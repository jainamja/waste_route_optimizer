import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from waste_route_optimizer import (
    app,
    db,
    User,
    Truck,
    Customer,
    MasterCustomer,
    SavedTemplate,
    DriverRouteAssignment,
    DriverLiveState,
    generate_auth_token,
    sync_firebase_to_sql,
)


@pytest.fixture
def isolation_audit_client():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    with app.app_context():
        db.create_all()
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        Customer.query.delete()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username.in_(['iso_adm', 'iso_drv'])).delete(synchronize_session=False)
        Truck.query.filter(Truck.id == 1).delete(synchronize_session=False)
        db.session.commit()

        adm = User(
            username='iso_adm',
            password_hash=generate_password_hash('IsoAdm@2026!'),
            role='ADMIN',
            is_superadmin=True,
            is_active=True,
            name='Iso Admin',
        )
        t1 = Truck(id=1, name='Truck 1', is_active=True)
        drv = User(
            username='iso_drv',
            password_hash=generate_password_hash('IsoDrv@2026!'),
            role='DRIVER',
            is_active=True,
            name='Iso Driver',
            truck_id=1,
        )
        db.session.add_all([adm, t1, drv])
        db.session.commit()
        ids = {'adm_id': adm.id, 'drv_id': drv.id}

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['user_id'] = ids['adm_id']
            sess['role'] = 'ADMIN'
        yield client, ids

    with app.app_context():
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        Customer.query.delete()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username.in_(['iso_adm', 'iso_drv'])).delete(synchronize_session=False)
        Truck.query.filter(Truck.id == 1).delete(synchronize_session=False)
        db.session.commit()


class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


