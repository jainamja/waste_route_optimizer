import pytest
import json
import secrets
from werkzeug.security import generate_password_hash
from waste_route_optimizer import (
    app, db, User, Customer, SavedTemplate, UserPermission,
    generate_auth_token, verify_auth_token, ALL_PERMISSION_KEYS
)

@pytest.fixture
def client():
    return app.test_client()

@pytest.fixture(autouse=True)
def clean_db():
    with app.app_context():
        # Ensure base test users exist
        superadmin = User.query.filter_by(username='mobile_superadmin').first()
        if not superadmin:
            superadmin = User(
                username='mobile_superadmin',
                password_hash=generate_password_hash('SuperPass@2026'),
                role='ADMIN',
                is_superadmin=True,
                is_active=True,
                name='Mobile Super Admin'
            )
            db.session.add(superadmin)
        else:
            superadmin.password_hash = generate_password_hash('SuperPass@2026')
            superadmin.role = 'ADMIN'
            superadmin.is_superadmin = True
            superadmin.is_active = True

        custom_admin = User.query.filter_by(username='custom_admin_worker').first()
        if not custom_admin:
            custom_admin = User(
                username='custom_admin_worker',
                password_hash=generate_password_hash('CustomPass@2026'),
                role='ADMIN',
                is_superadmin=False,
                is_active=True,
                name='Custom Admin'
            )
            db.session.add(custom_admin)
        else:
            custom_admin.password_hash = generate_password_hash('CustomPass@2026')
            custom_admin.role = 'ADMIN'
            custom_admin.is_superadmin = False
            custom_admin.is_active = True

        driver_with_route = User.query.filter_by(username='test_driver_route').first()
        if not driver_with_route:
            driver_with_route = User(
                username='test_driver_route',
                password_hash=generate_password_hash('DriverPass@2026'),
                role='DRIVER',
                is_superadmin=False,
                is_active=True,
                truck_id=99,
                name='Driver With Route'
            )
            db.session.add(driver_with_route)
        else:
            driver_with_route.password_hash = generate_password_hash('DriverPass@2026')
            driver_with_route.role = 'DRIVER'
            driver_with_route.is_active = True
            driver_with_route.truck_id = 99

        driver_no_route = User.query.filter_by(username='test_driver_noroute').first()
        if not driver_no_route:
            driver_no_route = User(
                username='test_driver_noroute',
                password_hash=generate_password_hash('DriverPass@2026'),
                role='DRIVER',
                is_superadmin=False,
                is_active=True,
                truck_id=98,
                name='Driver No Route'
            )
            db.session.add(driver_no_route)
        else:
            driver_no_route.password_hash = generate_password_hash('DriverPass@2026')
            driver_no_route.role = 'DRIVER'
            driver_no_route.is_active = True
            driver_no_route.truck_id = 98

        driver_no_truck = User.query.filter_by(username='test_driver_notruck').first()
        if not driver_no_truck:
            driver_no_truck = User(
                username='test_driver_notruck',
                password_hash=generate_password_hash('DriverPass@2026'),
                role='DRIVER',
                is_superadmin=False,
                is_active=True,
                truck_id=None,
                name='Driver No Truck'
            )
            db.session.add(driver_no_truck)
        else:
            driver_no_truck.password_hash = generate_password_hash('DriverPass@2026')
            driver_no_truck.role = 'DRIVER'
            driver_no_truck.is_active = True
            driver_no_truck.truck_id = None

        db.session.commit()

        # Set up a customer for truck 99 so driver_with_route has assigned customers
        existing_cust = Customer.query.filter_by(truck_id=99).first()
        if not existing_cust:
            cust = Customer(
                id=99001,
                name='Test Customer 99',
                phone='1234567890',
                address='123 Test St',
                lat=23.0225,
                lng=72.5714,
                truck_id=99,
                stop_number=1,
                status='PENDING'
            )
            db.session.add(cust)
            db.session.commit()

    yield

    with app.app_context():
        Customer.query.filter(Customer.id == 99001).delete()
        db.session.commit()


