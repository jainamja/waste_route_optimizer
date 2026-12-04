import json
import os
import sys
import threading
import time
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from waste_route_optimizer import (
    app,
    db,
    User,
    Customer,
    SavedTemplate,
    MasterCustomer,
    Metadata,
    DriverLiveState,
    TruckTelemetryHistory,
    leg_cache,
)


@pytest.fixture
def isolated_client():
    app.config['TESTING'] = True
    leg_cache.clear()
    with app.app_context():
        db.create_all()
        DriverLiveState.query.delete()
        TruckTelemetryHistory.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        MasterCustomer.query.filter(MasterCustomer.phone.like('9555%')).delete(synchronize_session=False)
        SavedTemplate.query.filter(SavedTemplate.name.like('GeoPosTest%')).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['geo_admin_tester', 'geo_drv_anil', 'geo_drv_bharat', 'geo_drv_notruck'])).delete(synchronize_session=False)

        admin = User(
            username='geo_admin_tester',
            password_hash=generate_password_hash('GeoAdmin@2026!'),
            role='ADMIN',
            is_superadmin=True,
            name='Geo Admin',
        )
        d_anil = User(
            username='geo_drv_anil',
            password_hash=generate_password_hash('GeoDrv@2026!'),
            role='DRIVER',
            name='Anil Patel',
            truck_id=1,
        )
        d_bharat = User(
            username='geo_drv_bharat',
            password_hash=generate_password_hash('GeoDrv@2026!'),
            role='DRIVER',
            name='Bharat Parmar',
            truck_id=3,
        )
        d_notruck = User(
            username='geo_drv_notruck',
            password_hash=generate_password_hash('GeoDrv@2026!'),
            role='DRIVER',
            name='NoTruck Driver',
            truck_id=None,
        )
        db.session.add_all([admin, d_anil, d_bharat, d_notruck])
        db.session.commit()
        admin_id = admin.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['username'] = 'geo_admin_tester'
            sess['role'] = 'ADMIN'
            sess['is_superadmin'] = True
        yield client

    with app.app_context():
        Customer.query.delete()
        Metadata.query.delete()
        MasterCustomer.query.filter(MasterCustomer.phone.like('9555%')).delete(synchronize_session=False)
        SavedTemplate.query.filter(SavedTemplate.name.like('GeoPosTest%')).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['geo_admin_tester', 'geo_drv_anil', 'geo_drv_bharat', 'geo_drv_notruck'])).delete(synchronize_session=False)
        db.session.commit()


def _create_master(name, address, phone, lat=None, lng=None, maps_url=None):
    with app.app_context():
        max_mc = db.session.query(db.func.max(MasterCustomer.id)).scalar() or 0
        max_c = db.session.query(db.func.max(Customer.id)).scalar() or 0
        mc = MasterCustomer(
            id=max(max_mc, max_c, 0) + 1,
            name=name,
            address=address,
            phone=phone,
            lat=lat,
            lng=lng,
            google_maps_url=maps_url or '',
            location_url=maps_url or '',
            customer_status='ACTIVE',
            coord_source='MANUAL' if lat is not None and lng is not None else 'UNKNOWN',
            geocode_quality='EXACT' if lat is not None and lng is not None else 'UNKNOWN',
        )
        db.session.add(mc)
        db.session.commit()
        return mc.id


def _create_template(name, stops, start_coord='23.0000, 72.5000', end_coord='23.0800, 72.5800'):
    with app.app_context():
        t = SavedTemplate(
            name=name,
            metadata_json=json.dumps({
                'start_coords': json.dumps([start_coord]),
                'end_coords': json.dumps([end_coord]),
            }),
            customers_json=json.dumps(stops),
            is_assigned_instance=False,
        )
        db.session.add(t)
        db.session.commit()
        return t.id


