import io
import json
import os
import sys
import threading
from unittest.mock import patch

import pandas as pd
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
def audit_client():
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
                'Audit Tuesday Route', 'Audit Wednesday Route', 'Audit Wednesday Updated', 'Audit Thursday Route'
            ])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['audit_admin', 'audit_drv1'])).delete(synchronize_session=False)
        db.session.commit()

        admin = User(username='audit_admin', password_hash='x', role='ADMIN', name='Audit Admin', is_superadmin=True)
        drv1 = User(username='audit_drv1', password_hash='x', role='DRIVER', name='Audit Driver', truck_id=1)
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
        SavedTemplate.query.filter(SavedTemplate.name.like('Audit %')).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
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


def test_full_acceptance_tuesday_wednesday_edit_thursday_deploy_isolation(audit_client):
    client, admin_id, drv1_id = audit_client

    tue_tpl = _seed_tpl('Audit Tuesday Route', [
        {'id': 4101, 'master_customer_id': 4101, 'name': 'Tue Alpha', 'address': '1 Tue', 'lat': 23.01, 'lng': 72.51, 'truck_id': 1, 'stop_number': 1},
        {'id': 4102, 'master_customer_id': 4102, 'name': 'Tue Beta', 'address': '2 Tue', 'lat': 23.02, 'lng': 72.52, 'truck_id': 1, 'stop_number': 2},
    ])
    wed_tpl = _seed_tpl('Audit Wednesday Route', [
        {'id': 4201, 'master_customer_id': 4201, 'name': 'Wed One', 'address': '1 Wed', 'lat': 23.11, 'lng': 72.61, 'truck_id': 1, 'stop_number': 1},
        {'id': 4202, 'master_customer_id': 4202, 'name': 'Wed Two', 'address': '2 Wed', 'lat': 23.12, 'lng': 72.62, 'truck_id': 1, 'stop_number': 2},
    ])
    thu_tpl = _seed_tpl('Audit Thursday Route', [
        {'id': 4301, 'master_customer_id': 4301, 'name': 'Thu Only', 'address': '1 Thu', 'lat': 23.21, 'lng': 72.71, 'truck_id': 1, 'stop_number': 1},
    ])

    r_tue = client.post('/api/admin/driver_assignments', json={'driver_id': drv1_id, 'template_id': tue_tpl, 'day_label': 'Tuesday'})
    tue_aid = r_tue.get_json()['assignment']['id']

    with app.app_context():
        drv_tok = generate_auth_token(db.session.get(User, drv1_id))

    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        # 1. Start Tuesday and complete Tue Alpha
        with client.session_transaction() as sess:
            sess.clear()
        st_tue = client.post(f'/api/driver/routes/{tue_aid}/start', headers={'Authorization': f'Bearer {drv_tok}'})
        assert st_tue.status_code == 200
        tue_sess = st_tue.get_json()['route_session_id']

        m1 = client.post('/api/mark_stop_status', json={
            'truck_id': 1, 'stop_id': 4101, 'status': 'COMPLETED',
            'assignment_id': tue_aid, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'})
        assert m1.status_code == 200
        assert m1.get_json()['route_completed'] is False

        # 2. Assign Wednesday while Tuesday is IN_PROGRESS
        with client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['role'] = 'ADMIN'
        r_wed = client.post('/api/admin/driver_assignments', json={'driver_id': drv1_id, 'template_id': wed_tpl, 'day_label': 'Wednesday'})
        assert r_wed.status_code in (200, 201)
        wed_aid = r_wed.get_json()['assignment']['id']
        wed_snap_id = r_wed.get_json()['assignment']['snapshot_template_id']
        assert tue_aid != wed_aid

    # 3. Open Edit on Wednesday (even if truck_id=1 is in URL!) -> MUST load ONLY Wednesday's stops, never Tuesday's
    with patch('waste_route_optimizer.get_firebase_token', return_value='fake_tok'), \
         patch('requests.put') as mock_fb_put, \
         patch('requests.patch') as mock_fb_patch:
        mock_fb_put.return_value.status_code = 200
        mock_fb_patch.return_value.status_code = 200

        edit_data = client.get(f'/api/data?assignment_id={wed_aid}&template_id={wed_snap_id}&truck_id=1').get_json()
        assert edit_data['isolated_snapshot'] is True
        assert edit_data['editing_assignment_id'] == wed_aid
        assert [c['name'] for c in edit_data['customers']] == ['Wed One', 'Wed Two']

        # Edit stop, add stop, reorder, remove stop, and save Wednesday -> ZERO Firebase writes & ZERO Tuesday changes
        upd_stop = client.post('/api/update_customer_details', json={
            'id': 4201, 'name': 'Wed One Edited', 'assignment_id': wed_aid
        })
        assert upd_stop.status_code == 200 and upd_stop.get_json()['isolated_snapshot'] is True

        add_res = client.post('/api/add_stop', json={
            'name': 'Wed Three Added', 'address': '3 Wed', 'lat': 23.13, 'lng': 72.63,
            'insert_mode': 'manual', 'target_sequence': 2, 'assignment_id': wed_aid,
        })
        assert add_res.status_code == 200 and add_res.get_json()['isolated_snapshot'] is True
        wed3_id = add_res.get_json()['customer_id']

        reord_res = client.post('/api/update_route_manual', json={
            'assignment_id': wed_aid,
            'routes': {'truck_1': [4202, wed3_id, 4201]},
        })
        assert reord_res.status_code == 200

        rem_res = client.post('/api/remove_stop', json={
            'customer_id': 4202, 'assignment_id': wed_aid,
        })
        assert rem_res.status_code == 200

        save_res = client.post('/api/save_template', json={
            'id': wed_snap_id, 'assignment_id': wed_aid,
            'name': 'Audit Wednesday Updated', 'is_edit_assigned': True,
        })
        assert save_res.status_code == 200 and save_res.get_json()['isolated_snapshot'] is True
        assert mock_fb_put.call_count == 0
        assert mock_fb_patch.call_count == 0

        # Export Wednesday -> exports ONLY Wednesday's edited stops
        exp_res = client.get(f'/download_excel?assignment_id={wed_aid}')
        assert exp_res.status_code == 200
        df = pd.read_excel(io.BytesIO(exp_res.data))
        assert list(df['name']) == ['Wed Three Added', 'Wed One Edited']

        # Original SavedTemplate for Wednesday remains unmodified
        with app.app_context():
            orig_wed = db.session.get(SavedTemplate, wed_tpl)
            assert [s['name'] for s in json.loads(orig_wed.customers_json)] == ['Wed One', 'Wed Two']

    # 4. Deploy Thursday while Tuesday is IN_PROGRESS and Wednesday is ASSIGNED
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        dep_thu = client.post(f'/api/deploy_template/{thu_tpl}?mode=deploy')
        assert dep_thu.status_code == 200
        thu_data = client.get('/api/data').get_json()
        assert [c['name'] for c in thu_data['customers']] == ['Thu Only']

        # Admin Assigned Routes shows Tuesday (IN_PROGRESS) and Wednesday (ASSIGNED)
        ar_list = client.get('/api/assigned_routes').get_json()['assigned_routes']
        assert [(a['assignment_id'], a['status'], a['stops_count'], a['pending_stops_count']) for a in ar_list] == [
            (tue_aid, 'IN_PROGRESS', 2, 1),
            (wed_aid, 'ASSIGNED', 2, 2),
        ]

        # Tuesday's live stops and progress remain 100% untouched
        with app.app_context():
            live_tue = Customer.query.filter_by(truck_id=1).order_by(Customer.stop_number.asc()).all()
            assert [(s.name, s.status) for s in live_tue] == [
                ('Tue Alpha', 'COMPLETED'),
                ('Tue Beta', 'PENDING'),
            ]

        # Driver still locked to Tuesday, cannot start Wednesday, GPS works on Tuesday
        with client.session_transaction() as sess:
            sess.clear()
        assert client.post(f'/api/driver/routes/{wed_aid}/start', headers={'Authorization': f'Bearer {drv_tok}'}).status_code == 409
        assert client.post('/api/driver/telemetry_sync', json={
            'lat': 23.025, 'lng': 72.525, 'truck_id': 1, 'driver_id': drv1_id, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'}).status_code == 200

        # Complete Tuesday final stop -> Tuesday COMPLETED & immutable, GPS shuts down, Wednesday starts with edited stops
        m2 = client.post('/api/mark_stop_status', json={
            'truck_id': 1, 'stop_id': 4102, 'status': 'COMPLETED',
            'assignment_id': tue_aid, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'})
        assert m2.status_code == 200 and m2.get_json()['route_completed'] is True and m2.get_json()['auto_offline'] is True

        # Completed historical route is immutable (409)
        with client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['role'] = 'ADMIN'
        assert client.post('/api/save_template', json={
            'assignment_id': tue_aid, 'name': 'Tamper', 'is_edit_assigned': True,
        }).status_code == 409
        assert client.post('/api/add_stop', json={
            'name': 'Tamper', 'lat': 23.0, 'lng': 72.5, 'assignment_id': tue_aid,
        }).status_code == 409

        # Ambiguous / missing route identities return 400 / 404
        assert client.get(f'/api/data?assignment_id={wed_aid}&template_id={tue_tpl}').status_code == 400
        assert client.get('/api/data?assignment_id=999999').status_code == 404

        # Start Wednesday -> loads Wednesday's edited stops cleanly!
        with client.session_transaction() as sess:
            sess.clear()
        st_wed = client.post(f'/api/driver/routes/{wed_aid}/start', headers={'Authorization': f'Bearer {drv_tok}'})
        assert st_wed.status_code == 200
        with app.app_context():
            wed_live = Customer.query.filter_by(truck_id=1).order_by(Customer.stop_number.asc()).all()
            assert [s.name for s in wed_live] == ['Wed Three Added', 'Wed One Edited']


def test_concurrent_edit_on_upcoming_route_and_progress_on_active_route(audit_client):
    client, admin_id, drv1_id = audit_client
    tue_tpl = _seed_tpl('Audit Tuesday Route', [
        {'id': 4401, 'master_customer_id': 4401, 'name': 'Tue C1', 'address': '1', 'lat': 23.01, 'lng': 72.51, 'truck_id': 1, 'stop_number': 1},
    ])
    wed_tpl = _seed_tpl('Audit Wednesday Route', [
        {'id': 4402, 'master_customer_id': 4402, 'name': 'Wed C1', 'address': '2', 'lat': 23.11, 'lng': 72.61, 'truck_id': 1, 'stop_number': 1},
    ])
    tue_aid = client.post('/api/admin/driver_assignments', json={'driver_id': drv1_id, 'template_id': tue_tpl, 'day_label': 'Tuesday'}).get_json()['assignment']['id']
    wed_aid = client.post('/api/admin/driver_assignments', json={'driver_id': drv1_id, 'template_id': wed_tpl, 'day_label': 'Wednesday'}).get_json()['assignment']['id']
    with app.app_context():
        drv_tok = generate_auth_token(db.session.get(User, drv1_id))
    with client.session_transaction() as sess:
        sess.clear()
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        st = client.post(f'/api/driver/routes/{tue_aid}/start', headers={'Authorization': f'Bearer {drv_tok}'})
        tue_sess = st.get_json()['route_session_id']

    codes = []
    def _edit_wed():
        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess['user_id'] = admin_id
                sess['role'] = 'ADMIN'
            r = c.post('/api/add_stop', json={
                'name': 'Wed Conc Stop', 'lat': 23.15, 'lng': 72.65,
                'insert_mode': 'manual', 'target_sequence': 1, 'assignment_id': wed_aid,
            })
            codes.append(('wed_edit', r.status_code))

    def _complete_tue():
        with app.test_client() as c:
            with patch('waste_route_optimizer.get_firebase_token', return_value=None):
                r = c.post('/api/mark_stop_status', json={
                    'truck_id': 1, 'stop_id': 4401, 'status': 'COMPLETED',
                    'assignment_id': tue_aid, 'route_session_id': tue_sess,
                }, headers={'Authorization': f'Bearer {drv_tok}'})
                codes.append(('tue_done', r.status_code))

    t1 = threading.Thread(target=_edit_wed)
    t2 = threading.Thread(target=_complete_tue)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert all(code == 200 for _, code in codes)


def test_edit_route_frontend_passes_assignment_id():
    root = os.path.dirname(os.path.dirname(__file__))
    adm_html = open(os.path.join(root, 'templates', 'admin_dashboard.html'), encoding='utf-8').read()
    live_html = open(os.path.join(root, 'templates', 'live_dashboard.html'), encoding='utf-8').read()
    assert 'editAssignedRoute(${r.id},' in adm_html
    assert 'assignment_id=${assignmentId}' in adm_html
    assert "urlParams.get('assignment_id')" in live_html
    assert "'&assignment_id=' + encodeURIComponent(window.editingAssignmentId)" in live_html
    assert "exportBtnEl.href = '/download_excel?assignment_id='" in live_html