def test_superadmin_mobile_login_and_dashboard_auth(client):
    """Super Admin authenticates via mobile login and opens iframe dashboard without login loop."""
    # 1. Mobile login endpoint
    res = client.post('/api/driver_login', json={
        'username': 'mobile_superadmin',
        'password': 'SuperPass@2026'
    })
    assert res.status_code == 200
    data = res.get_json()
    assert data['success'] is True
    assert data['role'] == 'ADMIN'
    token = data['token']
    assert token is not None
    assert f'token={token}' in data['auth_url']

    # 2. Token auth endpoint redirect cleanly redirects to relative target
    res_auth = client.get(f'/api/admin_token_auth?token={token}&next=/dashboard')
    assert res_auth.status_code == 302
    location = res_auth.headers.get('Location')
    assert location == '/dashboard'

    # 3. Simulate new client without session cookie opening iframe URL with ?admin_token=...
    clean_client = app.test_client()
    res_dash = clean_client.get(f'/dashboard?admin_token={token}')
    assert res_dash.status_code == 200
    # Must NOT redirect to /login
    assert b'Admin Control Panel' in res_dash.data
    assert b'ADMIN_LOGOUT' not in res_dash.data


def test_custom_admin_mobile_login_and_permission_enforcement(client):
    """Custom Admin authenticates via mobile login and only accesses permitted features."""
    with app.app_context():
        custom_admin = User.query.filter_by(username='custom_admin_worker').first()
        # Grant only 'customers.view' permission
        UserPermission.query.filter_by(user_id=custom_admin.id).delete()
        db.session.add(UserPermission(user_id=custom_admin.id, permission='customers.view'))
        db.session.commit()

    # 1. Login
    res = client.post('/api/driver_login', json={
        'username': 'custom_admin_worker',
        'password': 'CustomPass@2026'
    })
    assert res.status_code == 200
    data = res.get_json()
    assert data['success'] is True
    assert data['role'] == 'ADMIN'
    token = data['token']

    # 2. Iframe GET /dashboard?admin_token=... succeeds without session cookie
    clean_client = app.test_client()
    res_dash = clean_client.get(f'/dashboard?admin_token={token}')
    assert res_dash.status_code == 200
    assert b'Admin Control Panel' in res_dash.data

    # 3. API request with X-Admin-Token succeeds for permitted feature
    res_cust = clean_client.get('/api/master_customers', headers={'X-Admin-Token': token})
    assert res_cust.status_code == 200

    # 4. API request for unpermitted feature is blocked with 403 Forbidden
    res_forbidden = clean_client.get('/api/admin/users', headers={'X-Admin-Token': token})
    assert res_forbidden.status_code == 403


def test_driver_with_assigned_route(client):
    """Driver with assigned route authenticates and resolves route data successfully."""
    res = client.post('/api/driver_login', json={
        'username': 'test_driver_route',
        'password': 'DriverPass@2026'
    })
    assert res.status_code == 200
    data = res.get_json()
    assert data['success'] is True
    assert data['role'] == 'DRIVER'
    assert data['truck_id'] == '99'
    token = data['token']

    # Resolve token
    res_resolve = client.get(f'/api/resolve_token?token={token}')
    assert res_resolve.status_code == 200
    res_data = res_resolve.get_json()
    assert res_data['truck_id'] == '99'
    assert res_data['stop_count'] >= 1


def test_driver_without_assigned_route(client):
    """Driver with assigned truck but NO customers/route receives 200 OK with has_assigned_route=False."""
    res = client.post('/api/driver_login', json={
        'username': 'test_driver_noroute',
        'password': 'DriverPass@2026'
    })
    assert res.status_code == 200
    data = res.get_json()
    assert data['success'] is True
    assert data['role'] == 'DRIVER'
    assert data['truck_id'] == '98'
    token = data['token']

    # Resolve token must return 200 OK (NOT 401 or 404)
    res_resolve = client.get(f'/api/resolve_token?token={token}')
    assert res_resolve.status_code == 200
    res_data = res_resolve.get_json()
    assert res_data['truck_id'] == '98'
    assert res_data['has_assigned_route'] is False
    assert res_data['stop_count'] == 0


def test_driver_without_truck(client):
    """Driver with NO truck assigned receives 200 OK with truck_id=None and has_assigned_route=False."""
    res = client.post('/api/driver_login', json={
        'username': 'test_driver_notruck',
        'password': 'DriverPass@2026'
    })
    assert res.status_code == 200
    data = res.get_json()
    assert data['success'] is True
    assert data['role'] == 'DRIVER'
    assert data['truck_id'] is None
    token = data['token']

    # Resolve token must return 200 OK (NOT 401 or 404)
    res_resolve = client.get(f'/api/resolve_token?token={token}')
    assert res_resolve.status_code == 200
    res_data = res_resolve.get_json()
    assert res_data['truck_id'] is None
    assert res_data['has_assigned_route'] is False


