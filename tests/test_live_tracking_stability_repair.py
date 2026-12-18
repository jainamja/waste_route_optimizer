import json
import threading
import time

import pytest
from werkzeug.serving import make_server

from waste_route_optimizer import (
    Customer,
    DriverLiveState,
    DriverRouteAssignment,
    SavedTemplate,
    Truck,
    User,
    app,
    db,
    upsert_driver_live_state,
)


@pytest.fixture
def live_tracking_client():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    with app.app_context():
        db.create_all()
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        Customer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username.in_(['lt_adm', 'lt_drv1', 'lt_drv2'])).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([1, 2])).delete(synchronize_session=False)
        db.session.commit()

        adm = User(username='lt_adm', name='LT Admin', role='ADMIN', is_active=True, is_superadmin=True)
        adm.set_password('LtAdmPass123!')
        t1 = Truck(id=1, name='Truck 1', is_active=True)
        t2 = Truck(id=2, name='Truck 2', is_active=True)
        drv1 = User(username='lt_drv1', name='LT Driver 1', role='DRIVER', truck_id=1, is_active=True)
        drv1.set_password('LtDrvPass123!')
        drv2 = User(username='lt_drv2', name='LT Driver 2', role='DRIVER', truck_id=2, is_active=True)
        drv2.set_password('LtDrvPass123!')
        db.session.add_all([adm, t1, t2, drv1, drv2])
        db.session.commit()

        snap1 = SavedTemplate(
            name='LT Route 1',
            is_assigned_instance=True,
            customers_json=json.dumps([
                {'id': 501, 'name': 'Stop 1A', 'address': '1 A St', 'lat': 23.025, 'lng': 72.575, 'truck_id': 1, 'stop_number': 1, 'status': 'PENDING'},
                {'id': 502, 'name': 'Stop 1B', 'address': '2 B St', 'lat': 23.030, 'lng': 72.580, 'truck_id': 1, 'stop_number': 2, 'status': 'PENDING'},
            ]),
        )
        snap2 = SavedTemplate(
            name='LT Route 2',
            is_assigned_instance=True,
            customers_json=json.dumps([
                {'id': 601, 'name': 'Stop 2A', 'address': '1 C St', 'lat': 23.015, 'lng': 72.565, 'truck_id': 2, 'stop_number': 1, 'status': 'PENDING'},
            ]),
        )
        db.session.add_all([snap1, snap2])
        db.session.commit()

        da1 = DriverRouteAssignment(driver_id=drv1.id, truck_id=1, day_label='Tuesday', snapshot_template_id=snap1.id, route_name='LT Route 1', status='IN_PROGRESS', is_active_session=True, route_session_id='lt_s1')
        da2 = DriverRouteAssignment(driver_id=drv2.id, truck_id=2, day_label='Tuesday', snapshot_template_id=snap2.id, route_name='LT Route 2', status='IN_PROGRESS', is_active_session=True, route_session_id='lt_s2')
        db.session.add_all([da1, da2])
        now_ms = int(time.time() * 1000)
        db.session.add_all([
            Customer(id=501, name='Stop 1A', address='1 A St', lat=23.025, lng=72.575, truck_id=1, stop_number=1, status='PENDING'),
            Customer(id=502, name='Stop 1B', address='2 B St', lat=23.030, lng=72.580, truck_id=1, stop_number=2, status='PENDING'),
            Customer(id=601, name='Stop 2A', address='1 C St', lat=23.015, lng=72.565, truck_id=2, stop_number=1, status='PENDING'),
        ])
        db.session.commit()
        upsert_driver_live_state(drv1.id, truck_id=1, status='online', location_available=True, gps_permission='granted', latitude=23.0225, longitude=72.5714, location_at=now_ms, heartbeat_at=now_ms, commit=True)
        upsert_driver_live_state(drv2.id, truck_id=2, status='online', location_available=True, gps_permission='granted', latitude=23.0180, longitude=72.5680, location_at=now_ms, heartbeat_at=now_ms, commit=True)
        ids = {'adm_id': adm.id, 'drv1_id': drv1.id, 'drv2_id': drv2.id}

    yield ids

    with app.app_context():
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        Customer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username.in_(['lt_adm', 'lt_drv1', 'lt_drv2'])).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([1, 2])).delete(synchronize_session=False)
        db.session.commit()


def test_live_tracking_security_rbac_enforced(live_tracking_client):
    ids = live_tracking_client
    anon = app.test_client()
    for ep in ('/live', '/api/live_fleet_status', '/api/live_route_sync', '/api/live_drivers'):
        r = anon.get(ep)
        assert r.status_code in (302, 401, 403), f"Unauthenticated access allowed on {ep}"

    drv_client = app.test_client()
    with drv_client.session_transaction() as s:
        s['user_id'] = ids['drv1_id']
        s['role'] = 'DRIVER'
        s['username'] = 'lt_drv1'
    r_fleet = drv_client.get('/api/live_fleet_status')
    assert r_fleet.status_code in (401, 403), "DRIVER allowed on admin endpoint /api/live_fleet_status"

    # /api/live_drivers for DRIVER must return ONLY their own record (no other driver telemetry)
    r_drv = drv_client.get('/api/live_drivers')
    assert r_drv.status_code == 200
    drv_list = r_drv.get_json().get('drivers', [])
    assert [d['id'] for d in drv_list] == [ids['drv1_id']]

    # /api/live_route_sync for DRIVER must be scoped strictly to their own truck (not truck 2)
    r_sync = drv_client.get('/api/live_route_sync')
    assert r_sync.status_code == 200
    routes_map = r_sync.get_json().get('routes', {})
    assert 'route_2' not in routes_map


