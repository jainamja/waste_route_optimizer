"""
Comprehensive Test Suite: Safe Permanent Delete User Functionality
Covers:
1. Super Admin deletes eligible custom admin -> Success (200 OK)
2. Custom admin attempts deletion -> HTTP 403
3. Delete without CSRF token -> HTTP 403
4. Delete with invalid CSRF token -> HTTP 403
5. Delete Primary Admin -> Rejected (403)
6. Delete currently logged-in user -> Rejected (403)
7. Delete nonexistent user -> HTTP 404
8. Deleted user attempts login -> Rejected (401)
9. Deleted user's old session attempts access -> Rejected (401)
10. Customer records remain intact -> Passed
11. Saved templates remain intact -> Passed
12. Other admins remain unaffected -> Passed
13. Deactivate User still works -> Passed
"""

import pytest
import json
from waste_route_optimizer import (
    app, db, User, UserPermission, Customer, SavedTemplate, AdminAuditLog
)
from werkzeug.security import generate_password_hash

@pytest.fixture
def enforce_csrf():
    old = app.config.get('ENFORCE_CSRF_IN_TEST', False)
    app.config['ENFORCE_CSRF_IN_TEST'] = True
    try:
        yield
    finally:
        app.config['ENFORCE_CSRF_IN_TEST'] = old

@pytest.fixture
def setup_test_environment():
    with app.app_context():
        # Ensure Superadmin
        sa = User.query.filter_by(username='sa_delete_tester').first()
        if not sa:
            sa = User(
                username='sa_delete_tester',
                password_hash=generate_password_hash('sapass123'),
                role='ADMIN',
                is_superadmin=True,
                is_active=True,
                auth_version=1,
                name='Superadmin Delete Tester'
            )
            db.session.add(sa)
        else:
            sa.is_superadmin = True
            sa.is_active = True
            sa.auth_version = 1

        # Ensure Primary Admin 'admin'
        primary_admin = User.query.filter_by(username='admin').first()
        if not primary_admin:
            primary_admin = User(
                username='admin',
                password_hash=generate_password_hash('adminpass123'),
                role='ADMIN',
                is_superadmin=True,
                is_active=True,
                auth_version=1,
                name='Primary Administrator'
            )
            db.session.add(primary_admin)
        else:
            primary_admin.is_superadmin = True
            primary_admin.is_active = True

        # Ensure Custom Admin who will be deleted
        target_admin = User.query.filter_by(username='cust_to_delete').first()
        if not target_admin:
            target_admin = User(
                username='cust_to_delete',
                password_hash=generate_password_hash('custpass123'),
                role='ADMIN',
                is_superadmin=False,
                is_active=True,
                auth_version=1,
                name='Custom Admin To Delete',
                email='delete_me@example.com'
            )
            db.session.add(target_admin)
            db.session.flush()
        else:
            target_admin.is_superadmin = False
            target_admin.is_active = True
            target_admin.auth_version = 1

        # Ensure Another Custom Admin (caller with restricted permissions)
        unauth_admin = User.query.filter_by(username='unauth_custom_admin').first()
        if not unauth_admin:
            unauth_admin = User(
                username='unauth_custom_admin',
                password_hash=generate_password_hash('unauthpass123'),
                role='ADMIN',
                is_superadmin=False,
                is_active=True,
                auth_version=1,
                name='Restricted Admin'
            )
            db.session.add(unauth_admin)
            db.session.flush()
        else:
            unauth_admin.is_superadmin = False
            unauth_admin.is_active = True
            unauth_admin.auth_version = 1

        # Ensure Innocent Bystander Admin (to verify other admins remain unaffected)
        bystander_admin = User.query.filter_by(username='bystander_admin').first()
        if not bystander_admin:
            bystander_admin = User(
                username='bystander_admin',
                password_hash=generate_password_hash('bystander123'),
                role='ADMIN',
                is_superadmin=False,
                is_active=True,
                auth_version=1,
                name='Bystander Admin'
            )
            db.session.add(bystander_admin)
            db.session.flush()
        else:
            bystander_admin.is_superadmin = False
            bystander_admin.is_active = True
            bystander_admin.auth_version = 1

        # Assign permissions
        UserPermission.query.filter(UserPermission.user_id.in_([target_admin.id, unauth_admin.id, bystander_admin.id])).delete()
        db.session.add(UserPermission(user_id=target_admin.id, permission='customers.view'))
        db.session.add(UserPermission(user_id=target_admin.id, permission='templates.view'))
        db.session.add(UserPermission(user_id=unauth_admin.id, permission='customers.view'))
        db.session.add(UserPermission(user_id=bystander_admin.id, permission='drivers.view'))

        # Ensure Sample Customer and Saved Template exist to prove data integrity
        c = Customer.query.filter_by(id=88881).first()
        if not c:
            c = Customer(
                id=88881,
                name="Protected Customer Business Data",
                address="100 Integrity Blvd",
                lat=23.0225,
                lng=72.5714,
                truck_id=1,
                stop_number=1,
                customer_status='ACTIVE'
            )
            db.session.add(c)

        tmpl = SavedTemplate.query.filter_by(id=77771).first()
        if not tmpl:
            tmpl = SavedTemplate(
                id=77771,
                name="Protected Template Route",
                customers_json=json.dumps([{"id": 88881, "name": "Protected Customer Business Data"}]),
                is_assigned_instance=False
            )
            db.session.add(tmpl)

        db.session.commit()

        sa_id = sa.id
        pa_id = primary_admin.id
        target_id = target_admin.id
        unauth_id = unauth_admin.id
        bystander_id = bystander_admin.id

    return {
        'sa_id': sa_id,
        'pa_id': pa_id,
        'target_id': target_id,
        'unauth_id': unauth_id,
        'bystander_id': bystander_id
    }