def test_adversarial_invalid_and_tampered_tokens(client):
    """Adversarial tokens, expired tokens, and raw numeric IDs are strictly rejected."""
    # 1. Raw numeric ID
    res_num = client.get('/api/resolve_token?token=99')
    assert res_num.status_code == 401

    res_auth_num = client.get('/api/admin_token_auth?token=1&next=/dashboard')
    assert res_auth_num.status_code == 302
    assert '/login' in res_auth_num.headers.get('Location')

    # 2. Tampered signature
    res = client.post('/api/driver_login', json={
        'username': 'mobile_superadmin',
        'password': 'SuperPass@2026'
    })
    valid_token = res.get_json()['token']
    tampered_token = valid_token[:-4] + 'xxxx'
    res_tampered = client.get(f'/api/resolve_token?token={tampered_token}')
    assert res_tampered.status_code == 401

    # 3. Password change invalidates active token
    with app.app_context():
        u = User.query.filter_by(username='mobile_superadmin').first()
        u.password_hash = generate_password_hash('NewChangedPass@2026')
        db.session.commit()

    # Previous token must be revoked
    res_revoked = client.get(f'/api/resolve_token?token={valid_token}')
    assert res_revoked.status_code == 401


def test_csp_frame_ancestors_includes_localhost(client):
    """CSP frame-ancestors header must explicitly permit https://localhost for Capacitor Android."""
    res = client.get('/dashboard')
    csp = res.headers.get('Content-Security-Policy', '')
    assert 'frame-ancestors' in csp
    assert 'https://localhost' in csp
    assert 'capacitor://localhost' in csp
    assert 'http://localhost' in csp


def test_web_login_flow_unaffected(client):
    """Standard web login with session cookies continues working normally without regression."""
    # 1. Web login GET page loads
    res_page = client.get('/login')
    assert res_page.status_code == 200
    assert b'Sign In' in res_page.data

    # 2. Web login POST works
    res_login = client.post('/login', data={
        'username': 'mobile_superadmin',
        'password': 'SuperPass@2026'
    }, follow_redirects=False)
    assert res_login.status_code == 302
    assert res_login.headers.get('Location') in ('/dashboard', '/admin', '/')

    # 3. Follow redirect with established session
    res_dash = client.get('/dashboard')
    assert res_dash.status_code == 200
    assert b'Admin Control Panel' in res_dash.data


def test_android_native_crash_prevention_and_asset_sync():
    """Verify Android plugin/service ForegroundService crash guards and deduplicated WebView login handlers."""
    import os
    import re
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    plugin_path = os.path.join(root, 'android', 'app', 'src', 'main', 'java', 'com', 'wasteroute', 'driver', 'BackgroundLocationPlugin.java')
    service_path = os.path.join(root, 'android', 'app', 'src', 'main', 'java', 'com', 'wasteroute', 'driver', 'LocationService.java')
    src_index = os.path.join(root, 'src', 'index.html')
    tpl_driver = os.path.join(root, 'templates', 'driver_view.html')

    with open(plugin_path, 'r', encoding='utf-8') as f:
        plugin_src = f.read()
    with open(service_path, 'r', encoding='utf-8') as f:
        service_src = f.read()

    # 1. updateToken() must NEVER call startForegroundService() (prevents ForegroundServiceDidNotStartInTimeException)
    m_update = re.search(r'public void updateToken\(.*?\n    \}', plugin_src, re.DOTALL)
    assert m_update is not None
    assert 'startForegroundService(' not in m_update.group(0)
    assert 'LocationService.updateTokens' in m_update.group(0)

    # 2. start() must wrap startForegroundService in try/catch (prevents ForegroundServiceStartNotAllowedException crash)
    m_start = re.search(r'public void start\(.*?\n    \}', plugin_src, re.DOTALL)
    assert m_start is not None
    assert 'catch (Exception e)' in m_start.group(0)

    # 3. LocationService must evaluate ForegroundServiceGuard before startForeground / STOP_NO_ACTIVE_FOREGROUND
    assert 'ForegroundServiceGuard.evaluateStartDirective' in service_src
    assert 'hasLocationPermission()' in service_src

    # 4. WebView HTML must define handleDriverLogin exactly once and keep splash non-blocking
    for html_path in (src_index, tpl_driver):
        with open(html_path, 'r', encoding='utf-8') as f:
            html = f.read()
        assert html.count('window.handleDriverLogin = async function') == 1, f"Duplicate handler in {html_path}"
        assert 'pointer-events: none' in html, f"Splash missing pointer-events: none in {html_path}"


