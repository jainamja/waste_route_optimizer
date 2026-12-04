import json
import os
import sys
import threading
from unittest.mock import MagicMock, patch

import pytest
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from waste_route_optimizer import (
    app,
    db,
    User,
    Truck,
    Customer,
    SavedTemplate,
    Metadata,
    DriverLiveState,
    TruckTelemetryHistory,
    leg_cache,
    _compute_metrics_for_stops_detailed,
    recompute_route_metrics,
)


@pytest.fixture
def metrics_client():
    app.config['TESTING'] = True
    leg_cache.clear()
    with app.app_context():
        db.create_all()
        DriverLiveState.query.delete()
        TruckTelemetryHistory.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        SavedTemplate.query.filter(SavedTemplate.name.like('MetricsTest%')).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['metrics_admin', 'metrics_drv_anil', 'metrics_drv_jainam'])).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([1, 2])).delete(synchronize_session=False)

        admin = User(
            username='metrics_admin',
            password_hash=generate_password_hash('MetricsAdmin@2026!'),
            role='ADMIN',
            is_superadmin=True,
            name='Metrics Admin',
        )
        t1 = Truck(id=1, name='Truck 1', is_active=True)
        t2 = Truck(id=2, name='Truck 2', is_active=True)
        d1 = User(
            username='metrics_drv_anil',
            password_hash=generate_password_hash('MetricsDrv@2026!'),
            role='DRIVER',
            name='Anil',
            truck_id=1,
        )
        d2 = User(
            username='metrics_drv_jainam',
            password_hash=generate_password_hash('MetricsDrv@2026!'),
            role='DRIVER',
            name='jainam',
            truck_id=2,
        )
        db.session.add_all([admin, t1, t2, d1, d2])
        db.session.commit()
        admin_id = admin.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['username'] = 'metrics_admin'
            sess['role'] = 'ADMIN'
            sess['is_superadmin'] = True
        yield client

    with app.app_context():
        Customer.query.delete()
        Metadata.query.delete()
        SavedTemplate.query.filter(SavedTemplate.name.like('MetricsTest%')).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['metrics_admin', 'metrics_drv_anil', 'metrics_drv_jainam'])).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([1, 2])).delete(synchronize_session=False)
        db.session.commit()


def _create_template(name, stops, start_coord='23.0225, 72.5714', end_coord='23.0225, 72.5714'):
    with app.app_context():
        tpl = SavedTemplate(
            name=name,
            metadata_json=json.dumps({
                'start_coords': json.dumps([start_coord]),
                'end_coords': json.dumps([end_coord]),
            }),
            customers_json=json.dumps(stops),
            is_assigned_instance=False,
        )
        db.session.add(tpl)
        db.session.commit()
        return tpl.id


def _make_stops_list(count=62, base_lat=23.0225, base_lng=72.5714):
    return [
        {
            'id': idx,
            'name': f'Customer Stop {idx}',
            'address': f'{idx} Waste Pickup St, Ahmedabad',
            'phone': f'980000{idx:04d}',
            'lat': round(base_lat + (idx * 0.0008), 6),
            'lng': round(base_lng + ((idx % 7) * 0.0012), 6),
            'truck_id': None,
            'stop_number': idx,
        }
        for idx in range(1, count + 1)
    ]


def _mock_osrm_response(dist_per_leg=500.0, dur_per_leg=60.0):
    def _fake_get(url, timeout=None, **kwargs):
        resp = MagicMock()
        if 'project-osrm.org' in url:
            # Extract coordinates count from semicolon-separated path
            coords_part = url.split('/driving/')[1].split('?')[0]
            pts = coords_part.split(';')
            n_legs = max(0, len(pts) - 1)
            resp.status_code = 200
            resp.json.return_value = {
                'code': 'Ok',
                'routes': [{'legs': [{'distance': dist_per_leg, 'duration': dur_per_leg} for _ in range(n_legs)]}],
            }
            return resp
        resp.status_code = 404
        resp.json.return_value = {}
        return resp
    return _fake_get


