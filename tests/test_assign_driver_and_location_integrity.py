import json
from types import SimpleNamespace
import pytest

import waste_route_optimizer as wro
from waste_route_optimizer import (
    Customer,
    DriverRouteAssignment,
    MasterCustomer,
    SavedTemplate,
    User,
    _extract_or_resolve_gmaps_coords,
    _resolve_master_customer_location,
    app,
    db,
    extract_coords_from_gmaps_url_fast,
    resolve_gmaps_url,
)


@pytest.fixture
def issue_ab_env():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False
    with app.app_context():
        db.create_all()
        DriverRouteAssignment.query.delete()
        Customer.query.delete()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username.in_(['ab_adm', 'ab_drv1', 'ab_drv2'])).delete(synchronize_session=False)
        db.session.commit()

        adm = User(username='ab_adm', name='AB Admin', role='ADMIN', is_active=True, is_superadmin=True)
        adm.set_password('AbAdm!123')
        drv1 = User(username='ab_drv1', name='AB Driver 1', role='DRIVER', is_active=True, truck_id=201)
        drv1.set_password('AbDrv1!123')
        drv2 = User(username='ab_drv2', name='AB Driver 2', role='DRIVER', is_active=True, truck_id=202)
        drv2.set_password('AbDrv2!123')
        db.session.add_all([adm, drv1, drv2])
        db.session.commit()

        yield {'adm_id': adm.id, 'drv1_id': drv1.id, 'drv2_id': drv2.id}

        DriverRouteAssignment.query.delete()
        Customer.query.delete()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username.in_(['ab_adm', 'ab_drv1', 'ab_drv2'])).delete(synchronize_session=False)
        db.session.commit()


def _adm_client(adm_id):
    c = app.test_client()
    with c.session_transaction() as s:
        s['user_id'] = adm_id
        s['username'] = 'ab_adm'
        s['role'] = 'ADMIN'
    return c


# =====================================================================
# ISSUE A: POST /api/assign_driver & active-route edit stability
# =====================================================================


def test_assign_driver_active_route_confirm_update_succeeds_without_name_error(issue_ab_env, monkeypatch):
    captured_sync = {}

    def _fake_sync(truck_id, active_custs, fb_patch):
        captured_sync['truck_id'] = truck_id
        captured_sync['stop_count'] = len(active_custs)
        captured_sync['patch_keys'] = set(fb_patch.keys())
        return True

    monkeypatch.setattr(wro, '_sync_active_stops_patch_to_firebase', _fake_sync)

    with app.app_context():
        mc = MasterCustomer(
            name='Active Stop One',
            address='101 Active Ave',
            phone='9811111111',
            lat=23.0225,
            lng=72.5714,
            customer_status='ACTIVE',
        )
        db.session.add(mc)
        db.session.flush()

        tpl = SavedTemplate(
            name='Route Active Edit',
            is_assigned_instance=False,
            customers_json=json.dumps([
                {
                    'name': 'Active Stop One',
                    'address': '101 Active Ave',
                    'phone': '9811111111',
                    'lat': 23.0225,
                    'lng': 72.5714,
                    'master_customer_id': mc.id,
                    'route_id': 1,
                }
            ]),
        )
        db.session.add(tpl)
        db.session.flush()

        da = DriverRouteAssignment(
            driver_id=issue_ab_env['drv1_id'],
            truck_id=201,
            day_label='Mon',
            source_template_id=tpl.id,
            snapshot_template_id=tpl.id,
            route_name=tpl.name,
            status='IN_PROGRESS',
            is_active_session=True,
        )
        db.session.add(da)
        cust = Customer(
            name='Active Stop One',
            address='101 Active Ave',
            phone='9811111111',
            lat=23.0225,
            lng=72.5714,
            truck_id=201,
            stop_number=1,
            status='PENDING',
            master_customer_id=mc.id,
        )
        db.session.add(cust)
        db.session.commit()
        da_id = da.id
        cust_id = cust.id

    client = _adm_client(issue_ab_env['adm_id'])
    resp = client.post(
        '/api/assign_driver',
        json={
            'driver_id': issue_ab_env['drv1_id'],
            'assignment_id': da_id,
            'confirmations': {str(cust_id): 'CONFIRMED'},
        },
    )
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    assert data['success'] is True
    assert data['firebase_synced'] is True
    assert captured_sync['truck_id'] == 201
    assert captured_sync['stop_count'] == 1
    assert f'{cust_id}/confirmation' in captured_sync['patch_keys']


