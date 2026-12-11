import json
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import waste_route_optimizer as wro
from waste_route_optimizer import (
    app,
    db,
    User,
    Customer,
    SavedTemplate,
    Metadata,
    RouteDeployment,
    DriverRouteAssignment,
    generate_auth_token,
    sync_firebase_to_sql,
)


@pytest.fixture
def isolation_client():
    app.config['TESTING'] = True

    with app.app_context():
        db.create_all()
        RouteDeployment.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        DriverRouteAssignment.query.delete()
        SavedTemplate.query.filter(
            SavedTemplate.name.in_(['Tuesday Route', 'Wednesday Route', 'Thursday Route'])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['iso_admin', 'iso_drv1'])).delete(synchronize_session=False)
        db.session.commit()

        admin = User(username='iso_admin', password_hash='x', role='ADMIN', name='Iso Admin', is_superadmin=True)
        driver1 = User(username='iso_drv1', password_hash='x', role='DRIVER', name='Driver One', truck_id=1)
        db.session.add_all([admin, driver1])
        db.session.commit()
        admin_id = admin.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['role'] = 'ADMIN'
        yield client


def _seed_day_template(name, stops, start_coord='23.0225, 72.5714', end_coord='23.0225, 72.5714'):
    with app.app_context():
        t = SavedTemplate(
            name=name,
            metadata_json=json.dumps({
                'start_coord': start_coord,
                'end_coord': end_coord,
                'start_coords': json.dumps([start_coord]),
                'end_coords': json.dumps([end_coord]),
            }),
            customers_json=json.dumps(stops),
            is_assigned_instance=False,
        )
        db.session.add(t)
        db.session.commit()
        return t.id


