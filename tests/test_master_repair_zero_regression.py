import json
import os
import sys
import threading
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from waste_route_optimizer import (
    app,
    db,
    User,
    Truck,
    Customer,
    MasterCustomer,
    SavedTemplate,
    DriverRouteAssignment,
    DriverLiveState,
    generate_auth_token,
    validate_google_maps_url,
    resolve_gmaps_url,
    migrate_saved_template_customers_to_master,
)


@pytest.fixture
def master_repair_client():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    with app.app_context():
        db.create_all()
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        Customer.query.delete()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(
            User.username.in_(['mr_adm', 'mr_drv1', 'mr_drv2', 'mr_unassigned'])
        ).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([1, 2])).delete(synchronize_session=False)
        db.session.commit()

        adm = User(
            username='mr_adm',
            password_hash=generate_password_hash('MrAdm@2026!'),
            role='ADMIN',
            is_superadmin=True,
            is_active=True,
            name='MR Admin',
        )
        t1 = Truck(id=1, name='Truck 1', is_active=True)
        t2 = Truck(id=2, name='Truck 2', is_active=True)
        d1 = User(
            username='mr_drv1',
            password_hash=generate_password_hash('MrDrv1@2026!'),
            role='DRIVER',
            is_active=True,
            name='MR Driver 1',
            truck_id=1,
        )
        d2 = User(
            username='mr_drv2',
            password_hash=generate_password_hash('MrDrv2@2026!'),
            role='DRIVER',
            is_active=True,
            name='MR Driver 2',
            truck_id=2,
        )
        d_un = User(
            username='mr_unassigned',
            password_hash=generate_password_hash('MrUn@2026!'),
            role='DRIVER',
            is_active=True,
            name='MR Unassigned',
            truck_id=None,
        )
        db.session.add_all([adm, t1, t2, d1, d2, d_un])
        db.session.commit()
        ids = {'adm': adm.id, 'd1': d1.id, 'd2': d2.id, 'd_un': d_un.id}

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['user_id'] = ids['adm']
            sess['role'] = 'ADMIN'
        yield client, ids

    with app.app_context():
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        Customer.query.delete()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(
            User.username.in_(['mr_adm', 'mr_drv1', 'mr_drv2', 'mr_unassigned'])
        ).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([1, 2])).delete(synchronize_session=False)
        db.session.commit()


def test_google_maps_short_url_accepted_and_ssrf_blocked(master_repair_client):
    client, _ = master_repair_client

    # Backend URL validation accepts maps.app.goo.gl short links
    ok, msg = validate_google_maps_url('https://maps.app.goo.gl/FQv6v3te77gMxJow9')
    assert ok is True
    assert msg == 'https://maps.app.goo.gl/FQv6v3te77gMxJow9'

    # SSRF targets are blocked BEFORE any HTTP request
    with patch('requests.get') as mock_get:
        assert resolve_gmaps_url('http://127.0.0.1/maps') == (None, None)
        assert resolve_gmaps_url('http://169.254.169.254/latest/meta-data') == (None, None)
        assert resolve_gmaps_url('https://evil.com/?google./maps') == (None, None)
        assert not mock_get.called

    # Redirect hop to localhost/private IP is blocked
    class _FakeRedirect:
        status_code = 302
        headers = {'Location': 'http://127.0.0.1:8000/admin'}
        url = 'https://maps.app.goo.gl/FQv6v3te77gMxJow9'
        text = ''

    with patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('142.250.190.14', 0))]), \
         patch('requests.get', return_value=_FakeRedirect()):
        assert resolve_gmaps_url('https://maps.app.goo.gl/FQv6v3te77gMxJow9') == (None, None)

    # POST /api/master_customers accepts https://maps.app.goo.gl/FQv6v3te77gMxJow9
    res = client.post('/api/master_customers', json={
        'name': 'Short Link Customer',
        'address': '10 Short Link Rd',
        'phone': '9898989898',
        'google_maps_url': 'https://maps.app.goo.gl/FQv6v3te77gMxJow9',
        'lat': 23.025,
        'lng': 72.575,
    })
    assert res.status_code == 201
    assert res.get_json()['customer']['google_maps_url'] == 'https://maps.app.goo.gl/FQv6v3te77gMxJow9'