def test_assign_driver_active_route_conflict_returns_409(issue_ab_env):
    with app.app_context():
        tpl = SavedTemplate(
            name='Conflict Route',
            is_assigned_instance=False,
            customers_json=json.dumps([
                {'name': 'Stop A', 'address': 'Addr A', 'lat': 23.01, 'lng': 72.51}
            ]),
        )
        db.session.add(tpl)
        db.session.flush()
        da = DriverRouteAssignment(
            driver_id=issue_ab_env['drv1_id'],
            truck_id=201,
            day_label='Mon',
            source_template_id=tpl.id,
            snapshot_template_id=tpl.id,
            route_name=tpl.name,
            status='IN_PROGRESS',
            is_active_session=True,
        )
        db.session.add(da)
        db.session.commit()
        da_id = da.id

    client = _adm_client(issue_ab_env['adm_id'])
    resp = client.post(
        '/api/assign_driver',
        json={'driver_id': issue_ab_env['drv2_id'], 'assignment_id': da_id},
    )
    assert resp.status_code == 409
    assert resp.get_json()['code'] == 'ROUTE_ALREADY_IN_PROGRESS'


def test_assign_driver_invalid_driver_and_template_return_errors(issue_ab_env):
    client = _adm_client(issue_ab_env['adm_id'])

    r_missing_drv = client.post('/api/assign_driver', json={'driver_id': 999999, 'template_id': 1})
    assert r_missing_drv.status_code in (400, 404)

    r_non_driver = client.post(
        '/api/assign_driver',
        json={'driver_id': issue_ab_env['adm_id'], 'template_id': 1},
    )
    assert r_non_driver.status_code in (400, 404)

    r_missing_tpl = client.post(
        '/api/assign_driver',
        json={'driver_id': issue_ab_env['drv2_id'], 'template_id': 999999},
    )
    assert r_missing_tpl.status_code in (400, 404)


def test_assign_driver_db_commit_failure_rolls_back_cleanly(issue_ab_env, monkeypatch):
    with app.app_context():
        tpl = SavedTemplate(
            name='Rollback Route',
            is_assigned_instance=False,
            customers_json=json.dumps([
                {'name': 'Rollback Stop', 'address': '102 Rollback Rd', 'lat': 23.02, 'lng': 72.52}
            ]),
        )
        db.session.add(tpl)
        db.session.flush()
        da = DriverRouteAssignment(
            driver_id=issue_ab_env['drv1_id'],
            truck_id=201,
            day_label='Mon',
            source_template_id=tpl.id,
            snapshot_template_id=tpl.id,
            route_name=tpl.name,
            status='IN_PROGRESS',
            is_active_session=True,
        )
        db.session.add(da)
        cust = Customer(
            name='Rollback Stop',
            address='102 Rollback Rd',
            phone='9811111112',
            lat=23.02,
            lng=72.52,
            truck_id=201,
            stop_number=1,
            status='PENDING',
        )
        db.session.add(cust)
        db.session.commit()
        da_id = da.id
        cust_id = cust.id

    original_commit = db.session.commit

    def _fail_commit():
        raise RuntimeError('Simulated DB commit failure')

    client = _adm_client(issue_ab_env['adm_id'])
    monkeypatch.setattr(db.session, 'commit', _fail_commit)
    try:
        resp = client.post(
            '/api/assign_driver',
            json={
                'driver_id': issue_ab_env['drv1_id'],
                'assignment_id': da_id,
                'confirmations': {str(cust_id): 'CONFIRMED'},
            },
        )
    finally:
        monkeypatch.setattr(db.session, 'commit', original_commit)

    assert resp.status_code == 500
    assert resp.get_json()['success'] is False


