import json
import os
import sys
import time
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from waste_route_optimizer import (
    app,
    db,
    User,
    Customer,
    SavedTemplate,
    MasterCustomer,
    DriverLiveState,
    DriverRouteAssignment,
    TruckTelemetryHistory,
    RevokedToken,
    generate_auth_token,
    sync_firebase_to_sql,
)


@pytest.fixture
def feature_client():
    app.config['TESTING'] = True
    with app.app_context():
        db.create_all()
        RevokedToken.query.delete()
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        TruckTelemetryHistory.query.delete()
        Customer.query.delete()
        MasterCustomer.query.filter(MasterCustomer.phone.like('9888%')).delete(synchronize_session=False)
        SavedTemplate.query.filter(
            SavedTemplate.name.in_([
                'Tuesday Route', 'Wednesday Route', 'Thursday Route',
                'Tuesday Test Route', 'Wednesday Test Route'
            ])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['feat_admin', '9888000001', '9888000002'])).delete(synchronize_session=False)
        db.session.commit()

        admin = User(
            username='feat_admin',
            password_hash=generate_password_hash('AdminPass123!'),
            role='ADMIN',
            is_superadmin=True,
            is_active=True,
            name='Feature Admin',
        )
        d1 = User(
            username='9888000001',
            password_hash=generate_password_hash('DrvPass123!'),
            role='DRIVER',
            is_active=True,
            name='Anil Driver',
            truck_id=1,
        )
        d2 = User(
            username='9888000002',
            password_hash=generate_password_hash('DrvPass123!'),
            role='DRIVER',
            is_active=True,
            name='Other Driver',
            truck_id=2,
        )
        db.session.add_all([admin, d1, d2])
        db.session.commit()
        ids = (admin.id, d1.id, d2.id)

    with app.test_client() as client:
        yield client, ids[0], ids[1], ids[2]


def _login_admin(client, admin_id):
    with client.session_transaction() as sess:
        sess['user_id'] = admin_id
        sess['user_role'] = 'ADMIN'
        sess['username'] = 'feat_admin'
        sess['auth_version'] = 1


def _seed_tpl(name, stops):
    with app.app_context():
        t = SavedTemplate(
            name=name,
            metadata_json=json.dumps({'start_coords': json.dumps(['23.02, 72.52']), 'end_coords': json.dumps(['23.08, 72.58'])}),
            customers_json=json.dumps(stops),
            is_assigned_instance=False,
        )
        db.session.add(t)
        db.session.commit()
        return t.id