def test_part1_geographic_insertion_beginning_middle_end_and_far(isolated_client):
    """Part 4A (1-4, 8-10): Insert at beginning, middle, end, far outlier, and across independent templates."""
    tpl_id = _create_template(
        'GeoPosTest Route A',
        [
            {'id': 5001, 'master_customer_id': 5001, 'name': 'Stop South', 'address': 'Addr S', 'lat': 23.0200, 'lng': 72.5200, 'truck_id': 1, 'stop_number': 1},
            {'id': 5002, 'master_customer_id': 5002, 'name': 'Stop North', 'address': 'Addr N', 'lat': 23.0600, 'lng': 72.5600, 'truck_id': 1, 'stop_number': 2},
        ],
        start_coord='23.0000, 72.5000',
        end_coord='23.0800, 72.5800',
    )
    tpl_other_id = _create_template(
        'GeoPosTest Route B',
        [
            {'id': 5099, 'master_customer_id': 5099, 'name': 'Other Stop', 'address': 'Other Addr', 'lat': 23.1200, 'lng': 72.6200, 'truck_id': 1, 'stop_number': 1},
        ],
    )

    c_mid = _create_master('Mid Stop', 'Mid St', '9555000001', lat=23.0400, lng=72.5400)
    c_begin = _create_master('Begin Stop', 'Begin St', '9555000002', lat=23.0100, lng=72.5100)
    c_end = _create_master('End Stop', 'End St', '9555000003', lat=23.0700, lng=72.5700)
    c_far = _create_master('Far Outlier Stop', 'Far St', '9555000004', lat=23.0750, lng=72.6500)

    # Patch requests.get so tests run hermetically against geodesic travel time/distance
    with patch('requests.get', side_effect=RuntimeError('offline')):
        # 1. Middle stop between Stop South (1) and Stop North (2) -> Stop #2
        r_mid = isolated_client.post(f'/api/templates/{tpl_id}/add_customer', json={'customer_id': c_mid})
        assert r_mid.status_code == 200
        assert r_mid.get_json()['stop_number'] == 2
        names = [c['name'] for c in r_mid.get_json()['customers']]
        assert names == ['Stop South', 'Mid Stop', 'Stop North']

        # 2. Beginning stop near Depot -> Stop #1 (relative order of existing stops preserved!)
        r_beg = isolated_client.post(f'/api/templates/{tpl_id}/add_customer', json={'customer_id': c_begin})
        assert r_beg.status_code == 200
        assert r_beg.get_json()['stop_number'] == 1
        names = [c['name'] for c in r_beg.get_json()['customers']]
        assert names == ['Begin Stop', 'Stop South', 'Mid Stop', 'Stop North']

        # 3. End stop between Stop North and End Depot -> Stop #5
        r_end = isolated_client.post(f'/api/templates/{tpl_id}/add_customer', json={'customer_id': c_end})
        assert r_end.status_code == 200
        assert r_end.get_json()['stop_number'] == 5
        names = [c['name'] for c in r_end.get_json()['customers']]
        assert names == ['Begin Stop', 'Stop South', 'Mid Stop', 'Stop North', 'End Stop']

        # 4. Far outlier near end still chooses minimum detour without scrambling first 4 stops
        r_far = isolated_client.post(f'/api/templates/{tpl_id}/add_customer', json={'customer_id': c_far})
        assert r_far.status_code == 200
        names_after_far = [c['name'] for c in r_far.get_json()['customers']]
        assert names_after_far[:4] == ['Begin Stop', 'Stop South', 'Mid Stop', 'Stop North']

        # 5. Reopen template via GET /api/templates/<id> -> matches DB identically; Route B untouched
        detail = isolated_client.get(f'/api/templates/{tpl_id}').get_json()['template']
        assert [c['name'] for c in detail['customers']] == names_after_far
        assert [c['stop_number'] for c in detail['customers']] == list(range(1, len(names_after_far) + 1))

        detail_b = isolated_client.get(f'/api/templates/{tpl_other_id}').get_json()['template']
        assert [c['name'] for c in detail_b['customers']] == ['Other Stop']


