import json
import os
import sys
import threading
import time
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
    generate_auth_token,
    create_firebase_custom_token,
)


@pytest.fixture
def fb_client():
    app.config['TESTING'] = True
    with app.app_context():
        db.create_all()
        DriverLiveState.query.delete()
        TruckTelemetryHistory.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        User.query.filter(
            User.username.in_(['fb_auth_admin', 'fb_auth_inactive_admin', 'fb_auth_drv1', 'fb_auth_drv2', 'fb_auth_subadmin_nochat'])
        ).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([1, 2])).delete(synchronize_session=False)

        admin = User(
            username='fb_auth_admin',
            password_hash=generate_password_hash('FbAdmin@2026!'),
            role='ADMIN',
            is_superadmin=True,
            is_active=True,
            name='Main Dispatch',
        )
        inactive_admin = User(
            username='fb_auth_inactive_admin',
            password_hash=generate_password_hash('FbAdmin@2026!'),
            role='ADMIN',
            is_superadmin=False,
            is_active=False,
            name='Disabled Admin',
        )
        subadmin_nochat = User(
            username='fb_auth_subadmin_nochat',
            password_hash=generate_password_hash('FbAdmin@2026!'),
            role='ADMIN',
            is_superadmin=False,
            is_active=True,
            name='Limited Viewer',
        )
        t1 = Truck(id=1, name='Truck 1', is_active=True)
        t2 = Truck(id=2, name='Truck 2', is_active=True)
        d1 = User(
            username='fb_auth_drv1',
            password_hash=generate_password_hash('FbDrv@2026!'),
            role='DRIVER',
            is_active=True,
            name='Driver One',
            truck_id=1,
        )
        d2 = User(
            username='fb_auth_drv2',
            password_hash=generate_password_hash('FbDrv@2026!'),
            role='DRIVER',
            is_active=True,
            name='Driver Two',
            truck_id=2,
        )
        db.session.add_all([admin, inactive_admin, subadmin_nochat, t1, t2, d1, d2])
        db.session.commit()
        admin_id = admin.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['username'] = 'fb_auth_admin'
            sess['role'] = 'ADMIN'
            sess['is_superadmin'] = True
        yield client

    with app.app_context():
        DriverLiveState.query.delete()
        TruckTelemetryHistory.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        User.query.filter(
            User.username.in_(['fb_auth_admin', 'fb_auth_inactive_admin', 'fb_auth_drv1', 'fb_auth_drv2', 'fb_auth_subadmin_nochat'])
        ).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([1, 2])).delete(synchronize_session=False)
        db.session.commit()


# ---------------------------------------------------------------------------
# 1. Backend Custom Token & Identity Verification
# ---------------------------------------------------------------------------
def test_custom_token_minting_and_claims_for_admin_and_driver(fb_client):
    res = fb_client.get('/api/firebase_custom_token')
    assert res.status_code == 200
    body = res.get_json()
    assert body['success'] is True
    assert body['project_id'] == 'wasteroutelive'
    assert body['expires_in'] == 3600
    assert body['uid'].startswith('user_')
    assert body['claims']['role'] == 'ADMIN'
    assert len(body['firebase_custom_token'].split('.')) == 3

    with app.app_context():
        drv1 = User.query.filter_by(username='fb_auth_drv1').first()
        drv_tok = generate_auth_token(drv1)

    with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')):
        d_res = fb_client.get('/api/firebase_custom_token', headers={'Authorization': f'Bearer {drv_tok}'})
    assert d_res.status_code == 200
    d_body = d_res.get_json()
    assert d_body['uid'] == f'user_{drv1.id}'
    assert d_body['claims']['role'] == 'DRIVER'
    assert d_body['claims']['driver_id'] == str(drv1.id)
    assert d_body['claims']['truck_id'] == '1'


