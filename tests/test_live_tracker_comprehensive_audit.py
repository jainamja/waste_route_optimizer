import json
import os
import re
import threading
import time
import uuid
from unittest.mock import MagicMock, patch

import pytest
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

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
    generate_auth_token,
)


@pytest.fixture
def audit_client():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False
    with app.app_context():
        db.create_all()
        DriverLiveState.query.delete()
        TruckTelemetryHistory.query.delete()
        Customer.query.filter(Customer.id >= 9500).delete(synchronize_session=False)
        User.query.filter(
            User.username.in_(['audit_adm', 'audit_drv1', 'audit_drv2', 'audit_drv_unassigned'])
        ).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([21, 22, 23])).delete(synchronize_session=False)

        adm = User(
            username='audit_adm',
            password_hash=generate_password_hash('AuditAdm@2026!'),
            role='ADMIN',
            is_superadmin=True,
            is_active=True,
            name='Audit Dispatcher',
        )
        t21 = Truck(id=21, name='Truck 21', is_active=True)
        t22 = Truck(id=22, name='Truck 22', is_active=True)
        t23 = Truck(id=23, name='Truck 23', is_active=True)
        d1 = User(
            username='audit_drv1',
            password_hash=generate_password_hash('AuditDrv@2026!'),
            role='DRIVER',
            is_active=True,
            name='Audit Driver One',
            truck_id=21,
        )
        d2 = User(
            username='audit_drv2',
            password_hash=generate_password_hash('AuditDrv@2026!'),
            role='DRIVER',
            is_active=True,
            name='Audit Driver Two',
            truck_id=22,
        )
        d_un = User(
            username='audit_drv_unassigned',
            password_hash=generate_password_hash('AuditDrv@2026!'),
            role='DRIVER',
            is_active=True,
            name='Audit Unassigned Driver',
            truck_id=None,
        )
        db.session.add_all([adm, t21, t22, t23, d1, d2, d_un])
        db.session.commit()

    with app.test_client() as client:
        yield client

    with app.app_context():
        DriverLiveState.query.delete()
        TruckTelemetryHistory.query.delete()
        Customer.query.filter(Customer.id >= 9500).delete(synchronize_session=False)
        User.query.filter(
            User.username.in_(['audit_adm', 'audit_drv1', 'audit_drv2', 'audit_drv_unassigned'])
        ).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([21, 22, 23])).delete(synchronize_session=False)
        db.session.commit()


def _get_audit_identities():
    with app.app_context():
        adm = User.query.filter_by(username='audit_adm').first()
        d1 = User.query.filter_by(username='audit_drv1').first()
        d2 = User.query.filter_by(username='audit_drv2').first()
        d_un = User.query.filter_by(username='audit_drv_unassigned').first()
        return {
            'adm_id': adm.id,
            'adm_tok': generate_auth_token(adm),
            'd1_id': d1.id,
            'd1_tok': generate_auth_token(d1),
            'd2_id': d2.id,
            'd2_tok': generate_auth_token(d2),
            'dun_id': d_un.id,
            'dun_tok': generate_auth_token(d_un),
        }


def test_1_unassigned_driver_cannot_inject_telemetry_for_other_trucks(audit_client):
    ids = _get_audit_identities()
    now_ms = int(time.time() * 1000)

    # Unassigned driver holding a cached/buffered record claiming truck 21 MUST be rejected
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        res = audit_client.post(
            '/api/driver/telemetry_sync',
            headers={'Authorization': f"Bearer {ids['dun_tok']}"},
            json={
                'records': [
                    {
                        'event_id': str(uuid.uuid4()),
                        'driver_id': ids['dun_id'],
                        'truck_id': 21,
                        'latitude': 23.0401,
                        'longitude': 72.5401,
                        'accuracy': 5.0,
                        'speed': 15.0,
                        'capture_time': now_ms,
                    }
                ]
            },
        )
    assert res.status_code == 200
    body = res.get_json()
    assert body['synced_count'] == 0
    assert body['rejected_count'] == 1

    # Confirm truck 21 in /api/live_fleet_status remains completely untouched
    fleet = audit_client.get(
        '/api/live_fleet_status',
        headers={'Authorization': f"Bearer {ids['adm_tok']}"},
    ).get_json()['fleet_telemetry']
    assert '21' not in fleet


