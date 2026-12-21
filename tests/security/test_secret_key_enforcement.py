import os
import secrets
import subprocess
import sys

import pytest

from waste_route_optimizer import (
    User,
    app,
    db,
    is_production_runtime,
    resolve_app_secret_key,
    validate_production_secret_key,
)


def _clean_subproc_env(extra):
    env = os.environ.copy()
    for k in ('PYTEST_CURRENT_TEST', 'FLASK_TESTING', 'RENDER', 'DATABASE_URL', 'FLASK_ENV', 'ENV', 'SECRET_KEY'):
        env.pop(k, None)
    env.update(extra)
    return env


def test_production_rejects_missing_or_weak_secret_keys():
    for prod_flags in (
        {'RENDER': 'true'},
        {'FLASK_ENV': 'production'},
        {'ENV': 'production'},
        {'DATABASE_URL': 'postgresql://user:pass@host:5432/db'},
    ):
        assert is_production_runtime(env=prod_flags, is_testing=False) is True
        # Missing / empty
        with pytest.raises(RuntimeError, match='FATAL: Production requires a strong SECRET_KEY'):
            resolve_app_secret_key(env=prod_flags, is_testing=False)
        with pytest.raises(RuntimeError):
            resolve_app_secret_key(env={**prod_flags, 'SECRET_KEY': '   '}, is_testing=False)
        # Weak / placeholder / low-entropy
        for bad in (
            'replace_with_a_secure_random_64_character_hex_string',
            'secret',
            'changeme',
            'too_short_key',
            'a' * 64,
        ):
            assert validate_production_secret_key(bad) is False
            with pytest.raises(RuntimeError):
                resolve_app_secret_key(env={**prod_flags, 'SECRET_KEY': bad}, is_testing=False)


def test_production_accepts_strong_secret_key_and_subprocess_startup():
    strong = secrets.token_hex(32)
    assert validate_production_secret_key(strong) is True
    assert resolve_app_secret_key(env={'RENDER': 'true', 'SECRET_KEY': strong}, is_testing=False) == strong

    # Subprocess startup with RENDER=true and missing SECRET_KEY must fail closed
    fail_proc = subprocess.run(
        [sys.executable, '-c', 'import waste_route_optimizer'],
        env=_clean_subproc_env({'RENDER': 'true'}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert fail_proc.returncode != 0
    assert 'SECRET_KEY' in (fail_proc.stderr + fail_proc.stdout)

    # Subprocess startup with RENDER=true and valid SECRET_KEY succeeds
    ok_proc = subprocess.run(
        [sys.executable, '-c', 'import waste_route_optimizer as w; assert len(w.app.secret_key) >= 32'],
        env=_clean_subproc_env({'RENDER': 'true', 'SECRET_KEY': strong, 'DATABASE_URL': 'sqlite:///:memory:'}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert ok_proc.returncode == 0


def test_local_dev_and_testing_startup_preserved():
    assert is_production_runtime(env={}, is_testing=False) is False
    assert is_production_runtime(env={'DATABASE_URL': 'sqlite:///local.db'}, is_testing=False) is False
    local_key = resolve_app_secret_key(env={}, is_testing=False)
    assert isinstance(local_key, str) and len(local_key) == 64

    # Automated testing mode does not fail even if RENDER flag is present
    assert is_production_runtime(env={'RENDER': 'true'}, is_testing=True) is False
    test_key = resolve_app_secret_key(env={'RENDER': 'true'}, is_testing=True)
    assert isinstance(test_key, str) and len(test_key) == 64


def test_session_login_logout_and_csrf_with_secret_key():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False
    with app.app_context():
        db.create_all()
        User.query.filter_by(username='sk_admin').delete()
        db.session.commit()
        adm = User(username='sk_admin', name='SK Admin', role='ADMIN', is_active=True, is_superadmin=True)
        adm.set_password('SkAdminPass!1')
        db.session.add(adm)
        db.session.commit()

    try:
        c = app.test_client()
        r_login = c.post('/login', data={'username': 'sk_admin', 'password': 'SkAdminPass!1'}, follow_redirects=False)
        assert r_login.status_code in (200, 302)

        # Authenticated session persists & emits CSRF header/cookie
        r_dash = c.get('/api/master_customers')
        assert r_dash.status_code == 200
        csrf_tok = r_dash.headers.get('X-CSRF-Token')
        assert csrf_tok

        # State-changing request with ENFORCE_CSRF_IN_TEST requires matching token
        prev = app.config.get('ENFORCE_CSRF_IN_TEST')
        app.config['ENFORCE_CSRF_IN_TEST'] = True
        try:
            assert c.post('/api/master_customers', json={'name': 'NoCsrf'}).status_code == 403
            r_ok = c.post('/api/master_customers', headers={'X-CSRF-Token': csrf_tok}, json={})
            assert r_ok.status_code == 400  # Passed CSRF, reached payload validation
        finally:
            app.config['ENFORCE_CSRF_IN_TEST'] = prev

        # Logout clears session
        c.get('/logout')
        assert c.get('/api/master_customers').status_code in (302, 401)
    finally:
        with app.app_context():
            User.query.filter_by(username='sk_admin').delete()
            db.session.commit()
