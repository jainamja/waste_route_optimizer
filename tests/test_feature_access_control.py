"""
Comprehensive Security Test Suite: Feature Access Control and Granular Permissions Enforcement
Tests Super Admin unrestricted authority, Custom Admin restricted visibility and 403 enforcement,
zero-permission isolation, immediate permission granting/revocation, session revocation,
and driver role isolation.
"""

import pytest
import json
from waste_route_optimizer import (
    app, db, User, UserPermission, AdminAuditLog, SavedTemplate, MasterCustomer
)
from werkzeug.security import generate_password_hash

@pytest.fixture
def client():
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = False
    with app.app_context():
        db.create_all()
        # Clean up permissions, audit logs, customers, and non-admin test users
        UserPermission.query.delete()
        AdminAuditLog.query.delete()
        MasterCustomer.query.delete()
        User.query.filter(User.username != 'admin').delete()

        # Ensure primary superadmin exists
        admin = User.query.filter_by(username='admin').first()
        if not admin:
            admin = User(
                username='admin',
                password_hash=generate_password_hash('admin123'),
                role='ADMIN',
                name='Primary Admin',
                email='admin@trashtrekyx.com',
                is_active=True,
                is_superadmin=True,
                auth_version=1
            )
            db.session.add(admin)
        else:
            admin.is_superadmin = True
            admin.is_active = True
            admin.auth_version = 1

        # Ensure test driver exists
        driver = User.query.filter_by(username='driver_test').first()
        if not driver:
            driver = User(
                username='driver_test',
                password_hash=generate_password_hash('driverpass123'),
                role='DRIVER',
                name='Driver Test',
                is_active=True,
                truck_id=1,
                auth_version=1
            )
            db.session.add(driver)

        # Ensure a test template exists
        t = db.session.get(SavedTemplate, 5)
        if not t:
            t = SavedTemplate(id=5, name='Tuesday Route', customers_json='[{"id": 101, "name": "Stop 1", "address": "Addr 1", "truck_id": 1, "stop_number": 1}]', is_assigned_instance=False)
            db.session.add(t)

        db.session.commit()

    with app.test_client() as client:
        yield client

def login_user(client, user_or_id, auth_version=1):
    """Helper to simulate logging in as a specific user in session."""
    if isinstance(user_or_id, int):
        uid = user_or_id
        ver = auth_version
    else:
        uid = user_or_id.id
        ver = getattr(user_or_id, 'auth_version', auth_version)
    with client.session_transaction() as sess:
        sess['user_id'] = uid
        sess['auth_version'] = ver

def get_admin_user():
    return User.query.filter_by(username='admin').first()

def create_custom_admin(username, permissions=None, is_active=True):
    """Helper to create a custom admin user with specific permissions."""
    u = User(
        username=username,
        password_hash=generate_password_hash('Password123!'),
        role='ADMIN',
        name=f'Admin {username}',
        email=f'{username}@example.com',
        is_active=is_active,
        is_superadmin=False,
        auth_version=1
    )
    db.session.add(u)
    db.session.commit()
    uid = u.id

    if permissions:
        for p in permissions:
            db.session.add(UserPermission(user_id=uid, permission=p))
        db.session.commit()
    return uid


# -----------------------------------------------------------------------------
# 1. SUPER ADMIN UNRESTRICTED ACCESS
# -----------------------------------------------------------------------------

def test_superadmin_unrestricted_page_access(client):
    """Super Admin has unrestricted access to all admin pages and tabs."""
    with app.app_context():
        admin = get_admin_user()
    login_user(client, admin)

    # Core pages
    assert client.get('/dashboard').status_code == 200
    assert client.get('/master-customers').status_code == 200
    assert client.get('/saved-templates').status_code == 200
    assert client.get('/routes').status_code == 200
    assert client.get('/live').status_code == 200
    assert client.get('/generate').status_code == 200
    assert client.get('/select-start-point').status_code == 200

    # Tabs via query parameter
    assert client.get('/dashboard?tab=overview').status_code == 200
    assert client.get('/dashboard?tab=customers').status_code == 200
    assert client.get('/dashboard?tab=templates').status_code == 200
    assert client.get('/dashboard?tab=drivers').status_code == 200
    assert client.get('/dashboard?tab=users').status_code == 200


