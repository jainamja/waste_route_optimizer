import json
import re
import pytest

from waste_route_optimizer import (
    DEFAULT_TRUSTED_CORS_ORIGINS,
    MasterCustomer,
    User,
    UserPermission,
    app,
    db,
    resolve_cors_allowed_origins,
)


TRUSTED_ORIGINS = [
    'https://waste-route-optimizer-190z.onrender.com',
    'capacitor://localhost',
    'https://localhost',
    'http://localhost',
]

ENDPOINTS = [
    '/login',
    '/api/master_customers',
    '/api/driver/routes',
    '/api/data',
    '/api/admin/users',
]


@pytest.fixture
def cors_env():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False
    with app.app_context():
        db.create_all()
        User.query.filter(User.username.in_(['cors_adm', 'cors_lim', 'cors_drv'])).delete(synchronize_session=False)
        MasterCustomer.query.filter(MasterCustomer.name == 'CORS Probe Cust').delete(synchronize_session=False)
        db.session.commit()

        adm = User(username='cors_adm', name='CORS Admin', role='ADMIN', is_active=True, is_superadmin=True)
        adm.set_password('CorsAdm!1')
        lim = User(username='cors_lim', name='CORS Limited', role='ADMIN', is_active=True, is_superadmin=False)
        lim.set_password('CorsLim!1')
        drv = User(username='cors_drv', name='CORS Driver', role='DRIVER', is_active=True, truck_id=88)
        drv.set_password('CorsDrv!1')
        db.session.add_all([adm, lim, drv])
        db.session.flush()
        db.session.add(UserPermission(user_id=lim.id, permission='customers.view'))
        db.session.commit()

        ids = {'adm_id': adm.id, 'lim_id': lim.id, 'drv_id': drv.id}

    yield ids

    with app.app_context():
        User.query.filter(User.username.in_(['cors_adm', 'cors_lim', 'cors_drv'])).delete(synchronize_session=False)
        MasterCustomer.query.filter(MasterCustomer.name == 'CORS Probe Cust').delete(synchronize_session=False)
        db.session.commit()


def test_untrusted_origin_rejected_on_get_and_options(cors_env):
    client = app.test_client()
    untrusted_origins = [
        'https://evil-attacker.example',
        'https://waste-route-optimizer-190z.onrender.com.evil.example',
        'https://localhost.evil.example',
        'http://127.0.0.1:5000',  # disabled by default unless explicitly enabled
    ]
    for origin in untrusted_origins:
        for ep in ENDPOINTS:
            g = client.get(ep, headers={'Origin': origin})
            assert g.headers.get('Access-Control-Allow-Origin') is None, f'GET {ep} reflected {origin}'
            assert g.headers.get('Access-Control-Allow-Credentials') is None

            o = client.open(
                ep,
                method='OPTIONS',
                headers={
                    'Origin': origin,
                    'Access-Control-Request-Method': 'POST',
                    'Access-Control-Request-Headers': 'Authorization, Content-Type, X-CSRF-Token',
                },
            )
            assert o.headers.get('Access-Control-Allow-Origin') is None, f'OPTIONS {ep} reflected {origin}'
            assert o.headers.get('Access-Control-Allow-Credentials') is None


def test_trusted_origins_accepted_without_credentials(cors_env):
    client = app.test_client()
    for origin in TRUSTED_ORIGINS:
        for ep in ENDPOINTS:
            g = client.get(ep, headers={'Origin': origin})
            assert g.headers.get('Access-Control-Allow-Origin') == origin
            assert g.headers.get('Access-Control-Allow-Credentials') is None

            o = client.open(
                ep,
                method='OPTIONS',
                headers={
                    'Origin': origin,
                    'Access-Control-Request-Method': 'POST',
                    'Access-Control-Request-Headers': 'Authorization, Content-Type, X-CSRF-Token',
                },
            )
            assert o.headers.get('Access-Control-Allow-Origin') == origin
            assert o.headers.get('Access-Control-Allow-Credentials') is None
            allow_hdrs = o.headers.get('Access-Control-Allow-Headers', '')
            for req_h in ('Authorization', 'Content-Type', 'X-CSRF-Token'):
                assert req_h in allow_hdrs


