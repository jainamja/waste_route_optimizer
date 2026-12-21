import pytest

from waste_route_optimizer import User, app, db


@pytest.fixture
def hdr_env():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False
    with app.app_context():
        db.create_all()
        User.query.filter(User.username == 'hdr_adm').delete(synchronize_session=False)
        db.session.commit()

        adm = User(username='hdr_adm', name='Header Admin', role='ADMIN', is_active=True, is_superadmin=True)
        adm.set_password('HdrAdm!1')
        db.session.add(adm)
        db.session.commit()
        adm_id = adm.id

    yield adm_id

    with app.app_context():
        User.query.filter(User.username == 'hdr_adm').delete(synchronize_session=False)
        db.session.commit()


def _assert_core_security_headers(resp, expect_hsts=False):
    assert resp.headers.get('X-Frame-Options') == 'SAMEORIGIN'
    assert resp.headers.get('X-Content-Type-Options') == 'nosniff'
    assert resp.headers.get('Referrer-Policy') == 'strict-origin-when-cross-origin'
    csp = resp.headers.get('Content-Security-Policy', '')
    assert "object-src 'none'" in csp
    assert "base-uri 'self'" in csp
    assert "frame-ancestors 'self' https://localhost capacitor://localhost http://localhost https://waste-route-optimizer-190z.onrender.com;" in csp
    if expect_hsts:
        assert resp.headers.get('Strict-Transport-Security') == 'max-age=31536000; includeSubDomains'


def test_login_page_includes_x_frame_options_and_existing_headers(hdr_env):
    client = app.test_client()
    resp = client.get('/login', headers={'X-Forwarded-Proto': 'https'})
    assert resp.status_code == 200
    _assert_core_security_headers(resp, expect_hsts=True)


def test_authenticated_responses_include_x_frame_options(hdr_env):
    client = app.test_client()
    with client.session_transaction() as s:
        s['user_id'] = hdr_env
        s['username'] = 'hdr_adm'
        s['role'] = 'ADMIN'

    for path in ('/admin', '/api/master_customers'):
        resp = client.get(path, headers={'X-Forwarded-Proto': 'https'})
        assert resp.status_code == 200
        _assert_core_security_headers(resp, expect_hsts=True)


def test_error_responses_include_x_frame_options(hdr_env):
    client = app.test_client()
    r401 = client.get('/api/master_customers', headers={'X-Forwarded-Proto': 'https'})
    assert r401.status_code == 401
    _assert_core_security_headers(r401, expect_hsts=True)

    r404 = client.get('/api/nonexistent_header_probe_xyz', headers={'X-Forwarded-Proto': 'https'})
    assert r404.status_code == 404
    _assert_core_security_headers(r404, expect_hsts=True)
