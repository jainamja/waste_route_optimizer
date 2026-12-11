import json
import os
import sys
import threading
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from waste_route_optimizer import (
    app, db, User, Customer, SavedTemplate, MasterCustomer, RouteDeployment, Metadata
)


@pytest.fixture
def deploy_client():
    app.config['TESTING'] = True

    with app.app_context():
        db.create_all()
        RouteDeployment.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        MasterCustomer.query.filter(MasterCustomer.phone == '9000111222').delete(synchronize_session=False)
        SavedTemplate.query.filter(
            SavedTemplate.name.in_([
                'Tuesday Route', 'Wednesday Route', 'Thursday Route',
                'Day One Route', 'Day Two Route', 'Conc One', 'Conc Two',
                'Next Day Route', 'Replacement Route', 'After Firebase Sync Route', 'Clean Next Route'
            ])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['single_deploy_admin', '9111222333'])).delete(synchronize_session=False)
        db.session.commit()

        admin = User(
            username='single_deploy_admin',
            password_hash=generate_password_hash('AdminPass123!'),
            role='ADMIN',
            is_superadmin=True,
            is_active=True,
            name='Deploy Admin',
        )
        driver = User(
            username='9111222333',
            password_hash=generate_password_hash('DriverPass123!'),
            role='DRIVER',
            is_active=True,
            name='Active Driver',
            truck_id=2,
        )
        db.session.add_all([admin, driver])
        db.session.commit()
        admin_id = admin.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['user_role'] = 'ADMIN'
            sess['username'] = 'single_deploy_admin'
            sess['auth_version'] = 1
        yield client


def _seed_template(name, stops):
    with app.app_context():
        tpl = SavedTemplate(
            name=name,
            metadata_json=json.dumps({
                'start_coords': json.dumps(['23.0200, 72.5200']),
                'end_coords': json.dumps(['23.0800, 72.5800']),
            }),
            customers_json=json.dumps(stops),
            is_assigned_instance=False,
        )
        db.session.add(tpl)
        db.session.commit()
        return tpl.id


