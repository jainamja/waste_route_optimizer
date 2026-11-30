import pytest
import json
from waste_route_optimizer import app, db, User, UserPermission
from werkzeug.security import generate_password_hash

@pytest.fixture(autouse=True)
def setup_users():
    with app.app_context():
        # Ensure superadmin
        sa = User.query.filter_by(username='test_superadmin').first()
        if not sa:
            sa = User(username='test_superadmin', password_hash=generate_password_hash('superpass123'), role='ADMIN', is_superadmin=True, is_active=True, auth_version=1)
            db.session.add(sa)
        else:
            sa.is_superadmin = True
            sa.is_active = True
        
        # Ensure target custom admin
        target = User.query.filter_by(username='test_target_admin').first()
        if not target:
            target = User(username='test_target_admin', password_hash=generate_password_hash('targetpass123'), role='ADMIN', is_superadmin=False, is_active=True, auth_version=1)
            db.session.add(target)
        else:
            target.is_superadmin = False
            target.is_active = True
            
        # Ensure restricted custom admin (no user management)
        restricted = User.query.filter_by(username='test_restricted_admin').first()
        if not restricted:
            restricted = User(username='test_restricted_admin', password_hash=generate_password_hash('restrpass123'), role='ADMIN', is_superadmin=False, is_active=True, auth_version=1)
            db.session.add(restricted)
            db.session.flush()
            db.session.add(UserPermission(user_id=restricted.id, permission='routes.view'))
        
        db.session.commit()

@pytest.fixture
def enforce_csrf():
    old = app.config.get('ENFORCE_CSRF_IN_TEST', False)
    app.config['ENFORCE_CSRF_IN_TEST'] = True
    try:
        yield
    finally:
        app.config['ENFORCE_CSRF_IN_TEST'] = old

def test_permissions_update_fails_without_csrf(enforce_csrf):
    client = app.test_client()
    
    with app.app_context():
        target = User.query.filter_by(username='test_target_admin').first()
        target_id = target.id

    # Login as superadmin
    login_res = client.post('/login', data={'username': 'test_superadmin', 'password': 'superpass123'})
    assert login_res.status_code == 302

    # Attempt PUT permissions WITHOUT any CSRF token
    res = client.put(
        f'/api/admin/users/{target_id}/permissions',
        data=json.dumps({'permissions': ['customers.view', 'customers.edit']}),
        content_type='application/json'
    )
    assert res.status_code == 403
    data = res.get_json()
    assert 'CSRF validation failed' in data.get('error', '')

def test_permissions_update_fails_with_invalid_csrf(enforce_csrf):
    client = app.test_client()
    
    with app.app_context():
        target = User.query.filter_by(username='test_target_admin').first()
        target_id = target.id

    client.post('/login', data={'username': 'test_superadmin', 'password': 'superpass123'})

    # Attempt PUT with bogus CSRF token
    res = client.put(
        f'/api/admin/users/{target_id}/permissions',
        data=json.dumps({'permissions': ['customers.view']}),
        content_type='application/json',
        headers={'X-CSRF-Token': 'bogus_invalid_csrf_token_12345'}
    )
    assert res.status_code == 403
    data = res.get_json()
    assert 'CSRF validation failed' in data.get('error', '')

def test_permissions_update_succeeds_with_valid_header_csrf(enforce_csrf):
    client = app.test_client()
    
    with app.app_context():
        target = User.query.filter_by(username='test_target_admin').first()
        target_id = target.id

    client.post('/login', data={'username': 'test_superadmin', 'password': 'superpass123'})
    xsrf = client.get_cookie('XSRF-TOKEN')
    assert xsrf is not None, "XSRF-TOKEN cookie must be set after login"
    valid_token = xsrf.value

    # Attempt PUT with valid X-CSRF-Token header
    res = client.put(
        f'/api/admin/users/{target_id}/permissions',
        data=json.dumps({'permissions': ['customers.view', 'customers.create']}),
        content_type='application/json',
        headers={'X-CSRF-Token': valid_token}
    )
    assert res.status_code == 200
    data = res.get_json()
    assert data.get('success') is True
    assert 'customers.view' in data.get('permissions', [])
    assert 'customers.create' in data.get('permissions', [])

def test_permissions_update_succeeds_with_json_body_csrf(enforce_csrf):
    client = app.test_client()
    
    with app.app_context():
        target = User.query.filter_by(username='test_target_admin').first()
        target_id = target.id

    client.post('/login', data={'username': 'test_superadmin', 'password': 'superpass123'})
    xsrf = client.get_cookie('XSRF-TOKEN')
    assert xsrf is not None
    valid_token = xsrf.value

    # Attempt PUT with valid csrf_token in JSON payload
    res = client.put(
        f'/api/admin/users/{target_id}/permissions',
        data=json.dumps({
            'permissions': ['customers.view'],
            'csrf_token': valid_token
        }),
        content_type='application/json'
    )
    assert res.status_code == 200
    data = res.get_json()
    assert data.get('success') is True
