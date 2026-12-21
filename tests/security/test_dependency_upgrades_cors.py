import importlib.metadata as md

from waste_route_optimizer import User, app, db, generate_auth_token


def test_upgraded_package_versions_exact():
    assert md.version('Werkzeug') == '3.1.9'
    assert md.version('urllib3') == '2.8.1'
    assert md.version('Flask-Cors') == '6.0.5'
    assert md.version('ortools') == '9.15.6755'


def test_flask_cors_6_preflight_get_post_auth_and_csrf():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False
    with app.app_context():
        db.create_all()
        User.query.filter_by(username='cors_admin').delete()
        db.session.commit()
        adm = User(username='cors_admin', name='CORS Admin', role='ADMIN', is_active=True, is_superadmin=True)
        adm.set_password('CorsAdmin!1')
        db.session.add(adm)
        db.session.commit()
        tok = generate_auth_token(adm)
        adm_id = adm.id

    try:
        c = app.test_client()
        anon = app.test_client()
        for origin in (
            'https://localhost',
            'capacitor://localhost',
            'https://waste-route-optimizer-190z.onrender.com',
        ):
            # OPTIONS preflight
            r_opt = c.options(
                '/api/master_customers',
                headers={
                    'Origin': origin,
                    'Access-Control-Request-Method': 'POST',
                    'Access-Control-Request-Headers': 'Authorization, Content-Type, X-CSRF-Token',
                },
            )
            assert r_opt.status_code in (200, 204)
            assert r_opt.headers.get('Access-Control-Allow-Origin') in ('*', origin)
            allow_hdrs = (r_opt.headers.get('Access-Control-Allow-Headers') or '').lower()
            assert 'authorization' in allow_hdrs
            assert 'x-csrf-token' in allow_hdrs

            # GET with Origin + Bearer token
            r_get = c.get(
                '/api/master_customers',
                headers={'Origin': origin, 'Authorization': f'Bearer {tok}'},
            )
            assert r_get.status_code == 200
            assert r_get.headers.get('Access-Control-Allow-Origin') in ('*', origin)

            # Unauthenticated GET with Origin remains blocked (401)
            r_unauth = anon.get('/api/master_customers', headers={'Origin': origin})
            assert r_unauth.status_code == 401

        # POST with session + CSRF enforced still requires X-CSRF-Token
        with c.session_transaction() as s:
            s['user_id'] = adm_id
            s['username'] = 'cors_admin'
            s['role'] = 'ADMIN'
            s['csrf_token'] = 'cors-csrf-tok'

        prev_csrf = app.config.get('ENFORCE_CSRF_IN_TEST')
        app.config['ENFORCE_CSRF_IN_TEST'] = True
        try:
            r_no_csrf = c.post(
                '/api/master_customers',
                headers={'Origin': 'https://localhost'},
                json={'name': 'NoCsrf'},
            )
            assert r_no_csrf.status_code == 403

            r_ok_csrf = c.post(
                '/api/master_customers',
                headers={'Origin': 'https://localhost', 'X-CSRF-Token': 'cors-csrf-tok'},
                json={},
            )
            assert r_ok_csrf.status_code == 400  # Passed CORS + CSRF, reached validation
            assert r_ok_csrf.headers.get('Access-Control-Allow-Origin') in ('*', 'https://localhost')
        finally:
            app.config['ENFORCE_CSRF_IN_TEST'] = prev_csrf
    finally:
        with app.app_context():
            User.query.filter_by(username='cors_admin').delete()
            db.session.commit()