def test_tuesday_wednesday_thursday_single_active_deployment(deploy_client):
    """Deploying Tuesday -> Wednesday -> Thursday keeps ONLY the latest deployment active and preserves all templates/history."""
    with app.app_context():
        mc = MasterCustomer(name='Master One', address='10 Main Rd', phone='9000111222', lat=23.03, lng=72.53)
        db.session.add(mc)
        db.session.commit()
        mc_id = mc.id

    tue_id = _seed_template('Tuesday Route', [
        {'id': mc_id, 'master_customer_id': mc_id, 'name': 'Tue Stop 1', 'address': '10 Tue St', 'lat': 23.03, 'lng': 72.53, 'truck_id': 1, 'stop_number': 1},
    ])
    wed_id = _seed_template('Wednesday Route', [
        {'id': mc_id, 'master_customer_id': mc_id, 'name': 'Wed Stop 1', 'address': '20 Wed St', 'lat': 23.04, 'lng': 72.54, 'truck_id': 1, 'stop_number': 1},
    ])
    thu_id = _seed_template('Thursday Route', [
        {'id': mc_id, 'master_customer_id': mc_id, 'name': 'Thu Stop 1', 'address': '30 Thu St', 'lat': 23.05, 'lng': 72.55, 'truck_id': 1, 'stop_number': 1},
        {'id': mc_id + 1, 'master_customer_id': mc_id, 'name': 'Thu Stop 2', 'address': '31 Thu St', 'lat': 23.06, 'lng': 72.56, 'truck_id': 2, 'stop_number': 1},
    ])

    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        # 1. Deploy Tuesday
        r_tue = deploy_client.post(f'/api/deploy_template/{tue_id}?mode=deploy')
        assert r_tue.status_code == 200
        d_tue = deploy_client.get('/api/data').get_json()
        assert d_tue['unassigned_count'] == 1
        assert d_tue['current_template_name'] == 'Tuesday Route'
        assert d_tue['active_deployment']['template_id'] == tue_id
        assert [c['name'] for c in d_tue['customers']] == ['Tue Stop 1']

        # 2. Deploy Wednesday -> Tuesday deactivated, ONLY Wednesday active
        r_wed = deploy_client.post(f'/api/deploy_template/{wed_id}?mode=deploy')
        assert r_wed.status_code == 200
        d_wed = deploy_client.get('/api/data').get_json()
        assert d_wed['unassigned_count'] == 1
        assert d_wed['current_template_name'] == 'Wednesday Route'
        assert d_wed['active_deployment']['template_id'] == wed_id
        assert [c['name'] for c in d_wed['customers']] == ['Wed Stop 1']

        # 3. Deploy Thursday (multi-section template) -> Wednesday deactivated, ONLY Thursday active
        r_thu = deploy_client.post(f'/api/deploy_template/{thu_id}?mode=deploy')
        assert r_thu.status_code == 200
        d_thu = deploy_client.get('/api/data').get_json()
        assert d_thu['unassigned_count'] == 2  # Both sections of Thursday only
        assert d_thu['current_template_name'] == 'Thursday Route'
        assert d_thu['active_deployment']['template_id'] == thu_id
        assert {c['name'] for c in d_thu['customers']} == {'Thu Stop 1', 'Thu Stop 2'}
        assert all(str(g['template_id']) == str(thu_id) for g in d_thu['route_groups'])

    with app.app_context():
        # Saved Templates & MasterCustomer preserved
        assert SavedTemplate.query.filter(
            SavedTemplate.id.in_([tue_id, wed_id, thu_id]),
            SavedTemplate.is_assigned_instance == False
        ).count() == 3
        assert db.session.get(MasterCustomer, mc_id) is not None

        # Deployment history preserved: Tuesday & Wednesday DEACTIVATED, Thursday ACTIVE
        active_deps = RouteDeployment.query.filter_by(status='ACTIVE').all()
        deact_deps = RouteDeployment.query.filter_by(status='DEACTIVATED').order_by(RouteDeployment.id.asc()).all()
        assert len(active_deps) == 1
        assert active_deps[0].template_id == thu_id
        assert [d.template_id for d in deact_deps] == [tue_id, wed_id]
        assert all(d.deactivated_at is not None for d in deact_deps)


