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
def same_society_client():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    with app.app_context():
        db.create_all()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username == 'soc_adm').delete(synchronize_session=False)
        db.session.commit()

        adm = User(username='soc_adm', name='Society Admin', role='ADMIN', is_active=True, is_superadmin=True)
        adm.set_password('SocAdmPass!')
        db.session.add(adm)
        db.session.commit()
        adm_id = adm.id

    client = app.test_client()
    with client.session_transaction() as s:
        s['user_id'] = adm_id
        s['role'] = 'ADMIN'
        s['username'] = 'soc_adm'

    try:
        yield client
    finally:
        with app.app_context():
            MasterCustomer.query.delete()
            SavedTemplate.query.delete()
            User.query.filter(User.username == 'soc_adm').delete(synchronize_session=False)
            db.session.commit()


def test_same_society_overlapping_customers_individually_accessible(same_society_client):
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright
    client = same_society_client

    with app.app_context():
        mcs = []
        # 10 different customers in Society Alpha with IDENTICAL coordinates
        for i in range(1, 11):
            mcs.append(MasterCustomer(
                id=i,
                name=f'Alpha Resident {i:02d}',
                phone=f'98100000{i:02d}',
                address=f'Flat {i:02d}, Alpha Residency',
                lat=23.022500,
                lng=72.571400,
                customer_status='ACTIVE',
            ))
        # 5 different customers in Society Beta with IDENTICAL coordinates
        for j in range(1, 6):
            cid = 10 + j
            mcs.append(MasterCustomer(
                id=cid,
                name=f'Beta Resident {j:02d}',
                phone=f'98200000{j:02d}',
                address=f'Flat {j:02d}, Beta Residency',
                lat=23.035000,
                lng=72.585000,
                customer_status='ACTIVE',
            ))
        # 3 nearby societies + same-name different-ID records
        mcs.append(MasterCustomer(id=16, name='Gamma Villa', phone='9830000001', address='Gamma Residency', lat=23.035200, lng=72.585200, customer_status='ACTIVE'))
        mcs.append(MasterCustomer(id=17, name='Gamma Villa', phone='9830000002', address='Gamma Residency Wing B', lat=23.035250, lng=72.585250, customer_status='ACTIVE'))
        mcs.append(MasterCustomer(id=18, name='Unassigned Neighbor', phone='9830000003', address='Delta Residency', lat=23.040000, lng=72.590000, customer_status='ACTIVE'))
        db.session.add_all(mcs)

        def _stops(cids):
            return [{'id': cid, 'master_customer_id': cid, 'name': f'Cust {cid}', 'address': 'Soc', 'truck_id': 1, 'stop_number': idx + 1} for idx, cid in enumerate(cids)]

        db.session.add_all([
            SavedTemplate(name='Thursday Route', is_assigned_instance=False, customers_json=json.dumps(_stops([1, 2, 3, 4, 5, 11, 12]))),
            SavedTemplate(name='Wednesday Route', is_assigned_instance=False, customers_json=json.dumps(_stops([6, 7, 8, 13, 14]))),
            SavedTemplate(name='Tuesday Route', is_assigned_instance=False, customers_json=json.dumps(_stops([9, 10, 15, 16, 17]))),
            # #18 stays Unassigned
        ])
        db.session.commit()

    r_map = client.get('/api/master_customers/map_data').get_json()
    assert r_map['total_count'] == 18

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
            page.fill('input[name="username"]', 'soc_adm')
            page.fill('input[name="password"]', 'SocAdmPass!')
            page.click('button[type="submit"]')
            page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

            page.goto(f'{base_url}/master-customers', wait_until='domcontentloaded')
            page.evaluate("() => switchMasterCustomerView('map')")
            page.wait_for_function("() => Object.keys(window._masterMapMarkersById || {}).length === 18", timeout=15000)

            # Click and inspect ALL 18 markers individually (10 Alpha + 5 Beta + 3 nearby)
            res = page.evaluate("""() => {
                const markers = window._masterMapMarkersById || {};
                const alphaPositions = new Set();
                const betaPositions = new Set();
                const alphaMatched = [];
                const betaMatched = [];

                for (let id = 1; id <= 10; id++) {
                    const m = markers[id];
                    const ll = m.getLatLng();
                    alphaPositions.add(`${ll.lat.toFixed(6)},${ll.lng.toFixed(6)}`);
                    m.openPopup();
                    const html = m.getPopup().getContent();
                    alphaMatched.push(html.includes(`Alpha Resident ${String(id).padStart(2, '0')}`) && html.includes(`editMasterCustomer(${id})`));
                }
                for (let id = 11; id <= 15; id++) {
                    const m = markers[id];
                    const ll = m.getLatLng();
                    betaPositions.add(`${ll.lat.toFixed(6)},${ll.lng.toFixed(6)}`);
                    m.openPopup();
                    const html = m.getPopup().getContent();
                    betaMatched.push(html.includes(`Beta Resident ${String(id - 10).padStart(2, '0')}`) && html.includes(`editMasterCustomer(${id})`));
                }

                // Route colors preserved: #1 (Thu) != #6 (Wed) != #9 (Tue) != #18 (Unassigned)
                const colorsDistinct = new Set([
                    markers[1].options.fillColor,
                    markers[6].options.fillColor,
                    markers[9].options.fillColor,
                    markers[18].options.fillColor,
                ]).size === 4;

                // Background refresh preserves all 18 markers without duplicates
                loadMasterCustomerMapData(false);

                return {
                    totalMarkers: Object.keys(markers).length,
                    alphaUniquePositions: alphaPositions.size,
                    betaUniquePositions: betaPositions.size,
                    allAlphaMatched: alphaMatched.every(Boolean),
                    allBetaMatched: betaMatched.every(Boolean),
                    colorsDistinct,
                };
            }""")
            page.wait_for_timeout(300)
            after_refresh_count = page.evaluate("() => Object.keys(window._masterMapMarkersById || {}).length")

            # Test search within the same society
            page.fill('#master-cust-search', 'Alpha Resident 07')
            page.wait_for_function("() => Object.keys(window._masterMapMarkersById || {}).length === 1 && Boolean(window._masterMapMarkersById[7])", timeout=10000)

            assert res['totalMarkers'] == 18
            assert res['alphaUniquePositions'] == 10
            assert res['betaUniquePositions'] == 5
            assert res['allAlphaMatched'] is True
            assert res['allBetaMatched'] is True
            assert res['colorsDistinct'] is True
            assert after_refresh_count == 18
            assert js_errors == []

            # Confirm DB coordinates were NEVER modified
            with app.app_context():
                for i in range(1, 11):
                    mc = db.session.get(MasterCustomer, i)
                    assert mc.lat == pytest.approx(23.0225) and mc.lng == pytest.approx(72.5714)

            browser.close()
    finally:
        server.shutdown()