def test_live_tracking_sustained_gps_stability_playwright(live_tracking_client):
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright

    server = make_server('127.0.0.1', 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f'http://127.0.0.1:{server.server_port}'

    mock_fb_sdk = """
    window.firebase = {
      apps: [],
      initializeApp: function() { return {}; },
      auth: function() {
        return {
          currentUser: null,
          onAuthStateChanged: function(cb) { setTimeout(() => cb(null), 5); return function(){}; },
          signInWithCustomToken: function() { return Promise.reject(new Error('mock')); }
        };
      },
      database: function() {
        return {
          goOnline: function() {},
          ref: function() { return { on: function(){}, off: function(){} }; }
        };
      }
    };
    """

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={'width': 1366, 'height': 860})

            def _route_handler(route):
                u = route.request.url
                if 'firebase-app-compat.js' in u:
                    route.fulfill(status=200, content_type='application/javascript', body=mock_fb_sdk)
                elif 'firebase-auth-compat.js' in u or 'firebase-database-compat.js' in u:
                    route.fulfill(status=200, content_type='application/javascript', body='/* mocked */')
                elif 'firebaseio.com' in u or 'google.com/vt' in u or 'router.project-osrm' in u:
                    route.abort()
                else:
                    route.continue_()

            ctx.route('**/*', _route_handler)
            page = ctx.new_page()
            js_errors = []
            page.on('pageerror', lambda err: (print('PAGEERROR:', err), js_errors.append(str(err))))

            page.goto(f'{base_url}/login', wait_until='domcontentloaded')
            page.fill('input[name="username"]', 'lt_adm')
            page.fill('input[name="password"]', 'LtAdmPass123!')
            page.click('button[type="submit"]')
            page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

            page.goto(f'{base_url}/live', wait_until='domcontentloaded')
            page.wait_for_function(
                "() => typeof map !== 'undefined' && typeof liveTruckMarkers !== 'undefined' && liveTruckMarkers['1'] && liveTruckMarkers['2'] && document.querySelector('[data-truck-card-slot=\"1\"]')",
                timeout=15000,
            )

            # Set custom user viewport in its own step so Leaflet pixel rounding / moveend settles
            page.evaluate("""() => {
                window._testMapRef = map;
                window._testMarker1Ref = liveTruckMarkers['1'];
                window._testMarker2Ref = liveTruckMarkers['2'];
                window._testCard1Ref = document.querySelector('[data-truck-card-slot="1"]');
                map.setView([23.021, 72.573], 14, { animate: false });
                liveTruckMarkers['1']._currentBearing = 120;
            }""")
            page.wait_for_timeout(150)
            page.evaluate("""() => {
                window._testCenterBefore = map.getCenter();
                window._testZoomBefore = map.getZoom();
            }""")

            # Run 12 rapid multi-vehicle GPS updates (both jitter and genuine movement + heading:null)
            sim = page.evaluate("""() => {
                const now = Date.now();
                for (let step = 0; step < 12; step++) {
                    mergeLocationData(window.liveTrucks, '1', {
                        truckId: 1,
                        status: 'online',
                        currentLat: 23.0225 + (step < 6 ? step * 0.000002 : (step - 5) * 0.0003),
                        currentLng: 72.5714 + (step < 6 ? 0 : (step - 5) * 0.0003),
                        heading: null,
                        gpsTimestamp: now + step * 500,
                        lastUpdated: now + step * 500
                    });
                    mergeLocationData(window.liveTrucks, '2', {
                        truckId: 2,
                        status: 'online',
                        currentLat: 23.0180 + step * 0.0002,
                        currentLng: 72.5680 + step * 0.0002,
                        heading: 90,
                        gpsTimestamp: now + step * 500,
                        lastUpdated: now + step * 500
                    });
                    renderProgress();
                }

                // Verify listener deduplication & lifecycle cleanup
                let regCount = 0;
                const fakeRef = { on: () => { regCount++; }, off: () => {} };
                registerFirebaseListener('test_dedup', fakeRef, 'value', () => {});
                registerFirebaseListener('test_dedup', fakeRef, 'value', () => {});
                const afterDedup = regCount;
                cleanupLiveTrackingLifecycle();

                const cAfter = map.getCenter();
                return {
                    sameMap: map === window._testMapRef,
                    sameMarker1: liveTruckMarkers['1'] === window._testMarker1Ref,
                    sameMarker2: liveTruckMarkers['2'] === window._testMarker2Ref,
                    sameCard1Dom: document.querySelector('[data-truck-card-slot="1"]') === window._testCard1Ref,
                    sameZoom: map.getZoom() === window._testZoomBefore,
                    centerDriftLat: Math.abs(cAfter.lat - window._testCenterBefore.lat),
                    centerDriftLng: Math.abs(cAfter.lng - window._testCenterBefore.lng),
                    bearingPreservedOrUpdated: liveTruckMarkers['1']._currentBearing !== 0,
                    listenerRegisteredOnce: afterDedup === 1,
                    listenersCleared: Object.keys(window.activeFirebaseListeners || {}).length === 0,
                    syncStopped: window._fleetSyncStopped === true
                };
            }""")

            assert sim['sameMap'] is True
            assert sim['sameMarker1'] is True
            assert sim['sameMarker2'] is True
            assert sim['sameCard1Dom'] is True
            assert sim['sameZoom'] is True
            assert sim['centerDriftLat'] < 1e-6
            assert sim['centerDriftLng'] < 1e-6
            assert sim['bearingPreservedOrUpdated'] is True
            assert sim['listenerRegisteredOnce'] is True
            assert sim['listenersCleared'] is True
            assert sim['syncStopped'] is True
            assert js_errors == []

            browser.close()
    finally:
        server.shutdown()
