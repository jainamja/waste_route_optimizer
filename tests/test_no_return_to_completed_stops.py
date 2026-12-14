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
    sync_firebase_to_sql,
)


@pytest.fixture
def monotonic_client():
    app.config['TESTING'] = True

    with app.app_context():
        db.create_all()
        RouteDeployment.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        SavedTemplate.query.filter(
            SavedTemplate.name.in_(['Mono Route', 'Mono Upcoming Route'])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['mono_admin', 'mono_drv'])).delete(synchronize_session=False)
        db.session.commit()

        admin = User(username='mono_admin', password_hash='x', role='ADMIN', name='Mono Admin', is_superadmin=True)
        drv = User(username='mono_drv', password_hash='x', role='DRIVER', name='Mono Driver', truck_id=1)
        db.session.add_all([admin, drv])
        db.session.commit()
        admin_id = admin.id
        drv_id = drv.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['role'] = 'ADMIN'
        yield client, admin_id, drv_id

    with app.app_context():
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        Customer.query.delete()
        SavedTemplate.query.filter(SavedTemplate.name.like('Mono %')).delete(synchronize_session=False)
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


def test_completed_stops_never_revert_on_stale_firebase_refresh_or_duplicate_calls(monotonic_client):
    client, admin_id, drv_id = monotonic_client

    # Includes two distinct stops at the same address, a skipped stop, a cancelled+bag stop, and Stop 3
    tpl_id = _seed_tpl('Mono Route', [
        {'id': 3101, 'master_customer_id': 3101, 'name': 'Unit A', 'address': '10 Shared Plaza', 'lat': 23.010, 'lng': 72.510, 'truck_id': 1, 'stop_number': 1},
        {'id': 3102, 'master_customer_id': 3102, 'name': 'Unit B', 'address': '10 Shared Plaza', 'lat': 23.010, 'lng': 72.510, 'truck_id': 1, 'stop_number': 2},
        {'id': 3103, 'master_customer_id': 3103, 'name': 'Stop Skip', 'address': '20 Oak St', 'lat': 23.020, 'lng': 72.520, 'truck_id': 1, 'stop_number': 3},
        {'id': 3104, 'master_customer_id': 3104, 'name': 'Cancel Bag', 'address': '30 Pine St', 'lat': 23.030, 'lng': 72.530, 'truck_id': 1, 'stop_number': 4, 'confirmation': 'CANCELLED', 'deliver_bag': True},
        {'id': 3105, 'master_customer_id': 3105, 'name': 'Stop Final', 'address': '40 Elm St', 'lat': 23.040, 'lng': 72.540, 'truck_id': 1, 'stop_number': 5},
    ])
    up_tpl_id = _seed_tpl('Mono Upcoming Route', [
        {'id': 3201, 'master_customer_id': 3201, 'name': 'Next Day Stop', 'address': '50 Next St', 'lat': 23.050, 'lng': 72.550, 'truck_id': 1, 'stop_number': 1},
    ])

    assign_res = client.post('/api/admin/driver_assignments', json={
        'driver_id': drv_id, 'template_id': tpl_id, 'day_label': 'Tuesday'
    })
    assert assign_res.status_code in (200, 201)
    tue_aid = assign_res.get_json()['assignment']['id']

    with app.app_context():
        drv_tok = generate_auth_token(db.session.get(User, drv_id))

    class _FakeResp:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self._payload = payload or {}

        def json(self):
            return self._payload

    with client.session_transaction() as sess:
        sess.clear()

    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        st = client.post(f'/api/driver/routes/{tue_aid}/start', headers={'Authorization': f'Bearer {drv_tok}'})
        assert st.status_code == 200
        tue_sess = st.get_json()['route_session_id']

        # 1. Complete Stop 1 (Unit A at 10 Shared Plaza) -> Unit B at same address stays PENDING
        c1 = client.post('/api/mark_stop_status', json={
            'truck_id': 1, 'stop_id': 3101, 'status': 'COMPLETED',
            'assignment_id': tue_aid, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'})
        assert c1.status_code == 200
        assert c1.get_json()['route_completed'] is False
        assert c1.get_json()['remaining_pending'] == 4

        # 2. Duplicate completion request is idempotent
        dup = client.post('/api/mark_stop_status', json={
            'truck_id': 1, 'stop_id': 3101, 'status': 'COMPLETED',
            'assignment_id': tue_aid, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'})
        assert dup.status_code == 200
        assert dup.get_json()['already_completed'] is True

        # 3. Complete Stop 2 (Unit B) & Skip Stop 3
        c2 = client.post('/api/mark_stop_status', json={
            'truck_id': 1, 'stop_id': 3102, 'status': 'COMPLETED',
            'assignment_id': tue_aid, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'})
        assert c2.status_code == 200
        s3 = client.post('/api/mark_stop_status', json={
            'truck_id': 1, 'stop_id': 3103, 'status': 'SKIPPED',
            'assignment_id': tue_aid, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'})
        assert s3.status_code == 200
        assert s3.get_json()['remaining_pending'] == 2  # Cancel Bag (3104) + Stop Final (3105)

    # 4. Stale Firebase payload saying Stop 1/2/3 are PENDING MUST NOT revert SQLite statuses!
    stale_fb = {
        'route_1': {
            'stops': {
                '3101': {'name': 'Unit A', 'status': 'PENDING'},
                '3102': {'name': 'Unit B', 'status': 'PENDING'},
                '3103': {'name': 'Stop Skip', 'status': 'PENDING'},
                '3104': {'name': 'Cancel Bag', 'status': 'PENDING'},
                '3105': {'name': 'Stop Final', 'status': 'PENDING'},
            }
        }
    }
    with patch('waste_route_optimizer.get_firebase_token', return_value='fake_tok'), \
         patch('waste_route_optimizer._fb_http_get', return_value=_FakeResp(200, stale_fb)), \
         patch('waste_route_optimizer._fb_http_patch', return_value=_FakeResp(200, {})) as mock_fb_push:
        with app.app_context():
            sync_firebase_to_sql(force=True)
        # Verify monotonic forward push repaired Firebase
        assert mock_fb_push.called

        # Verify /api/data (refresh / logout-login / app restart) still shows 3101 COMPLETED, 3102 COMPLETED, 3103 SKIPPED
        d_data = client.get('/api/data', headers={'Authorization': f'Bearer {drv_tok}'}).get_json()
        by_id = {c['id']: c['status'] for c in d_data['customers']}
        assert by_id == {
            3101: 'COMPLETED',
            3102: 'COMPLETED',
            3103: 'SKIPPED',
            3104: 'PENDING',
            3105: 'PENDING',
        }

        # Verify snapshot also persisted completion statuses
        with app.app_context():
            da = db.session.get(DriverRouteAssignment, tue_aid)
            snap = db.session.get(SavedTemplate, da.snapshot_template_id)
            snap_by_id = {int(s['id']): s['status'] for s in json.loads(snap.customers_json)}
            assert snap_by_id[3101] == 'COMPLETED'
            assert snap_by_id[3102] == 'COMPLETED'
            assert snap_by_id[3103] == 'SKIPPED'

    # 5. GPS update and Admin assigning upcoming route do not alter stop statuses
    assert client.post('/api/driver/telemetry_sync', json={
        'lat': 23.031, 'lng': 72.531, 'truck_id': 1, 'driver_id': drv_id, 'route_session_id': tue_sess,
    }, headers={'Authorization': f'Bearer {drv_tok}'}).status_code == 200

    with client.session_transaction() as sess:
        sess['user_id'] = admin_id
        sess['role'] = 'ADMIN'
    assert client.post('/api/admin/driver_assignments', json={
        'driver_id': drv_id, 'template_id': up_tpl_id, 'day_label': 'Wednesday'
    }).status_code in (200, 201)

    with client.session_transaction() as sess:
        sess.clear()
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        # Complete remaining actionable stops (Cancel Bag + Stop Final)
        c4 = client.post('/api/mark_stop_status', json={
            'truck_id': 1, 'stop_id': 3104, 'status': 'COMPLETED',
            'assignment_id': tue_aid, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'})
        assert c4.status_code == 200 and c4.get_json()['route_completed'] is False

        c5 = client.post('/api/mark_stop_status', json={
            'truck_id': 1, 'stop_id': 3105, 'status': 'COMPLETED',
            'assignment_id': tue_aid, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'})
        assert c5.status_code == 200 and c5.get_json()['route_completed'] is True

        # Historical snapshot retains all completed/skipped stop details
        with app.app_context():
            da_done = db.session.get(DriverRouteAssignment, tue_aid)
            assert da_done.status == 'COMPLETED'
            snap_done = json.loads(db.session.get(SavedTemplate, da_done.snapshot_template_id).customers_json)
            assert all(s['status'] in ('COMPLETED', 'SKIPPED') for s in snap_done)


def test_concurrent_stop_completions_preserve_all_progress(monotonic_client):
    client, admin_id, drv_id = monotonic_client
    tpl_id = _seed_tpl('Mono Route', [
        {'id': 3301, 'master_customer_id': 3301, 'name': 'Conc 1', 'address': '1 St', 'lat': 23.01, 'lng': 72.51, 'truck_id': 1, 'stop_number': 1},
        {'id': 3302, 'master_customer_id': 3302, 'name': 'Conc 2', 'address': '2 St', 'lat': 23.02, 'lng': 72.52, 'truck_id': 1, 'stop_number': 2},
    ])
    aid = client.post('/api/admin/driver_assignments', json={'driver_id': drv_id, 'template_id': tpl_id, 'day_label': 'Tuesday'}).get_json()['assignment']['id']
    with app.app_context():
        drv_tok = generate_auth_token(db.session.get(User, drv_id))
    with client.session_transaction() as sess:
        sess.clear()
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        tue_sess = client.post(f'/api/driver/routes/{aid}/start', headers={'Authorization': f'Bearer {drv_tok}'}).get_json()['route_session_id']

    codes = []
    def _done(sid):
        with app.test_client() as c:
            with patch('waste_route_optimizer.get_firebase_token', return_value=None):
                r = c.post('/api/mark_stop_status', json={
                    'truck_id': 1, 'stop_id': sid, 'status': 'COMPLETED',
                    'assignment_id': aid, 'route_session_id': tue_sess,
                }, headers={'Authorization': f'Bearer {drv_tok}'})
                codes.append(r.status_code)

    t1 = threading.Thread(target=_done, args=(3301,))
    t2 = threading.Thread(target=_done, args=(3302,))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert codes == [200, 200]
    with app.app_context():
        assert [c.status for c in Customer.query.filter_by(truck_id=1).all()] == ['COMPLETED', 'COMPLETED']


def test_driver_ui_monotonic_local_terminal_store_contracts():
    root = os.path.dirname(os.path.dirname(__file__))
    for rel in [
        os.path.join('templates', 'driver_view.html'),
        os.path.join('src', 'index.html'),
        os.path.join('android', 'app', 'src', 'main', 'assets', 'public', 'index.html'),
    ]:
        html = open(os.path.join(root, rel), encoding='utf-8').read()
        assert '_getLocalTerminalStops' in html
        assert '_recordLocalTerminalStops' in html
        assert '_markLocalStopsSynced' in html
        assert '_rollbackLocalTerminalStops' in html
