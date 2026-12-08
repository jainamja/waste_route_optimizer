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
                'Day One Route', 'Day Two Route', 'Conc One', 'Conc Two'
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


def test_active_driver_route_blocks_replacement_and_finished_route_allows_replacement(deploy_client):
    """If a driver is actively completing a route, deploying another template returns 409; once finished, deploy succeeds and preserves route report."""
    t1_id = _seed_template('Day One Route', [
        {'id': 9101, 'master_customer_id': 9101, 'name': 'Stop A', 'address': '1 A St', 'lat': 23.03, 'lng': 72.53, 'truck_id': 1, 'stop_number': 1},
    ])
    t2_id = _seed_template('Day Two Route', [
        {'id': 9102, 'master_customer_id': 9102, 'name': 'Stop B', 'address': '2 B St', 'lat': 23.04, 'lng': 72.54, 'truck_id': 1, 'stop_number': 1},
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

        # Driver still has PENDING stop -> deploying Day Two must be safely blocked (409)
        blocked = deploy_client.post(f'/api/deploy_template/{t2_id}?mode=deploy')
        assert blocked.status_code == 409
        blocked_json = blocked.get_json()
        assert blocked_json['success'] is False
        assert 'Active Driver' in blocked_json['error']
        assert 2 in blocked_json['active_trucks']

        # Active route stays intact
        d_still = deploy_client.get('/api/data').get_json()
        assert d_still['assigned_count'] == 1
        assert [c['name'] for c in d_still['customers']] == ['Stop A']

        # Now mark driver's stop COMPLETED -> deploying Day Two succeeds cleanly
        with app.app_context():
            stop_a = Customer.query.filter_by(truck_id=2).first()
            stop_a.status = 'COMPLETED'
            db.session.commit()

        res2 = deploy_client.post(f'/api/deploy_template/{t2_id}?mode=deploy')
        assert res2.status_code == 200
        d_after = deploy_client.get('/api/data').get_json()
        assert d_after['assigned_count'] == 0
        assert d_after['unassigned_count'] == 1
        assert [c['name'] for c in d_after['customers']] == ['Stop B']

        with app.app_context():
            # Assigned route report (is_assigned_instance=True) was preserved
            assert SavedTemplate.query.filter_by(is_assigned_instance=True).count() >= 1
            assert RouteDeployment.query.filter_by(status='ACTIVE').count() == 1
            assert RouteDeployment.query.filter_by(status='ACTIVE').first().template_id == t2_id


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