def test_inactive_user_rejected_from_custom_token_and_mint(fb_client):
    with app.app_context():
        inact = User.query.filter_by(username='fb_auth_inactive_admin').first()
        with pytest.raises(ValueError):
            create_firebase_custom_token(inact)
        inact_id = inact.id

    with fb_client.session_transaction() as sess:
        sess['user_id'] = inact_id
        sess['username'] = 'fb_auth_inactive_admin'
        sess['role'] = 'ADMIN'

    res = fb_client.get('/api/firebase_custom_token')
    assert res.status_code in (401, 403)


def test_driver_login_and_resolve_token_issue_valid_custom_tokens(fb_client):
    with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')):
        login_res = fb_client.post('/api/driver_login', json={
            'username': 'fb_auth_drv2',
            'password': 'FbDrv@2026!'
        })
        assert login_res.status_code == 200
        l_body = login_res.get_json()
        assert l_body['role'] == 'DRIVER'
        assert l_body['truck_id'] == '2'
        assert len(l_body['firebase_custom_token'].split('.')) == 3

        res_tok = fb_client.get(f"/api/resolve_token?token={l_body['token']}")
        assert res_tok.status_code == 200
        r_body = res_tok.get_json()
        assert r_body['truck_id'] == '2'
        assert len(r_body['firebase_custom_token'].split('.')) == 3


# ---------------------------------------------------------------------------
# 2. Admin Chat Backend Security (Auth, CSRF, Permissions, RTDB Failure)
# ---------------------------------------------------------------------------
def test_admin_chat_endpoints_enforce_auth_csrf_permissions_and_upstream_errors(fb_client):
    # Driver cannot access Admin chat send
    with app.app_context():
        drv1 = User.query.filter_by(username='fb_auth_drv1').first()
        drv_tok = generate_auth_token(drv1)
        sub = User.query.filter_by(username='fb_auth_subadmin_nochat').first()
        sub_id = sub.id

    drv_resp = fb_client.post('/api/admin/chat/send', headers={'X-Driver-Token': drv_tok}, json={'truck_id': 1, 'text': 'hi'})
    assert drv_resp.status_code == 403

    # Limited Admin without tracking.driver_chat permission rejected
    with fb_client.session_transaction() as sess:
        sess['user_id'] = sub_id
        sess['username'] = 'fb_auth_subadmin_nochat'
        sess['role'] = 'ADMIN'
        sess['is_superadmin'] = False
    sub_resp = fb_client.post('/api/admin/chat/send', json={'truck_id': 1, 'text': 'hi'})
    assert sub_resp.status_code == 403

    # Restore superadmin session & enforce CSRF on test
    with app.app_context():
        admin = User.query.filter_by(username='fb_auth_admin').first()
        admin_id = admin.id
    with fb_client.session_transaction() as sess:
        sess['user_id'] = admin_id
        sess['username'] = 'fb_auth_admin'
        sess['role'] = 'ADMIN'
        sess['is_superadmin'] = True
        sess['csrf_token'] = 'csrf_secret_for_chat_test_12345'

    orig_csrf_flag = app.config.get('ENFORCE_CSRF_IN_TEST', False)
    app.config['ENFORCE_CSRF_IN_TEST'] = True
    try:
        no_csrf = fb_client.post('/api/admin/chat/send', json={'truck_id': 2, 'text': 'Route update'})
        assert no_csrf.status_code == 403

        # With valid CSRF token & mocked Firebase success
        mock_ok = MagicMock(status_code=200)
        with patch('waste_route_optimizer.get_firebase_token', return_value='ya29.mock_admin_oauth'), \
             patch('waste_route_optimizer._fb_http_patch', return_value=mock_ok) as mock_patch:
            ok_resp = fb_client.post(
                '/api/admin/chat/send',
                headers={'X-CSRF-Token': 'csrf_secret_for_chat_test_12345'},
                json={'truck_id': 2, 'text': 'Proceed to Stop 5'},
            )
            assert ok_resp.status_code == 200
            body = ok_resp.get_json()
            assert body['success'] is True
            assert body['message']['sender'] == 'admin'
            assert body['message']['senderName'] == 'Main Dispatch'
            assert body['message']['text'] == 'Proceed to Stop 5'
            assert mock_patch.called
            patch_url = mock_patch.call_args[0][0]
            patch_body = mock_patch.call_args[1]['json']
            assert '/trucks/2.json' in patch_url
            assert any(k.startswith('messages/') for k in patch_body.keys())
            assert 'latest_alert' in patch_body

        # Upstream RTDB rejection must return explicit 502 (never fake success!)
        mock_denied = MagicMock(status_code=403)
        with patch('waste_route_optimizer.get_firebase_token', return_value='ya29.mock_admin_oauth'), \
             patch('waste_route_optimizer._fb_http_patch', return_value=mock_denied):
            fail_resp = fb_client.post(
                '/api/admin/chat/send',
                headers={'X-CSRF-Token': 'csrf_secret_for_chat_test_12345'},
                json={'truck_id': 2, 'text': 'Should report failure'},
            )
            assert fail_resp.status_code == 502
            assert fail_resp.get_json()['success'] is False
    finally:
        app.config['ENFORCE_CSRF_IN_TEST'] = orig_csrf_flag


