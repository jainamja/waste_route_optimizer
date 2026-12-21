import pytest

from waste_route_optimizer import (
    ALL_PERMISSION_KEYS,
    User,
    UserPermission,
    app,
    db,
    get_user_permissions,
    user_has_permission,
)


PREFIX_TEST_USERNAMES = [
    'rbac_super',
    'rbac_plain_admin',
    'rbac_explicit_admin',
    'sec_admin',
    'admin_ops',
    'test_manager',
    'adv_manager',
    'sync_test_admin',
    'fb_sec_admin',
    'admin_driver',
    'rbac_disabled_admin',
]


@pytest.fixture
def rbac_env():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False
    with app.app_context():
        db.create_all()
        existing = User.query.filter(User.username.in_(PREFIX_TEST_USERNAMES)).all()
        for u in existing:
            UserPermission.query.filter_by(user_id=u.id).delete()
        User.query.filter(User.username.in_(PREFIX_TEST_USERNAMES)).delete(synchronize_session=False)
        db.session.commit()

        users = {}
        sup = User(username='rbac_super', name='RBAC Super', role='ADMIN', is_active=True, is_superadmin=True)
        sup.set_password('RbacSuper!1')
        db.session.add(sup)

        plain = User(username='rbac_plain_admin', name='Plain Admin', role='ADMIN', is_active=True, is_superadmin=False)
        plain.set_password('RbacPlain!1')
        db.session.add(plain)

        explicit = User(username='rbac_explicit_admin', name='Explicit Admin', role='ADMIN', is_active=True, is_superadmin=False)
        explicit.set_password('RbacExp!1')
        db.session.add(explicit)

        for uname in ['sec_admin', 'admin_ops', 'test_manager', 'adv_manager', 'sync_test_admin', 'fb_sec_admin']:
            u = User(username=uname, name=uname, role='ADMIN', is_active=True, is_superadmin=False)
            u.set_password('RbacPref!1')
            db.session.add(u)

        drv_pref = User(username='admin_driver', name='Admin Prefix Driver', role='DRIVER', is_active=True, is_superadmin=False)
        drv_pref.set_password('RbacDrv!1')
        db.session.add(drv_pref)

        disabled = User(username='rbac_disabled_admin', name='Disabled Admin', role='ADMIN', is_active=False, is_superadmin=True)
        disabled.set_password('RbacDis!1')
        db.session.add(disabled)

        db.session.commit()

        db.session.add(UserPermission(user_id=explicit.id, permission='customers.view'))
        db.session.commit()

        for u in User.query.filter(User.username.in_(PREFIX_TEST_USERNAMES)).all():
            users[u.username] = u.id

    yield users

    with app.app_context():
        existing = User.query.filter(User.username.in_(PREFIX_TEST_USERNAMES)).all()
        for u in existing:
            UserPermission.query.filter_by(user_id=u.id).delete()
        User.query.filter(User.username.in_(PREFIX_TEST_USERNAMES)).delete(synchronize_session=False)
        db.session.commit()


def _login_session(client, user_id, username, role='ADMIN'):
    with client.session_transaction() as s:
        s['user_id'] = user_id
        s['username'] = username
        s['role'] = role


@pytest.mark.parametrize('uname', [
    'rbac_plain_admin',
    'sec_admin',
    'admin_ops',
    'test_manager',
    'adv_manager',
    'sync_test_admin',
    'fb_sec_admin',
])
def test_prefix_and_plain_admins_without_permissions_denied(rbac_env, uname):
    uid = rbac_env[uname]
    with app.app_context():
        u = db.session.get(User, uid)
        assert get_user_permissions(u) == set()
        for perm in ('users.create', 'users.delete', 'users.permissions', 'system.database_repair', 'customers.view', 'routes.assign'):
            assert user_has_permission(u, perm) is False

    c = app.test_client()
    _login_session(c, uid, uname, 'ADMIN')
    assert c.post('/api/admin/users', json={'username': 'newu', 'name': 'New', 'email': 'new@example.com', 'password': 'Password123!'}).status_code == 403
    assert c.delete(f"/api/admin/users/{rbac_env['rbac_plain_admin']}").status_code == 403
    assert c.put(f"/api/admin/users/{rbac_env['rbac_plain_admin']}/permissions", json={'permissions': ['users.create']}).status_code == 403
    assert c.post('/api/admin/repair_database', json={}).status_code == 403
    assert c.get('/api/admin/audit_logs').status_code == 403
    assert c.get('/api/master_customers').status_code == 403
    assert c.post('/api/assign_driver', json={}).status_code == 403


def test_driver_with_admin_prefix_and_disabled_admin_denied(rbac_env):
    # DRIVER with admin_ prefix
    c_drv = app.test_client()
    _login_session(c_drv, rbac_env['admin_driver'], 'admin_driver', 'DRIVER')
    assert c_drv.post('/api/admin/users', json={}).status_code == 403
    assert c_drv.post('/api/admin/repair_database', json={}).status_code == 403
    assert c_drv.get('/api/master_customers').status_code == 403

    # Disabled ADMIN (even with is_superadmin=True)
    with app.app_context():
        dis = db.session.get(User, rbac_env['rbac_disabled_admin'])
        assert get_user_permissions(dis) == set()
        assert user_has_permission(dis, 'users.create') is False
    c_dis = app.test_client()
    _login_session(c_dis, rbac_env['rbac_disabled_admin'], 'rbac_disabled_admin', 'ADMIN')
    assert c_dis.post('/api/admin/users', json={}).status_code in (401, 403)
    assert c_dis.post('/api/admin/repair_database', json={}).status_code in (401, 403)


def test_superadmin_and_explicit_delegated_admin_and_revocation(rbac_env):
    # Super Admin retains full access
    with app.app_context():
        sup = db.session.get(User, rbac_env['rbac_super'])
        assert get_user_permissions(sup) == set(ALL_PERMISSION_KEYS)
        assert user_has_permission(sup, 'users.create') is True
    c_sup = app.test_client()
    _login_session(c_sup, rbac_env['rbac_super'], 'rbac_super', 'ADMIN')
    assert c_sup.get('/api/master_customers').status_code == 200
    assert c_sup.get('/api/admin/audit_logs').status_code == 200

    # Explicit delegated admin allowed ONLY for granted permission
    c_exp = app.test_client()
    _login_session(c_exp, rbac_env['rbac_explicit_admin'], 'rbac_explicit_admin', 'ADMIN')
    assert c_exp.get('/api/master_customers').status_code == 200
    assert c_exp.post('/api/admin/users', json={}).status_code == 403
    assert c_exp.post('/api/admin/repair_database', json={}).status_code == 403

    # Revoke permission -> immediately denied
    r_rev = c_sup.put(
        f"/api/admin/users/{rbac_env['rbac_explicit_admin']}/permissions",
        json={'permissions': []},
    )
    assert r_rev.status_code == 200
    assert c_exp.get('/api/master_customers').status_code == 403