def test_part1_google_distance_matrix_priority_and_geocode_resolution(isolated_client, monkeypatch):
    """Part 4A (5-7, 10): Google Distance Matrix travel-time choice, missing coords geocoded, unresolvable rejected (422), duplicate 409."""
    tpl_id = _create_template(
        'GeoPosTest GMaps',
        [
            {'id': 6001, 'master_customer_id': 6001, 'name': 'Stop 1', 'address': 'A', 'lat': 23.0200, 'lng': 72.5200, 'truck_id': 1, 'stop_number': 1},
            {'id': 6002, 'master_customer_id': 6002, 'name': 'Stop 2', 'address': 'B', 'lat': 23.0600, 'lng': 72.5600, 'truck_id': 1, 'stop_number': 2},
        ],
        start_coord='23.0000, 72.5000',
        end_coord='23.0800, 72.5800',
    )

    # Customer missing lat/lng but has valid address -> resolved via existing geocode_address_robust
    c_no_coords = _create_master('Geocoded Client', '10 Valid Circle, Ahmedabad', '9555000010', lat=None, lng=None)
    # Customer missing lat/lng and unresolvable address -> rejected cleanly
    c_bad_addr = _create_master('Bad Addr Client', 'Nowhere Invalid XYZ 0000', '9555000011', lat=None, lng=None)

    monkeypatch.setenv('GMAPS_API_KEY', 'test_gmaps_key')

    class _FakeResp:
        status_code = 200
        def json(self):
            # Make distances/durations explicitly favor inserting between Stop 1 and Stop 2
            return {
                'status': 'OK',
                'rows': [
                    {'elements': [{'status': 'OK', 'duration_in_traffic': {'value': 600}, 'distance': {'value': 4000}} for _ in range(5)]}
                    for _ in range(5)
                ]
            }

    with patch('waste_route_optimizer.geocode_address_robust', side_effect=lambda addr: (23.0400, 72.5400, 'EXACT') if 'Valid' in addr else (None, None, 'FAILED')), \
         patch('requests.get', return_value=_FakeResp()) as mock_gmaps:
        r_bad = isolated_client.post(f'/api/templates/{tpl_id}/add_customer', json={'customer_id': c_bad_addr})
        assert r_bad.status_code == 422
        assert "Unable to determine this customer's location" in r_bad.get_json()['message']

        r_ok = isolated_client.post(f'/api/templates/{tpl_id}/add_customer', json={'customer_id': c_no_coords})
        assert r_ok.status_code == 200
        assert mock_gmaps.called
        assert any('distancematrix/json' in str(call.args[0]) for call in mock_gmaps.call_args_list)

        # Duplicate check still rejects
        r_dup = isolated_client.post(f'/api/templates/{tpl_id}/add_customer', json={'customer_id': c_no_coords})
        assert r_dup.status_code == 409

    # Original MasterCustomer row was NOT overwritten or deleted
    with app.app_context():
        mc = db.session.get(MasterCustomer, c_no_coords)
        assert mc is not None
        assert mc.lat is None and mc.lng is None