def test_active_driver_route_is_preserved_and_does_not_block_new_deployment(deploy_client):
    """Deploying a new template while a driver has an active assigned route succeeds (200),
    keeps the driver's assigned route/stops/template intact, does not auto-assign the new route,
    and still allows the driver to complete/skip their existing stops."""
    t1_id = _seed_template('Day One Route', [
        {'id': 9101, 'master_customer_id': 9101, 'name': 'Stop A', 'address': '1 A St', 'lat': 23.03, 'lng': 72.53, 'truck_id': 1, 'stop_number': 1},
    ])
    t2_id = _seed_template('Day Two Route', [
        {'id': 9102, 'master_customer_id': 9102, 'name': 'Stop B', 'address': '2 B St', 'lat': 23.04, 'lng': 72.54, 'truck_id': 1, 'stop_number': 1},
    ])
    t3_id = _seed_template('Thursday Route', [
        {'id': 9103, 'master_customer_id': 9103, 'name': 'Stop C', 'address': '3 C St', 'lat': 23.05, 'lng': 72.55, 'truck_id': 1, 'stop_number': 1},
    ])

    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        res1 = deploy_client.post(f'/api/deploy_template/{t1_id}?mode=deploy')
        assert res1.status_code == 200
        rk1 = res1.get_json()['route_keys'][0]

        with app.app_context():
            drv_id = User.query.filter_by(username='9111222333').first().id

        with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')), \
             patch('waste_route_optimizer.get_firebase_token', return_value='tok'), \
             patch('requests.put') as m_put, \
             patch('requests.patch') as m_patch:
            m_put.return_value.status_code = 200
            m_patch.return_value.status_code = 200
            assign_res = deploy_client.post('/api/assign_driver', json={'route_key': rk1, 'driver_id': drv_id})
            assert assign_res.status_code == 200

        with app.app_context():
            orig_assigned_tpl_id = db.session.get(User, drv_id).assigned_template_id
            assert orig_assigned_tpl_id is not None

        # Deploying Day Two while driver has PENDING Stop A must SUCCEED (200) and NOT interrupt driver
        res2 = deploy_client.post(f'/api/deploy_template/{t2_id}?mode=deploy')
        assert res2.status_code == 200
        assert res2.get_json()['success'] is True

        # Deploying Thursday replaces Day Two unassigned deployment, still without interrupting driver
        res3 = deploy_client.post(f'/api/deploy_template/{t3_id}?mode=deploy')
        assert res3.status_code == 200
        assert res3.get_json()['success'] is True

        d_after = deploy_client.get('/api/data').get_json()
        assert d_after['assigned_count'] == 0
        assert d_after['unassigned_count'] == 1
        assert d_after['current_template_name'] == 'Thursday Route'
        assert d_after['active_deployment']['template_id'] == t3_id
        # Admin Route Dashboard shows ONLY Thursday (Stop C); Driver's Stop A on Truck 2 does not leak into Admin /api/data
        names_by_truck = {c['name']: c['truck'] for c in d_after['customers']}
        assert names_by_truck == {'Stop C': None}
        # Driver's own /api/data?truck_id=2 still retains Stop A on Truck 2
        drv_data = deploy_client.get('/api/data?truck_id=2').get_json()
        assert {c['name']: c['truck'] for c in drv_data['customers']} == {'Stop A': 2}

        # Driver's assigned_template_id & stop completion still work uninterrupted
        with app.app_context():
            assert db.session.get(User, drv_id).assigned_template_id == orig_assigned_tpl_id
            stop_a = Customer.query.filter_by(truck_id=2, name='Stop A').first()
            assert stop_a is not None
            stop_a_id = stop_a.id

        upd_res = deploy_client.post('/api/mark_stop_status', json={
            'truck_id': 2,
            'stop_id': stop_a_id,
            'status': 'COMPLETED',
        })
        assert upd_res.status_code == 200
        with app.app_context():
            assert db.session.get(Customer, stop_a_id).status == 'COMPLETED'
            assert SavedTemplate.query.filter_by(is_assigned_instance=True).count() >= 1
            assert RouteDeployment.query.filter_by(status='ACTIVE').count() == 1
            assert RouteDeployment.query.filter_by(status='ACTIVE').first().template_id == t3_id


def test_concurrent_deploy_requests_leave_only_one_active(deploy_client):
    """Simultaneous deploy requests are serialized atomically with only ONE active deployment."""
    t1_id = _seed_template('Conc One', [
        {'id': 9201, 'master_customer_id': 9201, 'name': 'Conc Stop 1', 'address': '1 C St', 'lat': 23.03, 'lng': 72.53, 'truck_id': 1, 'stop_number': 1},
    ])
    t2_id = _seed_template('Conc Two', [
        {'id': 9202, 'master_customer_id': 9202, 'name': 'Conc Stop 2', 'address': '2 C St', 'lat': 23.04, 'lng': 72.54, 'truck_id': 1, 'stop_number': 1},
    ])

    results = []
    with app.app_context():
        admin_id = User.query.filter_by(username='single_deploy_admin').first().id

    def _worker(tid):
        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess['user_id'] = admin_id
                sess['user_role'] = 'ADMIN'
                sess['username'] = 'single_deploy_admin'
                sess['auth_version'] = 1
            with patch('waste_route_optimizer.get_firebase_token', return_value=None):
                r = c.post(f'/api/deploy_template/{tid}?mode=deploy')
                results.append(r.status_code)

    th1 = threading.Thread(target=_worker, args=(t1_id,))
    th2 = threading.Thread(target=_worker, args=(t2_id,))
    th1.start()
    th2.start()
    th1.join(timeout=15)
    th2.join(timeout=15)

    assert results == [200, 200]
    with app.app_context():
        assert RouteDeployment.query.filter_by(status='ACTIVE').count() == 1
        assert RouteDeployment.query.filter_by(status='DEACTIVATED').count() == 1
        assert Customer.query.count() == 1


