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
    SavedTemplate,
    Metadata,
    RouteDeployment,
    DriverRouteAssignment,
    DriverLiveState,
    generate_auth_token,
    sync_firebase_to_sql,
)


@pytest.fixture
def live_stop_client():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    with app.app_context():
        db.create_all()
        RouteDeployment.query.delete()
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        SavedTemplate.query.filter(
            SavedTemplate.name.in_(['SixtyTwo Route', 'Truck3 Route'])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(
            User.username.in_(['iso_admin', 'iso_drv2', 'iso_drv3'])
        ).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([2, 3])).delete(synchronize_session=False)
        db.session.commit()

        admin = User(
            username='iso_admin',
            password_hash=generate_password_hash('IsoAdmin@2026!'),
            role='ADMIN',
            name='Iso Admin',
            is_superadmin=True,
            is_active=True,
        )
        t2 = Truck(id=2, name='Truck 2', is_active=True)
        t3 = Truck(id=3, name='Truck 3', is_active=True)
        drv2 = User(
            username='iso_drv2',
            password_hash=generate_password_hash('IsoDrv2@2026!'),
            role='DRIVER',
            name='jainam',
            truck_id=2,
            is_active=True,
        )
        drv3 = User(
            username='iso_drv3',
            password_hash=generate_password_hash('IsoDrv3@2026!'),
            role='DRIVER',
            name='other_driver',
            truck_id=3,
            is_active=True,
        )
        db.session.add_all([admin, t2, t3, drv2, drv3])
        db.session.commit()
        ids = {'admin_id': admin.id, 'drv2_id': drv2.id, 'drv3_id': drv3.id}

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['user_id'] = ids['admin_id']
            sess['role'] = 'ADMIN'
        yield client, ids

    with app.app_context():
        RouteDeployment.query.delete()
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        SavedTemplate.query.filter(
            SavedTemplate.name.in_(['SixtyTwo Route', 'Truck3 Route'])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(
            User.username.in_(['iso_admin', 'iso_drv2', 'iso_drv3'])
        ).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([2, 3])).delete(synchronize_session=False)
        db.session.commit()


def _seed_template(name, truck_id, count, start_id=6100):
    stops = [
        {
            'id': start_id + i,
            'master_customer_id': start_id + i,
            'name': f'Customer {i + 1}',
            'address': f'{100 + i} Route Ave',
            'lat': 23.010 + (i * 0.0005),
            'lng': 72.510 + (i * 0.0005),
            'truck_id': truck_id,
            'stop_number': i + 1,
        }
        for i in range(count)
    ]
    with app.app_context():
        tpl = SavedTemplate(
            name=name,
            metadata_json=json.dumps({
                'start_coord': '23.0225, 72.5714',
                'end_coord': '23.0225, 72.5714',
            }),
            customers_json=json.dumps(stops),
            is_assigned_instance=False,
        )
        db.session.add(tpl)
        db.session.commit()
        return tpl.id, stops


class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