def test_full_tue_wed_thu_isolation_and_snapshot_protection(isolation_audit_client):
    client, ids = isolation_audit_client

    with app.app_context():
        mc = MasterCustomer(
            id=401,
            name='Shared Master Co',
            phone='9876500401',
            address='401 Shared Ave',
            lat=23.020,
            lng=72.570,
            customer_status='ACTIVE',
            geocode_quality='EXACT',
            coord_source='MANUAL',
        )
        tue_tpl = SavedTemplate(
            name='Tuesday Route',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps([
                {'id': 401, 'master_customer_id': 401, 'name': 'Shared Master Co', 'address': '401 Shared Ave', 'lat': 23.020, 'lng': 72.570, 'truck_id': 1, 'stop_number': 1},
                {'id': 1002, 'name': 'Tue Stop 2', 'address': '2 Tue Rd', 'lat': 23.021, 'lng': 72.571, 'truck_id': 1, 'stop_number': 2},
            ]),
            is_assigned_instance=False,
        )
        wed_tpl = SavedTemplate(
            name='Wednesday Route',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps([
                {'id': 401, 'master_customer_id': 401, 'name': 'Shared Master Co', 'address': '401 Shared Ave', 'lat': 23.020, 'lng': 72.570, 'truck_id': 1, 'stop_number': 1},
                {'id': 2002, 'name': 'Wed Stop 2', 'address': '2 Wed Rd', 'lat': 23.031, 'lng': 72.581, 'truck_id': 1, 'stop_number': 2},
            ]),
            is_assigned_instance=False,
        )
        thu_tpl = SavedTemplate(
            name='Thursday Route',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps([
                {'id': 3001, 'name': 'Thu Stop 1', 'address': '1 Thu Rd', 'lat': 23.041, 'lng': 72.591, 'truck_id': 1, 'stop_number': 1},
            ]),
            is_assigned_instance=False,
        )
        db.session.add_all([mc, tue_tpl, wed_tpl, thu_tpl])
        db.session.commit()
        tue_tid, wed_tid, thu_tid = tue_tpl.id, wed_tpl.id, thu_tpl.id
        drv_tok = generate_auth_token(db.session.get(User, ids['drv_id']))

    hdr_drv = {'Authorization': f'Bearer {drv_tok}'}

    # Assign Tuesday, Wednesday, and Thursday to the same driver
    r_tue = client.post('/api/admin/driver_assignments', json={'driver_id': ids['drv_id'], 'template_id': tue_tid, 'day_label': 'Tuesday'})
    r_wed = client.post('/api/admin/driver_assignments', json={'driver_id': ids['drv_id'], 'template_id': wed_tid, 'day_label': 'Wednesday'})
    r_thu = client.post('/api/admin/driver_assignments', json={'driver_id': ids['drv_id'], 'template_id': thu_tid, 'day_label': 'Thursday'})
    assert r_tue.status_code == 201
    assert r_wed.status_code == 201
    assert r_thu.status_code == 201
    tue_aid = r_tue.get_json()['assignment']['id']
    wed_aid = r_wed.get_json()['assignment']['id']
    thu_aid = r_thu.get_json()['assignment']['id']

    # Start Tuesday -> Tuesday is IN_PROGRESS, Wednesday and Thursday remain ASSIGNED
    r_start_tue = client.post(f'/api/driver/routes/{tue_aid}/start', headers=hdr_drv)
    assert r_start_tue.status_code == 200
    tue_sess = r_start_tue.get_json()['route_session_id']

    # Driver cannot switch to Wednesday while Tuesday is IN_PROGRESS
    r_switch = client.post(f'/api/driver/routes/{wed_aid}/start', headers=hdr_drv)
    assert r_switch.status_code == 409
    assert r_switch.get_json()['code'] == 'ROUTE_ALREADY_IN_PROGRESS'

    # Driver token resolution preserves active Tuesday route
    r_res = client.get(f'/api/resolve_token?skip_fb_token=1&token={drv_tok}')
    assert r_res.status_code == 200
    assert r_res.get_json()['has_assigned_route'] is True
    assert 'Tuesday' in r_res.get_json()['assigned_template_name']

    # Edit Wednesday & Thursday independently without affecting Tuesday's active route
    r_add_wed = client.post('/api/add_stop', json={
        'assignment_id': wed_aid,
        'name': 'Wed Extra Stop',
        'address': '99 Wed St',
        'lat': 23.035,
        'lng': 72.585,
    })
    assert r_add_wed.status_code == 200

    r_upd_thu = client.post('/api/update_customer_details', json={
        'assignment_id': thu_aid,
        'id': 3001,
        'name': 'Thu Stop 1 Renamed',
    })
    assert r_upd_thu.status_code == 200

    with app.app_context():
        tue_row = db.session.get(DriverRouteAssignment, tue_aid)
        wed_row = db.session.get(DriverRouteAssignment, wed_aid)
        thu_row = db.session.get(DriverRouteAssignment, thu_aid)
        assert tue_row.status == 'IN_PROGRESS' and tue_row.is_active_session is True
        assert wed_row.status == 'ASSIGNED' and wed_row.is_active_session is False
        assert thu_row.status == 'ASSIGNED' and thu_row.is_active_session is False

        tue_snap_id = tue_row.snapshot_template_id
        tue_stops_now = [c.name for c in Customer.query.filter(Customer.truck_id == 1, Customer.id > -1000).order_by(Customer.stop_number.asc()).all()]
        assert tue_stops_now == ['Shared Master Co', 'Tue Stop 2']

        wed_snap = json.loads(db.session.get(SavedTemplate, wed_row.snapshot_template_id).customers_json)
        assert any(s['name'] == 'Wed Extra Stop' for s in wed_snap)
        thu_snap = json.loads(db.session.get(SavedTemplate, thu_row.snapshot_template_id).customers_json)
        assert thu_snap[0]['name'] == 'Thu Stop 1 Renamed'

    # Snapshot referenced by an assignment CANNOT be deleted via /api/delete_template
    r_del_snap = client.delete(f'/api/delete_template/{tue_snap_id}')
    assert r_del_snap.status_code == 409

    # Deleting source library template does NOT delete Tuesday's active snapshot
    assert client.delete(f'/api/delete_template/{tue_tid}').status_code == 200
    with app.app_context():
        assert db.session.get(SavedTemplate, tue_snap_id) is not None

    # Complete Tuesday stop 1, verify stale Firebase PENDING cannot revert it
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        tue_c1 = Customer.query.filter(Customer.truck_id == 1, Customer.id > -1000).order_by(Customer.stop_number.asc()).all()
        c1_id, c2_id = tue_c1[0].id, tue_c1[1].id
        r_m1 = client.post('/api/mark_stop_status', headers=hdr_drv, json={
            'truck_id': 1, 'stop_id': c1_id, 'status': 'COMPLETED', 'assignment_id': tue_aid, 'route_session_id': tue_sess,
        })
        assert r_m1.status_code == 200
        assert r_m1.get_json()['route_completed'] is False

    stale_fb = {'route_1': {'stops': {str(c1_id): {'id': c1_id, 'status': 'PENDING'}, str(c2_id): {'id': c2_id, 'status': 'PENDING'}}}}
    with patch('waste_route_optimizer.get_firebase_token', return_value='tok'), \
         patch('waste_route_optimizer._fb_http_get', return_value=_FakeResp(200, stale_fb)), \
         patch('waste_route_optimizer._fb_http_patch', return_value=_FakeResp(200, {})):
        with app.app_context():
            sync_firebase_to_sql(force=True)
            assert db.session.get(Customer, c1_id).status == 'COMPLETED'
            assert db.session.get(DriverRouteAssignment, wed_aid).status == 'ASSIGNED'

    # Complete Tuesday final stop -> Tuesday COMPLETED, Wednesday becomes eligible and starts!
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        r_m2 = client.post('/api/mark_stop_status', headers=hdr_drv, json={
            'truck_id': 1, 'stop_id': c2_id, 'status': 'COMPLETED', 'assignment_id': tue_aid, 'route_session_id': tue_sess,
        })
        assert r_m2.status_code == 200
        assert r_m2.get_json()['route_completed'] is True

    # Completed Tuesday history is intact & immutable
    r_hist = client.get(f'/api/admin/route_history/{tue_aid}')
    assert r_hist.status_code == 200
    assert r_hist.get_json()['history']['completed_stops'] == 2
    assert len(r_hist.get_json()['completed_customers']) == 2
    r_mut_hist = client.post('/api/save_template', json={'assignment_id': tue_aid, 'name': 'Tamper', 'is_edit_assigned': True, 'customers': []})
    assert r_mut_hist.status_code == 409

    # Wednesday can now be started
    assert client.post(f'/api/driver/routes/{wed_aid}/start', headers=hdr_drv).status_code == 200


def test_simultaneous_admin_assignment_requests_no_duplicates(isolation_audit_client):
    client, ids = isolation_audit_client

    with app.app_context():
        fri_tpl = SavedTemplate(
            name='Friday Route',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps([
                {'id': 5001, 'name': 'Fri Stop', 'address': '1 Fri St', 'lat': 23.02, 'lng': 72.57, 'truck_id': 1, 'stop_number': 1}
            ]),
            is_assigned_instance=False,
        )
        db.session.add(fri_tpl)
        db.session.commit()
        fri_tid = fri_tpl.id

    def _assign_call():
        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess['user_id'] = ids['adm_id']
                sess['role'] = 'ADMIN'
            r = c.post('/api/admin/driver_assignments', json={
                'driver_id': ids['drv_id'],
                'template_id': fri_tid,
                'day_label': 'Friday',
            })
            return r.status_code

    with ThreadPoolExecutor(max_workers=4) as ex:
        statuses = list(ex.map(lambda _: _assign_call(), range(4)))

    assert statuses.count(201) == 1
    assert statuses.count(409) == 3
    with app.app_context():
        fri_rows = DriverRouteAssignment.query.filter_by(driver_id=ids['drv_id'], day_label='Friday').all()
        assert len(fri_rows) == 1
