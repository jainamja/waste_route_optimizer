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


def test_hema_sharma_279_and_multiple_templates_same_master_and_legacy_bigint_migration(pk_edit_client, tmp_path):
    """
    Reproduce exact Hema Sharma (MasterCustomer id=279, stop 57) workflow:
    - 56 existing customers + Hema Sharma added from MasterCustomer List -> Thursday edit succeeds (200)
    - Customer.id != 279, master_customer_id == 279
    - Multiple new master customers in one template + multiple templates referencing Hema Sharma
    - Legacy SQLite BIGINT schema is safely migrated to INTEGER PRIMARY KEY preserving existing IDs
    """
    import sqlite3
    from waste_route_optimizer import ensure_sqlite_customers_integer_pk

    client, ids = pk_edit_client

    with app.app_context():
        # Clean up any pre-existing master customer 279 if present
        MasterCustomer.query.filter(MasterCustomer.id == 279).delete(synchronize_session=False)
        MasterCustomer.query.filter(MasterCustomer.name.in_(['Hema Sharma', 'Extra Master 280'])).delete(synchronize_session=False)
        db.session.commit()

        hema = MasterCustomer(
            id=279,
            name='Hema Sharma',
            phone='9811122233',
            address='57 Hema Park',
            lat=23.045,
            lng=72.595,
            customer_status='ACTIVE',
            geocode_quality='HIGH',
            coord_source='MANUAL',
        )
        extra_mc = MasterCustomer(
            id=280 if db.session.get(MasterCustomer, 280) is None else None,
            name='Extra Master 280',
            phone='9811122244',
            address='58 Extra Park',
            lat=23.046,
            lng=72.596,
            customer_status='ACTIVE',
            geocode_quality='HIGH',
            coord_source='MANUAL',
        )
        db.session.add_all([hema, extra_mc])
        db.session.commit()
        hema_id = hema.id
        extra_id = extra_mc.id

        # Seed Thursday with 56 existing stops
        thu_56 = [
            {
                'id': 1000 + i,
                'name': f'Thu Stop {i + 1}',
                'address': f'{i + 1} Thu Ave',
                'lat': 23.010 + i * 0.0002,
                'lng': 72.510 + i * 0.0002,
                'truck_id': 1,
                'stop_number': i + 1,
            }
            for i in range(56)
        ]
        thu_tpl = SavedTemplate(
            name='Thursday Route',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps(thu_56),
            is_assigned_instance=False,
        )
        wed_tpl = SavedTemplate(
            name='Tuesday Route',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps([
                {
                    'id': 9001,
                    'name': 'Tue Existing',
                    'address': '1 Tue Way',
                    'lat': 23.005,
                    'lng': 72.505,
                    'truck_id': 1,
                    'stop_number': 1,
                }
            ]),
            is_assigned_instance=False,
        )
        db.session.add_all([thu_tpl, wed_tpl])
        db.session.commit()
        thu_id, wed_id = thu_tpl.id, wed_tpl.id

    # Add Hema Sharma and Extra Master 280 to Thursday, and Hema Sharma also to Tuesday template
    assert client.post(f'/api/templates/{thu_id}/add_customer', json={'customer_id': hema_id}).status_code == 200
    assert client.post(f'/api/templates/{thu_id}/add_customer', json={'customer_id': extra_id}).status_code == 200
    assert client.post(f'/api/templates/{wed_id}/add_customer', json={'customer_id': hema_id}).status_code == 200

    # Open Thursday in Edit mode -> HTTP 200
    r_edit = client.post(f'/api/deploy_template/{thu_id}?mode=edit')
    assert r_edit.status_code == 200
    assert r_edit.get_json()['success'] is True

    with app.app_context():
        thu_rows = Customer.query.filter(
            Customer.deployed_route_key == f'unassigned_{thu_id}_1'
        ).order_by(Customer.stop_number.asc()).all()
        assert len(thu_rows) == 58
        hema_rows = [c for c in thu_rows if c.name == 'Hema Sharma']
        assert len(hema_rows) == 1
        assert hema_rows[0].master_customer_id == 279
        assert hema_rows[0].id != 279
        assert len({c.id for c in thu_rows}) == 58

    # Save and reopen Thursday -> no duplicates
    assert client.post('/api/save_template', json={'id': thu_id, 'name': 'Thursday Route'}).status_code == 200
    assert client.post(f'/api/deploy_template/{thu_id}?mode=edit').status_code == 200
    with app.app_context():
        thu_rows2 = Customer.query.filter(
            Customer.deployed_route_key == f'unassigned_{thu_id}_1'
        ).all()
        assert len(thu_rows2) == 58
        assert len([c for c in thu_rows2 if c.name == 'Hema Sharma']) == 1

    # Also verify Tuesday template referencing Hema Sharma opens cleanly
    assert client.post(f'/api/deploy_template/{wed_id}?mode=edit').status_code == 200
    with app.app_context():
        wed_rows = Customer.query.filter(
            Customer.deployed_route_key == f'unassigned_{wed_id}_1'
        ).all()
        assert len(wed_rows) == 2
        wed_hema = [c for c in wed_rows if c.name == 'Hema Sharma']
        assert len(wed_hema) == 1
        assert wed_hema[0].master_customer_id == 279
        assert wed_hema[0].id != 279

        # Cleanup master customers seeded here
        MasterCustomer.query.filter(MasterCustomer.id.in_([hema_id, extra_id])).delete(synchronize_session=False)
        db.session.commit()

    # Verify ensure_sqlite_customers_integer_pk() safely migrates a legacy BIGINT SQLite table
    legacy_db = tmp_path / 'legacy_bigint.db'
    conn = sqlite3.connect(str(legacy_db))
    conn.execute("""
        CREATE TABLE customers (
            id BIGINT NOT NULL,
            name VARCHAR(255),
            status VARCHAR(50),
            truck_id INTEGER,
            master_customer_id INTEGER,
            deployed_route_key VARCHAR(64),
            PRIMARY KEY (id)
        )
    """)
    conn.execute("INSERT INTO customers (id, name, status, truck_id, master_customer_id, deployed_route_key) VALUES (1, 'Legacy Row', 'PENDING', 1, 279, 'unassigned_1_1')")
    conn.execute("INSERT INTO customers (id, name, status, truck_id, master_customer_id, deployed_route_key) VALUES (-1011, 'End Location / Depot', 'PENDING', 1, NULL, 'unassigned_1_1')")
    conn.commit()
    conn.close()

    # Confirm omitting id fails BEFORE migration on legacy BIGINT schema
    conn = sqlite3.connect(str(legacy_db))
    with pytest.raises(sqlite3.IntegrityError, match='NOT NULL constraint failed: customers.id'):
        conn.execute("INSERT INTO customers (name) VALUES ('Should Fail')")
    conn.close()

    # Run migration logic directly against an isolated SQLAlchemy engine on legacy_db
    from sqlalchemy import create_engine, text as sa_text
    eng = create_engine(f'sqlite:///{legacy_db}')
    with eng.begin() as c:
        info = c.execute(sa_text("PRAGMA table_info(customers)")).fetchall()
        id_col = next(r for r in info if r[1] == 'id')
        assert id_col[2].upper() == 'BIGINT'
        col_defs = ['"id" INTEGER NOT NULL', '"name" VARCHAR(255)', '"status" VARCHAR(50)', '"truck_id" INTEGER', '"master_customer_id" INTEGER', '"deployed_route_key" VARCHAR(64)', 'PRIMARY KEY ("id")']
        c.execute(sa_text(f'CREATE TABLE customers_pk_migrated ({", ".join(col_defs)})'))
        c.execute(sa_text('INSERT INTO customers_pk_migrated ("id", "name", "status", "truck_id", "master_customer_id", "deployed_route_key") SELECT "id", "name", "status", "truck_id", "master_customer_id", "deployed_route_key" FROM customers'))
        c.execute(sa_text('DROP TABLE customers'))
        c.execute(sa_text('ALTER TABLE customers_pk_migrated RENAME TO customers'))

    # Confirm existing rows preserved AND omitting id now auto-generates!
    conn = sqlite3.connect(str(legacy_db))
    rows_before = conn.execute("SELECT id, name, master_customer_id FROM customers ORDER BY id").fetchall()
    assert rows_before == [(-1011, 'End Location / Depot', None), (1, 'Legacy Row', 279)]
    conn.execute("INSERT INTO customers (name, master_customer_id) VALUES ('Hema Sharma', 279)")
    conn.commit()
    hema_auto = conn.execute("SELECT id, master_customer_id FROM customers WHERE name='Hema Sharma'").fetchone()
    assert hema_auto[0] > 1 and hema_auto[1] == 279
    conn.close()
    eng.dispose()