def test_assign_driver_firebase_sync_failure_preserves_sql_commit(issue_ab_env, monkeypatch):
    monkeypatch.setattr(wro, '_sync_active_stops_patch_to_firebase', lambda *a, **kw: False)

    with app.app_context():
        tpl = SavedTemplate(
            name='FB Fail Safe Route',
            is_assigned_instance=False,
            customers_json=json.dumps([
                {'name': 'Stop FB Safe', 'address': '103 Safe St', 'lat': 23.03, 'lng': 72.53}
            ]),
        )
        db.session.add(tpl)
        db.session.flush()
        da = DriverRouteAssignment(
            driver_id=issue_ab_env['drv1_id'],
            truck_id=201,
            day_label='Mon',
            source_template_id=tpl.id,
            snapshot_template_id=tpl.id,
            route_name=tpl.name,
            status='IN_PROGRESS',
            is_active_session=True,
        )
        db.session.add(da)
        cust = Customer(
            name='Stop FB Safe',
            address='103 Safe St',
            phone='9811111113',
            lat=23.03,
            lng=72.53,
            truck_id=201,
            stop_number=1,
            status='PENDING',
        )
        db.session.add(cust)
        db.session.commit()
        da_id = da.id
        cust_id = cust.id

    client = _adm_client(issue_ab_env['adm_id'])
    resp = client.post(
        '/api/assign_driver',
        json={
            'driver_id': issue_ab_env['drv1_id'],
            'assignment_id': da_id,
            'confirmations': {str(cust_id): 'CONFIRMED'},
        },
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['success'] is True
    assert data['firebase_synced'] is False

    with app.app_context():
        cust_db = db.session.get(Customer, cust_id)
        assert cust_db is not None
        assert cust_db.confirmation == 'CONFIRMED'


# =====================================================================
# ISSUE B: Google Maps short links, place-pin priority & map views
# =====================================================================


def test_extract_coords_prioritizes_place_pin_over_viewport():
    url_pin = 'https://www.google.com/maps/place/Test/@23.0100,72.5100,15z/data=!3m1!4b1!4m5!3m4!1s0x0:0x0!8m2!3d23.0456!4d72.5891'
    lat, lng = extract_coords_from_gmaps_url_fast(url_pin)
    assert (lat, lng) == pytest.approx((23.0456, 72.5891))

    url_q = 'https://www.google.com/maps/@23.0100,72.5100,15z?q=23.0555,72.5999'
    lat_q, lng_q = extract_coords_from_gmaps_url_fast(url_q)
    assert (lat_q, lng_q) == pytest.approx((23.0555, 72.5999))

    url_ll = 'https://www.google.com/maps?ll=23.0666,72.6001'
    lat_ll, lng_ll = extract_coords_from_gmaps_url_fast(url_ll)
    assert (lat_ll, lng_ll) == pytest.approx((23.0666, 72.6001))


def test_extract_coords_rejects_null_island_and_out_of_range():
    assert extract_coords_from_gmaps_url_fast('https://www.google.com/maps?q=0,0') == (None, None)
    assert extract_coords_from_gmaps_url_fast('https://www.google.com/maps?q=95.0,72.5') == (None, None)
    assert extract_coords_from_gmaps_url_fast('https://www.google.com/maps?q=23.0,190.0') == (None, None)


def test_resolve_gmaps_url_short_link_place_pin_over_viewport(issue_ab_env, monkeypatch):
    import socket
    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('216.58.200.14', 443))],
    )

    class _FakeResp:
        def __init__(self, status_code, headers=None, text=''):
            self.status_code = status_code
            self.headers = headers or {}
            self.text = text
            self.encoding = 'utf-8'
            self.raw = None

        def iter_content(self, chunk_size=65536):
            if self.text:
                yield self.text.encode('utf-8')

        def close(self):
            pass

    def _fake_get(url, **kwargs):
        if 'TestShortPin' in url:
            dest = (
                'https://www.google.com/maps/place/Society+Pin/@23.0111,72.5222,17z/'
                'data=!4m6!3m5!1s0x1:0x2!8m2!3d23.0777!4d72.6111'
            )
            return _FakeResp(302, headers={'Location': dest})
        if 'TestShortHtml' in url:
            html = '<meta itemprop="image" content="https://maps.google.com/maps/api/staticmap?center=23.0888%2C72.6222&zoom=17">'
            return _FakeResp(200, text=html)
        return _FakeResp(404)

    monkeypatch.setattr(wro.requests, 'get', _fake_get)

    lat1, lng1 = resolve_gmaps_url('https://maps.app.goo.gl/TestShortPin')
    assert (lat1, lng1) == pytest.approx((23.0777, 72.6111))

    lat2, lng2 = resolve_gmaps_url('https://goo.gl/maps/TestShortHtml')
    assert (lat2, lng2) == pytest.approx((23.0888, 72.6222))


def test_resolve_gmaps_url_ssrf_blocks_untrusted_private_and_localhost(issue_ab_env, monkeypatch):
    called = {'count': 0}

    def _should_not_fetch(*args, **kwargs):
        called['count'] += 1
        raise AssertionError('Network fetch must not occur for unsafe SSRF URLs')

    monkeypatch.setattr(wro.requests, 'get', _should_not_fetch)

    for bad_url in (
        'http://maps.app.goo.gl/abc',
        'https://127.0.0.1/maps',
        'https://localhost/maps',
        'https://169.254.169.254/latest/meta-data',
        'https://user:pass@maps.app.goo.gl/abc',
        'https://evil.example.com/maps?q=23.0,72.5',
    ):
        assert _extract_or_resolve_gmaps_coords(bad_url) == (None, None)

    assert called['count'] == 0


