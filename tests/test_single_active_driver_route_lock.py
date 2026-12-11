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
def lock_client():
    app.config['TESTING'] = True

    with app.app_context():
        db.create_all()
        RouteDeployment.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        SavedTemplate.query.filter(
            SavedTemplate.name.in_(['Lock Tue Route', 'Lock Wed Route', 'Lock Thu Admin Deploy'])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['lock_admin', 'lock_drv1'])).delete(synchronize_session=False)
        db.session.commit()

        admin = User(username='lock_admin', password_hash='x', role='ADMIN', name='Lock Admin', is_superadmin=True)
        drv1 = User(username='lock_drv1', password_hash='x', role='DRIVER', name='Lock Driver', truck_id=1)
        db.session.add_all([admin, drv1])
        db.session.commit()
        admin_id = admin.id
        drv1_id = drv1.id

    with app.test_client() as client:
        yield client, admin_id, drv1_id


def _create_assignment(admin_client, admin_id, drv_id, day_label, route_name, stops):
    with app.app_context():
        tpl = SavedTemplate(
            name=route_name,
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps(stops),
            is_assigned_instance=False,
        )
        db.session.add(tpl)
        db.session.commit()
        tpl_id = tpl.id

    with admin_client.session_transaction() as sess:
        sess['user_id'] = admin_id
        sess['role'] = 'ADMIN'
    res = admin_client.post('/api/admin/driver_assignments', json={
        'driver_id': drv_id,
        'template_id': tpl_id,
        'day_label': day_label,
    })
    assert res.status_code in (200, 201)
    return tpl_id, res.get_json()['assignment']['id']