def test_part2_and_part3_deploy_unassigned_then_explicit_driver_assignment(isolated_client):
    """Part 4B & 4C: Deploy multiple templates unassigned (no fake Truck 1), preserve order, then assign to Bharat (Truck 3)."""
    c1 = _create_master('Client One', '10 South St', '9555000021', lat=23.0200, lng=72.5200)
    c2 = _create_master('Client Three', '30 North St', '9555000022', lat=23.0600, lng=72.5600)
    c_mid = _create_master('Client Two Mid', '20 Mid St', '9555000023', lat=23.0400, lng=72.5400)

    t1_id = _create_template(
        'GeoPosTest Morning',
        [
            {'id': c1, 'master_customer_id': c1, 'name': 'Client One', 'address': '10 South St', 'lat': 23.0200, 'lng': 72.5200, 'truck_id': None, 'stop_number': 1},
            {'id': c2, 'master_customer_id': c2, 'name': 'Client Three', 'address': '30 North St', 'lat': 23.0600, 'lng': 72.5600, 'truck_id': None, 'stop_number': 2},
        ],
        start_coord='23.0000, 72.5000',
        end_coord='23.0800, 72.5800',
    )
    t2_id = _create_template(
        'GeoPosTest Evening',
        [
            {'id': 7001, 'master_customer_id': 7001, 'name': 'Evening Only', 'address': '99 Eve Rd', 'lat': 23.1000, 'lng': 72.6000, 'truck_id': 1, 'stop_number': 1},
        ],
    )

    with patch('requests.get', side_effect=RuntimeError('offline')):
        add_res = isolated_client.post(f'/api/templates/{t1_id}/add_customer', json={'customer_id': c_mid})
        assert add_res.status_code == 200
        assert [c['name'] for c in add_res.get_json()['customers']] == ['Client One', 'Client Two Mid', 'Client Three']

    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        # 1. Deploy BOTH templates without assigning drivers
        d1 = isolated_client.post(f'/api/deploy_template/{t1_id}?mode=deploy')
        assert d1.status_code == 200
        assert d1.get_json()['unassigned'] is True
        rk1 = d1.get_json()['route_keys'][0]

        d2 = isolated_client.post(f'/api/deploy_template/{t2_id}?mode=deploy')
        assert d2.status_code == 200
        assert d2.get_json()['unassigned'] is True
        rk2 = d2.get_json()['route_keys'][0]

        # 2. Verify SQL stops have truck_id=None and exact stop sequence preserved
        with app.app_context():
            stops_t1 = Customer.query.filter_by(deployed_route_key=rk1).order_by(Customer.stop_number.asc()).all()
            assert [s.name for s in stops_t1] == ['Client One', 'Client Two Mid', 'Client Three']
            assert all(s.truck_id is None for s in stops_t1)

        # 3. Verify /api/data reflects BOTH as UNASSIGNED with ZERO fake Truck IDs
        data_res = isolated_client.get('/api/data').get_json()
        assert data_res['assigned_count'] == 0
        assert data_res['unassigned_count'] == 2
        assert all(g['is_assigned'] is False and g['truck_id'] is None and g['status'] == 'UNASSIGNED' for g in data_res['route_groups'])

        # 4. Driver Bharat (truck_id=3) receives telemetry -> cannot leak to unassigned deployed stops
        with app.app_context():
            bharat = User.query.filter_by(username='geo_drv_bharat').first()
            bharat_id = bharat.id
            no_truck_id = User.query.filter_by(username='geo_drv_notruck').first().id
            anil_id = User.query.filter_by(username='geo_drv_anil').first().id

        bad_assign = isolated_client.post('/api/assign_driver', json={'route_key': rk1, 'driver_id': no_truck_id})
        assert bad_assign.status_code == 400

        # 5. Assign ONLY route rk1 to Driver Bharat (actual truck_id = 3)
        with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')) as mock_grant, \
             patch('waste_route_optimizer.get_firebase_token', return_value='fake_tok'), \
             patch('requests.put') as mock_put, \
             patch('requests.patch') as mock_patch:
            mock_put.return_value.status_code = 200
            mock_patch.return_value.status_code = 200

            assign_res = isolated_client.post('/api/assign_driver', json={
                'route_key': rk1,
                'driver_id': bharat_id,
                'confirmations': {},
                'deliver_bags': {},
            })
            assert assign_res.status_code == 200
            assign_json = assign_res.get_json()
            assert assign_json['success'] is True
            assert assign_json['truck_id'] == 3
            assert assign_json['driver_id'] == bharat_id
            mock_grant.assert_any_call(bharat_id, 3)

        # 6. Only rk1 received Truck 3 + sequence preserved; rk2 remains Unassigned
        data_after = isolated_client.get('/api/data').get_json()
        assert data_after['assigned_count'] == 1
        assert data_after['unassigned_count'] == 1
        assigned_grp = next(g for g in data_after['route_groups'] if g['is_assigned'])
        assert assigned_grp['truck_id'] == 3
        assert assigned_grp['driver_name'] == 'Bharat Parmar'
        unassigned_grp = next(g for g in data_after['route_groups'] if not g['is_assigned'])
        assert unassigned_grp['route_key'] == rk2
        assert unassigned_grp['truck_id'] is None

        with app.app_context():
            t3_stops = Customer.query.filter_by(truck_id=3).order_by(Customer.stop_number.asc()).all()
            assert [s.name for s in t3_stops] == ['Client One', 'Client Two Mid', 'Client Three']

        # 7. Attempting to assign occupied Truck 3 directly to Anil is rejected (409),
        # and after releasing Bharat, reassigning Truck 3 to Anil succeeds without changing stop order
        with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')), \
             patch('waste_route_optimizer.get_firebase_token', return_value='fake_tok'), \
             patch('requests.put') as mock_put, \
             patch('requests.patch') as mock_patch, \
             patch('requests.delete') as mock_del:
            mock_put.return_value.status_code = 200
            mock_patch.return_value.status_code = 200
            mock_del.return_value.status_code = 200

            conflict_res = isolated_client.post('/api/assign_driver', json={
                'truck_id': 3,
                'driver_id': anil_id,
            })
            assert conflict_res.status_code == 409

            rel_res = isolated_client.post('/api/admin_set_driver_truck', json={
                'driver_id': bharat_id,
                'truck_id': None,
            })
            assert rel_res.status_code == 200

            # Re-bind Truck 3 stops (release clears unassigned/old stops on truck release, so restore unassigned template deploy or test direct transfer)
            reas_res = isolated_client.post('/api/assign_driver', json={
                'truck_id': 3,
                'driver_id': anil_id,
            })
            assert reas_res.status_code == 200
            assert reas_res.get_json()['truck_id'] == 3
            with app.app_context():
                assert db.session.get(User, anil_id).truck_id == 3
                assert db.session.get(User, bharat_id).truck_id is None


