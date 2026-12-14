import json
import os
import sys
import threading
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from waste_route_optimizer import (
    app,
    db,
    User,
    Customer,
    SavedTemplate,
    Metadata,
    RouteDeployment,
    DriverRouteAssignment,
    DriverLiveState,
    generate_auth_token,
)


@pytest.fixture
def protect_client():
    app.config['TESTING'] = True

    with app.app_context():
        db.create_all()
        RouteDeployment.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        SavedTemplate.query.filter(
            SavedTemplate.name.in_([
                'Prot Tuesday Route', 'Prot Thursday Route', 'Prot Friday Deploy', 'Prot Saturday Route'
            ])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['prot_admin', 'prot_drv1'])).delete(synchronize_session=False)
        db.session.commit()

        admin = User(username='prot_admin', password_hash='x', role='ADMIN', name='Prot Admin', is_superadmin=True)
        drv1 = User(username='prot_drv1', password_hash='x', role='DRIVER', name='Prot Driver', truck_id=1)
        db.session.add_all([admin, drv1])
        db.session.commit()
        admin_id = admin.id
        drv1_id = drv1.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['role'] = 'ADMIN'
        yield client, admin_id, drv1_id

    with app.app_context():
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        Customer.query.delete()
        db.session.commit()


def _seed_tpl(name, stops):
    with app.app_context():
        t = SavedTemplate(
            name=name,
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps(stops),
            is_assigned_instance=False,
        )
        db.session.add(t)
        db.session.commit()
        return t.id