def _assign_stops_to_driver(driver_id, truck_id, tpl_name, stop_defs):
    """Helper to create an assigned route snapshot + SQL Customer stops for a driver."""
    with app.app_context():
        drv = db.session.get(User, driver_id)
        drv.truck_id = truck_id
        snap = SavedTemplate(
            name=tpl_name,
            metadata_json=json.dumps({'start_coords': json.dumps(['23.02, 72.52']), 'end_coords': json.dumps(['23.08, 72.58'])}),
            customers_json=json.dumps(stop_defs),
            is_assigned_instance=True,
        )
        db.session.add(snap)
        db.session.flush()
        drv.assigned_template_id = snap.id
        for s in stop_defs:
            db.session.add(Customer(
                id=s['id'],
                name=s['name'],
                address=s.get('address', 'Addr'),
                lat=s.get('lat', 23.03),
                lng=s.get('lng', 72.53),
                status=s.get('status', 'PENDING'),
                confirmation=s.get('confirmation', 'NOT_CONFIRMED'),
                deliver_bag=bool(s.get('deliver_bag', False)),
                customer_status=s.get('customer_status', 'ACTIVE'),
                truck_id=truck_id,
                stop_number=s.get('stop_number', 1),
            ))
        db.session.commit()
        return snap.id


def test_genuine_pending_and_mixed_stops_do_not_block_and_stay_preserved(deploy_client):
    """Existing driver with mixed completed+pending stops does not block new deployment and keeps their pending stop."""
    next_tpl_id = _seed_template('Next Day Route', [
        {'id': 9301, 'master_customer_id': 9301, 'name': 'Next Stop', 'address': '1 N St', 'lat': 23.03, 'lng': 72.53, 'truck_id': 1, 'stop_number': 1},
    ])
    with app.app_context():
        drv_id = User.query.filter_by(username='9111222333').first().id

    snap_id = _assign_stops_to_driver(drv_id, 2, 'Active Mixed Route', [
        {'id': 9311, 'name': 'Done Stop', 'status': 'COMPLETED', 'stop_number': 1},
        {'id': 9312, 'name': 'Still Pending', 'status': 'PENDING', 'stop_number': 2},
    ])

    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        res = deploy_client.post(f'/api/deploy_template/{next_tpl_id}?mode=deploy')
        assert res.status_code == 200
        assert res.get_json()['success'] is True

    with app.app_context():
        assert db.session.get(User, drv_id).assigned_template_id == snap_id
        assert db.session.get(Customer, 9312).truck_id == 2
        assert Customer.query.filter_by(truck_id=None, name='Next Stop').count() == 1


@pytest.mark.parametrize('final_statuses', [
    [{'status': 'COMPLETED', 'confirmation': 'CONFIRMED', 'deliver_bag': False}],
    [{'status': 'SKIPPED', 'confirmation': 'NOT_CONFIRMED', 'deliver_bag': False}],
    [{'status': 'PENDING', 'confirmation': 'CANCELLED', 'deliver_bag': False}],
    [
        {'status': 'COMPLETED', 'confirmation': 'CONFIRMED', 'deliver_bag': False},
        {'status': 'SKIPPED', 'confirmation': 'NOT_CONFIRMED', 'deliver_bag': False},
        {'status': 'PENDING', 'confirmation': 'CANCELLED', 'deliver_bag': False},
    ],
])
def test_completed_skipped_or_cancelled_routes_do_not_block_deployment(deploy_client, final_statuses):
    """Completed, skipped, and cancelled-without-bag routes with stale assigned_template_id do not block deploy."""
    next_tpl_id = _seed_template('Replacement Route', [
        {'id': 9401, 'master_customer_id': 9401, 'name': 'Fresh Stop', 'address': '1 F St', 'lat': 23.03, 'lng': 72.53, 'truck_id': 1, 'stop_number': 1},
    ])
    with app.app_context():
        drv_id = User.query.filter_by(username='9111222333').first().id

    stops = [
        {
            'id': 9410 + idx,
            'name': f'Old Stop {idx}',
            'status': item['status'],
            'confirmation': item['confirmation'],
            'deliver_bag': item['deliver_bag'],
            'stop_number': idx + 1,
        }
        for idx, item in enumerate(final_statuses)
    ]
    snap_id = _assign_stops_to_driver(drv_id, 2, 'Finished Route', stops)

    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        res = deploy_client.post(f'/api/deploy_template/{next_tpl_id}?mode=deploy')
        assert res.status_code == 200
        assert res.get_json()['success'] is True

    with app.app_context():
        # Historical assigned snapshot preserved, stale pointer cleared, new route active
        assert db.session.get(SavedTemplate, snap_id) is not None
        assert db.session.get(User, drv_id).assigned_template_id is None
        assert [c.name for c in Customer.query.all()] == ['Fresh Stop']