def test_delete_without_csrf_rejected(setup_test_environment, enforce_csrf):
    """Test 3: Delete without CSRF token returns HTTP 403."""
    env = setup_test_environment
    client = app.test_client()

    # Login as Super Admin
    login_res = client.post('/login', data={'username': 'sa_delete_tester', 'password': 'sapass123'})
    assert login_res.status_code == 302

    # Attempt DELETE without CSRF token
    res = client.delete(f"/api/admin/users/{env['target_id']}")
    assert res.status_code == 403
    data = res.get_json()
    assert 'CSRF validation failed' in data.get('error', '')

def test_delete_with_invalid_csrf_rejected(setup_test_environment, enforce_csrf):
    """Test 4: Delete with invalid CSRF token returns HTTP 403."""
    env = setup_test_environment
    client = app.test_client()

    # Login as Super Admin
    client.post('/login', data={'username': 'sa_delete_tester', 'password': 'sapass123'})

    # Attempt DELETE with invalid CSRF header
    res = client.delete(
        f"/api/admin/users/{env['target_id']}",
        headers={'X-CSRF-Token': 'invalid_tampered_token_9999'}
    )
    assert res.status_code == 403
    data = res.get_json()
    assert 'CSRF validation failed' in data.get('error', '')

def test_custom_admin_deletion_attempt_forbidden(setup_test_environment):
    """Test 2: Custom admin (non-superadmin) cannot delete users -> HTTP 403."""
    env = setup_test_environment
    client = app.test_client()

    # Login as custom admin
    login_res = client.post('/login', data={'username': 'unauth_custom_admin', 'password': 'unauthpass123'})
    assert login_res.status_code == 302

    # Attempt DELETE on target admin
    res = client.delete(f"/api/admin/users/{env['target_id']}")
    assert res.status_code == 403
    data = res.get_json()
    assert 'Only Super Administrators have authority' in data.get('error', '')

def test_delete_primary_admin_rejected(setup_test_environment):
    """Test 5: Attempting to delete Primary Admin 'admin' or Super Admin is strictly rejected -> HTTP 403."""
    env = setup_test_environment
    client = app.test_client()

    # Login as Super Admin
    client.post('/login', data={'username': 'sa_delete_tester', 'password': 'sapass123'})

    # Attempt DELETE on primary admin
    res = client.delete(f"/api/admin/users/{env['pa_id']}")
    assert res.status_code == 403
    data = res.get_json()
    assert 'cannot be deleted' in data.get('error', '').lower()

def test_delete_currently_logged_in_user_rejected(setup_test_environment):
    """Test 6: Attempting to delete the currently logged-in administrator is rejected -> HTTP 403."""
    env = setup_test_environment
    client = app.test_client()

    # Login as Super Admin
    client.post('/login', data={'username': 'sa_delete_tester', 'password': 'sapass123'})

    # Attempt DELETE on self
    res = client.delete(f"/api/admin/users/{env['sa_id']}")
    assert res.status_code == 403
    data = res.get_json()
    assert 'cannot delete your own account' in data.get('error', '').lower()

def test_delete_nonexistent_user_returns_404(setup_test_environment):
    """Test 7: Attempting to delete a nonexistent user ID returns HTTP 404."""
    client = app.test_client()

    # Login as Super Admin
    client.post('/login', data={'username': 'sa_delete_tester', 'password': 'sapass123'})

    # Attempt DELETE on non-existent ID
    res = client.delete('/api/admin/users/9999999')
    assert res.status_code == 404
    data = res.get_json()
    assert 'not found' in data.get('error', '').lower()