def test_superadmin_unrestricted_api_access(client):
    """Super Admin has unrestricted access to all admin APIs."""
    with app.app_context():
        admin = get_admin_user()
    login_user(client, admin)

    assert client.get('/api/drivers').status_code == 200
    assert client.get('/api/templates').status_code == 200
    assert client.get('/api/master_customers').status_code == 200
    assert client.get('/api/admin/users').status_code == 200
    assert client.get('/api/admin/permissions_meta').status_code == 200
    assert client.get('/api/auth/me').status_code == 200

    data = json.loads(client.get('/api/auth/me').data)
    assert data['user']['is_superadmin'] is True


# -----------------------------------------------------------------------------
# 2. CUSTOM ADMIN LIMITED PERMISSIONS ENFORCEMENT
# -----------------------------------------------------------------------------

def test_custom_admin_limited_permissions_page_access(client):
    """
    Custom admin with only 'customers.view' and 'tracking.view_map':
    - /master-customers and /live return 200
    - All unauthorized pages return HTTP 403 Forbidden
    """
    with app.app_context():
        cust_admin = create_custom_admin(
            'cust_ops',
            permissions=['customers.view', 'tracking.view_map']
        )
    login_user(client, cust_admin)

    # Authorized pages
    assert client.get('/master-customers').status_code == 200
    assert client.get('/live').status_code == 200
    assert client.get('/dashboard?tab=customers').status_code == 200

    # Unauthorized pages must strictly return HTTP 403
    assert client.get('/saved-templates').status_code == 403
    assert client.get('/routes').status_code == 403
    assert client.get('/generate').status_code == 403
    assert client.get('/select-start-point').status_code == 403
    assert client.get('/dashboard?tab=templates').status_code == 403
    assert client.get('/dashboard?tab=drivers').status_code == 403
    assert client.get('/dashboard?tab=users').status_code == 403


def test_custom_admin_limited_permissions_api_access(client):
    """
    Custom admin with only 'customers.view' and 'tracking.view_map':
    - Authorized APIs return 200
    - Unauthorized APIs strictly return HTTP 403
    """
    with app.app_context():
        cust_admin = create_custom_admin(
            'cust_ops_api',
            permissions=['customers.view', 'tracking.view_map']
        )
    login_user(client, cust_admin)

    # Permitted API
    assert client.get('/api/master_customers').status_code == 200

    # Denied APIs
    assert client.get('/api/templates').status_code == 403
    assert client.get('/api/drivers').status_code == 403
    assert client.get('/api/admin/users').status_code == 403
    assert client.post('/api/admin_create_driver', json={'name': 'D', 'phone': '123', 'password': 'p'}).status_code == 403
    assert client.post('/api/admin/repair_database').status_code == 403


# -----------------------------------------------------------------------------
# 3. CUSTOM ADMIN ZERO PERMISSIONS ISOLATION
# -----------------------------------------------------------------------------

def test_custom_admin_zero_permissions(client):
    """
    Custom admin with zero granted permissions:
    - /dashboard returns 200 displaying 'Access Restricted' / no-permissions-banner
    - Every feature page returns HTTP 403
    - Every protected API returns HTTP 403
    """
    with app.app_context():
        empty_admin = create_custom_admin('empty_admin', permissions=[])
    login_user(client, empty_admin)

    # Dashboard shows access restricted message
    dash_res = client.get('/dashboard')
    assert dash_res.status_code == 200
    html = dash_res.data.decode('utf-8')
    assert 'no-permissions-banner' in html
    assert 'Access Restricted' in html

    # Every feature page returns 403
    assert client.get('/master-customers').status_code == 403
    assert client.get('/saved-templates').status_code == 403
    assert client.get('/routes').status_code == 403
    assert client.get('/live').status_code == 403
    assert client.get('/generate').status_code == 403
    assert client.get('/select-start-point').status_code == 403

    # Every protected API returns 403
    assert client.get('/api/master_customers').status_code == 403
    assert client.get('/api/templates').status_code == 403
    assert client.get('/api/drivers').status_code == 403
    assert client.get('/api/assigned_routes').status_code == 403
    assert client.get('/api/admin/users').status_code == 403


# -----------------------------------------------------------------------------
# 4. IMMEDIATE PERMISSION GRANTING AND REVOCATION
# -----------------------------------------------------------------------------