def test_saved_template_sync_counters_exclude_assigned_instances_and_count_dups(master_repair_client):
    _, _ = master_repair_client

    with app.app_context():
        # 5 master library templates + 2 internal assigned driver snapshots (must be excluded)
        for t_idx in range(5):
            stops = [
                {
                    'id': 100 + s_idx,
                    'name': f'Cust T{t_idx}_S{s_idx}',
                    'phone': f'98000{t_idx:02d}{s_idx:03d}',
                    'address': f'{s_idx} St T{t_idx}',
                    'lat': 23.01 + s_idx * 0.001,
                    'lng': 72.51 + t_idx * 0.001,
                    'truck_id': 1,
                    'stop_number': s_idx + 1,
                }
                for s_idx in range(4)
            ]
            # Add a shared duplicate stop from T0 into T1..T4
            if t_idx > 0:
                stops.append({
                    'id': 100,
                    'name': 'Cust T0_S0',
                    'phone': '9800000000',
                    'address': '0 St T0',
                    'lat': 23.01,
                    'lng': 72.51,
                    'truck_id': 1,
                    'stop_number': 5,
                })
            db.session.add(SavedTemplate(
                name=f'Master Template {t_idx}',
                metadata_json='{}',
                customers_json=json.dumps(stops),
                is_assigned_instance=False,
            ))

        for a_idx in range(2):
            db.session.add(SavedTemplate(
                name=f'Assigned Snapshot {a_idx}',
                metadata_json='{}',
                customers_json=json.dumps([
                    {'id': 900 + a_idx, 'name': f'Snap {a_idx}', 'phone': f'970000000{a_idx}', 'address': 'Snap Rd', 'lat': 23.05, 'lng': 72.55}
                ]),
                is_assigned_instance=True,
            ))
        db.session.commit()

        stats1 = migrate_saved_template_customers_to_master()
        assert stats1['templates_scanned'] == 5
        assert stats1['processed'] == 24  # 5*4 + 4 shared
        assert stats1['newly_added'] == 20
        assert stats1['already_existing'] == 0
        assert stats1['duplicates_skipped'] == 4
        assert stats1['newly_added'] + stats1['already_existing'] + stats1['duplicates_skipped'] == stats1['processed']

        # Re-run: idempotent -> 0 newly_added, 20 unique already_existing, 4 duplicates_skipped
        stats2 = migrate_saved_template_customers_to_master()
        assert stats2['templates_scanned'] == 5
        assert stats2['processed'] == 24
        assert stats2['newly_added'] == 0
        assert stats2['already_existing'] == 20
        assert stats2['duplicates_skipped'] == 4


