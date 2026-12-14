import json
import os
import sys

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
    Metadata,
    RouteDeployment,
    DriverRouteAssignment,
    generate_auth_token,
)


@pytest.fixture
def pk_edit_client():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    with app.app_context():
        db.create_all()
        RouteDeployment.query.delete()
        DriverRouteAssignment.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        MasterCustomer.query.filter(
            MasterCustomer.name.in_(['Master Seed One', 'Hari Krishnan'])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter(
            SavedTemplate.name.in_(['Tuesday Route', 'Thursday Route', 'Other Same-Truck Route'])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(
            User.username.in_(['pk_admin', 'pk_driver1'])
        ).delete(synchronize_session=False)
        Truck.query.filter(Truck.id == 1).delete(synchronize_session=False)
        db.session.commit()

        admin = User(
            username='pk_admin',
            password_hash=generate_password_hash('PkAdmin@2026!'),
            role='ADMIN',
            name='PK Admin',
            is_superadmin=True,
            is_active=True,
        )
        t1 = Truck(id=1, name='Truck 1', is_active=True)
        drv1 = User(
            username='pk_driver1',
            password_hash=generate_password_hash('PkDrv1@2026!'),
            role='DRIVER',
            name='PK Driver 1',
            truck_id=1,
            is_active=True,
        )
        db.session.add_all([admin, t1, drv1])
        db.session.commit()
        ids = {'admin_id': admin.id, 'drv1_id': drv1.id}

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['user_id'] = ids['admin_id']
            sess['role'] = 'ADMIN'
        yield client, ids

    with app.app_context():
        RouteDeployment.query.delete()
        DriverRouteAssignment.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        MasterCustomer.query.filter(
            MasterCustomer.name.in_(['Master Seed One', 'Hari Krishnan'])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter(
            SavedTemplate.name.in_(['Tuesday Route', 'Thursday Route', 'Other Same-Truck Route'])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(
            User.username.in_(['pk_admin', 'pk_driver1'])
        ).delete(synchronize_session=False)
        Truck.query.filter(Truck.id == 1).delete(synchronize_session=False)
        db.session.commit()


def test_edit_saved_template_after_adding_master_customer_no_pk_collision(pk_edit_client):
    client, ids = pk_edit_client

    with app.app_context():
        # Create two master customers so the second one reliably has id=2 (or a concrete id)
        mc1 = MasterCustomer(
            name='Master Seed One',
            phone='9990001111',
            address='10 Seed St',
            lat=23.010,
            lng=72.510,
            customer_status='ACTIVE',
            geocode_quality='HIGH',
            coord_source='MANUAL',
        )
        mc2 = MasterCustomer(
            id=2 if db.session.get(MasterCustomer, 2) is None else None,
            name='Hari Krishnan',
            phone='9876543210',
            address='22 Hari Nagar',
            lat=23.025,
            lng=72.575,
            customer_status='ACTIVE',
            geocode_quality='HIGH',
            coord_source='MANUAL',
        )
        db.session.add_all([mc1, mc2])
        db.session.flush()
        hari_master_id = mc2.id

        # Seed Tuesday Route (will be assigned & started as active driver route on Truck 1)
        tue_tpl = SavedTemplate(
            name='Tuesday Route',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps([
                {
                    'id': hari_master_id,
                    'name': 'Tuesday Active Customer',
                    'address': '1 Tuesday Rd',
                    'lat': 23.015,
                    'lng': 72.520,
                    'truck_id': 1,
                    'stop_number': 1,
                }
            ]),
            is_assigned_instance=False,
        )
        # Seed Thursday Route with an old customer that ALSO has id == hari_master_id
        thu_tpl = SavedTemplate(
            name='Thursday Route',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps([
                {
                    'id': 1,
                    'name': 'Existing Thursday Stop 1',
                    'address': '101 Old Rd',
                    'lat': 23.011,
                    'lng': 72.511,
                    'truck_id': 1,
                    'stop_number': 1,
                },
                {
                    'id': hari_master_id,
                    'name': 'Existing Thursday Stop 2',
                    'address': '102 Old Rd',
                    'lat': 23.012,
                    'lng': 72.512,
                    'truck_id': 1,
                    'stop_number': 2,
                },
            ]),
            is_assigned_instance=False,
        )
        # Seed another upcoming template for the same truck (Truck 1)
        other_tpl = SavedTemplate(
            name='Other Same-Truck Route',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps([
                {
                    'id': 501,
                    'name': 'Upcoming Stop A',
                    'address': '501 Future Blvd',
                    'lat': 23.030,
                    'lng': 72.580,
                    'truck_id': 1,
                    'stop_number': 1,
                }
            ]),
            is_assigned_instance=False,
        )
        db.session.add_all([tue_tpl, thu_tpl, other_tpl])
        db.session.commit()
        tue_id, thu_id, other_id = tue_tpl.id, thu_tpl.id, other_tpl.id

    # Assign & start Tuesday Route on Truck 1, and assign Other Same-Truck Route as upcoming
    r_a_tue = client.post('/api/admin/driver_assignments', json={
        'driver_id': ids['drv1_id'],
        'template_id': tue_id,
        'day_label': 'Tuesday',
    })
    assert r_a_tue.status_code in (200, 201)
    tue_assign_id = r_a_tue.get_json()['assignment']['id']

    with app.app_context():
        drv_tok = generate_auth_token(db.session.get(User, ids['drv1_id']))
    r_start = client.post(
        f'/api/driver/routes/{tue_assign_id}/start',
        headers={'Authorization': f'Bearer {drv_tok}'},
    )
    assert r_start.status_code == 200

    r_a_other = client.post('/api/admin/driver_assignments', json={
        'driver_id': ids['drv1_id'],
        'template_id': other_id,
        'day_label': 'Friday',
    })
    assert r_a_other.status_code in (200, 201)
    other_assign_id = r_a_other.get_json()['assignment']['id']

    # Add Hari Krishnan (MasterCustomer) to Thursday Saved Template
    r_add = client.post(f'/api/templates/{thu_id}/add_customer', json={
        'customer_id': hari_master_id,
    })
    assert r_add.status_code == 200
    assert r_add.get_json()['success'] is True

    # Open Thursday in edit mode: MUST return HTTP 200 without IntegrityError
    r_edit = client.post(f'/api/deploy_template/{thu_id}?mode=edit')
    assert r_edit.status_code == 200
    assert r_edit.get_json()['success'] is True

    with app.app_context():
        thu_rows = Customer.query.filter(
            Customer.deployed_route_key.like(f'unassigned_{thu_id}_%')
        ).order_by(Customer.stop_number.asc()).all()
        assert len(thu_rows) == 3
        hari_rows = [c for c in thu_rows if c.name == 'Hari Krishnan']
        assert len(hari_rows) == 1
        hari_row = hari_rows[0]
        assert hari_row.master_customer_id == hari_master_id
        # Tuesday's active stop still has id == hari_master_id, so Hari's route row MUST have a distinct PK
        assert hari_row.id != hari_master_id
        assert len({c.id for c in thu_rows}) == 3
        assert {c.name for c in thu_rows} == {
            'Existing Thursday Stop 1',
            'Existing Thursday Stop 2',
            'Hari Krishnan',
        }

        # Tuesday active route on Truck 1 is completely untouched
        tue_custs = Customer.query.filter_by(truck_id=1).all()
        assert len(tue_custs) == 1
        assert tue_custs[0].name == 'Tuesday Active Customer'
        tue_assign = db.session.get(DriverRouteAssignment, tue_assign_id)
        assert tue_assign.status == 'IN_PROGRESS'
        assert tue_assign.is_active_session is True

        # Upcoming same-truck assignment snapshot is untouched
        other_assign = db.session.get(DriverRouteAssignment, other_assign_id)
        other_snap = db.session.get(SavedTemplate, other_assign.snapshot_template_id)
        other_stops = json.loads(other_snap.customers_json)
        assert len(other_stops) == 1
        assert other_stops[0]['name'] == 'Upcoming Stop A'

        # Master Customer List is unchanged
        mc_check = db.session.get(MasterCustomer, hari_master_id)
        assert mc_check is not None
        assert mc_check.name == 'Hari Krishnan'

    # Save Thursday template again, then reopen it in edit mode and confirm no duplicates
    r_save = client.post('/api/save_template', json={
        'id': thu_id,
        'name': 'Thursday Route',
    })
    assert r_save.status_code == 200
    assert r_save.get_json()['success'] is True

    r_reopen = client.post(f'/api/deploy_template/{thu_id}?mode=edit')
    assert r_reopen.status_code == 200
    assert r_reopen.get_json()['success'] is True

    with app.app_context():
        thu_rows_after = Customer.query.filter(
            Customer.deployed_route_key.like(f'unassigned_{thu_id}_%')
        ).order_by(Customer.stop_number.asc()).all()
        assert len(thu_rows_after) == 3
        hari_rows_after = [c for c in thu_rows_after if c.name == 'Hari Krishnan']
        assert len(hari_rows_after) == 1
        assert hari_rows_after[0].master_customer_id == hari_master_id
        assert hari_rows_after[0].id != hari_master_id
        assert len({c.id for c in thu_rows_after}) == 3