def test_single_active_driver_route_lock_lifecycle(lock_client):
    client, admin_id, drv1_id = lock_client

    _create_assignment(client, admin_id, drv1_id, 'Tuesday', 'Lock Tue Route', [
        {'id': 6101, 'master_customer_id': 6101, 'name': 'Tue S1', 'address': '1 Tue St', 'lat': 23.01, 'lng': 72.51, 'truck_id': 1, 'stop_number': 1},
        {'id': 6102, 'master_customer_id': 6102, 'name': 'Tue S2', 'address': '2 Tue St', 'lat': 23.02, 'lng': 72.52, 'truck_id': 1, 'stop_number': 2, 'confirmation': 'CANCELLED', 'deliver_bag': True},
    ])
    # Extract assignment ids cleanly
    with app.app_context():
        tue_id = DriverRouteAssignment.query.filter_by(driver_id=drv1_id, day_label='Tuesday').first().id
        drv1_tok = generate_auth_token(db.session.get(User, drv1_id))

    _, wed_id = _create_assignment(client, admin_id, drv1_id, 'Wednesday', 'Lock Wed Route', [
        {'id': 6201, 'master_customer_id': 6201, 'name': 'Wed S1', 'address': '1 Wed St', 'lat': 23.11, 'lng': 72.61, 'truck_id': 1, 'stop_number': 1},
    ])

    with client.session_transaction() as sess:
        sess.clear()

    # 1. Start Tuesday -> IN_PROGRESS and locked
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        st_res = client.post(f'/api/driver/routes/{tue_id}/start', headers={'Authorization': f'Bearer {drv1_tok}'})
        assert st_res.status_code == 200
        st_json = st_res.get_json()
        tue_sess = st_json['route_session_id']
        assert st_json['assignment']['status'] == 'IN_PROGRESS'

        # 2. Attempting to start Wednesday while Tuesday is IN_PROGRESS returns 409
        wed_try = client.post(f'/api/driver/routes/{wed_id}/start', headers={'Authorization': f'Bearer {drv1_tok}'})
        assert wed_try.status_code == 409
        wed_err = wed_try.get_json()
        assert wed_err['code'] == 'ROUTE_ALREADY_IN_PROGRESS'
        assert 'Lock Tue Route' in wed_err['error']

        # 3. Stop update targeting another assignment_id or route_session_id is rejected with 409
        bad_stop = client.post('/api/mark_stop_status', json={
            'truck_id': 1,
            'stop_id': 6101,
            'status': 'COMPLETED',
            'assignment_id': wed_id,
            'route_session_id': 'wrong_session_id',
        }, headers={'Authorization': f'Bearer {drv1_tok}'})
        assert bad_stop.status_code == 409

        # 4. Admin deploying another template does NOT unlock or overwrite Tuesday's active driver route
        with app.app_context():
            adm_tpl = SavedTemplate(
                name='Lock Thu Admin Deploy',
                metadata_json='{}',
                customers_json=json.dumps([{'id': 6301, 'name': 'Thu Admin Stop', 'lat': 23.2, 'lng': 72.7, 'truck_id': 1, 'stop_number': 1}]),
                is_assigned_instance=False,
            )
            db.session.add(adm_tpl)
            db.session.commit()
            adm_tpl_id = adm_tpl.id
        with client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['role'] = 'ADMIN'
        dep_res = client.post(f'/api/deploy_template/{adm_tpl_id}?mode=deploy')
        assert dep_res.status_code == 200

        with client.session_transaction() as sess:
            sess.clear()
        routes_after_deploy = client.get('/api/driver/routes', headers={'Authorization': f'Bearer {drv1_tok}'}).get_json()
        assert routes_after_deploy['active_assignment_id'] == tue_id
        assert routes_after_deploy['active_route_session_id'] == tue_sess

        # 5. Complete stop 1 -> stop 2 is CANCELLED+deliver_bag=True so route stays IN_PROGRESS
        s1_res = client.post('/api/mark_stop_status', json={
            'truck_id': 1, 'stop_id': 6101, 'status': 'COMPLETED',
            'assignment_id': tue_id, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv1_tok}'})
        assert s1_res.status_code == 200
        assert s1_res.get_json()['route_completed'] is False

        # Still locked against starting Wednesday
        assert client.post(f'/api/driver/routes/{wed_id}/start', headers={'Authorization': f'Bearer {drv1_tok}'}).status_code == 409

        # 6. Complete final actionable stop (6102) -> route COMPLETED, auto_offline=True, Wednesday unlocks
        s2_res = client.post('/api/mark_stop_status', json={
            'truck_id': 1, 'stop_id': 6102, 'status': 'COMPLETED',
            'assignment_id': tue_id, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv1_tok}'})
        assert s2_res.status_code == 200
        s2_json = s2_res.get_json()
        assert s2_json['route_completed'] is True
        assert s2_json['auto_offline'] is True

        # 7. Now Wednesday can be started cleanly
        wed_ok = client.post(f'/api/driver/routes/{wed_id}/start', headers={'Authorization': f'Bearer {drv1_tok}'})
        assert wed_ok.status_code == 200
        assert wed_ok.get_json()['assignment']['status'] == 'IN_PROGRESS'


def test_concurrent_route_start_requests_never_create_two_active_routes(lock_client):
    client, admin_id, drv1_id = lock_client
    _, tue_id = _create_assignment(client, admin_id, drv1_id, 'Tuesday', 'Lock Tue Route', [
        {'id': 6401, 'master_customer_id': 6401, 'name': 'Conc Tue', 'address': '1 C St', 'lat': 23.01, 'lng': 72.51, 'truck_id': 1, 'stop_number': 1},
    ])
    _, wed_id = _create_assignment(client, admin_id, drv1_id, 'Wednesday', 'Lock Wed Route', [
        {'id': 6402, 'master_customer_id': 6402, 'name': 'Conc Wed', 'address': '2 C St', 'lat': 23.02, 'lng': 72.52, 'truck_id': 1, 'stop_number': 1},
    ])
    with app.app_context():
        drv1_tok = generate_auth_token(db.session.get(User, drv1_id))

    statuses = []
    lock = threading.Lock()

    def _start(aid):
        with app.test_client() as c:
            with patch('waste_route_optimizer.get_firebase_token', return_value=None):
                r = c.post(f'/api/driver/routes/{aid}/start', headers={'Authorization': f'Bearer {drv1_tok}'})
                with lock:
                    statuses.append(r.status_code)

    t1 = threading.Thread(target=_start, args=(tue_id,))
    t2 = threading.Thread(target=_start, args=(wed_id,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert sorted(statuses) == [200, 409]
    with app.app_context():
        active_cnt = DriverRouteAssignment.query.filter_by(
            driver_id=drv1_id, status='IN_PROGRESS', is_active_session=True
        ).count()
        assert active_cnt == 1


def test_driver_ui_and_capacitor_navigation_lock_contracts():
    root = os.path.dirname(os.path.dirname(__file__))
    for rel in [
        os.path.join('templates', 'driver_view.html'),
        os.path.join('src', 'index.html'),
        os.path.join('android', 'app', 'src', 'main', 'assets', 'public', 'index.html'),
    ]:
        html = open(os.path.join(root, rel), encoding='utf-8').read()
        assert 'onDriverRoutesButtonClick()' in html
        assert 'showRouteAlreadyInProgressNotice' in html
        assert 'Route Already In Progress' in html
        assert 'Please complete your current route before starting another route.' in html
        assert "addEventListener('popstate'" in html
        assert 'window.activeInProgressAssignment' in html