# 1. Empty / unlocated / partial-coord validation
def test_missing_coordinates_never_fake_zero(metrics_client):
    with app.app_context():
        c1 = Customer(id=101, name='NoCoord 1', address='Unknown 1', lat=None, lng=None, truck_id=2, stop_number=1, status='PENDING')
        c2 = Customer(id=102, name='NoCoord 2', address='Unknown 2', lat=0.0, lng=0.0, truck_id=2, stop_number=2, status='PENDING')
        db.session.add_all([c1, c2])
        db.session.add(Metadata(key='workspace_truck_ids', value='[2]'))
        db.session.commit()

    resp = metrics_client.get('/api/data')
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['metrics_summary']['status'] == 'UNAVAILABLE'
    assert body['metrics_summary']['total_distance_m'] is None
    assert body['metrics_summary']['avg_duration_s'] is None
    assert body['route_groups'][0]['metrics_status'] == 'UNAVAILABLE'
    assert body['route_groups'][0]['distance_m'] is None
    assert body['route_groups'][0]['duration_s'] is None


def test_partial_missing_coordinates_calculates_valid_stops(metrics_client):
    with app.app_context():
        c1 = Customer(id=201, name='Valid 1', address='A', lat=23.0300, lng=72.5800, truck_id=1, stop_number=1, status='PENDING')
        c2 = Customer(id=202, name='Invalid 2', address='B', lat=None, lng=None, truck_id=1, stop_number=2, status='PENDING')
        db.session.add_all([c1, c2])
        db.session.add(Metadata(key='workspace_truck_ids', value='[1]'))
        db.session.commit()

    with patch('waste_route_optimizer.requests.get', side_effect=_mock_osrm_response(dist_per_leg=1200.0, dur_per_leg=150.0)):
        resp = metrics_client.get('/api/data')
    assert resp.status_code == 200
    body = resp.get_json()
    grp = body['route_groups'][0]
    assert grp['metrics_status'] == 'OK'
    # 1 valid stop => start -> Valid 1 = 1 leg (1200m, 150s) + 300s service = 450s
    assert grp['distance_m'] == 1200
    assert grp['drive_duration_s'] == 150
    assert grp['service_duration_s'] == 300
    assert grp['duration_s'] == 450


# 2. Provider fallback chain: Google Maps -> OSRM -> Geodesic
def test_provider_priority_google_directions_with_traffic(metrics_client, monkeypatch):
    monkeypatch.setenv('GMAPS_API_KEY', 'test_fake_key_123')
    stops = [
        Customer(id=301, name='S1', address='A', lat=23.030, lng=72.580, truck_id=2, stop_number=1, status='PENDING'),
        Customer(id=302, name='S2', address='B', lat=23.040, lng=72.590, truck_id=2, stop_number=2, status='PENDING'),
    ]

    def _fake_gmaps_get(url, params=None, timeout=None, **kwargs):
        assert 'directions/json' in url
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            'status': 'OK',
            'routes': [{
                'legs': [
                    {'distance': {'value': 1500}, 'duration': {'value': 200}, 'duration_in_traffic': {'value': 240}},
                    {'distance': {'value': 2100}, 'duration': {'value': 300}, 'duration_in_traffic': {'value': 330}},
                    {'distance': {'value': 1800}, 'duration': {'value': 250}},
                ]
            }]
        }
        return resp

    with app.app_context():
        with patch('waste_route_optimizer.requests.get', side_effect=_fake_gmaps_get):
            det = _compute_metrics_for_stops_detailed(
                stops, '23.0225, 72.5714', end_coord_str='23.0225, 72.5714', route_key='truck_2', force_refresh=True
            )

    assert det['status'] == 'OK'
    assert det['provider'] == 'google_maps'
    assert det['distance_m'] == 1500 + 2100 + 1800
    assert det['drive_duration_s'] == 240 + 330 + 250
    assert det['service_duration_s'] == 600  # 2 stops * 300s
    assert det['duration_s'] == 240 + 330 + 250 + 600