def test_2_reassignment_clears_sql_and_rtdb_for_both_truck_and_driver_locations(audit_client):
    ids = _get_audit_identities()
    now_ms = int(time.time() * 1000)

    # Driver 1 starts active & live on Truck 21
    hb_res = audit_client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f"Bearer {ids['d1_tok']}"},
        json={
            'truck_id': 21,
            'status': 'online',
            'location_available': True,
            'latitude': 23.025,
            'longitude': 72.575,
            'accuracy': 6.0,
            'speed': 14.0,
            'capture_time': now_ms,
        },
    )
    assert hb_res.status_code == 200

    # Admin moves Driver 1 -> Truck 23 via /api/admin_set_driver_truck with RTDB enabled in mock
    patched_urls = []

    def _capture_patch(url, json=None, **kwargs):
        patched_urls.append((url, json or {}))
        return MagicMock(status_code=200)

    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = True
    try:
        with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')), \
             patch('waste_route_optimizer.get_firebase_token', return_value='mock-adm-tok'), \
             patch('waste_route_optimizer.requests.patch', side_effect=_capture_patch), \
             patch('waste_route_optimizer._fb_http_patch', side_effect=_capture_patch), \
             patch('waste_route_optimizer.requests.delete', return_value=MagicMock(status_code=200)):
            move_res = audit_client.post(
                '/api/admin_set_driver_truck',
                headers={'Authorization': f"Bearer {ids['adm_tok']}"},
                json={'driver_id': ids['d1_id'], 'truck_id': 23},
            )
            assert move_res.status_code == 200
    finally:
        app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    # Verify DriverLiveState switched cleanly and cleared old coordinates
    with app.app_context():
        st = db.session.get(DriverLiveState, ids['d1_id'])
        assert st is not None
        assert st.truck_id == 23
        assert st.status == 'offline'
        assert st.latitude is None
        assert st.longitude is None

    # Verify RTDB cleared BOTH old /trucks/21 AND /driver_locations/{d1_id}
    drv_clear_patches = [p for u, p in patched_urls if f"/driver_locations/{ids['d1_id']}.json" in u]
    trk21_clear_patches = [p for u, p in patched_urls if '/trucks/21.json' in u]
    assert any(p.get('currentLat') is None and p.get('locationAvailable') is False for p in drv_clear_patches)
    assert any(p.get('currentLat') is None and p.get('driverId') is None for p in trk21_clear_patches)


def test_3_telemetry_sync_updates_location_available_and_finish_route_clears_gps(audit_client):
    ids = _get_audit_identities()
    now_ms = int(time.time() * 1000)
    patched_calls = []

    def _rec_patch(url, json=None, **kwargs):
        patched_calls.append((url, json or {}))
        return MagicMock(status_code=200)

    # First Driver 1 receives a stop on Truck 21
    with app.app_context():
        db.session.add(
            Customer(
                id=9501,
                name='Completed Stop',
                address='10 Main Rd',
                lat=23.03,
                lng=72.58,
                truck_id=21,
                stop_number=1,
                status='COMPLETED',
            )
        )
        db.session.commit()

    # 1. Fresh telemetry sync sets locationAvailable=True in RTDB patch
    with patch('waste_route_optimizer.get_firebase_token', return_value='mock-fb'), \
         patch('waste_route_optimizer._fb_http_get') as mock_fb_get, \
         patch('waste_route_optimizer._fb_http_patch', side_effect=_rec_patch):
        mock_fb_get.return_value = MagicMock(status_code=200)
        mock_fb_get.return_value.json.return_value = {'timestamp': now_ms - 4000}
        res = audit_client.post(
            '/api/driver/telemetry_sync',
            headers={'Authorization': f"Bearer {ids['d1_tok']}"},
            json={
                'records': [
                    {
                        'event_id': str(uuid.uuid4()),
                        'truck_id': 21,
                        'latitude': 23.0305,
                        'longitude': 72.5805,
                        'accuracy': 7.0,
                        'speed': 12.0,
                        'capture_time': now_ms,
                    }
                ]
            },
        )
        assert res.status_code == 200
        assert res.get_json()['synced_count'] == 1

    trk_patches = [p for u, p in patched_calls if '/trucks/21.json' in u]
    assert trk_patches and trk_patches[0].get('locationAvailable') is True

    # 2. Finishing route clears both truck & driver stale RTDB coordinates
    patched_calls.clear()
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = True
    try:
        with patch('waste_route_optimizer.sync_firebase_to_sql'), \
             patch('waste_route_optimizer.get_firebase_token', return_value='mock-fb'), \
             patch('waste_route_optimizer.requests.delete', return_value=MagicMock(status_code=200)), \
             patch('waste_route_optimizer.requests.patch', side_effect=_rec_patch), \
             patch('waste_route_optimizer._fb_http_patch', side_effect=_rec_patch):
            fin = audit_client.post(
                '/api/driver_finish_route',
                headers={'Authorization': f"Bearer {ids['d1_tok']}"},
                json={'truck_id': 21},
            )
            assert fin.status_code == 200
    finally:
        app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    assert any('/trucks/21.json' in u and p.get('currentLat') is None for u, p in patched_calls)
    assert any(f"/driver_locations/{ids['d1_id']}.json" in u and p.get('currentLat') is None for u, p in patched_calls)