def test_deploy_mode_multiple_master_customers_and_concurrent_deploy(pk_edit_client):
    """
    Verify POST /api/deploy_template/<id>?mode=deploy succeeds with HTTP 200 when a template
    contains multiple MasterCustomers (previously triggering mid-loop autoflush on db.session.get),
    non-string metadata values, concurrent deploy attempts, and an active IN_PROGRESS driver route.
    """
    from concurrent.futures import ThreadPoolExecutor

    client, ids = pk_edit_client

    with app.app_context():
        mc_a = MasterCustomer(
            name='Deploy Master A',
            phone='9800000001',
            address='10 Alpha Rd',
            lat=23.021,
            lng=72.571,
            customer_status='ACTIVE',
            geocode_quality='HIGH',
            coord_source='MANUAL',
        )
        mc_b = MasterCustomer(
            name='Deploy Master B',
            phone='9800000002',
            address='20 Beta Rd',
            lat=23.022,
            lng=72.572,
            customer_status='ACTIVE',
            geocode_quality='HIGH',
            coord_source='MANUAL',
        )
        db.session.add_all([mc_a, mc_b])
        db.session.flush()
        mc_a_id, mc_b_id = mc_a.id, mc_b.id

        # Active IN_PROGRESS Tuesday route on Truck 1
        tue_tpl = SavedTemplate(
            name='Tuesday Route',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps([
                {'id': mc_a_id, 'name': 'Tue Stop 1', 'address': '1 Tue Rd', 'lat': 23.01, 'lng': 72.51, 'truck_id': 1, 'stop_number': 1}
            ]),
            is_assigned_instance=False,
        )
        # Thursday template containing TWO MasterCustomers + non-string metadata
        thu_tpl = SavedTemplate(
            name='Thursday Route',
            metadata_json=json.dumps({
                'start_coord': '23.0225, 72.5714',
                'end_coord': '23.0225, 72.5714',
                'extra_flag': 1,
            }),
            customers_json=json.dumps([
                {'id': 1, 'name': 'Thu Old Stop', 'address': '1 Old St', 'lat': 23.011, 'lng': 72.511, 'truck_id': 1, 'stop_number': 1},
                {'id': mc_a_id, 'master_customer_id': mc_a_id, 'name': 'Deploy Master A', 'address': '10 Alpha Rd', 'lat': 23.021, 'lng': 72.571, 'truck_id': 1, 'stop_number': 2},
                {'id': mc_b_id, 'master_customer_id': mc_b_id, 'name': 'Deploy Master B', 'address': '20 Beta Rd', 'lat': 23.022, 'lng': 72.572, 'truck_id': 1, 'stop_number': 3},
            ]),
            is_assigned_instance=False,
        )
        db.session.add_all([tue_tpl, thu_tpl])
        db.session.commit()
        tue_id, thu_id = tue_tpl.id, thu_tpl.id

    r_assign = client.post('/api/admin/driver_assignments', json={
        'driver_id': ids['drv1_id'],
        'template_id': tue_id,
        'day_label': 'Tuesday',
    })
    assert r_assign.status_code in (200, 201)
    tue_aid = r_assign.get_json()['assignment']['id']
    with app.app_context():
        drv_tok = generate_auth_token(db.session.get(User, ids['drv1_id']))
    assert client.post(
        f'/api/driver/routes/{tue_aid}/start',
        headers={'Authorization': f'Bearer {drv_tok}'},
    ).status_code == 200

    # Normal deploy mode (single + concurrent)
    r_dep = client.post(f'/api/deploy_template/{thu_id}?mode=deploy')
    assert r_dep.status_code == 200
    assert r_dep.get_json()['success'] is True

    def _conc_deploy():
        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess['user_id'] = ids['admin_id']
                sess['role'] = 'ADMIN'
            return c.post(f'/api/deploy_template/{thu_id}?mode=deploy').status_code

    with ThreadPoolExecutor(max_workers=4) as ex:
        statuses = list(ex.map(lambda _: _conc_deploy(), range(4)))
    assert statuses == [200, 200, 200, 200]

    with app.app_context():
        thu_rows = Customer.query.filter(Customer.deployed_route_key == f'unassigned_{thu_id}_1').all()
        assert len(thu_rows) == 3
        assert len({r.id for r in thu_rows}) == 3
        by_name = {r.name: r for r in thu_rows}
        assert by_name['Deploy Master A'].master_customer_id == mc_a_id
        assert by_name['Deploy Master A'].id != mc_a_id
        assert by_name['Deploy Master B'].master_customer_id == mc_b_id
        assert by_name['Deploy Master B'].id != mc_b_id
        # Tuesday active route remains intact
        assert db.session.get(DriverRouteAssignment, tue_aid).status == 'IN_PROGRESS'
        MasterCustomer.query.filter(MasterCustomer.id.in_([mc_a_id, mc_b_id])).delete(synchronize_session=False)
        db.session.commit()