def test_admin_deployment_isolated_from_assigned_driver_routes(isolation_client):
    """
    Assign Tuesday to Driver 1 -> Deploy Wednesday (dashboard shows ONLY Wednesday)
    -> Deploy Thursday (dashboard shows ONLY Thursday) while Tuesday driver snapshot,
    stop statuses, GPS, and SavedTemplates remain intact.
    """
    tue_id = _seed_day_template('Tuesday Route', [
        {'id': 5101, 'master_customer_id': 5101, 'name': 'Tue Stop 1', 'address': '1 Tue Rd', 'lat': 23.01, 'lng': 72.51, 'truck_id': 1, 'stop_number': 1},
        {'id': 5102, 'master_customer_id': 5102, 'name': 'Tue Stop 2', 'address': '2 Tue Rd', 'lat': 23.02, 'lng': 72.52, 'truck_id': 1, 'stop_number': 2},
        {'id': 5103, 'master_customer_id': 5103, 'name': 'Tue Stop 3', 'address': '3 Tue Rd', 'lat': 23.03, 'lng': 72.53, 'truck_id': 1, 'stop_number': 3},
        {'id': 5104, 'master_customer_id': 5104, 'name': 'Tue Stop 4', 'address': '4 Tue Rd', 'lat': 23.04, 'lng': 72.54, 'truck_id': 1, 'stop_number': 4},
    ])
    wed_id = _seed_day_template('Wednesday Route', [
        {'id': 5201, 'master_customer_id': 5201, 'name': 'Wed Stop 1', 'address': '1 Wed Rd', 'lat': 23.11, 'lng': 72.61, 'truck_id': 1, 'stop_number': 1},
        {'id': 5202, 'master_customer_id': 5202, 'name': 'Wed Stop 2', 'address': '2 Wed Rd', 'lat': 23.12, 'lng': 72.62, 'truck_id': 1, 'stop_number': 2},
    ])
    thu_id = _seed_day_template('Thursday Route', [
        {'id': 5301, 'master_customer_id': 5301, 'name': 'Thu Stop 1', 'address': '1 Thu Rd', 'lat': 23.21, 'lng': 72.71, 'truck_id': 1, 'stop_number': 1},
    ])

    class _FakeResp:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self._payload = payload or {}

        def json(self):
            return self._payload

    with app.app_context():
        admin_id = User.query.filter_by(username='iso_admin').first().id
        drv1 = User.query.filter_by(username='iso_drv1').first()
        drv1_id = drv1.id
        drv1_tok = generate_auth_token(drv1)

    with patch('waste_route_optimizer.get_firebase_token', return_value=None), \
         patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')), \
         patch('waste_route_optimizer._compute_metrics_for_stops_detailed', return_value={
             'status': 'OK', 'distance_m': 1200, 'duration_s': 600,
             'drive_duration_s': 400, 'service_duration_s': 200, 'provider': 'mock', 'sig': 'ok'
         }):
        # 1. Deploy Tuesday and assign it to Driver 1 (Truck 1)
        d_tue = isolation_client.post(f'/api/deploy_template/{tue_id}?mode=deploy')
        assert d_tue.status_code == 200
        tue_rk = d_tue.get_json()['route_keys'][0]

        assign_tue = isolation_client.post('/api/assign_driver', json={
            'route_key': tue_rk,
            'driver_id': drv1_id,
            'confirmations': {'5101': 'CONFIRMED', '5103': 'CANCELLED'},
            'deliver_bags': {},
        })
        assert assign_tue.status_code == 200

        # Driver completes stop 1 and skips stop 2 -> stop 3 remains CANCELLED (or pending)
        with app.app_context():
            s1 = db.session.get(Customer, 5101)
            s2 = db.session.get(Customer, 5102)
            s1.status = 'COMPLETED'
            s2.status = 'SKIPPED'
            db.session.commit()
            tue_snap_id = db.session.get(User, drv1_id).assigned_template_id
            assert tue_snap_id is not None

        # 2. Admin deploys Wednesday -> Dashboard /api/data MUST show ONLY Wednesday stops
        d_wed = isolation_client.post(f'/api/deploy_template/{wed_id}?mode=deploy')
        assert d_wed.status_code == 200
        assert d_wed.get_json()['success'] is True

        wed_data = isolation_client.get('/api/data').get_json()
        assert wed_data['current_template_name'] == 'Wednesday Route'
        assert wed_data['assigned_count'] == 0
        assert wed_data['unassigned_count'] == 1
        assert [c['name'] for c in wed_data['customers']] == ['Wed Stop 1', 'Wed Stop 2']
        assert len(wed_data['route_groups']) == 1
        assert wed_data['route_groups'][0]['route_key'].startswith(f'unassigned_{wed_id}_')
        assert wed_data['active_deployment']['template_id'] == wed_id

        # Driver 1 still retains Tuesday snapshot, statuses, and GPS tracking still works
        with app.app_context():
            assert db.session.get(User, drv1_id).assigned_template_id == tue_snap_id
            tue_stops = Customer.query.filter_by(truck_id=1).order_by(Customer.stop_number.asc()).all()
            assert [(s.name, s.status, s.confirmation) for s in tue_stops] == [
                ('Tue Stop 1', 'COMPLETED', 'CONFIRMED'),
                ('Tue Stop 2', 'SKIPPED', 'NOT_CONFIRMED'),
                ('Tue Stop 3', 'PENDING', 'CANCELLED'),
                ('Tue Stop 4', 'PENDING', 'NOT_CONFIRMED'),
            ]
            assert DriverRouteAssignment.query.filter_by(driver_id=drv1_id).first() is not None

        with isolation_client.session_transaction() as sess:
            sess.clear()
        gps_res = isolation_client.post('/api/driver/telemetry_sync', json={
            'lat': 23.015, 'lng': 72.515, 'truck_id': 1, 'driver_id': drv1_id,
        }, headers={'Authorization': f'Bearer {drv1_tok}'})
        assert gps_res.status_code == 200
        with isolation_client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['role'] = 'ADMIN'

        # 3. Admin deploys Thursday -> Dashboard /api/data MUST show ONLY Thursday stops
        d_thu = isolation_client.post(f'/api/deploy_template/{thu_id}?mode=deploy')
        assert d_thu.status_code == 200
        assert d_thu.get_json()['success'] is True

        thu_data = isolation_client.get('/api/data').get_json()
        assert thu_data['current_template_name'] == 'Thursday Route'
        assert thu_data['assigned_count'] == 0
        assert thu_data['unassigned_count'] == 1
        assert [c['name'] for c in thu_data['customers']] == ['Thu Stop 1']
        assert len(thu_data['route_groups']) == 1
        assert thu_data['route_groups'][0]['route_key'].startswith(f'unassigned_{thu_id}_')
        assert thu_data['active_deployment']['template_id'] == thu_id

        with app.app_context():
            active_deps = RouteDeployment.query.filter_by(status='ACTIVE').all()
            assert [d.template_id for d in active_deps] == [thu_id]
            wed_dep = RouteDeployment.query.filter_by(template_id=wed_id).order_by(RouteDeployment.id.desc()).first()
            assert wed_dep.status == 'DEACTIVATED'
            # Driver 1 Tuesday route STILL preserved
            assert db.session.get(User, drv1_id).assigned_template_id == tue_snap_id
            assert [s.name for s in Customer.query.filter_by(truck_id=1).order_by(Customer.stop_number.asc()).all()] == [
                'Tue Stop 1', 'Tue Stop 2', 'Tue Stop 3', 'Tue Stop 4'
            ]
            # SavedTemplates remain untouched
            assert len(json.loads(db.session.get(SavedTemplate, tue_id).customers_json)) == 4
            assert len(json.loads(db.session.get(SavedTemplate, wed_id).customers_json)) == 2
            assert len(json.loads(db.session.get(SavedTemplate, thu_id).customers_json)) == 1

    # 4. Firebase sync with Tuesday route_1 must NOT leak Tuesday stops into Admin /api/data
    fb_routes = {
        'route_1': {
            'stops': {
                '5101': {'name': 'Tue Stop 1', 'status': 'COMPLETED'},
                '5102': {'name': 'Tue Stop 2', 'status': 'SKIPPED'},
            }
        }
    }
    with patch('waste_route_optimizer.get_firebase_token', return_value='fake_tok'), \
         patch('waste_route_optimizer._fb_http_get', return_value=_FakeResp(200, fb_routes)), \
         patch('waste_route_optimizer._compute_metrics_for_stops_detailed', return_value={
             'status': 'OK', 'distance_m': 1200, 'duration_s': 600,
             'drive_duration_s': 400, 'service_duration_s': 200, 'provider': 'mock', 'sig': 'ok'
         }):
        with app.app_context():
            sync_firebase_to_sql(force=True)
        after_fb = isolation_client.get('/api/data').get_json()
        assert [c['name'] for c in after_fb['customers']] == ['Thu Stop 1']
        assert after_fb['assigned_count'] == 0
        assert after_fb['unassigned_count'] == 1


def test_live_dashboard_frontend_layer_cleanup_and_stale_guards():
    tpl_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'templates', 'live_dashboard.html')
    html = open(tpl_path, encoding='utf-8').read()
    assert 'let _loadDataSeq = 0;' in html
    assert 'if (reqSeq !== _loadDataSeq) return;' in html
    assert 'let routeOverlayLayer = null;' in html
    assert 'routeOverlayLayer.clearLayers();' in html
    assert 'if (thisRenderId !== currentRenderId) return;' in html