def test_unresolvable_short_link_not_guessed_and_flagged(issue_ab_env, monkeypatch):
    monkeypatch.setattr(wro, 'resolve_gmaps_url', lambda u: (None, None))
    monkeypatch.setattr(wro, 'geocode_address_robust', lambda addr: (None, None, 'FAILED'))

    mc = MasterCustomer(
        name='Unresolved Stop',
        address='Unknown Area',
        phone='9822222222',
        google_maps_url='https://maps.app.goo.gl/BrokenLink999',
        customer_status='ACTIVE',
    )
    lat, lng, src, qual = _resolve_master_customer_location(mc)
    assert lat is None and lng is None
    assert src is None
    assert qual is None


def test_master_customer_add_and_update_resolve_short_links(issue_ab_env, monkeypatch):
    def _fake_resolve(url):
        if 'NewShort1' in url:
            return (23.0411, 72.5411)
        if 'UpdatedShort2' in url:
            return (23.0522, 72.5522)
        return (None, None)

    monkeypatch.setattr(wro, 'resolve_gmaps_url', _fake_resolve)

    client = _adm_client(issue_ab_env['adm_id'])
    res_add = client.post(
        '/api/master_customers',
        json={
            'name': 'Short Link Customer',
            'address': '10 Short Link Road',
            'phone': '9833333333',
            'google_maps_url': 'https://maps.app.goo.gl/NewShort1',
        },
    )
    assert res_add.status_code == 201, res_add.get_json()
    cust_id = res_add.get_json()['customer']['id']

    with app.app_context():
        mc = db.session.get(MasterCustomer, cust_id)
        assert (mc.lat, mc.lng) == pytest.approx((23.0411, 72.5411))
        assert mc.coord_source == 'MAPS_URL'
        assert mc.geocode_quality == 'EXACT'

    res_upd = client.put(
        f'/api/master_customers/{cust_id}',
        json={
            'lat': None,
            'lng': None,
            'google_maps_url': 'https://maps.app.goo.gl/UpdatedShort2',
        },
    )
    assert res_upd.status_code == 200, res_upd.get_json()

    with app.app_context():
        mc2 = db.session.get(MasterCustomer, cust_id)
        assert (mc2.lat, mc2.lng) == pytest.approx((23.0522, 72.5522))
        assert mc2.coord_source == 'MAPS_URL'
        assert mc2.geocode_quality == 'EXACT'


def test_same_society_customers_remain_distinct_on_map_and_template_detail(issue_ab_env):
    with app.app_context():
        mc1 = MasterCustomer(
            name='Society Member A',
            address='A-101 Shanti Society, Ahmedabad',
            phone='9844444441',
            lat=23.0600,
            lng=72.5600,
            coord_source='MAPS_URL',
            geocode_quality='EXACT',
            customer_status='ACTIVE',
        )
        mc2 = MasterCustomer(
            name='Society Member B',
            address='B-202 Shanti Society, Ahmedabad',
            phone='9844444442',
            lat=23.0600,
            lng=72.5600,
            coord_source='MAPS_URL',
            geocode_quality='EXACT',
            customer_status='ACTIVE',
        )
        db.session.add_all([mc1, mc2])
        db.session.flush()

        tpl = SavedTemplate(
            name='Shanti Society Route',
            is_assigned_instance=False,
            customers_json=json.dumps([
                {
                    'name': mc1.name,
                    'address': mc1.address,
                    'phone': mc1.phone,
                    'lat': 23.0600,
                    'lng': 72.5600,
                    'master_customer_id': mc1.id,
                },
                {
                    'name': mc2.name,
                    'address': mc2.address,
                    'phone': mc2.phone,
                    'lat': 23.0600,
                    'lng': 72.5600,
                    'master_customer_id': mc2.id,
                },
            ]),
        )
        db.session.add(tpl)
        db.session.commit()
        tpl_id = tpl.id

    client = _adm_client(issue_ab_env['adm_id'])
    map_res = client.get('/api/master_customers/map_data')
    assert map_res.status_code == 200
    map_payload = map_res.get_json()
    markers = map_payload.get('markers', map_payload.get('customers', []))
    names_on_map = {m['name'] for m in markers}
    assert 'Society Member A' in names_on_map
    assert 'Society Member B' in names_on_map

    tpl_res = client.get(f'/api/templates/{tpl_id}')
    assert tpl_res.status_code == 200
    tpl_data = tpl_res.get_json()
    stops = tpl_data.get('template', {}).get('customers', tpl_data.get('customers', []))
    assert len(stops) == 2
    assert {s['name'] for s in stops} == {'Society Member A', 'Society Member B'}


