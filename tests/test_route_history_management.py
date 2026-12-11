import datetime
import json
import os
import sys
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from waste_route_optimizer import (
    app,
    db,
    User,
    UserPermission,
    AdminAuditLog,
    Customer,
    SavedTemplate,
    MasterCustomer,
    DriverLiveState,
    DriverRouteAssignment,
    generate_auth_token,
    sync_firebase_to_sql,
)


@pytest.fixture
def hist_client():
    app.config['TESTING'] = True
    with app.app_context():
        db.create_all()
        AdminAuditLog.query.filter_by(action='ROUTE_HISTORY_DELETED').delete(synchronize_session=False)
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        Customer.query.delete()
        MasterCustomer.query.filter(MasterCustomer.phone.like('9777%')).delete(synchronize_session=False)
        SavedTemplate.query.filter(
            SavedTemplate.name.in_([
                'Hist Master Tuesday', 'Hist Master Wednesday', 'Hist Master Thursday',
                'Older Route', 'Newer Route', 'Driver2 Route'
            ])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        UserPermission.query.delete()
        User.query.filter(User.username.in_([
            'hist_superadmin', 'hist_view_only_admin', '9777000001', '9777000002'
        ])).delete(synchronize_session=False)
        db.session.commit()

        super_adm = User(
            username='hist_superadmin',
            password_hash=generate_password_hash('AdminPass123!'),
            role='ADMIN',
            is_superadmin=True,
            is_active=True,
            name='History SuperAdmin',
        )
        view_adm = User(
            username='hist_view_only_admin',
            password_hash=generate_password_hash('AdminPass123!'),
            role='ADMIN',
            is_superadmin=False,
            is_active=True,
            name='View Only Admin',
        )
        d1 = User(
            username='9777000001',
            password_hash=generate_password_hash('DrvPass123!'),
            role='DRIVER',
            is_active=True,
            name='Anil History',
            truck_id=1,
        )
        d2 = User(
            username='9777000002',
            password_hash=generate_password_hash('DrvPass123!'),
            role='DRIVER',
            is_active=True,
            name='Bharat History',
            truck_id=2,
        )
        db.session.add_all([super_adm, view_adm, d1, d2])
        db.session.flush()
        db.session.add(UserPermission(user_id=view_adm.id, permission='routes.view'))
        db.session.commit()
        ids = (super_adm.id, view_adm.id, d1.id, d2.id)

    with app.test_client() as client:
        yield client, ids[0], ids[1], ids[2], ids[3]


def _set_admin_session(client, uid, username):
    with client.session_transaction() as sess:
        sess['user_id'] = uid
        sess['user_role'] = 'ADMIN'
        sess['username'] = username
        sess['auth_version'] = 1


def _seed_completed_assignment(driver_id, truck_id, day_label, route_name, route_date, completed_dt, stops):
    with app.app_context():
        snap = SavedTemplate(
            name=route_name,
            metadata_json='{}',
            customers_json=json.dumps(stops),
            is_assigned_instance=True,
        )
        db.session.add(snap)
        db.session.flush()
        da = DriverRouteAssignment(
            driver_id=driver_id,
            truck_id=truck_id,
            day_label=day_label,
            snapshot_template_id=snap.id,
            route_name=route_name,
            status='COMPLETED',
            route_date=route_date,
            is_active_session=False,
            assigned_at=completed_dt - datetime.timedelta(hours=4),
            started_at=completed_dt - datetime.timedelta(hours=3),
            completed_at=completed_dt,
        )
        db.session.add(da)
        db.session.commit()
        return da.id, snap.id


def test_driver_route_history_sorting_dates_readonly_and_isolation(hist_client):
    client, _, _, d1_id, d2_id = hist_client

    t1 = datetime.datetime(2026, 12, 8, 11, 30, 0, tzinfo=datetime.timezone.utc)
    t2 = datetime.datetime(2026, 12, 10, 15, 45, 0, tzinfo=datetime.timezone.utc)

    old_id, _ = _seed_completed_assignment(d1_id, 1, 'Tuesday', 'Older Route', '2026-12-08', t1, [
        {'id': 501, 'name': 'Stop 1', 'address': '1 Old', 'status': 'COMPLETED', 'stop_number': 1},
    ])
    new_id, _ = _seed_completed_assignment(d1_id, 1, 'Thursday', 'Newer Route', '2026-12-10', t2, [
        {'id': 502, 'name': 'Stop A', 'address': '1 New', 'status': 'COMPLETED', 'stop_number': 1},
        {'id': 503, 'name': 'Stop B', 'address': '2 New', 'status': 'SKIPPED', 'stop_number': 2},
        {'id': 504, 'name': 'Stop C', 'address': '3 New', 'status': 'PENDING', 'confirmation': 'CANCELLED', 'stop_number': 3},
    ])
    d2_hist_id, _ = _seed_completed_assignment(d2_id, 2, 'Wednesday', 'Driver2 Route', '2026-12-09', t1, [
        {'id': 505, 'name': 'Other Stop', 'address': '9 Other', 'status': 'COMPLETED', 'stop_number': 1},
    ])

    # Upcoming assignment stays in My Assigned Routes, NOT in Route History
    with app.app_context():
        master_tpl = SavedTemplate(
            name='Hist Master Thursday', metadata_json='{}',
            customers_json=json.dumps([{'id': 601, 'name': 'Future Stop', 'lat': 23.03, 'lng': 72.53, 'stop_number': 1}]),
            is_assigned_instance=False
        )
        db.session.add(master_tpl)
        db.session.flush()
        db.session.add(DriverRouteAssignment(
            driver_id=d1_id, truck_id=1, day_label='Friday',
            source_template_id=master_tpl.id, snapshot_template_id=master_tpl.id,
            route_name='Friday Upcoming', status='ASSIGNED', route_date='2026-12-11', is_active_session=False
        ))
        db.session.commit()
        tok1 = generate_auth_token(db.session.get(User, d1_id))
        tok2 = generate_auth_token(db.session.get(User, d2_id))

    # My Assigned Routes contains ONLY upcoming ASSIGNED, never COMPLETED
    r_assigned = client.get('/api/driver/routes', headers={'Authorization': f'Bearer {tok1}'})
    assert r_assigned.status_code == 200
    assert [a['route_name'] for a in r_assigned.get_json()['assignments']] == ['Friday Upcoming']

    # Drivers CANNOT access route history APIs (either driver or admin endpoints), nor restart completed routes
    assert client.get('/api/driver/route_history', headers={'Authorization': f'Bearer {tok1}'}).status_code in (403, 404)
    assert client.get(f'/api/driver/route_history/{new_id}', headers={'Authorization': f'Bearer {tok1}'}).status_code in (403, 404)
    assert client.get('/api/admin/route_history', headers={'Authorization': f'Bearer {tok1}'}).status_code in (401, 403)
    assert client.get(f'/api/driver/routes/{new_id}', headers={'Authorization': f'Bearer {tok1}'}).status_code == 404
    assert client.post(f'/api/driver/routes/{new_id}/start', headers={'Authorization': f'Bearer {tok1}'}).status_code == 400
    assert client.delete(f'/api/admin/route_history/{new_id}', headers={'Authorization': f'Bearer {tok1}'}).status_code in (401, 403)

    # Route History tab & UI elements are completely absent from Driver App templates/assets
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    with open(os.path.join(root, 'templates', 'driver_view.html'), encoding='utf-8') as f:
        drv_html = f.read()
    assert 'drv-tab-history' not in drv_html
    assert 'loadDriverRouteHistory' not in drv_html


def test_admin_route_history_filter_delete_audit_and_data_integrity(hist_client):
    client, super_id, view_id, d1_id, d2_id = hist_client

    with app.app_context():
        mc = MasterCustomer(name='Preserved Master', address='1 Safe Rd', phone='9777111222', lat=23.02, lng=72.52)
        tpl = SavedTemplate(name='Hist Master Tuesday', metadata_json='{}', customers_json='[]', is_assigned_instance=False)
        db.session.add_all([mc, tpl])
        db.session.commit()
        mc_id, tpl_id = mc.id, tpl.id

    t1 = datetime.datetime(2026, 12, 9, 10, 0, 0, tzinfo=datetime.timezone.utc)
    t2 = datetime.datetime(2026, 12, 10, 12, 0, 0, tzinfo=datetime.timezone.utc)
    comp1_id, snap1_id = _seed_completed_assignment(d1_id, 1, 'Wednesday', 'Wed Done Route', '2026-12-09', t1, [
        {'id': 701, 'name': 'Stop 1', 'status': 'COMPLETED', 'stop_number': 1},
    ])
    comp2_id, _ = _seed_completed_assignment(d1_id, 1, 'Thursday', 'Thu Done Route', '2026-12-10', t2, [
        {'id': 702, 'name': 'Stop 2', 'status': 'COMPLETED', 'stop_number': 1},
    ])
    d2_comp_id, _ = _seed_completed_assignment(d2_id, 2, 'Thursday', 'Other Driver Done', '2026-12-10', t2, [])

    # Active & upcoming assignments that MUST NEVER be deletable via history deletion
    with app.app_context():
        active_da = DriverRouteAssignment(
            driver_id=d2_id, truck_id=2, day_label='Friday', route_name='Active Friday',
            status='IN_PROGRESS', route_date='2026-12-11', is_active_session=True
        )
        upcoming_da = DriverRouteAssignment(
            driver_id=d1_id, truck_id=1, day_label='Friday', route_name='Upcoming Friday',
            status='ASSIGNED', route_date='2026-12-11', is_active_session=False
        )
        db.session.add_all([active_da, upcoming_da])
        db.session.commit()
        active_id, upcoming_id = active_da.id, upcoming_da.id
        tok1 = generate_auth_token(db.session.get(User, d1_id))

    # View-only admin can view/filter but CANNOT delete (403)
    _set_admin_session(client, view_id, 'hist_view_only_admin')
    f_res = client.get('/api/admin/route_history?driver=Anil&completion_date=2026-12-09')
    assert f_res.status_code == 200
    assert [h['id'] for h in f_res.get_json()['history']] == [comp1_id]
    assert client.delete(f'/api/admin/route_history/{comp1_id}').status_code == 403

    # SuperAdmin cannot delete IN_PROGRESS or ASSIGNED via history deletion (409)
    _set_admin_session(client, super_id, 'hist_superadmin')
    assert client.delete(f'/api/admin/route_history/{active_id}').status_code == 409
    assert client.delete(f'/api/admin/route_history/{upcoming_id}').status_code == 409

    # SuperAdmin deletes comp1_id -> removed from Admin & Driver 1 history, audit logged, everything else intact
    del_res = client.delete(f'/api/admin/route_history/{comp1_id}')
    assert del_res.status_code == 200
    assert del_res.get_json()['deleted']['id'] == comp1_id

    # Admin history for Driver 1 now shows ONLY comp2_id; even after Firebase reconnect, comp1_id stays gone
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        with app.app_context():
            sync_firebase_to_sql(force=True)
    with client.session_transaction() as sess:
        sess['user_id'] = super_id
    d1_admin_hist = client.get('/api/admin/route_history?driver=Anil').get_json()['history']
    assert [h['id'] for h in d1_admin_hist] == [comp2_id]

    # Driver cannot access history endpoints and sees only their active/upcoming routes
    with client.session_transaction() as sess:
        sess.clear()
    assert client.get('/api/driver/route_history', headers={'Authorization': f'Bearer {tok1}'}).status_code in (403, 404)
    d1_routes = client.get('/api/driver/routes', headers={'Authorization': f'Bearer {tok1}'}).get_json()['assignments']
    assert [r['id'] for r in d1_routes] == [upcoming_id]

    src_html = open(os.path.join(os.path.dirname(os.path.dirname(__file__)), 'src', 'index.html'), encoding='utf-8').read()
    assert 'drv-tab-history' not in src_html
    assert 'loadDriverRouteHistory' not in src_html

    with app.app_context():
        assert db.session.get(DriverRouteAssignment, comp1_id) is None
        assert db.session.get(SavedTemplate, snap1_id) is None
        assert db.session.get(DriverRouteAssignment, comp2_id) is not None
        assert db.session.get(DriverRouteAssignment, d2_comp_id) is not None
        assert db.session.get(DriverRouteAssignment, active_id) is not None
        assert db.session.get(DriverRouteAssignment, upcoming_id) is not None
        assert db.session.get(MasterCustomer, mc_id) is not None
        assert db.session.get(SavedTemplate, tpl_id) is not None
        audit = AdminAuditLog.query.filter_by(action='ROUTE_HISTORY_DELETED').first()
        assert audit is not None
        assert audit.acting_admin_id == super_id
        assert f"id={comp1_id}" in audit.details