def test_auth_rbac_and_csrf_preserved_with_cors_restrictions(cors_env):
    client = app.test_client()

    # Unauthenticated protected APIs still return 401 even with trusted Origin
    for ep in ('/api/master_customers', '/api/driver/routes', '/api/data', '/api/admin/users'):
        r = client.get(ep, headers={'Origin': 'https://waste-route-optimizer-190z.onrender.com'})
        assert r.status_code == 401

    # Limited Admin & Driver RBAC still enforced
    with client.session_transaction() as s:
        s['user_id'] = cors_env['lim_id']
        s['username'] = 'cors_lim'
        s['role'] = 'ADMIN'
    assert client.get('/api/admin/users', headers={'Origin': 'https://localhost'}).status_code == 403

    with client.session_transaction() as s:
        s['user_id'] = cors_env['drv_id']
        s['username'] = 'cors_drv'
        s['role'] = 'DRIVER'
    assert client.get('/api/master_customers', headers={'Origin': 'capacitor://localhost'}).status_code == 403

    # Authenticated Super Admin + CSRF enforcement verified
    with client.session_transaction() as s:
        s['user_id'] = cors_env['adm_id']
        s['username'] = 'cors_adm'
        s['role'] = 'ADMIN'
        s['csrf_token'] = 'cors-test-csrf-token-123456'

    assert client.get('/api/master_customers', headers={'Origin': 'https://waste-route-optimizer-190z.onrender.com'}).status_code == 200

    prev_csrf = app.config.get('ENFORCE_CSRF_IN_TEST')
    app.config['ENFORCE_CSRF_IN_TEST'] = True
    try:
        # Missing CSRF token rejected (403) even from trusted origin
        r_no_csrf = client.post(
            '/api/master_customers',
            headers={'Origin': 'https://waste-route-optimizer-190z.onrender.com'},
            json={'name': 'CORS Probe Cust'},
        )
        assert r_no_csrf.status_code == 403

        # Valid CSRF token accepted (validation/business logic runs; create succeeds)
        r_ok_csrf = client.post(
            '/api/master_customers',
            headers={
                'Origin': 'https://waste-route-optimizer-190z.onrender.com',
                'X-CSRF-Token': 'cors-test-csrf-token-123456',
            },
            json={
                'name': 'CORS Probe Cust',
                'address': '100 CORS St',
                'phone': '9812345678',
                'google_maps_url': 'https://www.google.com/maps?q=23.0225,72.5714',
            },
        )
        assert r_ok_csrf.status_code == 201
    finally:
        app.config['ENFORCE_CSRF_IN_TEST'] = prev_csrf


def test_cors_configuration_validation_helpers():
    # Empty env -> exact 4 defaults, no localhost regex
    base = resolve_cors_allowed_origins({})
    assert base == list(DEFAULT_TRUSTED_CORS_ORIGINS)
    assert not any(isinstance(x, re.Pattern) for x in base)

    # Wildcard and invalid entries rejected; valid extra normalized & included
    configured = resolve_cors_allowed_origins({
        'CORS_ALLOWED_ORIGINS': '*, https://*.evil.com, not-a-url, ftp://bad.example, https://Admin.Example.COM:8443 , https://evil.com/path?a=1',
    })
    assert '*' not in configured
    assert 'https://admin.example.com:8443' in configured
    assert not any('evil' in str(x) for x in configured)
    assert not any('bad.example' in str(x) for x in configured)

    # Localhost dev mode only enabled when explicitly requested
    dev_enabled = resolve_cors_allowed_origins({'CORS_ALLOW_LOCALHOST_DEV': 'true'})
    patterns = [x for x in dev_enabled if isinstance(x, re.Pattern)]
    assert len(patterns) == 1
    assert patterns[0].match('http://127.0.0.1:5000')
    assert patterns[0].match('http://localhost:3000')
    assert not patterns[0].match('https://localhost.evil.com')


def test_security_headers_preserved_with_cors(cors_env):
    client = app.test_client()
    r = client.get(
        '/login',
        headers={'Origin': 'https://evil-attacker.example', 'X-Forwarded-Proto': 'https'},
    )
    assert r.status_code == 200
    assert r.headers.get('Access-Control-Allow-Origin') is None
    assert r.headers.get('X-Frame-Options') == 'SAMEORIGIN'
    assert r.headers.get('X-Content-Type-Options') == 'nosniff'
    assert r.headers.get('Referrer-Policy') == 'strict-origin-when-cross-origin'
    assert r.headers.get('Strict-Transport-Security') == 'max-age=31536000; includeSubDomains'
    csp = r.headers.get('Content-Security-Policy', '')
    assert "object-src 'none'" in csp
    assert "base-uri 'self'" in csp
    assert "frame-ancestors 'self' https://localhost capacitor://localhost http://localhost https://waste-route-optimizer-190z.onrender.com;" in csp