def test_feature1_and_feature2_multiday_and_final_stop_gps_shutdown(feature_client):
    client, admin_id, d1_id, d2_id = feature_client
    _login_admin(client, admin_id)

    tue_id = _seed_tpl('Tuesday Route', [
        {'id': 8101, 'name': 'Tue Stop 1', 'address': '1 T St', 'lat': 23.03, 'lng': 72.53, 'truck_id': 1, 'stop_number': 1},
        {'id': 8102, 'name': 'Tue Stop 2 Bag', 'address': '2 T St', 'lat': 23.04, 'lng': 72.54, 'truck_id': 1, 'stop_number': 2, 'confirmation': 'CANCELLED', 'deliver_bag': True},
    ])
    wed_id = _seed_tpl('Wednesday Route', [
        {'id': 8201, 'name': 'Wed Stop 1', 'address': '1 W St', 'lat': 23.05, 'lng': 72.55, 'truck_id': 1, 'stop_number': 1},
    ])
    _seed_tpl('Thursday Route', [
        {'id': 8301, 'name': 'Thu Stop 1', 'address': '1 Th St', 'lat': 23.06, 'lng': 72.56, 'truck_id': 1, 'stop_number': 1},
    ])

    with app.app_context():
        tok1 = generate_auth_token(db.session.get(User, d1_id))
        tok2 = generate_auth_token(db.session.get(User, d2_id))

    # Admin assigns ONLY Tuesday to Driver 1 (Thursday remains NOT ASSIGNED YET)
    r_assign_tue = client.post('/api/admin/driver_assignments', json={'driver_id': d1_id, 'template_id': tue_id, 'day_label': 'Tuesday'})
    assert r_assign_tue.status_code == 201
    tue_assign_id = r_assign_tue.get_json()['assignment']['id']

    # Duplicate Tuesday assignment rejected (409)
    r_dup = client.post('/api/admin/driver_assignments', json={'driver_id': d1_id, 'template_id': tue_id, 'day_label': 'Tuesday'})
    assert r_dup.status_code == 409

    # Driver 1 sees ONLY explicitly assigned Tuesday (unassigned weekdays like Monday/Wednesday/Thursday are NOT returned)
    r_list = client.get('/api/driver/routes', headers={'Authorization': f'Bearer {tok1}'})
    assert r_list.status_code == 200
    sched = {item['day_label']: item for item in r_list.get_json()['assignments']}
    assert list(sched.keys()) == ['Tuesday']
    assert sched['Tuesday']['status'] == 'ASSIGNED'
    assert 'Thursday' not in sched
    assert 'Monday' not in sched
    assert 'Wednesday' not in sched

    # Driver 2 cannot view or start Driver 1's assignment (403)
    assert client.get(f'/api/driver/routes/{tue_assign_id}', headers={'Authorization': f'Bearer {tok2}'}).status_code == 403
    assert client.post(f'/api/driver/routes/{tue_assign_id}/start', headers={'Authorization': f'Bearer {tok2}'}).status_code == 403

    # Driver 1 views Tuesday route without starting GPS
    r_prev = client.get(f'/api/driver/routes/{tue_assign_id}', headers={'Authorization': f'Bearer {tok1}'})
    assert r_prev.status_code == 200
    assert len(r_prev.get_json()['customers']) == 2

    # Driver 1 starts Tuesday route -> creates active session
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        r_start = client.post(f'/api/driver/routes/{tue_assign_id}/start', headers={'Authorization': f'Bearer {tok1}'})
    assert r_start.status_code == 200
    tue_sess_id = r_start.get_json()['route_session_id']
    tue_stop_ids = [c['id'] for c in r_start.get_json()['customers']]

    # Driver 1 & Driver 2 both send live GPS heartbeats -> both ONLINE
    now_ms = int(time.time() * 1000)
    assert client.post('/api/driver/heartbeat', headers={'Authorization': f'Bearer {tok1}'}, json={
        'truck_id': 1, 'status': 'online', 'route_session_id': tue_sess_id,
        'location_available': True, 'latitude': 23.03, 'longitude': 72.53, 'capture_time': now_ms
    }).status_code == 200
    assert client.post('/api/driver/heartbeat', headers={'Authorization': f'Bearer {tok2}'}, json={
        'truck_id': 2, 'status': 'online', 'location_available': True,
        'latitude': 23.07, 'longitude': 72.57, 'capture_time': now_ms
    }).status_code == 200

    # Admin assigns Wednesday while Tuesday is IN_PROGRESS -> Tuesday stays uninterrupted
    r_assign_wed = client.post('/api/admin/driver_assignments', json={'driver_id': d1_id, 'template_id': wed_id, 'day_label': 'Wednesday'})
    assert r_assign_wed.status_code == 201
    wed_assign_id = r_assign_wed.get_json()['assignment']['id']

    with app.app_context():
        assert db.session.get(DriverRouteAssignment, tue_assign_id).status == 'IN_PROGRESS'
        assert Customer.query.filter_by(truck_id=1).count() == 2

    # Complete non-final stop 1 -> cancelled-with-bag stop 2 still actionable -> GPS stays ONLINE
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        r_m1 = client.post('/api/mark_stop_status', headers={'Authorization': f'Bearer {tok1}'}, json={
            'truck_id': 1, 'stop_id': tue_stop_ids[0], 'status': 'COMPLETED'
        })
    assert r_m1.status_code == 200
    assert r_m1.get_json()['route_completed'] is False
    assert r_m1.get_json()['remaining_pending'] == 1

    # Complete final actionable stop 2 (deliver_bag=True) -> auto GPS shutdown!
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        r_m2 = client.post('/api/mark_stop_status', headers={'Authorization': f'Bearer {tok1}'}, json={
            'truck_id': 1, 'stop_id': tue_stop_ids[1], 'status': 'COMPLETED'
        })
    assert r_m2.status_code == 200
    assert r_m2.get_json()['route_completed'] is True
    assert r_m2.get_json()['auto_offline'] is True

    # Driver 1 is OFFLINE, Driver 2 remains ONLINE, and Wednesday assignment is preserved
    fleet = client.get('/api/live_fleet_status').get_json()['fleet_telemetry']
    assert fleet['1']['status'] == 'offline'
    assert fleet['1']['isOnline'] is False
    assert fleet['1']['currentLat'] is None
    assert fleet['2']['status'] == 'online'
    assert fleet['2']['isOnline'] is True

    # Completed Tuesday route disappears from driver's /api/driver/routes, cannot be viewed/restarted,
    # while Wednesday (ASSIGNED) stays visible and Admin still sees Tuesday COMPLETED in history!
    r_list_after_tue = client.get('/api/driver/routes', headers={'Authorization': f'Bearer {tok1}'})
    assert r_list_after_tue.status_code == 200
    assert [a['day_label'] for a in r_list_after_tue.get_json()['assignments']] == ['Wednesday']
    assert client.get(f'/api/driver/routes/{tue_assign_id}', headers={'Authorization': f'Bearer {tok1}'}).status_code == 404
    assert client.post(f'/api/driver/routes/{tue_assign_id}/start', headers={'Authorization': f'Bearer {tok1}'}).status_code == 400

    adm_hist = client.get(f'/api/admin/driver_assignments?driver_id={d1_id}').get_json()['assignments']
    adm_by_day = {a['day_label']: a for a in adm_hist}
    assert adm_by_day['Tuesday']['status'] == 'COMPLETED'
    assert adm_by_day['Tuesday']['completed_at'] is not None
    assert adm_by_day['Wednesday']['status'] == 'ASSIGNED'

    # Stale heartbeat for completed Tuesday session does NOT restore ONLINE
    stale_hb = client.post('/api/driver/heartbeat', headers={'Authorization': f'Bearer {tok1}'}, json={
        'truck_id': 1, 'status': 'online', 'route_session_id': tue_sess_id,
        'location_available': True, 'latitude': 23.039, 'longitude': 72.539, 'capture_time': int(time.time() * 1000)
    })
    assert stale_hb.status_code == 200
    assert stale_hb.get_json()['route_completed'] is True
    assert client.get('/api/live_fleet_status').get_json()['fleet_telemetry']['1']['isOnline'] is False

    # Firebase reconnect cannot restore ONLINE
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        with app.app_context():
            sync_firebase_to_sql(force=True)
    assert client.get('/api/live_fleet_status').get_json()['fleet_telemetry']['1']['isOnline'] is False

    # Driver 1 is still logged in and can now start Wednesday -> tracking resumes cleanly!
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        r_start_wed = client.post(f'/api/driver/routes/{wed_assign_id}/start', headers={'Authorization': f'Bearer {tok1}'})
    assert r_start_wed.status_code == 200
    wed_sess_id = r_start_wed.get_json()['route_session_id']
    assert wed_sess_id != tue_sess_id

    assert client.post('/api/driver/heartbeat', headers={'Authorization': f'Bearer {tok1}'}, json={
        'truck_id': 1, 'status': 'online', 'route_session_id': wed_sess_id,
        'location_available': True, 'latitude': 23.051, 'longitude': 72.551, 'capture_time': int(time.time() * 1000)
    }).status_code == 200
    assert client.get('/api/live_fleet_status').get_json()['fleet_telemetry']['1']['isOnline'] is True