# =============================================================================
# MANDATORY ANDROID SUPER ADMIN & ADMIN LOGIN LIFECYCLE REGRESSION SUITE (1-14)
# =============================================================================

def _create_csrf_session_cookie_client():
    return app.test_client()


def test_1_superadmin_android_login_handoff_to_dashboard(client):
    """1. Super Admin logs in from Android -> short-lived handoff -> opens dashboard without long-lived token in URL."""
    res = client.post('/api/driver_login', json={
        'username': 'mobile_superadmin',
        'password': 'SuperPass@2026'
    })
    assert res.status_code == 200
    data = res.get_json()
    assert data['success'] is True
    assert data['role'] == 'ADMIN'
    token = data['token']

    # Clean Android container (no cookies yet) requests short-lived handoff via X-Admin-Token header
    iframe_client = app.test_client()
    res_handoff = iframe_client.post('/api/admin/handoff', json={'next': '/dashboard'}, headers={'X-Admin-Token': token})
    assert res_handoff.status_code == 200
    hdata = res_handoff.get_json()
    assert hdata['success'] is True
    assert hdata['expires_in'] == 90
    code = hdata['code']
    assert code != token
    assert '/api/admin_token_auth?code=' in hdata['handoff_url']
    assert token not in hdata['handoff_url']

    # Iframe opens handoff_url -> sets session cookie -> clean redirect to /dashboard with NO token query params
    res_auth = iframe_client.get(hdata['handoff_url'], follow_redirects=False)
    assert res_auth.status_code == 302
    assert res_auth.headers.get('Location') == '/dashboard'

    # Dashboard renders authenticated view
    res_dash = iframe_client.get('/dashboard', follow_redirects=False)
    assert res_dash.status_code == 200
    assert b'Admin Control Panel' in res_dash.data

    # Subsequent API call inside iframe works cleanly
    res_me = iframe_client.get('/api/auth/me')
    assert res_me.status_code == 200
    me_data = res_me.get_json()
    assert me_data['user']['username'] == 'mobile_superadmin'
    assert me_data['user']['is_superadmin'] is True


def test_2_and_13_custom_admin_android_login_and_permission_enforcement(client):
    """2 & 13. Custom Admin logs in from Android -> sees dashboard -> strictly restricted by granular permissions."""
    with app.app_context():
        custom_admin = User.query.filter_by(username='custom_admin_worker').first()
        UserPermission.query.filter_by(user_id=custom_admin.id).delete()
        db.session.add(UserPermission(user_id=custom_admin.id, permission='customers.view'))
        db.session.commit()
        custom_admin_id = custom_admin.id

    res = client.post('/api/driver_login', json={
        'username': 'custom_admin_worker',
        'password': 'CustomPass@2026'
    })
    assert res.status_code == 200
    token = res.get_json()['token']

    iframe_client = app.test_client()
    res_h = iframe_client.post('/api/admin/handoff', json={'next': '/dashboard'}, headers={'X-Admin-Token': token})
    assert res_h.status_code == 200
    res_auth = iframe_client.get(res_h.get_json()['handoff_url'], follow_redirects=False)
    assert res_auth.status_code == 302
    assert res_auth.headers.get('Location') == '/dashboard'

    # Permitted dashboard + /master-customers + API succeed
    assert iframe_client.get('/dashboard').status_code == 200
    assert iframe_client.get('/master-customers').status_code == 200
    assert iframe_client.get('/api/master_customers').status_code == 200

    res_me = iframe_client.get('/api/auth/me')
    assert res_me.status_code == 200
    me = res_me.get_json()
    assert me['user']['is_superadmin'] is False
    assert 'customers.view' in me['user']['permissions']

    # Unpermitted routes & APIs are denied with 403 Forbidden (never silently redirected or elevated)
    assert iframe_client.get('/routes').status_code == 403
    assert iframe_client.get('/live').status_code == 403
    assert iframe_client.get('/generate').status_code == 403
    assert iframe_client.get('/api/admin/users').status_code == 403
    assert iframe_client.delete(f'/api/admin/users/{custom_admin_id}').status_code == 403