def test_individual_stop_keeps_driver_online_and_final_stop_completes(live_stop_client):
    client, ids = live_stop_client
    tpl2_id, stops2 = _seed_template('SixtyTwo Route', truck_id=2, count=62, start_id=6100)
    tpl3_id, stops3 = _seed_template('Truck3 Route', truck_id=3, count=3, start_id=7100)

    # Assign and start Truck 2 (62 stops) and Truck 3 (3 stops)
    r_a2 = client.post('/api/admin/driver_assignments', json={
        'driver_id': ids['drv2_id'],
        'template_id': tpl2_id,
        'day_label': 'Monday',
    })
    assert r_a2.status_code in (200, 201)
    a2_id = r_a2.get_json()['assignment']['id']

    r_a3 = client.post('/api/admin/driver_assignments', json={
        'driver_id': ids['drv3_id'],
        'template_id': tpl3_id,
        'day_label': 'Monday',
    })
    assert r_a3.status_code in (200, 201)
    a3_id = r_a3.get_json()['assignment']['id']

    with app.app_context():
        tok2 = generate_auth_token(db.session.get(User, ids['drv2_id']))
        tok3 = generate_auth_token(db.session.get(User, ids['drv3_id']))

    hdr2 = {'Authorization': f'Bearer {tok2}'}
    hdr3 = {'Authorization': f'Bearer {tok3}'}

    r_s2 = client.post(f'/api/driver/routes/{a2_id}/start', headers=hdr2)
    assert r_s2.status_code == 200
    sess2_id = r_s2.get_json()['route_session_id']

    r_s3 = client.post(f'/api/driver/routes/{a3_id}/start', headers=hdr3)
    assert r_s3.status_code == 200
    sess3_id = r_s3.get_json()['route_session_id']

    # Send live GPS telemetry for both drivers
    r_gps2 = client.post('/api/driver/telemetry_sync', headers=hdr2, json={
        'records': [{
            'event_id': 'evt_drv2_1',
            'latitude': 23.021,
            'longitude': 72.571,
            'truck_id': 2,
            'speed': 12.0,
            'accuracy': 6.0,
        }],
    })
    assert r_gps2.status_code == 200
    assert r_gps2.get_json()['synced_count'] == 1

    r_gps3 = client.post('/api/driver/telemetry_sync', headers=hdr3, json={
        'records': [{
            'event_id': 'evt_drv3_1',
            'latitude': 23.041,
            'longitude': 72.591,
            'truck_id': 3,
            'speed': 10.0,
            'accuracy': 6.0,
        }],
    })
    assert r_gps3.status_code == 200
    assert r_gps3.get_json()['synced_count'] == 1

    # Complete first 10 stops on Truck 2 (mock Firebase HTTP so it runs fast)
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        for idx in range(10):
            resp = client.post('/api/mark_stop_status', headers=hdr2, json={
                'truck_id': 2,
                'stop_id': stops2[idx]['id'],
                'status': 'COMPLETED',
                'assignment_id': a2_id,
                'route_session_id': sess2_id,
            })
            assert resp.status_code == 200
            body = resp.get_json()
            assert body['route_completed'] is False
            assert body['auto_offline'] is False
            assert body['remaining_pending'] == 62 - (idx + 1)

        # Clear User.assigned_template_id to verify build_live_drivers_summary still resolves active DriverRouteAssignment
        with app.app_context():
            u2 = db.session.get(User, ids['drv2_id'])
            u2.assigned_template_id = None
            db.session.commit()

        # Complete the 11th stop
        r_11 = client.post('/api/mark_stop_status', headers=hdr2, json={
            'truck_id': 2,
            'stop_id': stops2[10]['id'],
            'status': 'COMPLETED',
            'assignment_id': a2_id,
            'route_session_id': sess2_id,
        })
    assert r_11.status_code == 200
    b11 = r_11.get_json()
    assert b11['route_completed'] is False
    assert b11['auto_offline'] is False
    assert b11['remaining_pending'] == 51

    with app.app_context():
        live2 = DriverLiveState.query.filter_by(driver_id=ids['drv2_id']).first()
        assert live2 is not None
        assert live2.status == 'online'
        assert live2.location_available is True
        a2_row = db.session.get(DriverRouteAssignment, a2_id)
        assert a2_row.status == 'IN_PROGRESS'
        assert a2_row.is_active_session is True
        a3_row = db.session.get(DriverRouteAssignment, a3_id)
        assert a3_row.status == 'IN_PROGRESS'
        assert a3_row.is_active_session is True

    # /api/live_fleet_status must report Truck 2 online with non-null assigned_template_id and Truck 3 unaffected
    r_fleet = client.get('/api/live_fleet_status')
    assert r_fleet.status_code == 200
    fleet_data = r_fleet.get_json()
    assert fleet_data['fleet_telemetry']['2']['status'] == 'online'
    assert fleet_data['fleet_telemetry']['2']['gpsStatus'] in ('live', 'weak')
    assert fleet_data['fleet_telemetry']['2']['location_available'] is True
    assert fleet_data['fleet_telemetry']['3']['status'] == 'online'
    drv2_summary = next(d for d in fleet_data['drivers'] if d['truck_id'] == 2)
    assert drv2_summary['assigned_template_id'] is not None
    assert drv2_summary['active_assignment_id'] == a2_id
    assert drv2_summary['active_route_session_id'] == sess2_id

    # Stale Firebase PENDING payload must not revert completed stops or end active session
    stale_stops = {
        str(s['id']): {
            'id': s['id'],
            'name': s['name'],
            'address': s['address'],
            'lat': s['lat'],
            'lng': s['lng'],
            'truck_id': 2,
            'stop_number': s['stop_number'],
            'status': 'PENDING',
        }
        for s in stops2
    }
    with patch('waste_route_optimizer.get_firebase_token', return_value='fake_tok'), \
         patch('waste_route_optimizer._fb_http_get', return_value=_FakeResp(200, {'route_2': {'stops': stale_stops}})), \
         patch('waste_route_optimizer._fb_http_patch', return_value=_FakeResp(200, {})):
        with app.app_context():
            sync_firebase_to_sql(force=True)
            a2_row = db.session.get(DriverRouteAssignment, a2_id)
            assert a2_row.status == 'IN_PROGRESS'
            assert a2_row.is_active_session is True
            snap_stops = json.loads(db.session.get(SavedTemplate, a2_row.snapshot_template_id).customers_json)
            completed_count = sum(1 for s in snap_stops if s.get('status') == 'COMPLETED')
            assert completed_count == 11

    # Complete stops 12..61 -> still active (mock Firebase HTTP so 50 calls run in <1s)
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        for idx in range(11, 61):
            resp = client.post('/api/mark_stop_status', headers=hdr2, json={
                'truck_id': 2,
                'stop_id': stops2[idx]['id'],
                'status': 'COMPLETED',
                'assignment_id': a2_id,
                'route_session_id': sess2_id,
            })
            assert resp.status_code == 200
            assert resp.get_json()['route_completed'] is False

        # Complete 62nd final stop -> route COMPLETED, auto_offline=True, session ended, Truck 3 untouched
        r_62 = client.post('/api/mark_stop_status', headers=hdr2, json={
            'truck_id': 2,
            'stop_id': stops2[61]['id'],
            'status': 'COMPLETED',
            'assignment_id': a2_id,
            'route_session_id': sess2_id,
        })
    assert r_62.status_code == 200
    b62 = r_62.get_json()
    assert b62['route_completed'] is True
    assert b62['auto_offline'] is True
    assert b62['remaining_pending'] == 0

    with app.app_context():
        a2_final = db.session.get(DriverRouteAssignment, a2_id)
        assert a2_final.status == 'COMPLETED'
        assert a2_final.is_active_session is False
        live2_final = DriverLiveState.query.filter_by(driver_id=ids['drv2_id']).first()
        assert live2_final.status == 'offline'
        a3_final = db.session.get(DriverRouteAssignment, a3_id)
        assert a3_final.status == 'IN_PROGRESS'
        assert a3_final.is_active_session is True


