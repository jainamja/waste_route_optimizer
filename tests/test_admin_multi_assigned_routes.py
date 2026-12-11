import json
import os
import sys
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
    sync_firebase_to_sql,
)


@pytest.fixture
def multi_assign_client():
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
                'Tuesday Route', 'Wednesday Route', 'Thursday Route', 'Friday Admin Deploy'
            ])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['multi_admin', 'jainam_drv'])).delete(synchronize_session=False)
        db.session.commit()

        admin = User(username='multi_admin', password_hash='x', role='ADMIN', name='Multi Admin', is_superadmin=True)
        drv = User(username='jainam_drv', password_hash='x', role='DRIVER', name='Jainam', truck_id=2)
        db.session.add_all([admin, drv])
        db.session.commit()
        admin_id = admin.id
        drv_id = drv.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['role'] = 'ADMIN'
        yield client, admin_id, drv_id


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


def test_admin_assigned_routes_shows_all_three_independent_assignments(multi_assign_client):
    client, admin_id, drv_id = multi_assign_client

    tue_tpl = _seed_tpl('Tuesday Route', [
        {'id': 8101, 'master_customer_id': 8101, 'name': 'Tue 1', 'address': '1 T Rd', 'lat': 23.01, 'lng': 72.51, 'truck_id': 2, 'stop_number': 1},
        {'id': 8102, 'master_customer_id': 8102, 'name': 'Tue 2', 'address': '2 T Rd', 'lat': 23.02, 'lng': 72.52, 'truck_id': 2, 'stop_number': 2},
    ])
    wed_tpl = _seed_tpl('Wednesday Route', [
        {'id': 8201, 'master_customer_id': 8201, 'name': 'Wed 1', 'address': '1 W Rd', 'lat': 23.03, 'lng': 72.53, 'truck_id': 2, 'stop_number': 1},
        {'id': 8202, 'master_customer_id': 8202, 'name': 'Wed 2', 'address': '2 W Rd', 'lat': 23.04, 'lng': 72.54, 'truck_id': 2, 'stop_number': 2},
        {'id': 8203, 'master_customer_id': 8203, 'name': 'Wed 3', 'address': '3 W Rd', 'lat': 23.05, 'lng': 72.55, 'truck_id': 2, 'stop_number': 3},
    ])
    thu_tpl = _seed_tpl('Thursday Route', [
        {'id': 8301, 'master_customer_id': 8301, 'name': 'Thu 1', 'address': '1 Th Rd', 'lat': 23.06, 'lng': 72.56, 'truck_id': 2, 'stop_number': 1},
    ])

    r1 = client.post('/api/admin/driver_assignments', json={'driver_id': drv_id, 'template_id': tue_tpl, 'day_label': 'Tuesday'})
    r2 = client.post('/api/admin/driver_assignments', json={'driver_id': drv_id, 'template_id': wed_tpl, 'day_label': 'Wednesday'})
    r3 = client.post('/api/admin/driver_assignments', json={'driver_id': drv_id, 'template_id': thu_tpl, 'day_label': 'Thursday'})
    assert r1.status_code in (200, 201)
    assert r2.status_code in (200, 201)
    assert r3.status_code in (200, 201)
    tue_aid = r1.get_json()['assignment']['id']
    wed_aid = r2.get_json()['assignment']['id']
    thu_aid = r3.get_json()['assignment']['id']

    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        ar_res = client.get('/api/assigned_routes')
        assert ar_res.status_code == 200
        routes = ar_res.get_json()['assigned_routes']
        assert len(routes) == 3
        assert [(x['name'], x['driver_name'], x['truck_id'], x['stops_count'], x['pending_stops_count'], x['status']) for x in routes] == [
            ('Tuesday Route', 'Jainam', 2, 2, 2, 'ASSIGNED'),
            ('Wednesday Route', 'Jainam', 2, 3, 3, 'ASSIGNED'),
            ('Thursday Route', 'Jainam', 2, 1, 1, 'ASSIGNED'),
        ]

        # Start Tuesday -> Tuesday becomes IN_PROGRESS, Wednesday & Thursday stay ASSIGNED and locked
        with app.app_context():
            drv_tok = generate_auth_token(db.session.get(User, drv_id))
        with client.session_transaction() as sess:
            sess.clear()

        st_tue = client.post(f'/api/driver/routes/{tue_aid}/start', headers={'Authorization': f'Bearer {drv_tok}'})
        assert st_tue.status_code == 200
        tue_sess = st_tue.get_json()['route_session_id']
        assert client.post(f'/api/driver/routes/{wed_aid}/start', headers={'Authorization': f'Bearer {drv_tok}'}).status_code == 409

        # Complete 1 stop on Tuesday -> Tuesday shows 1/2 remaining; Wed & Thu unchanged
        m1 = client.post('/api/mark_stop_status', json={
            'truck_id': 2, 'stop_id': 8101, 'status': 'COMPLETED',
            'assignment_id': tue_aid, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'})
        assert m1.status_code == 200
        assert m1.get_json()['route_completed'] is False

        with client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['role'] = 'ADMIN'

        # Admin deploying Friday does NOT overwrite Jainam's 3 assignments
        fri_tpl = _seed_tpl('Friday Admin Deploy', [
            {'id': 8401, 'master_customer_id': 8401, 'name': 'Fri 1', 'address': '1 F Rd', 'lat': 23.1, 'lng': 72.6, 'truck_id': 1, 'stop_number': 1},
        ])
        assert client.post(f'/api/deploy_template/{fri_tpl}?mode=deploy').status_code == 200

        ar_mid = client.get('/api/assigned_routes').get_json()['assigned_routes']
        assert [(x['name'], x['stops_count'], x['pending_stops_count'], x['status']) for x in ar_mid] == [
            ('Tuesday Route', 2, 1, 'IN_PROGRESS'),
            ('Wednesday Route', 3, 3, 'ASSIGNED'),
            ('Thursday Route', 1, 1, 'ASSIGNED'),
        ]

        # Unassign ONLY Wednesday -> Tuesday (IN_PROGRESS) and Thursday (ASSIGNED) remain intact
        un_res = client.post('/api/unassign_route', json={'assignment_id': wed_aid})
        assert un_res.status_code == 200
        ar_after_un = client.get('/api/assigned_routes').get_json()['assigned_routes']
        assert [(x['name'], x['status']) for x in ar_after_un] == [
            ('Tuesday Route', 'IN_PROGRESS'),
            ('Thursday Route', 'ASSIGNED'),
        ]

        # Firebase sync does not merge or overwrite remaining assignments
        with app.app_context():
            sync_firebase_to_sql(force=True)
        ar_after_fb = client.get('/api/assigned_routes').get_json()['assigned_routes']
        assert [x['assignment_id'] for x in ar_after_fb] == [tue_aid, thu_aid]

        # Complete Tuesday's final stop -> Tuesday leaves active Assigned Routes; Thursday stays ASSIGNED & unlocks
        with client.session_transaction() as sess:
            sess.clear()
        m2 = client.post('/api/mark_stop_status', json={
            'truck_id': 2, 'stop_id': 8102, 'status': 'COMPLETED',
            'assignment_id': tue_aid, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'})
        assert m2.status_code == 200
        assert m2.get_json()['route_completed'] is True

        with client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['role'] = 'ADMIN'
        ar_final = client.get('/api/assigned_routes').get_json()['assigned_routes']
        assert [(x['assignment_id'], x['name'], x['status']) for x in ar_final] == [
            (thu_aid, 'Thursday Route', 'ASSIGNED'),
        ]

        # Driver can now start Thursday
        with client.session_transaction() as sess:
            sess.clear()
        st_thu = client.post(f'/api/driver/routes/{thu_aid}/start', headers={'Authorization': f'Bearer {drv_tok}'})
        assert st_thu.status_code == 200
        assert st_thu.get_json()['assignment']['status'] == 'IN_PROGRESS'


def test_admin_dashboard_assigned_routes_ui_contracts():
    html_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'templates', 'admin_dashboard.html')
    html = open(html_path, encoding='utf-8').read()
    assert 'data.assigned_routes.forEach' in html
    assert 'data-assignment-id="${assignArg}"' in html
    assert 'unassignRoute(${r.id},' in html
    assert 'assignment_id: assignmentId' in html
    tpl_block = html.split('data.templates.forEach(t => {')[1].split("document.getElementById('template-list').innerHTML")[0]
    assert 'assignTemplateToDriverPrompt' not in tpl_block
    assert 'Assign Driver' not in tpl_block
    assert 'viewTemplate(' in tpl_block
    assert 'deployTemplate(' in tpl_block
    assert 'editTemplate(' in tpl_block
    assert 'deleteTemplate(' in tpl_block