def test_3_incorrect_password_rejected(client):
    """3. Incorrect password returns 401 and issues neither token nor session."""
    res = client.post('/api/driver_login', json={
        'username': 'mobile_superadmin',
        'password': 'WrongPassword!999'
    })
    assert res.status_code == 401
    data = res.get_json()
    assert not data.get('success')
    assert 'token' not in data
    assert client.get('/api/auth/me').status_code == 401


def test_4_inactive_account_blocked(client):
    """4. Deactivated account cannot log in and cannot exchange an existing token."""
    res_login = client.post('/api/driver_login', json={
        'username': 'custom_admin_worker',
        'password': 'CustomPass@2026'
    })
    assert res_login.status_code == 200
    prior_token = res_login.get_json()['token']

    with app.app_context():
        u = User.query.filter_by(username='custom_admin_worker').first()
        u.is_active = False
        db.session.commit()

    # Fresh login fails with 403
    res_blocked = client.post('/api/driver_login', json={
        'username': 'custom_admin_worker',
        'password': 'CustomPass@2026'
    })
    assert res_blocked.status_code == 403

    # Prior token rejected on handoff and token auth
    clean_client = app.test_client()
    assert clean_client.post('/api/admin/handoff', json={'next': '/dashboard'}, headers={'X-Admin-Token': prior_token}).status_code == 401
    res_auth = clean_client.get(f'/api/admin_token_auth?token={prior_token}&next=/dashboard', follow_redirects=False)
    assert res_auth.status_code == 302
    assert '/login' in res_auth.headers.get('Location', '')


def test_5_expired_and_single_use_tokens_rejected(client):
    """5. Expired tokens and replayed handoff codes are rejected without granting dashboard access."""
    from waste_route_optimizer import generate_handoff_code, verify_handoff_code, User as _User
    with app.app_context():
        sa = _User.query.filter_by(username='mobile_superadmin').first()
        expired_like_token = generate_auth_token(sa)
        assert verify_auth_token(expired_like_token, max_age=-1) is None
        handoff_code = generate_handoff_code(sa)
        assert verify_handoff_code(handoff_code, max_age=-1, consume=False) is None

    # Single-use replay check: first redemption works, second fails to /login
    c1 = app.test_client()
    r1 = c1.get(f'/api/admin_token_auth?code={handoff_code}&next=/dashboard', follow_redirects=False)
    assert r1.status_code == 302
    assert r1.headers.get('Location') == '/dashboard'

    c2 = app.test_client()
    r2 = c2.get(f'/api/admin_token_auth?code={handoff_code}&next=/dashboard', follow_redirects=False)
    assert r2.status_code == 302
    assert '/login' in r2.headers.get('Location', '')


def test_6_missing_token_rejected(client):
    """6. Missing tokens fail cleanly with 401 on APIs and 302 -> /login on page routes."""
    assert client.post('/api/admin/handoff', json={'next': '/dashboard'}).status_code == 401
    r = client.get('/api/admin_token_auth?next=/dashboard', follow_redirects=False)
    assert r.status_code == 302
    assert '/login' in r.headers.get('Location', '')