def test_gmaps_failure_falls_back_to_osrm_even_with_key_set(metrics_client, monkeypatch):
    monkeypatch.setenv('GMAPS_API_KEY', 'test_fake_key_123')
    stops = [
        Customer(id=401, name='S1', address='A', lat=23.030, lng=72.580, truck_id=2, stop_number=1, status='PENDING'),
        Customer(id=402, name='S2', address='B', lat=23.040, lng=72.590, truck_id=2, stop_number=2, status='PENDING'),
    ]
    calls = []

    def _fake_get(url, params=None, timeout=None, **kwargs):
        calls.append(url)
        resp = MagicMock()
        if 'googleapis.com' in url:
            resp.status_code = 200
            resp.json.return_value = {'status': 'REQUEST_DENIED', 'error_message': 'API key restricted'}
            return resp
        if 'project-osrm.org' in url:
            resp.status_code = 200
            resp.json.return_value = {
                'code': 'Ok',
                'routes': [{'legs': [{'distance': 1100.0, 'duration': 140.0}, {'distance': 900.0, 'duration': 110.0}]}],
            }
            return resp
        raise AssertionError(f'Unexpected URL: {url}')

    with app.app_context():
        with patch('waste_route_optimizer.requests.get', side_effect=_fake_get):
            det = _compute_metrics_for_stops_detailed(stops, '23.0225, 72.5714', route_key='truck_2', force_refresh=True)

    assert any('googleapis.com' in u for u in calls)
    assert any('project-osrm.org' in u for u in calls)
    assert det['status'] == 'OK'
    assert det['provider'] == 'osrm'
    assert det['distance_m'] == 2000
    assert det['drive_duration_s'] == 250
    assert det['service_duration_s'] == 600
    assert det['duration_s'] == 850