def test_live_tracker_ui_preserves_progress_on_stop_update_and_empty_snapshot(live_stop_client):
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright
    client, ids = live_stop_client
    tpl2_id, stops2 = _seed_template('SixtyTwo Route', truck_id=2, count=62, start_id=6200)

    r_a2 = client.post('/api/admin/driver_assignments', json={
        'driver_id': ids['drv2_id'],
        'template_id': tpl2_id,
        'day_label': 'Monday',
    })
    assert r_a2.status_code in (200, 201)
    a2_id = r_a2.get_json()['assignment']['id']

    with app.app_context():
        tok2 = generate_auth_token(db.session.get(User, ids['drv2_id']))
    hdr2 = {'Authorization': f'Bearer {tok2}'}

    r_s2 = client.post(f'/api/driver/routes/{a2_id}/start', headers=hdr2)
    assert r_s2.status_code == 200
    sess2_id = r_s2.get_json()['route_session_id']

    client.post('/api/driver/telemetry_sync', headers=hdr2, json={
        'records': [{
            'event_id': 'evt_pw_drv2_1',
            'latitude': 23.021,
            'longitude': 72.571,
            'truck_id': 2,
            'speed': 12.0,
            'accuracy': 6.0,
        }],
    })

    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        for idx in range(10):
            client.post('/api/mark_stop_status', headers=hdr2, json={
                'truck_id': 2,
                'stop_id': stops2[idx]['id'],
                'status': 'COMPLETED',
                'assignment_id': a2_id,
                'route_session_id': sess2_id,
            })

    # Clear User.assigned_template_id to exercise the DriverRouteAssignment fallback in /live
    with app.app_context():
        u2 = db.session.get(User, ids['drv2_id'])
        u2.assigned_template_id = None
        db.session.commit()

    stops_fb = {
        str(s['id']): {
            'id': s['id'],
            'name': s['name'],
            'address': s['address'],
            'lat': s['lat'],
            'lng': s['lng'],
            'truck_id': 2,
            'stop_number': s['stop_number'],
            'status': 'COMPLETED' if i < 10 else 'PENDING',
        }
        for i, s in enumerate(stops2)
    }

    server = make_server('127.0.0.1', 0, app, threaded=True)
    port = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f'http://127.0.0.1:{port}'
    stops_json = json.dumps(stops_fb)

    mock_sdk_js = f"""
    (function() {{
      window._fbListeners = {{}};
      window._fbMockAuth = {{ currentUser: null, _authStateCbs: [] }};
      window._fbMockData = {{
        driver_locations: {{ '{ids["drv2_id"]}': {{ driverId: {ids["drv2_id"]}, truckId: 2, currentLat: 23.021, currentLng: 72.571, status: 'online', speed: 12, accuracy: 6, gpsTimestamp: Date.now() - 1000, lastUpdated: Date.now() - 1000, locationAvailable: true }} }},
        trucks: {{ '2': {{ driverId: {ids["drv2_id"]}, driverName: 'jainam', currentLat: 23.021, currentLng: 72.571, status: 'online', speed: 12, accuracy: 6, gpsTimestamp: Date.now() - 1000, lastUpdated: Date.now() - 1000, locationAvailable: true }} }},
        routes: {{ 'route_2': {{ stops: {stops_json} }} }}
      }};
      function getPath(p) {{
        if (!p || p === '.info/connected') return true;
        return p.split('/').filter(Boolean).reduce((c, k) => (c && typeof c === 'object') ? c[k] : null, window._fbMockData);
      }}
      window.firebase = {{
        initializeApp: function() {{}},
        auth: function() {{
          return {{
            get currentUser() {{ return window._fbMockAuth.currentUser; }},
            onAuthStateChanged: function(cb) {{ window._fbMockAuth._authStateCbs.push(cb); return () => {{}}; }},
            signInWithCustomToken: async function(tok) {{
              const payload = JSON.parse(atob(tok.split('.')[1].replace(/-/g,'+').replace(/_/g,'/')));
              window._fbMockAuth.currentUser = {{ uid: payload.uid || 'u1', getIdTokenResult: async () => ({{ claims: payload.claims || payload }}) }};
              window._fbMockAuth._authStateCbs.forEach(cb => cb(window._fbMockAuth.currentUser));
              return {{ user: window._fbMockAuth.currentUser }};
            }}
          }};
        }},
        database: function() {{
          return {{
            goOnline: function() {{}},
            ref: function(path) {{
              const p = (path || '').replace(/^\\/+|\\/+$/g, '');
              return {{
                off: function() {{}},
                once: async function() {{ return {{ val: () => getPath(p) }}; }},
                on: function(ev, cb) {{
                  window._fbListeners[p] = window._fbListeners[p] || [];
                  window._fbListeners[p].push({{ ev, cb }});
                  if (ev === 'value') setTimeout(() => cb({{ val: () => getPath(p) }}), 5);
                }}
              }};
            }}
          }};
        }}
      }};
    }})();
    """

    page_errors = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={'width': 1366, 'height': 860})

            def _route_handler(route):
                u = route.request.url
                if 'firebase-app-compat.js' in u:
                    route.fulfill(status=200, content_type='application/javascript', body=mock_sdk_js)
                elif 'firebase-auth-compat.js' in u or 'firebase-database-compat.js' in u:
                    route.fulfill(status=200, content_type='application/javascript', body='/* mocked */')
                elif 'firebaseio.com' in u or 'project-osrm.org' in u:
                    route.abort()
                else:
                    route.continue_()

            ctx.route('**/*', _route_handler)
            page = ctx.new_page()
            page.on('pageerror', lambda exc: page_errors.append(str(exc)))

            page.goto(f'{base_url}/login', wait_until='domcontentloaded')
            page.fill('input[name="username"]', 'iso_admin')
            page.fill('input[name="password"]', 'IsoAdmin@2026!')
            page.click('button[type="submit"]')
            page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

            page.goto(f'{base_url}/live', wait_until='domcontentloaded')
            page.wait_for_function("() => window._firebaseAuthReady === true", timeout=10000)
            try:
                page.wait_for_function(
                    "() => window.routesData && window.routesData['route_2'] && Object.keys((window.routesData['route_2'] || {}).stops || {}).length >= 62",
                    timeout=10000,
                )
            except Exception as exc:
                diag = page.evaluate("""() => ({
                    authReady: window._firebaseAuthReady,
                    routesKeys: Object.keys(window.routesData || {}),
                    route2: window.routesData ? window.routesData['route_2'] : null,
                    fbKeys: Object.keys(window._fbListeners || {}),
                    trucks: window.liveTrucks || null
                })""")
                raise AssertionError(f"Playwright wait failed: {exc}; diag={diag}; page_errors={page_errors}")

            # Complete the 11th stop via Firebase listener update
            stop11_id = str(stops2[10]['id'])
            page.evaluate(f"""() => {{
              window._fbMockData.routes.route_2.stops['{stop11_id}'].status = 'COMPLETED';
              (window._fbListeners['routes/route_2/stops'] || []).forEach(l => l.cb({{ val: () => window._fbMockData.routes.route_2.stops }}));
              (window._fbListeners['routes'] || []).forEach(l => l.cb({{ val: () => window._fbMockData.routes }}));
              if (typeof renderProgress === 'function') renderProgress();
            }}""")
            page.wait_for_timeout(150)

            body_text_after_11 = page.locator('#truck-list').inner_text() + '\n' + page.locator('#progress-card, body').first.inner_text()
            assert 'All trucks are currently offline.' not in body_text_after_11
            assert '11/62 active' in body_text_after_11
            assert '18%' in body_text_after_11
            assert '11 done' in body_text_after_11
            assert '51 left' in body_text_after_11

            # Inject a transient empty Firebase stops snapshot: progress must NOT reset to 0/0 or All trucks offline
            page.evaluate("""() => {
              (window._fbListeners['routes/route_2/stops'] || []).forEach(l => l.cb({ val: () => ({}) }));
              (window._fbListeners['routes'] || []).forEach(l => l.cb({ val: () => ({ route_2: { stops: {} } }) }));
              if (typeof renderProgress === 'function') renderProgress();
            }""")
            page.wait_for_timeout(150)

            body_text_after_empty = page.locator('#truck-list').inner_text() + '\n' + page.locator('#progress-card, body').first.inner_text()
            assert 'All trucks are currently offline.' not in body_text_after_empty
            assert '11/62 active' in body_text_after_empty
            assert '18%' in body_text_after_empty
            assert '11 done' in body_text_after_empty
            assert '51 left' in body_text_after_empty
            assert page_errors == []
            browser.close()
    finally:
        server.shutdown()