def test_immediate_permission_granting_and_revocation(client):
    """
    Permission changes in the database take effect immediately on subsequent requests
    without requiring user re-login.
    """
    with app.app_context():
        uid = create_custom_admin('dyn_perm_user', permissions=['templates.view'])
    login_user(client, uid)

    # Currently has templates.view
    assert client.get('/saved-templates').status_code == 200
    assert client.get('/master-customers').status_code == 403

    # Revoke templates.view and grant customers.view directly in DB
    with app.app_context():
        UserPermission.query.filter_by(user_id=uid).delete()
        db.session.add(UserPermission(user_id=uid, permission='customers.view'))
        db.session.commit()

    # Immediate effect in the same active session
    assert client.get('/saved-templates').status_code == 403
    assert client.get('/master-customers').status_code == 200


# -----------------------------------------------------------------------------
# 5. USER DEACTIVATION & SESSION REVOCATION
# -----------------------------------------------------------------------------

def test_deactivated_user_immediate_block(client):
    """Deactivated admin user is immediately rejected on their next request."""
    with app.app_context():
        uid = create_custom_admin('deact_user', permissions=['customers.view'], is_active=True)
    login_user(client, uid)

    assert client.get('/master-customers').status_code == 200

    # Deactivate user
    with app.app_context():
        user = db.session.get(User, uid)
        user.is_active = False
        db.session.commit()

    # Next request is blocked (redirect to login or 401)
    res = client.get('/master-customers')
    assert res.status_code in [302, 401]


def test_revoked_session_immediate_block(client):
    """When a user's session is revoked (auth_version incremented), active session is immediately rejected."""
    with app.app_context():
        uid = create_custom_admin('session_revoke_user', permissions=['customers.view'])
    login_user(client, uid)

    assert client.get('/master-customers').status_code == 200

    # Increment auth_version to invalidate existing sessions
    with app.app_context():
        user = db.session.get(User, uid)
        user.auth_version = user.auth_version + 1
        db.session.commit()

    # Next request with old session auth_version is blocked
    res = client.get('/master-customers')
    assert res.status_code in [302, 401]


# -----------------------------------------------------------------------------
# 6. DRIVER ROLE CANNOT ACCESS ADMIN PAGES OR APIS
# -----------------------------------------------------------------------------

def test_driver_role_cannot_access_admin_pages_or_apis(client):
    """Driver accounts cannot access admin routes or APIs even when authenticated."""
    with app.app_context():
        driver = User.query.filter_by(username='driver_test').first()
        driver_id = driver.id
    login_user(client, driver_id)

    assert client.get('/dashboard').status_code == 403
    assert client.get('/master-customers').status_code == 403
    assert client.get('/saved-templates').status_code == 403
    assert client.get('/routes').status_code == 403
    assert client.get('/generate').status_code == 403
    assert client.get('/api/admin/users').status_code == 403
    assert client.get('/api/templates').status_code == 403
    assert client.get('/api/drivers').status_code == 403


# -----------------------------------------------------------------------------
# 7. PRIVILEGE ESCALATION RESISTANCE
# -----------------------------------------------------------------------------

def test_non_superadmin_cannot_manage_users_or_permissions(client):
    """A custom admin lacking 'users.create'/'users.edit' cannot escalate privileges."""
    with app.app_context():
        uid = create_custom_admin('non_manager', permissions=['customers.view'])
    login_user(client, uid)

    # Attempt to create a user
    res = client.post('/api/admin/users', json={
        'name': 'Hacker',
        'username': 'hacker',
        'email': 'h@example.com',
        'password': 'Password123!',
        'is_superadmin': True
    })
    assert res.status_code == 403

    # Attempt to modify permissions
    res = client.put(f'/api/admin/users/{uid}/permissions', json={
        'permissions': ['users.create', 'users.edit']
    })
    assert res.status_code == 403


# -----------------------------------------------------------------------------
# 8. AUTH ME REFLECTS REALTIME PERMISSIONS
# -----------------------------------------------------------------------------

def test_auth_me_reflects_realtime_permissions(client):
    """The /api/auth/me endpoint returns accurate and real-time permission status."""
    with app.app_context():
        uid = create_custom_admin('meta_user', permissions=['customers.view', 'customers.edit'])
    login_user(client, uid)

    res = client.get('/api/auth/me')
    assert res.status_code == 200
    data = json.loads(res.data)
    assert 'customers.view' in data['user']['permissions']
    assert 'customers.edit' in data['user']['permissions']
    assert 'templates.view' not in data['user']['permissions']

    # Add a permission
    with app.app_context():
        db.session.add(UserPermission(user_id=uid, permission='templates.view'))
        db.session.commit()

    res2 = client.get('/api/auth/me')
    assert res2.status_code == 200
    data2 = json.loads(res2.data)
    assert 'templates.view' in data2['user']['permissions']