def test_4_android_and_webview_gps_resilience_contracts():
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    loc_svc = open(
        os.path.join(root, 'android', 'app', 'src', 'main', 'java', 'com', 'wasteroute', 'driver', 'LocationService.java'),
        encoding='utf-8',
    ).read()
    bg_plugin = open(
        os.path.join(root, 'android', 'app', 'src', 'main', 'java', 'com', 'wasteroute', 'driver', 'BackgroundLocationPlugin.java'),
        encoding='utf-8',
    ).read()
    drv_html = open(os.path.join(root, 'templates', 'driver_view.html'), encoding='utf-8').read()

    # Android LocationService must store normalized speedKmh, use single FusedLocationProviderClient pipeline (no competing dual LocationManager listeners)
    assert 'record.speed = speedKmh;' in loc_svc
    assert 'ageSinceLive <= 105_000L' in loc_svc
    assert 'setMinUpdateDistanceMeters(0.0f)' in loc_svc
    assert 'backupLocationListener' not in loc_svc
    assert 'lastSyncTriggerMs' in loc_svc
    assert '[GPS_DIAG]' in loc_svc
    assert 'ForegroundServiceGuard.clearCachedTokens()' in bg_plugin
    assert 'currentLat\\": null' in loc_svc

    g_val = open(
        os.path.join(root, 'android', 'app', 'src', 'main', 'java', 'com', 'wasteroute', 'driver', 'GpsAccuracyValidator.java'),
        encoding='utf-8',
    ).read()
    assert 'accuracy = 50.0f;' in g_val

    # WebView driver_view.html defers to native BackgroundLocation service cleanly and uses 95s grace alignment
    assert 'freshAge > 95000' in drv_html
    assert 'if (!hasNativeBgPlugin)' in drv_html


def test_4b_heartbeat_does_not_overwrite_newer_gps_in_sql_or_rtdb(audit_client):
    ids = _get_audit_identities()
    now_ms = int(time.time() * 1000)

    # 1. Valid fresh GPS fix reaches backend SQL & RTDB
    patched_calls = []

    def _rec_patch(url, json=None, **kwargs):
        patched_calls.append((url, json or {}))
        return MagicMock(status_code=200)

    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = True
    try:
        # Mock existing RTDB truck node already holding fresh direct Android GPS fix
        with patch('waste_route_optimizer.get_firebase_token', return_value='mock-fb'), \
             patch('waste_route_optimizer._fb_http_get') as mock_get, \
             patch('waste_route_optimizer._fb_http_patch', side_effect=_rec_patch):
            mock_get.return_value = MagicMock(status_code=200)
            mock_get.return_value.json.return_value = {
                'currentLat': 23.041,
                'currentLng': 72.581,
                'gpsTimestamp': now_ms - 3000,
                'timestamp': now_ms - 3000,
                'status': 'online',
            }

            sync_res = audit_client.post(
                '/api/driver/telemetry_sync',
                headers={'Authorization': f"Bearer {ids['d1_tok']}"},
                json={
                    'records': [
                        {
                            'event_id': str(uuid.uuid4()),
                            'truck_id': 21,
                            'latitude': 23.0422,
                            'longitude': 72.5822,
                            'accuracy': 6.0,
                            'speed': 14.0,
                            'capture_time': now_ms - 1000,
                        }
                    ]
                },
            )
            assert sync_res.status_code == 200

            # Now simulate an acquiring/keepalive heartbeat WITHOUT coordinates arriving right after
            patched_calls.clear()
            mock_get.return_value.json.return_value = {
                'currentLat': 23.0422,
                'currentLng': 72.5822,
                'gpsTimestamp': now_ms - 1000,
                'timestamp': now_ms - 1000,
                'status': 'online',
            }
            hb_res = audit_client.post(
                '/api/driver/heartbeat',
                headers={'Authorization': f"Bearer {ids['d1_tok']}"},
                json={
                    'truck_id': 21,
                    'status': 'online',
                    'location_available': False,
                    'gps_permission': 'granted',
                    'gps_error': 'Acquiring GPS fix',
                },
            )
            assert hb_res.status_code == 200
            st = hb_res.get_json()['state']
            # SQL state must KEEP fresh GPS coordinates and NOT overwrite with Location Unavailable!
            assert st['hasFreshGps'] is True
            assert st['location_available'] is True
            assert abs(st['currentLat'] - 23.0422) < 1e-6
            assert abs(st['currentLng'] - 72.5822) < 1e-6
            assert st['gpsTimestamp'] == now_ms - 1000
            assert st['heartbeatAt'] >= st['gpsTimestamp']

            # Firebase RTDB mirror patch from that heartbeat must NOT blank currentLat or locationAvailable!
            trk_patches = [p for u, p in patched_calls if '/trucks/21.json' in u]
            assert trk_patches
            for p in trk_patches:
                assert 'currentLat' not in p or p['currentLat'] is not None
                assert p.get('locationAvailable') is not False

        # 2. Pure heartbeat on fresh driver WITHOUT any GPS fix must keep gpsTimestamp == 0 & Last GPS unset
        with patch('waste_route_optimizer.get_firebase_token', return_value=None):
            hb2 = audit_client.post(
                '/api/driver/heartbeat',
                headers={'Authorization': f"Bearer {ids['d2_tok']}"},
                json={
                    'truck_id': 22,
                    'status': 'online',
                    'location_available': False,
                    'gps_permission': 'granted',
                    'gps_error': 'Waiting for GPS satellite fix',
                },
            )
            assert hb2.status_code == 200
            st2 = hb2.get_json()['state']
            assert st2['isOnline'] is True
            assert st2['hasFreshGps'] is False
            assert st2['gpsTimestamp'] == 0
            assert st2['heartbeatAt'] > 0
            assert st2['currentLat'] is None
    finally:
        app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False