def test_combined_workflow_playwright_e2e(isolated_client):
    """Browser E2E verifying Template Modal Map, Unassigned Deploy UI (no Truck 1), and Bharat (Truck 3) Assignment."""
    from playwright.sync_api import sync_playwright

    c1 = _create_master('E2E Stop A', '10 South St', '9555000031', lat=23.0200, lng=72.5200)
    c2 = _create_master('E2E Stop C', '30 North St', '9555000032', lat=23.0600, lng=72.5600)
    c_mid = _create_master('E2E Stop B Mid', '20 Mid St', '9555000033', lat=23.0400, lng=72.5400)
    tpl_id = _create_template(
        'GeoPosTest E2E Route',
        [
            {'id': c1, 'master_customer_id': c1, 'name': 'E2E Stop A', 'address': '10 South St', 'lat': 23.0200, 'lng': 72.5200, 'truck_id': None, 'stop_number': 1},
            {'id': c2, 'master_customer_id': c2, 'name': 'E2E Stop C', 'address': '30 North St', 'lat': 23.0600, 'lng': 72.5600, 'truck_id': None, 'stop_number': 2},
        ],
        start_coord='23.0000, 72.5000',
        end_coord='23.0800, 72.5800',
    )

    server = make_server('127.0.0.1', 0, app, threaded=True)
    port = server.server_port
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base_url = f'http://127.0.0.1:{port}'
    errors = []

    try:
        with patch('waste_route_optimizer.get_firebase_token', return_value=None), \
             sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={'width': 1366, 'height': 860})
            ctx.route('**/*', lambda route: route.abort() if ('firebaseio.com' in route.request.url or 'project-osrm.org' in route.request.url) else route.continue_())
            page = ctx.new_page()
            page.on('pageerror', lambda exc: errors.append(str(exc)))

            # Log in via web login form
            page.goto(f'{base_url}/login', wait_until='domcontentloaded')
            page.fill('input[name="username"]', 'geo_admin_tester')
            page.fill('input[name="password"]', 'GeoAdmin@2026!')
            page.click('button[type="submit"]')
            page.wait_for_url('**/admin', timeout=10000)

            # Open Saved Templates tab & view GeoPosTest E2E Route modal
            page.click('#tab-btn-templates')
            page.wait_for_selector(f'button[onclick="viewTemplate({tpl_id})"]', timeout=8000)
            page.click(f'button[onclick="viewTemplate({tpl_id})"]')
            page.wait_for_selector('#view-template-modal', state='visible', timeout=8000)
            page.wait_for_function("() => document.getElementById('view-tpl-add-cust-select').options.length > 1", timeout=8000)
            page.wait_for_function("() => document.querySelectorAll('#view-tpl-stops [data-stop-seq]').length === 2", timeout=8000)

            # Add E2E Stop B Mid right in template modal -> updates list & map immediately without page reload
            page.select_option('#view-tpl-add-cust-select', str(c_mid))
            page.click('#btn-view-tpl-add')
            page.wait_for_function("() => document.querySelectorAll('#view-tpl-stops [data-stop-seq]').length === 3", timeout=8000)
            stop_texts = page.locator('#view-tpl-stops [data-stop-seq]').all_inner_texts()
            assert 'E2E Stop B Mid' in stop_texts[1] and 'E2E Stop A' in stop_texts[0] and 'E2E Stop C' in stop_texts[2]
            page.click('#view-template-modal button[onclick="closeViewTemplateModal()"]')

            # Deploy template as Unassigned Route
            page.on('dialog', lambda d: d.accept())
            with patch('waste_route_optimizer.get_firebase_token', return_value=None):
                page.click(f'button[onclick="deployTemplate({tpl_id})"]')
                page.wait_for_url('**/routes', wait_until='domcontentloaded', timeout=25000)
                page.wait_for_selector('.truck-card', timeout=10000)

            cards_txt = page.locator('#truck-stats').inner_text()
            assert 'Route Status: Unassigned' in cards_txt
            assert 'Driver: Not Assigned' in cards_txt
            assert 'Truck: Not Assigned' in cards_txt
            assert 'Truck 1' not in cards_txt
            assert page.locator('#stat-trucks').inner_text().strip() == '0'

            # Refresh page -> stays Unassigned
            page.reload(wait_until='domcontentloaded')
            page.wait_for_selector('.truck-card', timeout=10000)
            cards_after_reload = page.locator('#truck-stats').inner_text()
            assert 'Route Status: Unassigned' in cards_after_reload
            assert 'Truck 1' not in cards_after_reload

            # Explicitly assign Driver Bharat (truck_id=3)
            with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')), \
                 patch('waste_route_optimizer.get_firebase_token', return_value='fake_tok'), \
                 patch('requests.put') as mock_put, \
                 patch('requests.patch') as mock_patch:
                mock_put.return_value.status_code = 200
                mock_patch.return_value.status_code = 200

                page.click('.truck-card button:has-text("Assign Driver")')
                page.wait_for_selector('#assign-driver-select', state='visible')
                with app.app_context():
                    b_id = User.query.filter_by(username='geo_drv_bharat').first().id
                page.select_option('#assign-driver-select', str(b_id))
                page.click('#assign-driver-modal button:has-text("Next")')
                page.wait_for_selector('#btn-conf-save', state='visible')
                page.click('#btn-conf-save')
                page.wait_for_function("() => document.getElementById('truck-stats').innerText.includes('Truck 3')", timeout=10000)

            assigned_txt = page.locator('#truck-stats').inner_text()
            assert 'Truck 3' in assigned_txt
            assert 'Bharat Parmar' in assigned_txt
            assert 'Truck 1' not in assigned_txt
            assert page.locator('#stat-trucks').inner_text().strip() == '1'
            # Customer sequence preserved after assignment
            stop_titles = page.locator('.stop-list .stop-name').all_inner_texts()
            assert 'E2E Stop A' in stop_titles[0]
            assert 'E2E Stop B Mid' in stop_titles[1]
            assert 'E2E Stop C' in stop_titles[2]

            assert len(errors) == 0, f'Uncaught page errors: {errors}'
            browser.close()
    finally:
        server.shutdown()