def test_master_customer_map_181_customers_and_spiderfy_and_frontend_url_check(master_repair_client):
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright
    client, _ = master_repair_client

    with app.app_context():
        # Create 181 MasterCustomers: 60 Thu, 67 Wed, 54 Tue (with 2 missing coords, and 2 sharing coords)
        mcs = []
        for i in range(181):
            no_coords = (i in (179, 180))
            dup_coords = (i in (0, 1))
            mcs.append(MasterCustomer(
                id=i + 1,
                name=f'MC {i + 1}',
                phone=f'910000{i:04d}',
                address=f'{i + 1} Master Ave',
                lat=None if no_coords else (23.0200 if dup_coords else 23.01 + (i % 30) * 0.001),
                lng=None if no_coords else (72.5700 if dup_coords else 72.51 + (i // 30) * 0.001),
                customer_status='ACTIVE',
                geocode_quality='EXACT' if not no_coords else 'UNKNOWN',
                coord_source='MANUAL' if not no_coords else 'UNKNOWN',
            ))
        db.session.add_all(mcs)

        def _make_stops(start_idx, count):
            return [
                {'id': idx + 1, 'master_customer_id': idx + 1, 'name': f'MC {idx + 1}', 'address': f'{idx + 1} Master Ave', 'truck_id': 1, 'stop_number': pos + 1}
                for pos, idx in enumerate(range(start_idx, start_idx + count))
            ]

        db.session.add_all([
            SavedTemplate(name='Thursday Route', metadata_json='{}', customers_json=json.dumps(_make_stops(0, 60)), is_assigned_instance=False),
            SavedTemplate(name='Wednesday Route', metadata_json='{}', customers_json=json.dumps(_make_stops(60, 67)), is_assigned_instance=False),
            SavedTemplate(name='Tuesday Route', metadata_json='{}', customers_json=json.dumps(_make_stops(127, 54)), is_assigned_instance=False),
        ])
        db.session.commit()

    r_map = client.get('/api/master_customers/map_data')
    assert r_map.status_code == 200
    mdata = r_map.get_json()
    assert mdata['total_count'] == 181
    assert mdata['missing_coords_count'] == 2
    assert mdata['unassigned_count'] == 0
    assert sum(t['count'] for t in mdata['templates']) == 181

    server = make_server('127.0.0.1', 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f'http://127.0.0.1:{server.server_port}'
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={'width': 1366, 'height': 860})
            ctx.route('**/*', lambda r: r.abort() if ('firebase' in r.request.url or 'openstreetmap' in r.request.url) else r.continue_())
            page = ctx.new_page()

            page.goto(f'{base_url}/login', wait_until='domcontentloaded')
            page.fill('input[name="username"]', 'mr_adm')
            page.fill('input[name="password"]', 'MrAdm@2026!')
            page.click('button[type="submit"]')
            page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

            page.goto(f'{base_url}/master-customers', wait_until='domcontentloaded')
            page.wait_for_function("() => typeof isValidGoogleMapsUrl === 'function' && typeof switchMasterCustomerView === 'function'", timeout=15000)
            page.evaluate("() => switchMasterCustomerView('map')")
            page.wait_for_function("() => typeof _masterCustomerMapPayload !== 'undefined' && _masterCustomerMapPayload && _masterCustomerMapPayload.total_count === 181 && _masterCustomerMapLayer && _masterCustomerMapLayer.getLayers().length === 179", timeout=15000)

            check = page.evaluate("""() => {
                const shortOk = isValidGoogleMapsUrl('https://maps.app.goo.gl/FQv6v3te77gMxJow9');
                const gooMapsOk = isValidGoogleMapsUrl('https://goo.gl/maps/abc123');
                const gMapsOk = isValidGoogleMapsUrl('https://www.google.com/maps/place/Test');
                const evilFail = isValidGoogleMapsUrl('https://evil.com/?google./maps');
                const mdFail = isValidGoogleMapsUrl('[Maps](https://maps.app.goo.gl/FQv6v3te77gMxJow9)');
                const httpFail = isValidGoogleMapsUrl('http://127.0.0.1/maps');
                const layers = _masterCustomerMapLayer ? _masterCustomerMapLayer.getLayers() : [];
                const coords = layers.map(l => {
                    const ll = l.getLatLng();
                    return `${ll.lat.toFixed(6)},${ll.lng.toFixed(6)}`;
                });
                const uniqueCoords = new Set(coords).size;
                return { shortOk, gooMapsOk, gMapsOk, evilFail, mdFail, httpFail, layerCount: layers.length, uniqueCoords };
            }""")
            assert check['shortOk'] is True
            assert check['gooMapsOk'] is True
            assert check['gMapsOk'] is True
            assert check['evilFail'] is False
            assert check['mdFail'] is False
            assert check['httpFail'] is False
            assert check['layerCount'] == 179
            assert check['uniqueCoords'] == 179  # Duplicate coords spiderfied!
            browser.close()
    finally:
        server.shutdown()


def test_security_idor_telemetry_live_sync_and_auth_hardening(master_repair_client):
    client, ids = master_repair_client

    with app.app_context():
        d1_tok = generate_auth_token(db.session.get(User, ids['d1']))
        un_tok = generate_auth_token(db.session.get(User, ids['d_un']))
        db.session.add(DriverLiveState(
            driver_id=ids['d2'],
            truck_id=2,
            status='online',
            latitude=23.099,
            longitude=72.599,
            location_available=True,
            heartbeat_at=9999999999999,
            location_at=9999999999999,
        ))
        ua_cust = Customer(id=9901, name='Unassigned Stop', address='1 UA', lat=23.01, lng=72.51, truck_id=None, stop_number=1)
        db.session.add(ua_cust)
        db.session.commit()

    # 1. Unassigned driver cannot read Truck 1 telemetry
    r_tel = client.get('/api/truck_telemetry/1', headers={'Authorization': f'Bearer {un_tok}'})
    assert r_tel.status_code == 403

    # 2. Driver 1 on /api/live_route_sync cannot see Truck 2's live GPS
    r_sync = client.get('/api/live_route_sync', headers={'Authorization': f'Bearer {d1_tok}'})
    assert r_sync.status_code == 200
    assert '2' not in (r_sync.get_json().get('fleet_telemetry') or {})

    # 3. Driver 1 on /api/mark_completed/<unassigned_id> returns 403 (never 500 TypeError)
    r_mc = client.post('/api/mark_completed/9901', headers={'Authorization': f'Bearer {d1_tok}'})
    assert r_mc.status_code == 403

    # 4. Deactivated session user cannot mint firebase_custom_token via /api/app_user_info
    with app.test_client() as c2:
        with c2.session_transaction() as sess:
            sess['user_id'] = ids['d1']
            sess['auth_version'] = 1
        with app.app_context():
            u1 = db.session.get(User, ids['d1'])
            u1.is_active = False
            db.session.commit()
        r_info = c2.get('/api/app_user_info')
        assert r_info.status_code == 401
        with app.app_context():
            u1 = db.session.get(User, ids['d1'])
            u1.is_active = True
            db.session.commit()