def test_5_e2e_live_tracker_comprehensive_audit_desktop_and_mobile(audit_client):
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright
    ids = _get_audit_identities()
    now_ms = int(time.time() * 1000)

    # Seed two active trucks + customers (including XSS-laced customer name to verify escaping)
    with app.app_context():
        d1 = db.session.get(User, ids['d1_id'])
        d2 = db.session.get(User, ids['d2_id'])
        d1.assigned_template_id = 101
        d2.assigned_template_id = 102
        db.session.add_all([
            Customer(id=9511, name='Cust Alpha <img src=x onerror=alert(1)>', address='12 Oak Ave', lat=23.025, lng=72.572, truck_id=21, stop_number=1, status='PENDING', confirmation='CONFIRMED'),
            Customer(id=9512, name='Cust Beta', address='14 Oak Ave', lat=23.028, lng=72.575, truck_id=21, stop_number=2, status='COMPLETED', confirmation='CONFIRMED'),
            Customer(id=9521, name='Cust Gamma', address='22 Pine Rd', lat=23.045, lng=72.590, truck_id=22, stop_number=1, status='PENDING', confirmation='CONFIRMED'),
            DriverLiveState(
                driver_id=ids['d1_id'], truck_id=21, status='online',
                latitude=23.024, longitude=72.571, accuracy=6.0, speed=15.0, heading=45.0,
                location_at=now_ms - 3000, heartbeat_at=now_ms - 1000, location_available=True, updated_at=now_ms
            ),
            DriverLiveState(
                driver_id=ids['d2_id'], truck_id=22, status='online',
                latitude=23.046, longitude=72.591, accuracy=55.0, speed=18.0, heading=120.0,
                location_at=now_ms - 5000, heartbeat_at=now_ms - 1000, location_available=True, updated_at=now_ms
            ),
        ])
        db.session.commit()

    server = make_server('127.0.0.1', 0, app, threaded=True)
    port = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f'http://127.0.0.1:{port}'

    # Stateful mock Firebase SDK allowing dynamic emissions, permission denials, and ref.on throw simulation
    mock_sdk_js = f"""
    (function() {{
      window._fbListeners = {{}};
      window._fbThrowPaths = {{}};
      window._fbDenyPaths = {{}};
      window._fbEvents = [];
      window._fbMockAuth = {{ currentUser: null, _authStateCbs: [] }};
      window._fbMockData = {{
        driver_locations: {{
          '{ids["d1_id"]}': {{ driverId: {ids["d1_id"]}, truckId: 21, currentLat: 23.024, currentLng: 72.571, status: 'online', speed: 15, accuracy: 6, gpsTimestamp: Date.now() - 2000, lastUpdated: Date.now() - 2000, locationAvailable: true }},
          '{ids["d2_id"]}': {{ driverId: {ids["d2_id"]}, truckId: 22, currentLat: 23.046, currentLng: 72.591, status: 'online', speed: 18, accuracy: 55, gpsTimestamp: Date.now() - 4000, lastUpdated: Date.now() - 4000, locationAvailable: true }}
        }},
        trucks: {{
          '21': {{ driverId: {ids["d1_id"]}, driverName: 'Audit Driver One', currentLat: 23.024, currentLng: 72.571, status: 'online', speed: 15, accuracy: 6, gpsTimestamp: Date.now() - 2000, lastUpdated: Date.now() - 2000, locationAvailable: true }},
          '22': {{ driverId: {ids["d2_id"]}, driverName: 'Audit Driver Two', currentLat: 23.046, currentLng: 72.591, status: 'online', speed: 18, accuracy: 55, gpsTimestamp: Date.now() - 4000, lastUpdated: Date.now() - 4000, locationAvailable: true }}
        }},
        routes: {{
          'route_21': {{ stops: {{
            '9511': {{ id: 9511, name: 'Cust Alpha <img src=x onerror=alert(1)>', lat: 23.025, lng: 72.572, sequence: 1, status: 'PENDING', confirmation: 'CONFIRMED' }},
            '9512': {{ id: 9512, name: 'Cust Beta', lat: 23.028, lng: 72.575, sequence: 2, status: 'COMPLETED', confirmation: 'CONFIRMED' }}
          }} }},
          'route_22': {{ stops: {{
            '9521': {{ id: 9521, name: 'Cust Gamma', lat: 23.045, lng: 72.590, sequence: 1, status: 'PENDING', confirmation: 'CONFIRMED' }}
          }} }}
        }}
      }};

      function getPath(path) {{
        if (!path || path === '.info/connected') return true;
        const parts = path.split('/').filter(Boolean);
        let cur = window._fbMockData;
        for (const p of parts) {{
          if (cur == null || typeof cur !== 'object') return null;
          cur = cur[p];
        }}
        return cur === undefined ? null : cur;
      }}

      window._triggerMockPath = function(path, val) {{
        const parts = path.split('/').filter(Boolean);
        if (parts.length > 0) {{
          let cur = window._fbMockData;
          for (let i = 0; i < parts.length - 1; i++) {{
            if (!cur[parts[i]]) cur[parts[i]] = {{}};
            cur = cur[parts[i]];
          }}
          if (val === null) delete cur[parts[parts.length - 1]];
          else cur[parts[parts.length - 1]] = val;
        }}
        const subs = window._fbListeners[path] || [];
        subs.forEach(s => {{
          if (s.ev === 'value') s.cb({{ val: () => getPath(path) }});
        }});
      }};

      window.firebase = {{
        initializeApp: function() {{}},
        auth: function() {{
          return {{
            get currentUser() {{ return window._fbMockAuth.currentUser; }},
            onAuthStateChanged: function(cb) {{ window._fbMockAuth._authStateCbs.push(cb); return () => {{}}; }},
            signInWithCustomToken: async function(tok) {{
              const payload = JSON.parse(atob(tok.split('.')[1].replace(/-/g,'+').replace(/_/g,'/')));
              const claims = payload.claims || payload;
              window._fbMockAuth.currentUser = {{
                uid: payload.uid || 'user_1',
                getIdTokenResult: async () => ({{ claims: claims }})
              }};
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
                push: function() {{ return {{ key: '-k_' + Date.now() }}; }},
                off: function(ev, cb) {{
                  if (window._fbListeners[p]) {{
                    window._fbListeners[p] = window._fbListeners[p].filter(x => x.cb !== cb);
                  }}
                }},
                once: async function() {{ return {{ val: () => getPath(p) }}; }},
                update: async function() {{ return true; }},
                on: function(ev, cb, errCb) {{
                  if (window._fbThrowPaths[p]) {{
                    throw new Error('Simulated synchronous SDK error on ' + p);
                  }}
                  if (window._fbDenyPaths[p]) {{
                    const err = new Error('PERMISSION_DENIED');
                    err.code = 'PERMISSION_DENIED';
                    if (errCb) setTimeout(() => errCb(err), 5);
                    return;
                  }}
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

            # ---- Desktop Viewport (1366x860) ----
            ctx = browser.new_context(viewport={'width': 1366, 'height': 860})
            ctx.route('**/*', _route_handler)
            page = ctx.new_page()
            page.on('pageerror', lambda exc: page_errors.append(f'desktop: {exc}'))

            page.goto(f'{base_url}/login', wait_until='domcontentloaded')
            page.fill('input[name="username"]', 'audit_adm')
            page.fill('input[name="password"]', 'AuditAdm@2026!')
            page.click('button[type="submit"]')
            page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

            page.goto(f'{base_url}/live', wait_until='domcontentloaded')
            page.wait_for_function(
                "() => window._firebaseAuthReady === true && window.liveTruckMarkers && window.liveTruckMarkers['21'] && window.liveTruckMarkers['22']",
                timeout=12000,
            )

            # A. Verify compact card defaults (diagnostics collapsed by default) & Weak GPS on Truck 22;
            # expanding diagnostics reveals exact speed (15 km/h NOT 54 km/h, 18 km/h on Truck 22)
            list_html = page.locator('#truck-list').inner_text()
            assert 'Truck 21' in list_html and 'Truck 22' in list_html
            assert 'Weak GPS' in list_html
            assert '15 km/h' not in list_html  # Technical diagnostics hidden by default
            page.evaluate("""() => {
                document.querySelectorAll('.truck-diag-summary').forEach(el => el.click());
            }""")
            expanded_text = page.locator('#truck-list').inner_text()
            assert '15 km/h' in expanded_text
            assert '54 km/h' not in expanded_text
            assert '18 km/h' in expanded_text

            # B. Verify XSS string escaped safely & zero horizontal overflow on desktop
            assert '<img src=x' in page.locator('#truck-list').inner_html() or '&lt;img' in page.locator('#truck-list').inner_html()
            assert page.evaluate("() => document.querySelectorAll('#truck-list img[src=\"x\"]').length") == 0
            assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 2")

            # C. Verify exception-safe registerFirebaseListener cleans up failed key & allows recovery retry
            listener_res = page.evaluate("""() => {
                window._fbThrowPaths['test/flaky'] = true;
                let gotErr = false;
                window.registerFirebaseListener('flaky_key', firebase.database().ref('test/flaky'), 'value', () => {}, () => { gotErr = true; });
                const stillLockedAfterThrow = Boolean(window.activeFirebaseListeners['flaky_key']);
                delete window._fbThrowPaths['test/flaky'];
                window.registerFirebaseListener('flaky_key', firebase.database().ref('test/flaky'), 'value', () => {}, () => {});
                const registeredAfterRetry = Boolean(window.activeFirebaseListeners['flaky_key']);
                window.unregisterFirebaseListener('flaky_key');
                return { gotErr, stillLockedAfterThrow, registeredAfterRetry };
            }""")
            assert listener_res == {'gotErr': True, 'stillLockedAfterThrow': False, 'registeredAfterRetry': True}

            # Verify card diagnostics & HTTP fallback resilience WHILE both trucks have active stops:
            # 1) Heartbeat-only state with NO coordinates must show "No GPS fix" (NEVER heartbeat age!) & zero marker while keeping stops intact
            # 2) Recovering via direct Android RTDB fix (even with stale locationAvailable=false) spawns marker dynamically!
            # 3) Subsequent no-location heartbeat cannot erase fresh active coordinates or marker!
            diag_flow = page.evaluate(f"""() => {{
                const tsNow = Date.now();
                // Case 1: Pure heartbeat 7s ago with no coords + leftover timestamp -> must NOT show "7s ago" for Last GPS
                const hbOnlyState = window.evaluateTruckTrackingState({{
                    status: 'online',
                    locationAvailable: false,
                    heartbeatAt: tsNow - 7000,
                    lastUpdated: tsNow - 7000,
                    timestamp: tsNow - 7000,
                    gps_permission: 'granted',
                    last_error: 'Waiting for GPS satellite fix'
                }}, false);

                // Also test live Truck 22 transitioning cleanly when GPS becomes unavailable (keeps route stops visible!)
                window.liveTrucks['22'] = {{
                    driverId: {ids["d2_id"]},
                    status: 'online',
                    locationAvailable: false,
                    heartbeatAt: tsNow - 7000,
                    lastUpdated: tsNow - 7000,
                    gps_permission: 'granted',
                    last_error: 'Waiting for GPS satellite fix'
                }};
                window.driverLocations['{ids["d2_id"]}'] = window.liveTrucks['22'];
                window.renderProgress();
                const marker22WhenNoGps = Boolean(window.liveTruckMarkers['22']);
                const stops22StillPresentWhenNoGps = Boolean(window.routesData['route_22'] && Object.keys(window.routesData['route_22'].stops || {{}}).length > 0);
                const cardHtmlNoGps = (document.querySelector('[data-truck-card-slot="22"]') || document.getElementById('truck-list')).innerText;

                // Case 2: Reproduce exact screenshot race -> direct Android write on /trucks/22 with newer coords + stale locationAvailable=false
                window.mergeLocationData(window.liveTrucks, '22', {{
                    driverId: {ids["d2_id"]},
                    status: 'online',
                    locationAvailable: false,
                    heartbeatAt: tsNow - 20000,
                    lastUpdated: tsNow - 4000,
                    currentLat: 23.0462,
                    currentLng: 72.5912,
                    lat: 23.0462,
                    lng: 72.5912,
                    speed: 14,
                    accuracy: 9,
                    timestamp: tsNow - 4000
                }});
                const afterDirectFix = window.evaluateTruckTrackingState(window.getTruckData('22'), false);

                // Case 3: Out-of-order/keepalive no-coord heartbeat arrives 1s later -> must NOT wipe active coordinates
                window.mergeLocationData(window.liveTrucks, '22', {{
                    driverId: {ids["d2_id"]},
                    status: 'online',
                    locationAvailable: false,
                    heartbeatAt: tsNow - 3000,
                    lastUpdated: tsNow - 3000,
                    gps_permission: 'granted',
                    last_error: 'Waiting for GPS satellite fix'
                }});
                const afterKeepaliveHb = window.evaluateTruckTrackingState(window.getTruckData('22'), false);

                window.renderProgress();
                return {{
                    hbState: hbOnlyState.state,
                    hbGpsTs: hbOnlyState.gpsTimestamp,
                    hbPresence: hbOnlyState.presenceLabel,
                    marker22WhenNoGps,
                    stops22StillPresentWhenNoGps,
                    hasNoGpsFixLabel: cardHtmlNoGps.includes('No GPS') && !cardHtmlNoGps.includes('Last GPS:'),
                    directState: afterDirectFix.state,
                    directHasFresh: afterDirectFix.hasFreshGps,
                    afterHbHasFresh: afterKeepaliveHb.hasFreshGps,
                    marker22StillPresent: Boolean(window.liveTruckMarkers['22'])
                }};
            }}""")
            assert diag_flow['hbState'] == 'location_unavailable'
            assert diag_flow['hbGpsTs'] == 0
            assert diag_flow['hbPresence'] == 'Online'
            assert diag_flow['marker22WhenNoGps'] is False
            assert diag_flow['stops22StillPresentWhenNoGps'] is True
            assert diag_flow['hasNoGpsFixLabel'] is True
            assert diag_flow['directState'] == 'online'
            assert diag_flow['directHasFresh'] is True
            assert diag_flow['afterHbHasFresh'] is True
            assert diag_flow['marker22StillPresent'] is True

            # Verify live diagnostic readout rendered when Diagnostics is expanded (zero secrets)
            card_text = page.locator('#truck-list').inner_text()
            assert 'Heartbeat:' in card_text
            assert 'Sync:' in card_text

            # D. Verify routes/route_22/stops = null clears stops (instead of leaving stale stops behind)
            page.evaluate("""() => {
                window.ensureTruckRouteListener('22');
                setTimeout(() => window._triggerMockPath('routes/route_22/stops', null), 30);
            }""")
            page.wait_for_function(
                "() => window.routesData['route_22'] && Object.keys(window.routesData['route_22'].stops || {}).length === 0",
                timeout=5000,
            )

            # E. Verify applyDriversPayload reassigning driver 1 from Truck 21 -> 23 purges stale locations/markers/listeners
            page.evaluate(f"""() => {{
                window.applyDriversPayload([
                    {{ id: {ids["d1_id"]}, name: 'Audit Driver One', truck_id: 23, assigned_template_id: 103 }},
                    {{ id: {ids["d2_id"]}, name: 'Audit Driver Two', truck_id: 22, assigned_template_id: 102 }}
                ]);
            }}""")
            reassign_check = page.evaluate(f"""() => ({{
                hasOldMarker21: Boolean(window.liveTruckMarkers['21']),
                hasOldTruck21Data: Boolean(window.liveTrucks['21']),
                hasOldDrv1Loc: Boolean(window.driverLocations['{ids["d1_id"]}']),
                hasRoute21: Boolean(window.routesData['route_21'])
            }})""")
            assert reassign_check == {
                'hasOldMarker21': False,
                'hasOldTruck21Data': False,
                'hasOldDrv1Loc': False,
                'hasRoute21': False,
            }

            # F. Verify HTTP chat history fallback runs cleanly if RTDB listener encounters PERMISSION_DENIED
            with patch('waste_route_optimizer.get_firebase_token', return_value='mock-fb'), \
                 patch('waste_route_optimizer._fb_http_get') as mock_chat_get:
                mock_chat_get.return_value = MagicMock(status_code=200)
                mock_chat_get.return_value.json.return_value = {
                    'm_http': {'sender': 'driver', 'senderName': 'Audit Driver One', 'text': 'Fallback msg OK', 'timestamp': now_ms, 'read': False}
                }
                page.evaluate("""() => {
                    window._fbDenyPaths['trucks/23/messages'] = true;
                    openAdminChat('23', 'Audit Driver One');
                }""")
                page.wait_for_function(
                    "() => document.getElementById('admin-chat-messages').innerText.includes('Fallback msg OK')",
                    timeout=5000,
                )

            # G. Verify cleanupLiveTracking clears all tracked intervals, timers, and listeners
            page.evaluate("() => window.cleanupLiveTracking()")
            cleanup_ok = page.evaluate("""() => ({
                stopped: window._fleetSyncStopped === true,
                listenersLeft: Object.keys(window.activeFirebaseListeners || {}).length,
                driversTimer: window._driversPollIntervalId,
                countersTimer: window._timeCountersIntervalId,
                chatTimer: window._chatPollIntervalId,
                routesTimer: window._routesSyncIntervalId
            })""")
            assert cleanup_ok['stopped'] is True
            assert cleanup_ok['listenersLeft'] == 0
            assert cleanup_ok['driversTimer'] is None
            assert cleanup_ok['countersTimer'] is None
            assert cleanup_ok['chatTimer'] is None
            assert cleanup_ok['routesTimer'] is None
            ctx.close()

            # ---- Mobile Viewport (390x844) ----
            m_ctx = browser.new_context(viewport={'width': 390, 'height': 844})
            m_ctx.route('**/*', _route_handler)
            m_page = m_ctx.new_page()
            m_page.on('pageerror', lambda exc: page_errors.append(f'mobile: {exc}'))

            m_page.goto(f'{base_url}/login', wait_until='domcontentloaded')
            m_page.fill('input[name="username"]', 'audit_adm')
            m_page.fill('input[name="password"]', 'AuditAdm@2026!')
            m_page.click('button[type="submit"]')
            m_page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

            m_page.goto(f'{base_url}/live', wait_until='domcontentloaded')
            m_page.wait_for_function(
                "() => window._firebaseAuthReady === true && window.liveTruckMarkers && window.liveTruckMarkers['22']",
                timeout=12000,
            )
            assert m_page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 2")
            assert 'Truck 22' in m_page.locator('#truck-list').inner_text()
            m_ctx.close()

            browser.close()
    finally:
        server.shutdown()

    assert page_errors == []


def test_6_performance_75_stops_no_redundant_pin_redraws_or_polling(audit_client):
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright
    ids = _get_audit_identities()
    now_ms = int(time.time() * 1000)

    # Seed 1 active truck with 75 customer stops to test smooth live updates & zero redundant stop rebuilds
    stops_rows = []
    stops_fb = {}
    for idx in range(1, 76):
        cid = 9600 + idx
        lat = 23.020 + idx * 0.0004
        lng = 72.570 + (idx % 5) * 0.0005
        stops_rows.append(
            Customer(
                id=cid,
                name=f'Perf Stop {idx}',
                address=f'{idx} Route Blvd',
                lat=lat,
                lng=lng,
                truck_id=21,
                stop_number=idx,
                status='PENDING',
                confirmation='CONFIRMED',
            )
        )
        stops_fb[str(cid)] = {
            'id': cid,
            'name': f'Perf Stop {idx}',
            'address': f'{idx} Route Blvd',
            'lat': lat,
            'lng': lng,
            'sequence': idx,
            'status': 'PENDING',
            'confirmation': 'CONFIRMED',
        }

    with app.app_context():
        d1 = db.session.get(User, ids['d1_id'])
        d1.assigned_template_id = 101
        db.session.add_all(stops_rows)
        db.session.add(
            DriverLiveState(
                driver_id=ids['d1_id'],
                truck_id=21,
                status='online',
                latitude=23.021,
                longitude=72.571,
                accuracy=7.0,
                speed=14.0,
                heading=30.0,
                location_at=now_ms - 1000,
                heartbeat_at=now_ms - 500,
                location_available=True,
                updated_at=now_ms,
            )
        )
        db.session.commit()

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
        driver_locations: {{ '{ids["d1_id"]}': {{ driverId: {ids["d1_id"]}, truckId: 21, currentLat: 23.021, currentLng: 72.571, status: 'online', speed: 14, accuracy: 7, gpsTimestamp: Date.now() - 1000, lastUpdated: Date.now() - 1000, locationAvailable: true }} }},
        trucks: {{ '21': {{ driverId: {ids["d1_id"]}, driverName: 'Audit Driver One', currentLat: 23.021, currentLng: 72.571, status: 'online', speed: 14, accuracy: 7, gpsTimestamp: Date.now() - 1000, lastUpdated: Date.now() - 1000, locationAvailable: true }} }},
        routes: {{ 'route_21': {{ stops: {stops_json} }} }}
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
    network_counts = {'fleet': 0, 'routes': 0}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={'width': 1366, 'height': 860})

            def _route_handler(route):
                u = route.request.url
                if '/api/live_fleet_status' in u:
                    network_counts['fleet'] += 1
                elif '/api/live_route_sync' in u:
                    network_counts['routes'] += 1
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
            page.fill('input[name="username"]', 'audit_adm')
            page.fill('input[name="password"]', 'AuditAdm@2026!')
            page.click('button[type="submit"]')
            page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

            page.goto(f'{base_url}/live', wait_until='domcontentloaded')
            page.wait_for_function(
                "() => window._firebaseAuthReady === true && window.liveTruckMarkers && window.liveTruckMarkers['21'] && Object.keys((window.routesData['route_21'] || {}).stops || {}).length >= 75",
                timeout=12000,
            )

            # Instrument L.marker creation vs marker reuse during 10 repeated GPS updates
            perf_res = page.evaluate("""() => {
                let initialMarkerObj = window.liveTruckMarkers['21'];
                let stopMarkersBefore = Object.keys((window.routesData['route_21'] || {}).stops || {}).length;
                let duplicateListenerCount = Object.keys(window.activeFirebaseListeners || {}).filter(k => k.startsWith('route_stops_')).length;

                let origCreateIcon = window.L.divIcon;
                let divIconCreates = 0;
                window.L.divIcon = function() { divIconCreates++; return origCreateIcon.apply(this, arguments); };

                const t0 = performance.now();
                for (let i = 1; i <= 10; i++) {
                    window.mergeLocationData(window.liveTrucks, '21', {
                        driverId: window.liveTrucks['21'].driverId,
                        currentLat: 23.021 + i * 0.0002,
                        currentLng: 72.571 + i * 0.0002,
                        lat: 23.021 + i * 0.0002,
                        lng: 72.571 + i * 0.0002,
                        speed: 15,
                        accuracy: 6,
                        gpsTimestamp: Date.now(),
                        timestamp: Date.now(),
                        lastUpdated: Date.now(),
                        status: 'online'
                    });
                    window._routesNeedRender = true;
                    window.renderProgress();
                }
                const elapsedMs = performance.now() - t0;
                window.L.divIcon = origCreateIcon;

                return {
                    sameMarkerReused: window.liveTruckMarkers['21'] === initialMarkerObj,
                    stopMarkersBefore,
                    duplicateListenerCount,
                    divIconCreates,
                    elapsedMs
                };
            }""")
            assert perf_res['sameMarkerReused'] is True
            assert perf_res['stopMarkersBefore'] >= 75
            # When routes_root is healthy, zero redundant per-truck route_stops_* listeners should be spawned
            assert perf_res['duplicateListenerCount'] == 0
            # With pinSig caching on 75 unchanged stops, zero stop divIcons are rebuilt across 10 GPS updates!
            assert perf_res['divIconCreates'] == 0
            assert perf_res['elapsedMs'] < 1500
            # Verify no runaway polling burst happened while RTDB was healthy
            assert network_counts['fleet'] <= 3
            assert network_counts['routes'] <= 3

            page.evaluate("() => window.cleanupLiveTracking()")
            ctx.close()
            browser.close()
    finally:
        server.shutdown()

    assert page_errors == []