def test_assign_thursday_via_assign_driver_or_assign_route_never_replaces_ongoing_tuesday(protect_client):
    client, admin_id, drv1_id = protect_client

    tue_tpl = _seed_tpl('Prot Tuesday Route', [
        {'id': 7101, 'master_customer_id': 7101, 'name': 'Tue Stop 1', 'address': '1 Tue Rd', 'lat': 23.01, 'lng': 72.51, 'truck_id': 1, 'stop_number': 1},
        {'id': 7102, 'master_customer_id': 7102, 'name': 'Tue Stop 2', 'address': '2 Tue Rd', 'lat': 23.02, 'lng': 72.52, 'truck_id': 1, 'stop_number': 2},
    ])
    thu_tpl = _seed_tpl('Prot Thursday Route', [
        {'id': 7201, 'master_customer_id': 7201, 'name': 'Thu Stop 1', 'address': '1 Thu Rd', 'lat': 23.11, 'lng': 72.61, 'truck_id': 1, 'stop_number': 1},
    ])
    sat_tpl = _seed_tpl('Prot Saturday Route', [
        {'id': 7301, 'master_customer_id': 7301, 'name': 'Sat Stop 1', 'address': '1 Sat Rd', 'lat': 23.21, 'lng': 72.71, 'truck_id': 1, 'stop_number': 1},
    ])

    with app.app_context():
        drv_tok = generate_auth_token(db.session.get(User, drv1_id))

    # 1. Assign Tuesday to Driver 1 and start it
    r_tue = client.post('/api/admin/driver_assignments', json={'driver_id': drv1_id, 'template_id': tue_tpl, 'day_label': 'Tuesday'})
    assert r_tue.status_code in (200, 201)
    tue_id = r_tue.get_json()['assignment']['id']

    with client.session_transaction() as sess:
        sess.clear()
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        st_tue = client.post(f'/api/driver/routes/{tue_id}/start', headers={'Authorization': f'Bearer {drv_tok}'})
        assert st_tue.status_code == 200
        tue_sess = st_tue.get_json()['route_session_id']

        # Driver completes Stop 1 of Tuesday; Stop 2 remains PENDING
        m1 = client.post('/api/mark_stop_status', json={
            'truck_id': 1, 'stop_id': 7101, 'status': 'COMPLETED',
            'assignment_id': tue_id, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'})
        assert m1.status_code == 200
        assert m1.get_json()['route_completed'] is False

        with app.app_context():
            tue_snap_id = db.session.get(User, drv1_id).assigned_template_id

    # 2. Admin deploys Thursday and assigns it via /api/assign_driver WHILE Tuesday is IN_PROGRESS
    with client.session_transaction() as sess:
        sess['user_id'] = admin_id
        sess['role'] = 'ADMIN'
    with patch('waste_route_optimizer.get_firebase_token', return_value='fake_tok'), \
         patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')), \
         patch('requests.put') as mock_fb_put, \
         patch('requests.patch') as mock_fb_patch:
        mock_fb_put.return_value.status_code = 200
        mock_fb_patch.return_value.status_code = 200

        dep_thu = client.post(f'/api/deploy_template/{thu_tpl}?mode=deploy')
        assert dep_thu.status_code == 200
        thu_rk = dep_thu.get_json()['route_keys'][0]

        asg_thu = client.post('/api/assign_driver', json={'route_key': thu_rk, 'driver_id': drv1_id})
        assert asg_thu.status_code == 200
        asg_thu_json = asg_thu.get_json()
        assert asg_thu_json['queued_upcoming'] is True
        assert asg_thu_json['active_route_preserved'] is True
        thu_id = asg_thu_json['assignment']['id']
        # Firebase /routes/route_1 MUST NOT be overwritten with Thursday stops!
        assert mock_fb_put.call_count == 0

        # Also assign Saturday via /api/assign_route WHILE Tuesday is IN_PROGRESS -> queued, Tuesday untouched!
        asg_sat = client.post('/api/assign_route', json={'driver_id': drv1_id, 'template_id': sat_tpl, 'truck_id': 1})
        assert asg_sat.status_code == 200
        assert asg_sat.get_json()['queued_upcoming'] is True
        assert mock_fb_put.call_count == 0

    # 3. Verify Tuesday remains active with Stop 1 COMPLETED and Stop 2 PENDING; Thursday is ASSIGNED
    with app.app_context():
        assert db.session.get(User, drv1_id).assigned_template_id == tue_snap_id
        live_stops = Customer.query.filter_by(truck_id=1).order_by(Customer.stop_number.asc()).all()
        assert [(s.name, s.status) for s in live_stops] == [
            ('Tue Stop 1', 'COMPLETED'),
            ('Tue Stop 2', 'PENDING'),
        ]

    # 4. Verify refresh / logout-login / resolve_token & driver/routes restore Tuesday as IN_PROGRESS
    with client.session_transaction() as sess:
        sess.clear()
    res_tok = client.get(f'/api/resolve_token?skip_fb_token=1&token={drv_tok}').get_json()
    assert res_tok['assigned_template_name'] == 'Prot Tuesday Route'
    assert res_tok['has_assigned_route'] is True

    drv_routes = client.get('/api/driver/routes', headers={'Authorization': f'Bearer {drv_tok}'}).get_json()
    assert drv_routes['active_assignment_id'] == tue_id
    assert drv_routes['active_route_session_id'] == tue_sess
    assert [(a['id'], a['day_label'], a['status']) for a in drv_routes['assignments']] == [
        (tue_id, 'Tuesday', 'IN_PROGRESS'),
        (thu_id, 'Thursday', 'ASSIGNED'),
        (asg_sat.get_json()['assignment']['id'], 'Saturday', 'ASSIGNED'),
    ]

    # Driver cannot start Thursday while Tuesday is IN_PROGRESS
    assert client.post(f'/api/driver/routes/{thu_id}/start', headers={'Authorization': f'Bearer {drv_tok}'}).status_code == 409

    # GPS updates continue against Tuesday
    gps = client.post('/api/driver/telemetry_sync', json={
        'lat': 23.021, 'lng': 72.521, 'truck_id': 1, 'driver_id': drv1_id, 'route_session_id': tue_sess
    }, headers={'Authorization': f'Bearer {drv_tok}'})
    assert gps.status_code == 200

    # 5. Admin deploys another template (Friday) -> neither Tuesday nor Thursday is disturbed
    with client.session_transaction() as sess:
        sess['user_id'] = admin_id
        sess['role'] = 'ADMIN'
    fri_tpl = _seed_tpl('Prot Friday Deploy', [
        {'id': 7401, 'master_customer_id': 7401, 'name': 'Fri Stop', 'address': '1 Fri Rd', 'lat': 23.3, 'lng': 72.8, 'truck_id': 1, 'stop_number': 1},
    ])
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        assert client.post(f'/api/deploy_template/{fri_tpl}?mode=deploy').status_code == 200

    # 6. Complete Tuesday's final stop -> GPS shuts down -> Thursday becomes available and starts cleanly
    with client.session_transaction() as sess:
        sess.clear()
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        m2 = client.post('/api/mark_stop_status', json={
            'truck_id': 1, 'stop_id': 7102, 'status': 'COMPLETED',
            'assignment_id': tue_id, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'})
        assert m2.status_code == 200
        assert m2.get_json()['route_completed'] is True
        assert m2.get_json()['auto_offline'] is True

        st_thu = client.post(f'/api/driver/routes/{thu_id}/start', headers={'Authorization': f'Bearer {drv_tok}'})
        assert st_thu.status_code == 200
        assert st_thu.get_json()['assignment']['status'] == 'IN_PROGRESS'
        with app.app_context():
            assert [s.name for s in Customer.query.filter_by(truck_id=1).all()] == ['Thu Stop 1']


def test_concurrent_upcoming_assignment_and_start_cannot_corrupt_active_route(protect_client):
    client, admin_id, drv1_id = protect_client
    tue_tpl = _seed_tpl('Prot Tuesday Route', [
        {'id': 7501, 'master_customer_id': 7501, 'name': 'Tue Conc', 'address': '1 T', 'lat': 23.01, 'lng': 72.51, 'truck_id': 1, 'stop_number': 1},
    ])
    thu_tpl = _seed_tpl('Prot Thursday Route', [
        {'id': 7502, 'master_customer_id': 7502, 'name': 'Thu Conc', 'address': '2 T', 'lat': 23.11, 'lng': 72.61, 'truck_id': 1, 'stop_number': 1},
    ])
    r_tue = client.post('/api/admin/driver_assignments', json={'driver_id': drv1_id, 'template_id': tue_tpl, 'day_label': 'Tuesday'})
    tue_id = r_tue.get_json()['assignment']['id']
    with app.app_context():
        drv_tok = generate_auth_token(db.session.get(User, drv1_id))
    with client.session_transaction() as sess:
        sess.clear()
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        assert client.post(f'/api/driver/routes/{tue_id}/start', headers={'Authorization': f'Bearer {drv_tok}'}).status_code == 200

    results = []
    def _assign_thu():
        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess['user_id'] = admin_id
                sess['role'] = 'ADMIN'
            with patch('waste_route_optimizer.get_firebase_token', return_value=None):
                r = c.post('/api/assign_route', json={'driver_id': drv1_id, 'template_id': thu_tpl, 'truck_id': 1})
                results.append(('assign', r.status_code))

    def _start_tue():
        with app.test_client() as c:
            with patch('waste_route_optimizer.get_firebase_token', return_value=None):
                r = c.post(f'/api/driver/routes/{tue_id}/start', headers={'Authorization': f'Bearer {drv_tok}'})
                results.append(('start', r.status_code))

    th1 = threading.Thread(target=_assign_thu)
    th2 = threading.Thread(target=_start_tue)
    th1.start(); th2.start(); th1.join(); th2.join()

    assert all(code == 200 for _, code in results)
    with app.app_context():
        tue_da = db.session.get(DriverRouteAssignment, tue_id)
        assert tue_da.status == 'IN_PROGRESS'
        assert tue_da.is_active_session is True
        assert [s.name for s in Customer.query.filter_by(truck_id=1).all()] == ['Tue Conc']