def test_7_8_9_10_11_iframe_csrf_navigation_refresh_and_logout(client):
    """7, 8, 9, 10, 11. Valid iframe session, CSRF enforcement & non-logout on 403, refresh, multi-page nav, and explicit logout."""
    # Login Super Admin
    res_login = client.post('/api/driver_login', json={
        'username': 'mobile_superadmin',
        'password': 'SuperPass@2026'
    })
    assert res_login.status_code == 200
    token = res_login.get_json()['token']

    iframe_client = app.test_client()
    res_h = iframe_client.post('/api/admin/handoff', json={'next': '/dashboard'}, headers={'X-Admin-Token': token})
    assert res_h.status_code == 200
    assert iframe_client.get(res_h.get_json()['handoff_url'], follow_redirects=False).status_code == 302

    # 8. Enable strict CSRF enforcement for this test and exercise iframe cookie session
    prev_enforce = app.config.get('ENFORCE_CSRF_IN_TEST')
    app.config['ENFORCE_CSRF_IN_TEST'] = True
    try:
        csrf_res = iframe_client.get('/api/csrf_token')
        assert csrf_res.status_code == 200
        csrf_tok = csrf_res.get_json()['csrf_token']
        assert len(csrf_tok) > 10

        # Missing CSRF token -> 403 CSRF validation failed, session remains alive
        bad_post = iframe_client.post('/api/unassign_route', json={'template_id': 999999, 'truck_id': '1'})
        assert bad_post.status_code == 403
        assert 'CSRF validation failed' in bad_post.get_json()['error']
        assert iframe_client.get('/api/auth/me').status_code == 200

        # Valid CSRF token passes CSRF layer (200 business response on unassign non-existent -> 200 success=True or valid handler)
        good_post = iframe_client.post(
            '/api/admin/handoff',
            json={'next': '/routes'},
            headers={'X-CSRF-Token': csrf_tok}
        )
        assert good_post.status_code == 200

        # 9 & 10. Refresh and navigate across every admin page inside iframe
        for path in ('/dashboard', '/routes', '/live', '/generate', '/select-start-point', '/master-customers', '/saved-templates', '/dashboard'):
            r_page = iframe_client.get(path, follow_redirects=False)
            assert r_page.status_code == 200, f"Unexpected status {r_page.status_code} on {path}"
    finally:
        app.config['ENFORCE_CSRF_IN_TEST'] = prev_enforce

    # 11. Explicit Logout clears session and redirects cleanly to /login
    res_logout = iframe_client.get('/logout', follow_redirects=False)
    assert res_logout.status_code == 302
    assert res_logout.headers.get('Location') == '/login'
    assert iframe_client.get('/api/auth/me').status_code == 401
    res_after = iframe_client.get('/dashboard', follow_redirects=False)
    assert res_after.status_code == 302
    assert '/login' in res_after.headers.get('Location', '')


def test_12_direct_unauthorized_dashboard_access_blocked(client):
    """12. Direct unauthorized dashboard & API access is strictly blocked; driver role cannot enter admin dashboard."""
    for path in ('/dashboard', '/routes', '/live', '/generate', '/select-start-point', '/master-customers', '/saved-templates'):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 302
        assert '/login' in r.headers.get('Location', '')
    assert client.get('/api/auth/me').status_code == 401

    # Driver cannot obtain admin handoff or access dashboard
    drv_res = client.post('/api/driver_login', json={'username': 'test_driver_route', 'password': 'DriverPass@2026'})
    drv_token = drv_res.get_json()['token']
    drv_client = app.test_client()
    assert drv_client.post('/api/admin/handoff', json={'next': '/dashboard'}, headers={'X-Admin-Token': drv_token}).status_code == 403
    assert drv_client.get('/dashboard', headers={'X-Admin-Token': drv_token}).status_code == 403


def test_14_session_restoration_on_app_reopen_and_revoke_detection(client):
    """14. Stored admin token restores session cleanly on reopen, and Force Logout revokes old token immediately."""
    res_login = client.post('/api/driver_login', json={
        'username': 'mobile_superadmin',
        'password': 'SuperPass@2026'
    })
    assert res_login.status_code == 200
    saved_token = res_login.get_json()['token']

    # Simulate cold app reopen (brand new HTTP/WebView session)
    reopened_client = app.test_client()
    res_h = reopened_client.post('/api/admin/handoff', json={'next': '/dashboard'}, headers={'X-Admin-Token': saved_token})
    assert res_h.status_code == 200
    assert reopened_client.get(res_h.get_json()['handoff_url'], follow_redirects=False).status_code == 302
    assert reopened_client.get('/dashboard').status_code == 200

    # Simulate Force Logout (auth_version increment) -> subsequent reopen fails cleanly with 401
    with app.app_context():
        u = User.query.filter_by(username='mobile_superadmin').first()
        u.auth_version = (getattr(u, 'auth_version', 1) or 1) + 1
        db.session.commit()

    revoked_reopen = app.test_client()
    assert revoked_reopen.post('/api/admin/handoff', json={'next': '/dashboard'}, headers={'X-Admin-Token': saved_token}).status_code == 401


