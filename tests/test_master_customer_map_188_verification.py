import json
import threading

import pytest
from werkzeug.serving import make_server

from waste_route_optimizer import (
    MasterCustomer,
    SavedTemplate,
    User,
    app,
    db,
)


@pytest.fixture
def map_188_client():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    with app.app_context():
        db.create_all()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username == 'map188_adm').delete(synchronize_session=False)
        db.session.commit()

        adm = User(username='map188_adm', name='Map 188 Admin', role='ADMIN', is_active=True, is_superadmin=True)
        adm.set_password('Map188Pass!')
        db.session.add(adm)
        db.session.commit()
        adm_id = adm.id

    client = app.test_client()
    with client.session_transaction() as s:
        s['user_id'] = adm_id
        s['role'] = 'ADMIN'
        s['username'] = 'map188_adm'

    try:
        yield client
    finally:
        with app.app_context():
            MasterCustomer.query.delete()
            SavedTemplate.query.delete()
            User.query.filter(User.username == 'map188_adm').delete(synchronize_session=False)
            db.session.commit()


def test_master_customer_map_188_records_individual_accessibility(map_188_client):
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright
    client = map_188_client

    with app.app_context():
        mcs = []
        for i in range(188):
            cid = i + 1
            if i in (186, 187):
                lat, lng = (None, None) if i == 186 else (999.0, 999.0)
            elif i < 6:
                # 6 customers with identical coordinates
                lat, lng = 23.0225, 72.5714
            elif i < 10:
                # 4 customers with near-identical coordinates (~1.5m apart)
                lat, lng = 23.0350 + (i - 6) * 0.00001, 72.5850 + (i - 6) * 0.00001
            else:
                lat, lng = 23.00 + (i % 25) * 0.002, 72.50 + (i // 25) * 0.003

            name = 'Duplicate Name Co' if i in (10, 11) else f'Customer {cid:03d}'
            mcs.append(MasterCustomer(
                id=cid,
                name=name,
                phone=f'990000{i % 150:04d}',
                address=f'{cid} Shared Complex' if i < 6 else f'{cid} Street',
                lat=lat,
                lng=lng,
                customer_status=None if i == 185 else 'ACTIVE',
                geocode_quality='EXACT' if lat is not None and lat <= 90 else 'UNKNOWN',
                coord_source='MANUAL' if lat is not None and lat <= 90 else 'UNKNOWN',
            ))
        db.session.add_all(mcs)

        def _stops(start, count):
            return [{'id': idx + 1, 'master_customer_id': idx + 1, 'name': f'Customer {idx + 1:03d}', 'address': f'{idx + 1} St', 'truck_id': 1, 'stop_number': pos + 1} for pos, idx in enumerate(range(start, start + count))]

        db.session.add_all([
            SavedTemplate(name='Thursday Route', is_assigned_instance=False, customers_json=json.dumps(_stops(0, 60))),
            SavedTemplate(name='Wednesday Route', is_assigned_instance=False, customers_json=json.dumps(_stops(60, 60))),
            SavedTemplate(name='Tuesday Route', is_assigned_instance=False, customers_json=json.dumps(_stops(120, 50))),
            # Remaining 18 customers (170..187) are Unassigned (including the 2 missing coords)
        ])
        db.session.commit()

    # Verify API counts & pagination
    r_list = client.get('/api/master_customers?page=1&limit=50').get_json()
    assert r_list['total'] == 188 and r_list['total_pages'] == 4
    r_map = client.get('/api/master_customers/map_data').get_json()
    assert r_map['total_count'] == 188
    assert r_map['missing_coords_count'] == 2
    assert r_map['unassigned_count'] == 18

    server = make_server('127.0.0.1', 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f'http://127.0.0.1:{server.server_port}'

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={'width': 1366, 'height': 860})
            ctx.route('**/*', lambda r: r.abort() if ('firebase' in r.request.url or 'openstreetmap' in r.request.url) else r.continue_())
            page = ctx.new_page()
            js_errors = []
            page.on('pageerror', lambda err: js_errors.append(str(err)))

            page.goto(f'{base_url}/login', wait_until='domcontentloaded')
            page.fill('input[name="username"]', 'map188_adm')
            page.fill('input[name="password"]', 'Map188Pass!')
            page.click('button[type="submit"]')
            page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

            page.goto(f'{base_url}/master-customers', wait_until='domcontentloaded')
            page.wait_for_function("() => (document.getElementById('master-cust-page-info')?.innerText || '').includes('1-50 of 188 customers')", timeout=15000)

            page.evaluate("() => switchMasterCustomerView('map')")
            page.wait_for_function("() => typeof _masterCustomerMapPayload !== 'undefined' && _masterCustomerMapPayload && _masterCustomerMapPayload.total_count === 188 && Object.keys(window._masterMapMarkersById || {}).length === 186", timeout=15000)

            # Verify all 186 markers exist, identical & nearby coords have distinct rendered lat/lng, and each popup shows its exact customer
            check = page.evaluate("""() => {
                const markersById = window._masterMapMarkersById || {};
                const markerIds = Object.keys(markersById);
                const identicalCoords = [1, 2, 3, 4, 5, 6].map(id => {
                    const ll = markersById[id].getLatLng();
                    return `${ll.lat.toFixed(6)},${ll.lng.toFixed(6)}`;
                });
                const nearbyCoords = [7, 8, 9, 10].map(id => {
                    const ll = markersById[id].getLatLng();
                    return `${ll.lat.toFixed(6)},${ll.lng.toFixed(6)}`;
                });
                // Open popups on identical-coord customer #1 and #4 to confirm individual selection
                markersById[1].openPopup();
                const popup1 = markersById[1].getPopup().getContent();
                markersById[4].openPopup();
                const popup4 = markersById[4].getPopup().getContent();
                _masterCustomerMap.closePopup();
                _masterCustomerMap.setView([23.025, 72.575], 14, { animate: false });

                return {
                    markerCount: markerIds.length,
                    layerCount: _masterCustomerMapLayer.getLayers().length,
                    uniqueIdenticalPositions: new Set(identicalCoords).size,
                    uniqueNearbyPositions: new Set(nearbyCoords).size,
                    popup1Ok: popup1.includes('Customer 001'),
                    popup4Ok: popup4.includes('Customer 004'),
                    missingListText: (document.getElementById('map-missing-coords-list')?.innerText || ''),
                    badgeText: (document.getElementById('map-missing-coords-badge')?.innerText || ''),
                    thuColor: (_masterCustomerMapPayload.templates.find(t => t.name.includes('Thursday')) || {}).color,
                    wedColor: (_masterCustomerMapPayload.templates.find(t => t.name.includes('Wednesday')) || {}).color,
                    tueColor: (_masterCustomerMapPayload.templates.find(t => t.name.includes('Tuesday')) || {}).color,
                    unassignedColor: _masterCustomerMapPayload.unassigned_color,
                };
            }""")
            page.wait_for_timeout(350)
            before_refresh = page.evaluate("""() => {
                const zBefore = _masterCustomerMap.getZoom();
                const cBefore = _masterCustomerMap.getCenter();
                loadMasterCustomerMapData(false);
                return { zBefore, cBeforeLat: cBefore.lat, cBeforeLng: cBefore.lng };
            }""")
            page.wait_for_timeout(350)
            after_refresh = page.evaluate("""() => ({
                markerCount: Object.keys(window._masterMapMarkersById || {}).length,
                zAfter: _masterCustomerMap.getZoom(),
                cAfterLat: _masterCustomerMap.getCenter().lat,
                cAfterLng: _masterCustomerMap.getCenter().lng,
            })""")

            assert check['markerCount'] == 186
            assert check['layerCount'] == 186
            assert check['uniqueIdenticalPositions'] == 6
            assert check['uniqueNearbyPositions'] == 4
            assert check['popup1Ok'] is True and check['popup4Ok'] is True
            assert 'Customer 187' in check['missingListText']
            assert 'Customer 188' in check['missingListText']
            assert 'Map: 186 | No coords: 2 | Total: 188' in check['badgeText']
            assert after_refresh['markerCount'] == 186
            assert after_refresh['zAfter'] == before_refresh['zBefore']
            assert abs(after_refresh['cAfterLat'] - before_refresh['cBeforeLat']) < 1e-6
            assert abs(after_refresh['cAfterLng'] - before_refresh['cBeforeLng']) < 1e-6
            assert js_errors == []

            browser.close()
    finally:
        server.shutdown()