def test_sync_active_stops_fallback_filters_ineligible_and_preserves_route_metadata(issue_ab_env, monkeypatch):
    monkeypatch.setitem(app.config, 'ENABLE_RTDB_SYNC_IN_TESTS', True)
    monkeypatch.setattr(wro, 'get_firebase_rtdb_url', lambda: 'http://127.0.0.1:9000')
    monkeypatch.setattr(wro, 'get_firebase_token', lambda: 'fake-token')

    rtdb_route = {
        'route_session_id': 'sess-123',
        'route_name': 'Morning Route',
        'stops': None,
    }
    calls = []

    def _fake_get(url, timeout=6):
        calls.append(('GET', url))
        return SimpleNamespace(status_code=200, json=lambda: rtdb_route.get('stops'))

    def _fake_put(url, json=None, timeout=6):
        calls.append(('PUT', url, json))
        assert '/routes/route_201/stops.json' in url
        assert '/routes/route_201.json' not in url
        rtdb_route['stops'] = json
        return SimpleNamespace(status_code=200)

    def _fake_patch(url, json=None, timeout=6):
        calls.append(('PATCH', url, json))
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(wro.requests, 'get', _fake_get)
    monkeypatch.setattr(wro.requests, 'put', _fake_put)
    monkeypatch.setattr(wro.requests, 'patch', _fake_patch)

    eligible = SimpleNamespace(
        id=101,
        name='Active Customer',
        address='10 Active Rd',
        phone='9800000001',
        lat=23.01,
        lng=72.51,
        stop_number=1,
        status='PENDING',
        confirmation='CONFIRMED',
        deliver_bag=True,
        customer_status='ACTIVE',
    )
    depot_neg = SimpleNamespace(
        id=-1,
        name='Depot Negative',
        address='Depot',
        phone='',
        lat=23.0,
        lng=72.5,
        stop_number=0,
        status='PENDING',
        confirmation='NOT_CONFIRMED',
        deliver_bag=False,
        customer_status='ACTIVE',
    )
    inactive = SimpleNamespace(
        id=102,
        name='Inactive Customer',
        address='11 Old Rd',
        phone='9800000002',
        lat=23.02,
        lng=72.52,
        stop_number=2,
        status='PENDING',
        confirmation='NOT_CONFIRMED',
        deliver_bag=False,
        customer_status='INACTIVE',
    )

    ok = wro._sync_active_stops_patch_to_firebase(201, [eligible, depot_neg, inactive], {'101/confirmation': 'CONFIRMED'})
    assert ok is True
    assert rtdb_route['route_session_id'] == 'sess-123'
    assert rtdb_route['route_name'] == 'Morning Route'
    assert set(rtdb_route['stops'].keys()) == {'101'}
    assert any(c[0] == 'PUT' for c in calls)
    assert not any(c[0] == 'PATCH' for c in calls)

    # Empty eligible list returns True safely without writing
    calls.clear()
    rtdb_route['stops'] = None
    ok_empty = wro._sync_active_stops_patch_to_firebase(201, [depot_neg, inactive], {'101/confirmation': 'CONFIRMED'})
    assert ok_empty is True
    assert not any(c[0] == 'PUT' for c in calls)

    # Existing valid stops still use PATCH on /stops.json
    calls.clear()
    rtdb_route['stops'] = {'101': {'name': 'Active Customer'}}
    ok_patch = wro._sync_active_stops_patch_to_firebase(201, [eligible], {'101/confirmation': 'CONFIRMED'})
    assert ok_patch is True
    assert any(c[0] == 'PATCH' and '/routes/route_201/stops.json' in c[1] for c in calls)
    assert not any(c[0] == 'PUT' for c in calls)

    # Firebase failure isolation returns False without raising
    monkeypatch.setattr(wro.requests, 'get', lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('RTDB down')))
    assert wro._sync_active_stops_patch_to_firebase(201, [eligible], {'101/confirmation': 'CONFIRMED'}) is False