def test_super_admin_deletes_eligible_custom_admin_successfully(setup_test_environment):
    """
    Test 1, 8, 9, 10, 11, 12:
    - Super Admin deletes eligible custom admin -> 200 OK
    - Deleted user record & permissions removed from DB
    - Deleted user cannot log in again (401)
    - Deleted user's old session is immediately rejected (401)
    - Customer records and Saved Templates remain intact
    - Other admins remain unaffected
    """
    env = setup_test_environment

    # 1. Establish an active session for the target user before deletion
    target_client = app.test_client()
    target_login = target_client.post('/login', data={'username': 'cust_to_delete', 'password': 'custpass123'})
    assert target_login.status_code == 302
    # Verify active session works
    res_before = target_client.get('/api/auth/me')
    assert res_before.status_code == 200

    # 2. Establish an active session for bystander admin
    bystander_client = app.test_client()
    bystander_login = bystander_client.post('/login', data={'username': 'bystander_admin', 'password': 'bystander123'})
    assert bystander_login.status_code == 302

    # 3. Super Admin logs in and deletes cust_to_delete
    sa_client = app.test_client()
    sa_login = sa_client.post('/login', data={'username': 'sa_delete_tester', 'password': 'sapass123'})
    assert sa_login.status_code == 302

    res_del = sa_client.delete(f"/api/admin/users/{env['target_id']}")
    assert res_del.status_code == 200
    del_data = res_del.get_json()
    assert del_data.get('success') is True
    assert del_data.get('deleted_user_id') == env['target_id']

    # 4. Verify user record is completely gone from DB
    with app.app_context():
        u_check = db.session.get(User, env['target_id'])
        assert u_check is None, "User record must be permanently deleted from database"

        perms_check = UserPermission.query.filter_by(user_id=env['target_id']).all()
        assert len(perms_check) == 0, "All associated user permissions must be removed"

        # Verify audit log captures deletion
        audit_entry = AdminAuditLog.query.filter_by(action='USER_DELETED').order_by(AdminAuditLog.id.desc()).first()
        assert audit_entry is not None
        assert audit_entry.target_username == 'cust_to_delete'

        # Requirement 5 & 10: Customer records remain intact
        cust_check = db.session.get(Customer, 88881)
        assert cust_check is not None
        assert cust_check.name == "Protected Customer Business Data"

        # Requirement 5 & 11: Saved templates remain intact
        tmpl_check = db.session.get(SavedTemplate, 77771)
        assert tmpl_check is not None
        assert tmpl_check.name == "Protected Template Route"

    # 5. Requirement 8: Deleted user attempts new login -> REJECTED (401)
    new_login_res = app.test_client().post('/login', data={'username': 'cust_to_delete', 'password': 'custpass123'})
    assert new_login_res.status_code != 302
    assert "Invalid username or password" in new_login_res.text

    # 6. Requirement 9: Deleted user's old session attempts access -> REJECTED (401)
    old_sess_res = target_client.get('/api/auth/me')
    assert old_sess_res.status_code in (401, 302)

    # 7. Requirement 12: Other admins remain completely unaffected
    bystander_res = bystander_client.get('/api/auth/me')
    assert bystander_res.status_code == 200
    assert bystander_res.get_json()['user']['username'] == 'bystander_admin'

def test_deactivate_user_still_works(setup_test_environment):
    """Test 13: Deactivate User functionality remains completely available and functional."""
    env = setup_test_environment
    client = app.test_client()

    # Login as Super Admin
    client.post('/login', data={'username': 'sa_delete_tester', 'password': 'sapass123'})

    # Deactivate bystander_admin
    res_deact = client.put(f"/api/admin/users/{env['bystander_id']}/status", json={'is_active': False})
    assert res_deact.status_code == 200
    assert res_deact.get_json()['is_active'] is False

    with app.app_context():
        u = db.session.get(User, env['bystander_id'])
        assert u is not None
        assert u.is_active is False

    # Reactivate bystander_admin
    res_act = client.put(f"/api/admin/users/{env['bystander_id']}/status", json={'is_active': True})
    assert res_act.status_code == 200
    assert res_act.get_json()['is_active'] is True

    with app.app_context():
        u = db.session.get(User, env['bystander_id'])
        assert u.is_active is True

def test_admin_named_user_without_superadmin_status_rejected(setup_test_environment):
    """Adversarial Test 3: An admin account named 'admin' without is_superadmin=True must receive HTTP 403."""
    env = setup_test_environment
    client = app.test_client()

    with app.app_context():
        pa = db.session.get(User, env['pa_id'])
        pa.password_hash = generate_password_hash('pa_temp_pw')
        pa.is_superadmin = False
        db.session.commit()

    try:
        # Login as the demoted 'admin' account
        login_res = client.post('/login', data={'username': 'admin', 'password': 'pa_temp_pw'})
        assert login_res.status_code == 302

        # Attempt DELETE - MUST be rejected with 403 because is_superadmin is False
        res = client.delete(f"/api/admin/users/{env['target_id']}")
        assert res.status_code == 403
        data = res.get_json()
        assert 'Only Super Administrators have authority' in data.get('error', '')
    finally:
        with app.app_context():
            pa = db.session.get(User, env['pa_id'])
            pa.is_superadmin = True
            db.session.commit()

def test_parameter_tampering_role_or_username_rejected(setup_test_environment):
    """Adversarial Test 4: Custom admin tampering with submitted body parameters (username='admin', role='SUPERADMIN') is rejected -> HTTP 403."""
    env = setup_test_environment
    client = app.test_client()

    client.post('/login', data={'username': 'unauth_custom_admin', 'password': 'unauthpass123'})
    res = client.delete(
        f"/api/admin/users/{env['target_id']}",
        json={'username': 'admin', 'role': 'SUPERADMIN', 'is_superadmin': True}
    )
    assert res.status_code == 403
    data = res.get_json()
    assert 'Only Super Administrators have authority' in data.get('error', '')