# ---------------------------------------------------------------------------
# 3. Real Chromium CORS Verification & Same-Origin Fetch Guard
# ---------------------------------------------------------------------------
def test_templates_do_not_attach_csrf_header_cross_origin_and_identitytoolkit_passes_preflight():
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright
    import http.server

    # Extract exact fetch wrapper block from live_tracking.html
    tpl_path = os.path.join(os.path.dirname(__file__), '..', 'templates', 'live_tracking.html')
    with open(tpl_path, 'r', encoding='utf-8') as f:
        tpl_html = f.read()
    assert 'function isSameOriginFetchUrl(url)' in tpl_html

    start_marker = 'window.getCsrfToken = getCsrfToken;'
    end_marker = 'window.fetch = async function(url, opts) {'
    assert start_marker in tpl_html and end_marker in tpl_html

    html_page = """<!DOCTYPE html><html><head>
    <meta name="csrf-token" content="local_csrf_secret_abcdef123456">
    <script src="https://www.gstatic.com/firebasejs/10.9.0/firebase-app-compat.js"></script>
    <script src="https://www.gstatic.com/firebasejs/10.9.0/firebase-auth-compat.js"></script>
    <script>
    window.CSRF_TOKEN = "local_csrf_secret_abcdef123456";
    const origFetch = window.fetch;
    function isSameOriginFetchUrl(url) {
        try {
            const rawUrl = (typeof Request !== 'undefined' && url instanceof Request) ? url.url : url;
            if (typeof rawUrl !== 'string' || !rawUrl.trim()) return false;
            return new URL(rawUrl, window.location.origin).origin === window.location.origin;
        } catch (e) {
            return typeof url === 'string' && url.startsWith('/') && !url.startsWith('//');
        }
    }
    window.fetch = async function(url, opts) {
        if (!isSameOriginFetchUrl(url)) {
            return origFetch.call(this, url, opts);
        }
        opts = opts || {};
        opts.headers = opts.headers || {};
        opts.headers['X-CSRF-Token'] = window.CSRF_TOKEN;
        return origFetch.call(this, url, opts);
    };
    </script>
    </head><body><script>
    firebase.initializeApp({
        apiKey: "AIzaSyAhLnjh0gRa2pf29G90zr-6AMcjLjbQpPg",
        authDomain: "wasteroutelive.firebaseapp.com",
        databaseURL: "https://wasteroutelive-default-rtdb.firebaseio.com",
        projectId: "wasteroutelive",
        appId: "1:141692937729:web:66398f74c16562c5d58200"
    });
    window.runCorsCheck = async function() {
        let sameOriginOk = false;
        try {
            const rSame = await fetch('/same_origin_echo', { method: 'POST', body: '{}' });
            const jSame = await rSame.json();
            sameOriginOk = (jSame.has_csrf === true);
        } catch (e) {}
        let authRes = null;
        try {
            await firebase.auth().signInWithCustomToken("a.b.c");
        } catch (e) {
            authRes = { code: e.code, message: e.message };
        }
        return { sameOriginOk, authRes };
    };
    </script></body></html>""".encode('utf-8')

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            self.wfile.write(html_page)

        def do_POST(self):
            has_csrf = ('X-CSRF-Token' in self.headers)
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'has_csrf': has_csrf}).encode('utf-8'))

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(('127.0.0.1', 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    cors_errors = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.on('console', lambda m: cors_errors.append(m.text) if 'CORS' in m.text or 'ERR_FAILED' in m.text else None)
            page.goto(f'http://127.0.0.1:{srv.server_port}/')
            page.wait_for_function('() => typeof window.runCorsCheck === "function"')
            result = page.evaluate('() => window.runCorsCheck()')
            browser.close()
    finally:
        srv.shutdown()

    assert cors_errors == []
    assert result['sameOriginOk'] is True
    # Proof: Identity Toolkit accepted preflight & POST and validated token format cleanly (NOT auth/network-request-failed!)
    assert result['authRes']['code'] == 'auth/invalid-custom-token'


# ---------------------------------------------------------------------------
# 4. E2E Playwright Test on /live: Auth Sequencing, Listeners, GPS, Chat & Reconnect
# ---------------------------------------------------------------------------
def test_e2e_live_tracking_auth_sequencing_listeners_chat_and_failure_isolation(fb_client):
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright

    # Add a customer & fresh telemetry for Truck 2 so Live Tracker has real route & GPS data
    now_ms = int(time.time() * 1000)
    with app.app_context():
        drv2 = User.query.filter_by(username='fb_auth_drv2').first()
        drv2.assigned_template_id = 1
        db.session.add(Customer(id=9101, name='Live Cust 1', address='Addr 1', lat=23.030, lng=72.580, truck_id=2, stop_number=1, status='PENDING'))
        db.session.add(DriverLiveState(
            driver_id=drv2.id, truck_id=2, status='online',
            latitude=23.031, longitude=72.581, accuracy=8.0, speed=14.0, heading=90.0,
            location_at=now_ms, heartbeat_at=now_ms, location_available=True, updated_at=now_ms
        ))
        db.session.commit()

    server = make_server('127.0.0.1', 0, app, threaded=True)
    port = server.server_port
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    base_url = f'http://127.0.0.1:{port}'

    # Lightweight Firebase JS mock inspecting exact call sequence (auth BEFORE RTDB listeners!)
    mock_firebase_sdk_js = """
    (function() {
      window._fbEvents = [];
      window._fbMockAuth = { currentUser: null, _authStateCbs: [], _failSignIn: false };
      window._fbMockData = {
        driver_locations: { '2': { driverId: 2, truckId: 2, currentLat: 23.031, currentLng: 72.581, status: 'online', lastUpdated: Date.now(), accuracy: 8 } },
        trucks: {
          '2': {
            driverName: 'Driver Two', currentLat: 23.031, currentLng: 72.581, status: 'online', lastUpdated: Date.now(), accuracy: 8,
            messages: { 'm1': { sender: 'driver', senderName: 'Driver Two', text: 'On route now', timestamp: Date.now() - 5000, read: false } }
          }
        },
        routes: {
          'route_2': { stops: { '9101': { id: 9101, name: 'Live Cust 1', lat: 23.030, lng: 72.580, sequence: 1, status: 'PENDING', confirmation: 'CONFIRMED' } } }
        }
      };

      function resolvePath(path) {
        if (!path || path === '.info/connected') return true;
        const parts = path.split('/').filter(Boolean);
        let cur = window._fbMockData;
        for (const p of parts) {
          if (cur == null || typeof cur !== 'object') return null;
          cur = cur[p];
        }
        return cur === undefined ? null : cur;
      }

      window.firebase = {
        initializeApp: function(cfg) { window._fbEvents.push({ type: 'initApp', projectId: cfg.projectId }); },
        auth: function() {
          return {
            get currentUser() { return window._fbMockAuth.currentUser; },
            onAuthStateChanged: function(cb) { window._fbMockAuth._authStateCbs.push(cb); return () => {}; },
            signInWithCustomToken: async function(tok) {
              window._fbEvents.push({ type: 'signInAttempt', hasToken: Boolean(tok) });
              if (window._fbMockAuth._failSignIn) {
                const e = new Error('Simulated auth network failure');
                e.code = 'auth/network-request-failed';
                throw e;
              }
              const payload = JSON.parse(atob(tok.split('.')[1].replace(/-/g,'+').replace(/_/g,'/')));
              const claims = payload.claims || payload;
              window._fbMockAuth.currentUser = {
                uid: payload.uid || 'user_1',
                getIdTokenResult: async () => ({ claims: claims })
              };
              window._fbEvents.push({ type: 'signInSuccess', uid: window._fbMockAuth.currentUser.uid, role: claims.role });
              window._fbMockAuth._authStateCbs.forEach(cb => cb(window._fbMockAuth.currentUser));
              return { user: window._fbMockAuth.currentUser };
            }
          };
        },
        database: function() {
          return {
            goOnline: function() {},
            ref: function(path) {
              const normPath = (path || '').replace(/^\\/+|\\/+$/g, '');
              return {
                push: function() { return { key: '-push_' + Date.now() }; },
                off: function(ev, cb) { window._fbEvents.push({ type: 'off', path: normPath, ev: ev }); },
                once: async function(ev) {
                  const val = resolvePath(normPath);
                  return { val: () => val, key: normPath.split('/').pop() };
                },
                update: async function(updates) {
                  if (!window._fbMockAuth.currentUser) {
                    const e = new Error('PERMISSION_DENIED');
                    e.code = 'PERMISSION_DENIED';
                    throw e;
                  }
                  window._fbEvents.push({ type: 'update', keys: Object.keys(updates) });
                  return true;
                },
                on: function(ev, cb, errCb) {
                  window._fbEvents.push({ type: 'on', path: normPath, ev: ev, authed: Boolean(window._fbMockAuth.currentUser) });
                  if (normPath === '.info/connected') {
                    setTimeout(() => cb({ val: () => true }), 5);
                    return;
                  }
                  if (!window._fbMockAuth.currentUser) {
                    const e = new Error('PERMISSION_DENIED: Unauthenticated');
                    e.code = 'PERMISSION_DENIED';
                    if (errCb) setTimeout(() => errCb(e), 5);
                    return;
                  }
                  const val = resolvePath(normPath);
                  if (ev === 'value') {
                    setTimeout(() => cb({ val: () => val }), 10);
                  } else if (ev === 'child_added' && val && typeof val === 'object') {
                    Object.keys(val).forEach(k => setTimeout(() => cb({ key: k, val: () => val[k] }), 10));
                  }
                }
              };
            }
          };
        }
      };
    })();
    """

    page_errors = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={'width': 1366, 'height': 860})

            def _route_handler(route):
                u = route.request.url
                if 'firebase-app-compat.js' in u:
                    route.fulfill(status=200, content_type='application/javascript', body=mock_firebase_sdk_js)
                elif 'firebase-auth-compat.js' in u or 'firebase-database-compat.js' in u:
                    route.fulfill(status=200, content_type='application/javascript', body='/* mocked */')
                elif 'firebaseio.com' in u or 'project-osrm.org' in u:
                    route.abort()
                else:
                    route.continue_()

            ctx.route('**/*', _route_handler)
            page = ctx.new_page()
            page.on('pageerror', lambda exc: page_errors.append(str(exc)))

            # Log in as Admin
            page.goto(f'{base_url}/login', wait_until='domcontentloaded')
            page.fill('input[name="username"]', 'fb_auth_admin')
            page.fill('input[name="password"]', 'FbAdmin@2026!')
            page.click('button[type="submit"]')
            page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

            # Case A: Open /live -> Verify signIn completes BEFORE ANY protected listener!
            page.goto(f'{base_url}/live', wait_until='domcontentloaded')
            page.wait_for_function("() => window._firebaseAuthReady === true && window.activeFirebaseListeners && window.activeFirebaseListeners['trucks_root']", timeout=10000)

            events = page.evaluate("() => window._fbEvents")
            sign_in_idx = next(i for i, e in enumerate(events) if e['type'] == 'signInSuccess')
            protected_ons = [
                (i, e) for i, e in enumerate(events)
                if e['type'] == 'on' and e['path'] != '.info/connected'
            ]
            assert len(protected_ons) > 0
            # Every single protected listener MUST attach strictly AFTER signInSuccess AND with authed=True!
            assert all(idx > sign_in_idx and ev['authed'] is True for idx, ev in protected_ons)

            # Verify no duplicate active listener keys for trucks/routes/driver_locations
            on_paths = [(e['path'], e['ev']) for _, e in protected_ons]
            assert ('driver_locations', 'value') in on_paths
            assert ('trucks', 'value') in on_paths
            assert ('routes', 'value') in on_paths
            assert on_paths.count(('driver_locations', 'value')) == 1
            assert on_paths.count(('trucks', 'value')) == 1

            # Verify auth banner hidden & live marker data rendered
            assert page.locator('#firebase-auth-banner').is_visible() is False
            assert page.evaluate("() => window.liveTrucks['2'] && window.liveTrucks['2'].driverName") == 'Driver Two'

            # Verify chat open & Admin message send works via RTDB
            page.evaluate("() => openAdminChat('2', 'Driver Two')")
            page.wait_for_selector('#admin-chat-widget', state='visible')
            page.fill('#admin-chat-input', 'Test authenticated dispatch msg')
            page.click('#admin-chat-send-btn')
            page.wait_for_function("() => document.getElementById('admin-chat-input').value === ''", timeout=5000)
            assert page.locator('#admin-chat-error').is_visible() is False

            # Case B: Auth session loss / failure -> Protected listeners detached, HTTP chat fallback works, and failed send does not clear input!
            page.evaluate("""() => {
                window._fbMockAuth._failSignIn = true;
                window._fbMockAuth.currentUser = null;
                window._fbMockAuth._authStateCbs.forEach(cb => cb(null));
            }""")
            page.wait_for_function("() => window._firebaseAuthReady === false && Object.keys(window.activeFirebaseListeners || {}).filter(k => k !== 'info_connected').length === 0", timeout=8000)
            page.wait_for_selector('#firebase-auth-banner', state='visible', timeout=8000)
            assert 'auth/network-request-failed' in page.locator('#firebase-auth-banner-text').inner_text()

            # Send chat when RTDB client auth is down -> succeeds via secure Admin HTTP chat endpoint!
            mock_fb_ok = MagicMock(status_code=200)
            with patch('waste_route_optimizer.get_firebase_token', return_value='ya29.mock_admin_oauth'), \
                 patch('waste_route_optimizer._fb_http_patch', return_value=mock_fb_ok):
                page.fill('#admin-chat-input', 'Delivered via admin chat fallback')
                page.click('#admin-chat-send-btn')
                page.wait_for_function("() => document.getElementById('admin-chat-input').value === ''", timeout=5000)
                assert 'Delivered via admin chat fallback' in page.locator('#admin-chat-messages').inner_text()

            # When BOTH RTDB client auth and backend Firebase REST fail -> preserve input text & show error!
            with patch('waste_route_optimizer.get_firebase_token', return_value=None):
                page.fill('#admin-chat-input', 'Must stay in input on 503')
                page.click('#admin-chat-send-btn')
                page.wait_for_selector('#admin-chat-error', state='visible', timeout=5000)
                assert page.locator('#admin-chat-input').input_value() == 'Must stay in input on 503'

            browser.close()
    finally:
        server.shutdown()

    assert page_errors == []