def test_osrm_leg_mismatch_and_failure_falls_back_to_geodesic(metrics_client, monkeypatch):
    monkeypatch.delenv('GMAPS_API_KEY', raising=False)
    stops = [
        Customer(id=501, name='S1', address='A', lat=23.0325, lng=72.5814, truck_id=2, stop_number=1, status='PENDING'),
        Customer(id=502, name='S2', address='B', lat=23.0425, lng=72.5914, truck_id=2, stop_number=2, status='PENDING'),
    ]

    def _bad_osrm(url, timeout=None, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        # Leg mismatch (1 instead of 2) triggers geodesic fallback
        resp.json.return_value = {'code': 'Ok', 'routes': [{'legs': [{'distance': 100, 'duration': 10}]}]}
        return resp

    with app.app_context():
        with patch('waste_route_optimizer.requests.get', side_effect=_bad_osrm):
            det = _compute_metrics_for_stops_detailed(stops, '23.0225, 72.5714', route_key='truck_2', force_refresh=True)

    assert det['status'] == 'OK'
    assert det['provider'] == 'geodesic'
    assert det['distance_m'] > 2000
    assert det['service_duration_s'] == 600
    assert det['duration_s'] == det['drive_duration_s'] + 600


# 3. 62-stop chunking + deploy template + driver assignment (Truck 2 / jainam) + caching + self-healing
def test_deploy_62_stops_and_assign_driver_jainam_preserves_metrics_and_caches(metrics_client, monkeypatch):
    monkeypatch.delenv('GMAPS_API_KEY', raising=False)
    stops_62 = _make_stops_list(62)
    tpl_id = _create_template('MetricsTest 62 Stops', stops_62)

    osrm_calls = []

    def _tracked_osrm(url, timeout=None, **kwargs):
        osrm_calls.append(url)
        return _mock_osrm_response(dist_per_leg=400.0, dur_per_leg=50.0)(url, timeout=timeout, **kwargs)

    with patch('waste_route_optimizer.get_firebase_token', return_value=None), \
         patch('waste_route_optimizer.requests.get', side_effect=_tracked_osrm):
        dep_resp = metrics_client.post(f'/api/deploy_template/{tpl_id}')
        assert dep_resp.status_code == 200
        assert dep_resp.get_json()['success'] is True

        data1 = metrics_client.get('/api/data').get_json()
        assert data1['unassigned_count'] == 1
        ua_grp = data1['route_groups'][0]
        assert ua_grp['metrics_status'] == 'OK'
        # 62 stops with start & end depot => 63 legs * 400m = 25200m; 63*50s + 62*300s = 21750s
        assert ua_grp['distance_m'] == 63 * 400
        assert ua_grp['drive_duration_s'] == 63 * 50
        assert ua_grp['service_duration_s'] == 62 * 300
        assert ua_grp['duration_s'] == 63 * 50 + 62 * 300
        assert data1['metrics_summary']['status'] == 'OK'
        assert data1['metrics_summary']['total_distance_m'] == 63 * 400
        assert data1['metrics_summary']['avg_duration_s'] == 63 * 50 + 62 * 300

        calls_after_deploy = len(osrm_calls)
        assert calls_after_deploy > 0

        # Assign Driver jainam (Truck 2)
        with app.app_context():
            jainam = User.query.filter_by(username='metrics_drv_jainam').first()
            jainam_id = jainam.id

        with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')):
            assign_resp = metrics_client.post('/api/assign_driver', json={
                'driver_id': jainam_id,
                'route_key': ua_grp['route_key'],
            })
        assert assign_resp.status_code == 200
        assert assign_resp.get_json()['truck_id'] == 2

        # Reload /api/data -> Truck 2 shows exact non-zero metrics & cache prevents extra OSRM HTTP requests!
        data2 = metrics_client.get('/api/data').get_json()
        assert data2['assigned_count'] == 1
        grp2 = data2['route_groups'][0]
        assert grp2['truck_id'] == 2
        assert grp2['driver_name'] == 'jainam'
        assert grp2['metrics_status'] == 'OK'
        assert grp2['distance_m'] == 63 * 400
        assert grp2['duration_s'] == 63 * 50 + 62 * 300
        assert data2['metrics_summary']['total_distance_m'] == 63 * 400
        assert data2['metrics_summary']['avg_duration_s'] == 63 * 50 + 62 * 300
        assert len(osrm_calls) == calls_after_deploy  # cache hit!


def test_self_heal_missing_stale_metadata_reconstructs_on_api_data(metrics_client, monkeypatch):
    monkeypatch.delenv('GMAPS_API_KEY', raising=False)
    with app.app_context():
        for i in range(1, 5):
            db.session.add(Customer(
                id=700 + i, name=f'Legacy Stop {i}', address='Ahmedabad',
                lat=23.025 + i * 0.002, lng=72.575 + i * 0.002,
                truck_id=2, stop_number=i, status='PENDING',
            ))
        # Simulate pre-fix bug state: assigned stops exist on Truck 2, but metrics metadata was empty
        db.session.add(Metadata(key='workspace_truck_ids', value='[2]'))
        db.session.add(Metadata(key='route_distances', value='[]'))
        db.session.add(Metadata(key='route_times', value='[]'))
        db.session.commit()

    with patch('waste_route_optimizer.requests.get', side_effect=_mock_osrm_response(dist_per_leg=750.0, dur_per_leg=90.0)):
        body = metrics_client.get('/api/data').get_json()

    assert body['metrics_summary']['status'] == 'OK'
    assert body['route_groups'][0]['truck_id'] == 2
    assert body['route_groups'][0]['distance_m'] == 4 * 750
    assert body['route_groups'][0]['duration_s'] == (4 * 90) + (4 * 300)

    # Confirm persisted back to Metadata
    with app.app_context():
        am = Metadata.query.filter_by(key='assigned_route_metrics').first()
        assert am is not None
        parsed = json.loads(am.value)
        assert parsed['2']['distance_m'] == 4 * 750
        assert parsed['2']['duration_s'] == (4 * 90) + (4 * 300)


# 4. Dynamic recalculation on Add, Remove, Reorder, Edit, Mark Complete & Multi-Truck isolation
def test_recalculation_on_add_remove_reorder_edit_and_multi_truck(metrics_client, monkeypatch):
    monkeypatch.delenv('GMAPS_API_KEY', raising=False)
    with app.app_context():
        db.session.add(Customer(id=801, name='T1 Stop 1', address='A', lat=23.030, lng=72.580, truck_id=1, stop_number=1, status='PENDING'))
        db.session.add(Customer(id=802, name='T2 Stop 1', address='B', lat=23.035, lng=72.585, truck_id=2, stop_number=1, status='PENDING'))
        db.session.add(Customer(id=803, name='T2 Stop 2', address='C', lat=23.050, lng=72.600, truck_id=2, stop_number=2, status='PENDING'))
        db.session.add(Metadata(key='workspace_truck_ids', value='[1, 2]'))
        db.session.add(Metadata(key='start_coords', value='["23.0225, 72.5714", "23.0225, 72.5714"]'))
        db.session.commit()
        recompute_route_metrics(force_refresh=True)

    def _dist_sensitive_osrm(url, timeout=None, **kwargs):
        # Compute unique OSRM leg distances/durations proportional to coordinate deltas so reorders change result
        coords_part = url.split('/driving/')[1].split('?')[0]
        pts = [tuple(map(float, p.split(','))) for p in coords_part.split(';')]
        legs = []
        for idx in range(len(pts) - 1):
            lng1, lat1 = pts[idx]
            lng2, lat2 = pts[idx + 1]
            d = round((abs(lat2 - lat1) + abs(lng2 - lng1)) * 100000.0, 2)
            t = round(d / 8.0, 2)
            legs.append({'distance': d, 'duration': t})
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {'code': 'Ok', 'routes': [{'legs': legs}]}
        return resp

    with patch('waste_route_optimizer.get_firebase_token', return_value=None), \
         patch('waste_route_optimizer.requests.get', side_effect=_dist_sensitive_osrm):
        with app.app_context():
            recompute_route_metrics(force_refresh=True)
        init_data = metrics_client.get('/api/data').get_json()
        t1_init = next(g for g in init_data['route_groups'] if g['truck_id'] == 1)
        t2_init = next(g for g in init_data['route_groups'] if g['truck_id'] == 2)
        assert t1_init['distance_m'] != t2_init['distance_m']

        # Edit Assigned Route filtered query (?truck_id=2) must NOT clobber Truck 1 metadata
        filtered_t2 = metrics_client.get('/api/data?truck_id=2').get_json()
        assert len(filtered_t2['route_groups']) == 1
        assert filtered_t2['route_groups'][0]['truck_id'] == 2
        assert filtered_t2['route_groups'][0]['distance_m'] == t2_init['distance_m']
        full_after_filter = metrics_client.get('/api/data').get_json()
        assert len(full_after_filter['route_groups']) == 2

        # Add stop to Truck 2 -> distance & service time (+300s) increase
        add_resp = metrics_client.post('/api/add_stop', json={
            'name': 'T2 Stop 3 Far',
            'address': 'D',
            'lat': 23.080,
            'lng': 72.630,
            'insert_mode': 'manual',
            'target_truck_id': 2,
            'target_sequence': 2,
        })
        assert add_resp.status_code == 200
        new_cust_id = add_resp.get_json()['customer_id']
        after_add = metrics_client.get('/api/data').get_json()
        t2_add = next(g for g in after_add['route_groups'] if g['truck_id'] == 2)
        assert t2_add['distance_m'] > t2_init['distance_m']
        assert t2_add['service_duration_s'] == 900  # 3 stops * 300s

        # Edit stop coords -> distance changes again
        edit_resp = metrics_client.post('/api/update_customer_details', json={
            'id': new_cust_id,
            'lat': 23.095,
            'lng': 72.650,
        })
        assert edit_resp.status_code == 200
        after_edit = metrics_client.get('/api/data').get_json()
        t2_edit = next(g for g in after_edit['route_groups'] if g['truck_id'] == 2)
        assert t2_edit['distance_m'] > t2_add['distance_m']

        # Reorder Truck 2 stops -> recalculates
        reord_resp = metrics_client.post('/api/update_route_manual', json={
            'routes': {'truck_2': [new_cust_id, 802, 803]}
        })
        assert reord_resp.status_code == 200
        after_reorder = metrics_client.get('/api/data').get_json()
        t2_reord = next(g for g in after_reorder['route_groups'] if g['truck_id'] == 2)
        assert t2_reord['distance_m'] != t2_edit['distance_m']

        # Mark stop completed -> metrics preserved & completion intact
        comp_resp = metrics_client.post('/api/mark_stop_status', json={
            'customer_id': 802,
            'status': 'COMPLETED',
        })
        assert comp_resp.status_code == 200
        after_comp = metrics_client.get('/api/data').get_json()
        t2_comp = next(g for g in after_comp['route_groups'] if g['truck_id'] == 2)
        assert t2_comp['distance_m'] == t2_reord['distance_m']
        assert t2_comp['duration_s'] == t2_reord['duration_s']

        # Remove stop -> back to 2 stops (service 600s) and Truck 1 untouched
        rem_resp = metrics_client.post('/api/remove_stop', json={
            'customer_id': new_cust_id,
            'truck_id': 2,
        })
        assert rem_resp.status_code == 200
        after_rem = metrics_client.get('/api/data').get_json()
        t2_rem = next(g for g in after_rem['route_groups'] if g['truck_id'] == 2)
        t1_rem = next(g for g in after_rem['route_groups'] if g['truck_id'] == 1)
        assert t2_rem['service_duration_s'] == 600
        assert t2_rem['distance_m'] == t2_init['distance_m']
        assert t1_rem['distance_m'] == t1_init['distance_m']


# 5. Browser E2E Playwright Test on /routes
def test_e2e_routes_dashboard_displays_distance_and_avg_time_not_dash(metrics_client, monkeypatch):
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright
    monkeypatch.delenv('GMAPS_API_KEY', raising=False)

    stops_10 = _make_stops_list(10)
    tpl_id = _create_template('MetricsTest E2E 10 Stops', stops_10)

    server = make_server('127.0.0.1', 0, app, threaded=True)
    port = server.server_port
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base_url = f'http://127.0.0.1:{port}'
    page_errors = []

    try:
        with patch('waste_route_optimizer.get_firebase_token', return_value=None), \
             patch('waste_route_optimizer.requests.get', side_effect=_mock_osrm_response(dist_per_leg=1000.0, dur_per_leg=120.0)):
            dep_resp = metrics_client.post(f'/api/deploy_template/{tpl_id}')
            assert dep_resp.status_code == 200

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                ctx = browser.new_context(viewport={'width': 1366, 'height': 860})
                ctx.route(
                    '**/*',
                    lambda route: route.abort() if ('firebaseio.com' in route.request.url or 'project-osrm.org' in route.request.url) else route.continue_(),
                )
                page = ctx.new_page()
                page.on('pageerror', lambda exc: page_errors.append(str(exc)))

                # Log in via web UI
                page.goto(f'{base_url}/login', wait_until='domcontentloaded')
                page.fill('input[name="username"]', 'metrics_admin')
                page.fill('input[name="password"]', 'MetricsAdmin@2026!')
                page.click('button[type="submit"]')
                page.wait_for_url('**/admin', timeout=10000)

                # Open /routes while Unassigned
                page.goto(f'{base_url}/routes', wait_until='domcontentloaded')
                page.wait_for_selector('.truck-card', timeout=10000)
                page.wait_for_function(
                    "() => !['-', 'Calculating...'].includes(document.getElementById('stat-dist').innerText.trim())",
                    timeout=10000,
                )

                dist_unassigned = page.locator('#stat-dist').inner_text().strip()
                time_unassigned = page.locator('#stat-time').inner_text().strip()
                card_unassigned = page.locator('.truck-card').first.inner_text()
                # 11 legs * 1000m = 11.0 km; 11*120s + 10*300s = 4320s = 1h 12m
                assert dist_unassigned == '11.0 km'
                assert time_unassigned == '1h 12m'
                assert '11.0 km' in card_unassigned
                assert '1h 12m' in card_unassigned

                # Assign Driver jainam (Truck 2) via UI modal
                with app.app_context():
                    jainam_id = User.query.filter_by(username='metrics_drv_jainam').first().id
                with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')):
                    page.click('.truck-card button:has-text("Assign Driver")')
                    page.wait_for_selector('#assign-driver-select', state='visible')
                    page.select_option('#assign-driver-select', str(jainam_id))
                    page.click('#assign-driver-modal button:has-text("Next")')
                    page.wait_for_selector('#btn-conf-save', state='visible')
                    page.click('#btn-conf-save')
                    page.wait_for_function(
                        "() => document.querySelector('.truck-card') && document.querySelector('.truck-card').innerText.includes('Truck 2')",
                        timeout=10000,
                    )

                # Reload /routes -> must still show 11.0 km and 1h 12m (never '-')
                page.reload(wait_until='domcontentloaded')
                page.wait_for_selector('.truck-card', timeout=10000)
                page.wait_for_function(
                    "() => !['-', 'Calculating...'].includes(document.getElementById('stat-dist').innerText.trim())",
                    timeout=10000,
                )
                assert page.locator('#stat-dist').inner_text().strip() == '11.0 km'
                assert page.locator('#stat-time').inner_text().strip() == '1h 12m'
                card_assigned = page.locator('.truck-card').first.inner_text()
                assert 'Truck 2' in card_assigned
                assert 'jainam' in card_assigned
                assert '11.0 km' in card_assigned
                assert '1h 12m' in card_assigned

                # Simulate missing coordinates on all stops -> header and card display Unavailable (not '-')
                with app.app_context():
                    Customer.query.update({Customer.lat: None, Customer.lng: None})
                    Metadata.query.filter_by(key='assigned_route_metrics').delete()
                    db.session.commit()
                page.reload(wait_until='domcontentloaded')
                page.wait_for_selector('.truck-card', timeout=10000)
                page.wait_for_function(
                    "() => document.getElementById('stat-dist').innerText.trim() === 'Unavailable'",
                    timeout=10000,
                )
                assert page.locator('#stat-time').inner_text().strip() == 'Unavailable'
                assert 'Unavailable' in page.locator('.truck-card').first.inner_text()

                browser.close()
    finally:
        server.shutdown()

    assert page_errors == []