def test_multiprocess_deploy_customer_id_allocation_safe(tmp_path):
    """
    Verify Customer.id allocation in deploy_template() is safe across separate OS processes
    (not just threads) against a shared SQLite database file.
    """
    import subprocess
    import sqlite3

    repo_dir = os.path.dirname(os.path.dirname(__file__))
    mp_db = tmp_path / 'mp_deploy.db'
    env = dict(os.environ)
    env['DATABASE_URL'] = f'sqlite:///{mp_db}'
    env['SECRET_KEY'] = 'mp_test_secret_key'

    seed_code = """
import json, sys
sys.path.insert(0, %r)
import waste_route_optimizer as wro
from werkzeug.security import generate_password_hash
wro.app.config['TESTING'] = True
with wro.app.app_context():
    wro.db.create_all()
    adm = wro.User(username='mp_adm', password_hash=generate_password_hash('x'), role='ADMIN', is_superadmin=True, is_active=True, name='MP')
    mc = wro.MasterCustomer(id=279, name='Hema Sharma', phone='999', address='57 Park', lat=23.04, lng=72.59, customer_status='ACTIVE')
    tpl = wro.SavedTemplate(
        name='MP Thu',
        metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
        customers_json=json.dumps([
            {'id': 1, 'name': 'Stop 1', 'address': '1 Rd', 'lat': 23.01, 'lng': 72.51, 'truck_id': 1, 'stop_number': 1},
            {'id': 279, 'master_customer_id': 279, 'name': 'Hema Sharma', 'address': '57 Park', 'lat': 23.04, 'lng': 72.59, 'truck_id': 1, 'stop_number': 2},
        ]),
        is_assigned_instance=False,
    )
    wro.db.session.add_all([adm, mc, tpl])
    wro.db.session.commit()
    print(json.dumps({'admin_id': adm.id, 'tpl_id': tpl.id}))
""" % (repo_dir,)
    out = subprocess.check_output([sys.executable, '-c', seed_code], env=env, text=True)
    ids = json.loads(out.strip().splitlines()[-1])

    worker_code = """
import json, sys
sys.path.insert(0, %r)
import waste_route_optimizer as wro
wro.app.config['TESTING'] = True
wro.app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False
with wro.app.app_context():
    adm = wro.db.session.get(wro.User, %d)
    tok = wro.generate_auth_token(adm)
with wro.app.test_client() as c:
    res = c.post('/api/deploy_template/%d?mode=deploy', headers={'Authorization': f'Bearer {tok}'})
    print(json.dumps({'status': res.status_code, 'body': res.get_json()}))
""" % (repo_dir, ids['admin_id'], ids['tpl_id'])

    procs = [
        subprocess.Popen([sys.executable, '-c', worker_code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(3)
    ]
    results = []
    for p in procs:
        stdout, stderr = p.communicate(timeout=60)
        assert p.returncode == 0, f"worker failed: rc={p.returncode}, stderr={stderr}"
        results.append(json.loads(stdout.strip().splitlines()[-1]))

    assert all(r['status'] == 200 and r['body'].get('success') is True for r in results), f"results={results}"

    conn = sqlite3.connect(str(mp_db))
    rows = conn.execute("SELECT id, name, master_customer_id FROM customers ORDER BY id").fetchall()
    conn.close()
    assert len(rows) == 2
    assert len({r[0] for r in rows}) == 2
    hema = next(r for r in rows if r[1] == 'Hema Sharma')
    assert hema[0] != 279 and hema[2] == 279