def test_feature3_master_customer_sync_and_color_coded_map(feature_client):
    client, admin_id, d1_id, _ = feature_client
    _login_admin(client, admin_id)

    with app.app_context():
        mc1 = MasterCustomer(name='Shared Cust', address='10 Old Rd', phone='9888111111', lat=23.02, lng=72.52)
        mc2 = MasterCustomer(name='Unassigned Cust', address='20 Free Rd', phone='9888222222', lat=23.03, lng=72.53)
        mc3 = MasterCustomer(name='No Coord Cust', address='30 Blank Rd', phone='9888333333', lat=None, lng=None)
        db.session.add_all([mc1, mc2, mc3])
        db.session.commit()
        mc1_id, mc2_id, mc3_id = mc1.id, mc2.id, mc3.id

        snap = SavedTemplate(
            name='Completed Historical Snapshot',
            metadata_json='{}',
            customers_json=json.dumps([{'id': 777, 'master_customer_id': mc1_id, 'name': 'Shared Cust', 'address': '10 Old Rd', 'status': 'COMPLETED', 'truck_id': 1, 'stop_number': 1}]),
            is_assigned_instance=True,
        )
        db.session.add(snap)
        db.session.commit()
        snap_id = snap.id

    tue_id = _seed_tpl('Tuesday Test Route', [
        {'id': mc1_id, 'master_customer_id': mc1_id, 'name': 'Shared Cust', 'address': '10 Old Rd', 'lat': 23.02, 'lng': 72.52, 'truck_id': 1, 'stop_number': 1},
        {'id': 9999, 'master_customer_id': 9999, 'name': 'Unrelated Stop', 'address': '99 Other Rd', 'lat': 23.09, 'lng': 72.59, 'truck_id': 1, 'stop_number': 2},
    ])
    wed_id = _seed_tpl('Wednesday Test Route', [
        {'id': mc1_id, 'master_customer_id': mc1_id, 'name': 'Shared Cust', 'address': '10 Old Rd', 'lat': 23.02, 'lng': 72.52, 'truck_id': 1, 'stop_number': 1},
    ])

    # Edit MasterCustomer mc1 -> automatically syncs to BOTH Tuesday & Wednesday SavedTemplates, preserving stop order & snapshots
    upd = client.put(f'/api/master_customers/{mc1_id}', json={
        'name': 'Shared Cust Updated',
        'address': '10 New Ave',
        'phone': '9888999999',
        'lat': 23.111,
        'lng': 72.611,
    })
    assert upd.status_code == 200
    assert upd.get_json()['synced_templates'] == 2

    with app.app_context():
        tue_stops = json.loads(db.session.get(SavedTemplate, tue_id).customers_json)
        assert tue_stops[0]['name'] == 'Shared Cust Updated'
        assert tue_stops[0]['address'] == '10 New Ave'
        assert tue_stops[0]['lat'] == pytest.approx(23.111, abs=1e-5)
        assert tue_stops[0]['stop_number'] == 1
        assert tue_stops[1]['name'] == 'Unrelated Stop'
        assert tue_stops[1]['stop_number'] == 2
        # Historical assigned snapshot was NOT mutated
        snap_stops = json.loads(db.session.get(SavedTemplate, snap_id).customers_json)
        assert snap_stops[0]['name'] == 'Shared Cust'

    # Map data endpoint verifies colors, multi-membership, unassigned color, and missing coords count
    map_res = client.get('/api/master_customers/map_data')
    assert map_res.status_code == 200
    mdata = map_res.get_json()
    assert mdata['unassigned_color'] == '#dc2626'
    assert mdata['missing_coords_count'] >= 1
    assert mdata['multi_template_count'] >= 1

    by_id = {c['id']: c for c in mdata['customers']}
    assert by_id[mc1_id]['is_multi_template'] is True
    assert set(by_id[mc1_id]['template_names']) == {'Tuesday Test Route', 'Wednesday Test Route'}
    assert by_id[mc1_id]['primary_color'] == '#2563eb'  # Tuesday Blue
    assert by_id[mc1_id]['lat'] == pytest.approx(23.111, abs=1e-5)
    assert by_id[mc2_id]['is_assigned'] is False
    assert by_id[mc2_id]['primary_color'] == '#dc2626'  # Unassigned Red
    assert by_id[mc3_id]['has_coords'] is False
    assert by_id[mc3_id]['lat'] is None