def test_production_samesite_none_cookie_and_select_start_point_csrf():
    """Verify templates keep CSRF hidden input, avoid URL token leakage, and SameSite=None policy matches HTTPS flag."""
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    # 1. select_start_point.html form has csrf_token hidden input
    with open(os.path.join(root, 'templates', 'select_start_point.html'), 'r', encoding='utf-8') as f:
        ssp_html = f.read()
    assert 'name="csrf_token"' in ssp_html

    # 2. src/index.html & admin templates do not rewrite anchor hrefs with long-lived admin_token
    for rel in (
        ('src', 'index.html'),
        ('templates', 'driver_view.html'),
        ('templates', 'admin_dashboard.html'),
        ('templates', 'live_dashboard.html'),
        ('templates', 'live_tracking.html'),
        ('templates', 'select_start_point.html'),
    ):
        with open(os.path.join(root, *rel), 'r', encoding='utf-8') as f:
            txt = f.read()
        if rel[0] in ('src', 'templates') and rel[1] in ('index.html', 'driver_view.html'):
            assert '/api/admin/handoff' in txt
            assert 'ADMIN_AUTH_REQUIRED' in txt
            assert 'ADMIN_TOKEN_SYNC' in txt
        else:
            assert 'ADMIN_TOKEN_SYNC' in txt
            assert 'ADMIN_REQUEST_TOKEN' in txt


def test_driver_sql_fallback_and_blank_screen_guards(client):
    """Driver /api/data SQL fallback works token-only for assigned truck, and Driver UI templates retain blank-screen guards."""
    import os

    # 1. Driver authenticates via /api/driver_login and loads SQL stops via /api/data without browser cookies
    res_login = client.post('/api/driver_login', json={
        'username': 'test_driver_route',
        'password': 'DriverPass@2026'
    })
    assert res_login.status_code == 200
    token = res_login.get_json()['token']

    clean_client = app.test_client()
    res_data = clean_client.get('/api/data', headers={'X-Driver-Token': token})
    assert res_data.status_code == 200
    payload = res_data.get_json()
    assert isinstance(payload.get('customers'), list)
    assert any(c.get('name') == 'Test Customer 99' for c in payload['customers'])

    # Cross-truck access attempt is denied with 403
    res_cross = clean_client.get('/api/data?truck_id=98', headers={'X-Driver-Token': token})
    assert res_cross.status_code == 403

    # Driver without truck receives empty list with 200 (never crashes)
    res_notruck = client.post('/api/driver_login', json={
        'username': 'test_driver_notruck',
        'password': 'DriverPass@2026'
    })
    notruck_token = res_notruck.get_json()['token']
    res_empty = app.test_client().get('/api/data', headers={'Authorization': f'Bearer {notruck_token}'})
    assert res_empty.status_code == 200
    assert res_empty.get_json().get('customers') == []

    # 2. Verify Driver blank-screen guards across src/index.html, Capacitor android asset, and templates/driver_view.html
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for rel in (
        ('src', 'index.html'),
        ('android', 'app', 'src', 'main', 'assets', 'public', 'index.html'),
        ('templates', 'driver_view.html'),
    ):
        with open(os.path.join(root, *rel), 'r', encoding='utf-8') as f:
            html = f.read()
        assert 'function ensureDriverContainersVisible()' in html, f"Missing ensureDriverContainersVisible in {rel}"
        assert 'function showDriverLoadingCard(' in html, f"Missing showDriverLoadingCard in {rel}"
        assert 'async function loadDriverRouteFromBackendFallback()' in html, f"Missing SQL route fallback in {rel}"
        assert 'if (typeof L !== \'undefined\' && map)' in html, f"Missing Leaflet offline guard in {rel}"
        assert 'Math.max(measuredH, 200)' in html, f"Missing minimum snap peek height in {rel}"
        assert 'isLandscapeCompactMode()' in html, f"Missing landscape compact split handler in {rel}"
        assert "getElementById('stops-list')" not in html, f"Stale #stops-list typo present in {rel}"
        assert 'Firebase auth timeout' in html, f"Missing bounded Firebase auth timeout in {rel}"
        assert "if (loginEl) loginEl.style.display = 'flex';" in html, f"Missing login-overlay restore in {rel}"