def test_firebase_completed_stops_synced_before_409_check_and_no_resurrection_on_reconnect(deploy_client):
    """If Firebase already shows stops completed/skipped, deploy syncs first and succeeds; reconnect does not resurrect old route."""
    next_tpl_id = _seed_template('After Firebase Sync Route', [
        {'id': 9501, 'master_customer_id': 9501, 'name': 'New Day Stop', 'address': '1 ND St', 'lat': 23.03, 'lng': 72.53, 'truck_id': 1, 'stop_number': 1},
    ])
    with app.app_context():
        drv_id = User.query.filter_by(username='9111222333').first().id

    # SQLite still has PENDING, but Firebase has COMPLETED
    snap_id = _assign_stops_to_driver(drv_id, 2, 'Mobile Completed Route', [
        {'id': 9511, 'name': 'Mobile Stop 1', 'status': 'PENDING', 'stop_number': 1},
    ])

    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
        def json(self):
            return self._payload

    fb_routes_payload = {
        'route_2': {
            'stops': {
                '9511': {'name': 'Mobile Stop 1', 'status': 'COMPLETED'}
            }
        }
    }

    with patch('waste_route_optimizer.get_firebase_token', return_value='fake_tok'), \
         patch('waste_route_optimizer._fb_http_get', return_value=_FakeResp(200, fb_routes_payload)), \
         patch('requests.get', return_value=_FakeResp(200, fb_routes_payload)), \
         patch('requests.delete', return_value=_FakeResp(200, None)):
        res = deploy_client.post(f'/api/deploy_template/{next_tpl_id}?mode=deploy')
        assert res.status_code == 200

    # Simulate Firebase reconnect still returning stale route_2 data -> must NOT resurrect old stops or assignment
    with patch('waste_route_optimizer.get_firebase_token', return_value='fake_tok'), \
         patch('waste_route_optimizer._fb_http_get', return_value=_FakeResp(200, fb_routes_payload)):
        from waste_route_optimizer import sync_firebase_to_sql
        with app.app_context():
            sync_firebase_to_sql(force=True)
            assert db.session.get(SavedTemplate, snap_id) is not None
            assert db.session.get(User, drv_id).assigned_template_id is None
            assert [c.name for c in Customer.query.all()] == ['New Day Stop']


def test_historical_route_snapshot_never_blocks_deployment(deploy_client):
    """Orphaned historical SavedTemplate (is_assigned_instance=True) never blocks new deployment."""
    next_tpl_id = _seed_template('Clean Next Route', [
        {'id': 9601, 'master_customer_id': 9601, 'name': 'Clean Stop', 'address': '1 Clean St', 'lat': 23.03, 'lng': 72.53, 'truck_id': 1, 'stop_number': 1},
    ])
    with app.app_context():
        hist_snap = SavedTemplate(
            name='Old Historical Snapshot',
            metadata_json='{}',
            customers_json=json.dumps([{'id': 9611, 'name': 'Old Stop', 'status': 'PENDING', 'truck_id': 2}]),
            is_assigned_instance=True,
        )
        db.session.add(hist_snap)
        db.session.commit()
        hist_id = hist_snap.id

    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        res = deploy_client.post(f'/api/deploy_template/{next_tpl_id}?mode=deploy')
        assert res.status_code == 200

    with app.app_context():
        assert db.session.get(SavedTemplate, hist_id) is not None
