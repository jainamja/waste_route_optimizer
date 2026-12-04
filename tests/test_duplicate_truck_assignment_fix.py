import json
import os
import sys
import threading
import time
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from waste_route_optimizer import (
    app,
    db,
    User,
    Truck,
    Customer,
    SavedTemplate,
    MasterCustomer,
    Metadata,
    DriverLiveState,
    TruckTelemetryHistory,
    UserPermission,
    detect_truck_assignment_conflicts,
    ensure_driver_truck_assignments,
    _ensure_driver_truck_unique_index,
    upsert_driver_live_state,
)


@pytest.fixture
def client():
    app.config['TESTING'] = True
    with app.app_context():
        db.create_all()
        DriverLiveState.query.delete()
        TruckTelemetryHistory.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        UserPermission.query.delete()
        User.query.filter(User.role == 'DRIVER').delete(synchronize_session=False)
        User.query.filter(User.username.like('dup_fix_%')).delete(synchronize_session=False)
        Truck.query.delete(synchronize_session=False)
        db.session.commit()
        _ensure_driver_truck_unique_index()

        admin = User.query.filter_by(username='dup_fix_superadmin').first()
        if not admin:
            admin = User(
                username='dup_fix_superadmin',
                password_hash=generate_password_hash('AdminPass@2026!'),
                role='ADMIN',
                is_active=True,
                is_superadmin=True,
                name='Dup Fix SuperAdmin',
            )
            db.session.add(admin)
            db.session.commit()
        admin_id = admin.id
        admin_auth = getattr(admin, 'auth_version', 1)

    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['username'] = 'dup_fix_superadmin'
            sess['role'] = 'ADMIN'
            sess['is_superadmin'] = True
            sess['auth_version'] = admin_auth
        yield c

    with app.app_context():
        db.session.rollback()
        DriverLiveState.query.delete()
        TruckTelemetryHistory.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        UserPermission.query.delete()
        User.query.filter(User.role == 'DRIVER').delete(synchronize_session=False)
        User.query.filter(User.username.like('dup_fix_%')).delete(synchronize_session=False)
        Truck.query.delete(synchronize_session=False)
        db.session.commit()
        _ensure_driver_truck_unique_index()


def test_1_and_2_create_two_drivers_two_trucks_available_and_assign_different_trucks(client):
    with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')):
        r1 = client.post('/api/trucks', json={'truck_id': 1})
        r2 = client.post('/api/trucks', json={'truck_id': 2})
        assert r1.status_code == 201
        assert r2.status_code == 201

        d1_res = client.post('/api/admin_create_driver', json={
            'name': 'Anil', 'username': '9111000001', 'password': 'Pass@123', 'truck_id': 1
        })
        assert d1_res.status_code == 200
        assert d1_res.get_json()['truck_id'] == 1

        # After Truck 1 is occupied, only Truck 2 remains available
        roster = client.get('/api/drivers').get_json()
        assert [t['id'] for t in roster['available_trucks']] == [2]

        d2_res = client.post('/api/admin_create_driver', json={
            'name': 'Jainam', 'username': '9111000002', 'password': 'Pass@123', 'truck_id': 2
        })
        assert d2_res.status_code == 200
        assert d2_res.get_json()['truck_id'] == 2

        roster2 = client.get('/api/drivers').get_json()
        assert roster2['available_trucks'] == []
        by_name = {d['name']: d['truck_id'] for d in roster2['drivers']}
        assert by_name == {'Anil': 1, 'Jainam': 2}


def test_3_4_10_reject_duplicate_truck_assignments_across_all_apis_and_db_constraint(client):
    with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')):
        client.post('/api/trucks', json={'truck_id': 1})
        client.post('/api/trucks', json={'truck_id': 2})

        r_anil = client.post('/api/admin_create_driver', json={
            'name': 'Anil', 'username': '9111000011', 'password': 'Pass@123', 'truck_id': 1
        })
        r_jainam = client.post('/api/admin_create_driver', json={
            'name': 'Jainam', 'username': '9111000012', 'password': 'Pass@123', 'truck_id': 2
        })
        assert r_anil.status_code == 200 and r_jainam.status_code == 200
        jainam_id = r_jainam.get_json()['id']

        # Direct API create attempting already-occupied Truck 1 -> 409 Conflict
        dup_create = client.post('/api/admin_create_driver', json={
            'name': 'Duplicate', 'username': '9111000013', 'password': 'Pass@123', 'truck_id': 1
        })
        assert dup_create.status_code == 409
        assert dup_create.get_json().get('conflict') is True

        # Direct API reassign Jainam -> Truck 1 (occupied by Anil) -> 409 Conflict
        dup_set = client.post('/api/admin_set_driver_truck', json={
            'driver_id': jainam_id, 'truck_id': 1
        })
        assert dup_set.status_code == 409

        # Direct /api/assign_driver & /api/assign_route -> 409 Conflict
        dup_assign_drv = client.post('/api/assign_driver', json={
            'driver_id': jainam_id, 'truck_id': 1
        })
        assert dup_assign_drv.status_code == 409

        dup_assign_rt = client.post('/api/assign_route', json={
            'driver_id': jainam_id, 'truck_id': 1
        })
        assert dup_assign_rt.status_code == 409

        # Database partial unique index also prevents raw duplicate insertion
        with app.app_context():
            anil_obj = User.query.filter_by(name='Anil').first()
            jainam_obj = db.session.get(User, jainam_id)
            assert anil_obj.truck_id == 1
            assert jainam_obj.truck_id == 2
            with pytest.raises(IntegrityError):
                db.session.add(User(
                    username='raw_dup_99',
                    password_hash='x',
                    role='DRIVER',
                    is_active=True,
                    truck_id=1,
                    name='Raw Dup'
                ))
                db.session.commit()
            db.session.rollback()


def test_5_and_6_create_driver_when_no_trucks_available_creates_unassigned(client):
    with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')):
        # Case A: zero trucks exist in fleet
        res_empty = client.post('/api/admin_create_driver', json={
            'name': 'Unassigned One', 'username': '9111000021', 'password': 'Pass@123'
        })
        assert res_empty.status_code == 200
        assert res_empty.get_json()['truck_id'] is None

        # Case B: only Truck 1 exists and is occupied -> creating another driver leaves it Unassigned (never generates Truck 2)
        client.post('/api/trucks', json={'truck_id': 1})
        res_t1 = client.post('/api/admin_create_driver', json={
            'name': 'Anil', 'username': '9111000022', 'password': 'Pass@123', 'truck_id': 1
        })
        assert res_t1.status_code == 200

        res_full = client.post('/api/admin_create_driver', json={
            'name': 'Jainam', 'username': '9111000023', 'password': 'Pass@123'
        })
        assert res_full.status_code == 200
        assert res_full.get_json()['truck_id'] is None

        roster = client.get('/api/drivers').get_json()
        assert [t['id'] for t in roster['trucks']] == [1]
        by_name = {d['name']: d['truck_id'] for d in roster['drivers']}
        assert by_name['Anil'] == 1
        assert by_name['Unassigned One'] is None
        assert by_name['Jainam'] is None


def test_7_and_8_release_truck_reassign_and_edit_driver_assignment(client):
    with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')):
        client.post('/api/trucks', json={'truck_id': 1})
        client.post('/api/trucks', json={'truck_id': 2})

        r_a = client.post('/api/admin_create_driver', json={
            'name': 'Anil', 'username': '9111000031', 'password': 'Pass@123', 'truck_id': 1
        })
        r_b = client.post('/api/admin_create_driver', json={
            'name': 'Jainam', 'username': '9111000032', 'password': 'Pass@123'
        })
        a_id = r_a.get_json()['id']
        b_id = r_b.get_json()['id']

        # Deleting occupied Truck 1 is rejected
        del_busy = client.delete('/api/trucks/1')
        assert del_busy.status_code == 409

        # Release Truck 1 from Anil
        rel_res = client.post('/api/admin_set_driver_truck', json={'driver_id': a_id, 'truck_id': None})
        assert rel_res.status_code == 200
        assert rel_res.get_json()['truck_id'] is None

        # Assign freed Truck 1 to Jainam
        assign_b = client.post('/api/admin_set_driver_truck', json={'driver_id': b_id, 'truck_id': 1})
        assert assign_b.status_code == 200
        assert assign_b.get_json()['truck_id'] == 1

        # Edit Jainam's assignment from Truck 1 -> Truck 2 (safely releasing Truck 1)
        edit_b = client.post('/api/admin_set_driver_truck', json={'driver_id': b_id, 'truck_id': 2})
        assert edit_b.status_code == 200
        assert edit_b.get_json()['truck_id'] == 2

        roster = client.get('/api/drivers').get_json()
        assert [t['id'] for t in roster['available_trucks']] == [1]
        assert client.delete('/api/trucks/1').status_code == 200


def test_9_simultaneous_assignment_requests_to_same_truck_allow_only_one(client):
    with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')):
        client.post('/api/trucks', json={'truck_id': 5})
        r1 = client.post('/api/admin_create_driver', json={
            'name': 'Race One', 'username': '9111000041', 'password': 'Pass@123'
        })
        r2 = client.post('/api/admin_create_driver', json={
            'name': 'Race Two', 'username': '9111000042', 'password': 'Pass@123'
        })
        d1_id = r1.get_json()['id']
        d2_id = r2.get_json()['id']

        results = []
        barrier = threading.Barrier(2)

        def assign_worker(did):
            with app.test_client() as tc:
                with tc.session_transaction() as sess:
                    with app.app_context():
                        adm = User.query.filter_by(username='dup_fix_superadmin').first()
                        sess['user_id'] = adm.id
                        sess['username'] = adm.username
                        sess['role'] = 'ADMIN'
                        sess['is_superadmin'] = True
                        sess['auth_version'] = getattr(adm, 'auth_version', 1)
                barrier.wait(timeout=5)
                res = tc.post('/api/admin_set_driver_truck', json={'driver_id': did, 'truck_id': 5})
                results.append((did, res.status_code))

        t1 = threading.Thread(target=assign_worker, args=(d1_id,))
        t2 = threading.Thread(target=assign_worker, args=(d2_id,))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        statuses = sorted(s for _, s in results)
        assert statuses == [200, 409]
        with app.app_context():
            holders = User.query.filter_by(role='DRIVER', is_active=True, truck_id=5).all()
            assert len(holders) == 1


def test_existing_conflict_detection_preservation_and_safe_resolution(client):
    """Simulate legacy duplicate rows in SQLite, verify zero auto-mutation, then resolve safely via API."""
    with app.app_context():
        db.session.execute(text("DROP INDEX IF EXISTS uq_users_active_driver_truck;"))
        db.session.commit()

        d_anil = User(username='legacy_anil', password_hash='x', role='DRIVER', name='Anil', truck_id=1, is_active=True)
        d_jainam = User(username='legacy_jainam', password_hash='x', role='DRIVER', name='Jainam', truck_id=1, is_active=True)
        d_third = User(username='legacy_ramesh', password_hash='x', role='DRIVER', name='Ramesh', truck_id=None, is_active=True)
        db.session.add_all([d_anil, d_jainam, d_third])
        db.session.commit()
        anil_id, jainam_id, ramesh_id = d_anil.id, d_jainam.id, d_third.id

        # Must preserve both records without silently deleting or picking a winner
        conflicts = ensure_driver_truck_assignments()
        assert len(conflicts) == 1
        assert conflicts[0]['truck_id'] == 1
        assert db.session.get(User, anil_id).truck_id == 1
        assert db.session.get(User, jainam_id).truck_id == 1

    roster = client.get('/api/drivers').get_json()
    assert len(roster['conflicts']) == 1
    by_name = {d['name']: d for d in roster['drivers']}
    assert by_name['Anil']['has_conflict'] is True
    assert by_name['Jainam']['has_conflict'] is True
    assert by_name['Ramesh']['has_conflict'] is False

    with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')):
        # Assigning Ramesh to conflicting Truck 1 must still be rejected
        assert client.post('/api/admin_set_driver_truck', json={'driver_id': ramesh_id, 'truck_id': 1}).status_code == 409

        # Admin explicitly selects Anil to retain Truck 1
        res_ok = client.post('/api/admin/resolve_truck_conflicts', json={'truck_id': 1, 'keep_driver_id': anil_id})
        assert res_ok.status_code == 200
        rj = res_ok.get_json()
        assert rj['unique_index_enforced'] is True
        assert rj['conflicts'] == []

    with app.app_context():
        assert db.session.get(User, anil_id).truck_id == 1
        assert db.session.get(User, jainam_id).truck_id is None  # Account preserved!
        with pytest.raises(IntegrityError):
            db.session.add(User(username='post_resolve_dup', password_hash='x', role='DRIVER', name='Dup', truck_id=1, is_active=True))
            db.session.commit()
        db.session.rollback()


def test_11_permissions_admin_limited_vs_superadmin(client):
    with app.app_context():
        limited = User(
            username='dup_fix_limited',
            password_hash=generate_password_hash('LimPass@123'),
            role='ADMIN',
            is_active=True,
            is_superadmin=False,
            name='Limited Admin',
        )
        unpriv_driver = User(
            username='9111000051',
            password_hash=generate_password_hash('DrvPass@123'),
            role='DRIVER',
            is_active=True,
            truck_id=None,
            name='Plain Driver',
        )
        db.session.add_all([limited, unpriv_driver])
        db.session.commit()
        lim_id, lim_auth = limited.id, getattr(limited, 'auth_version', 1)
        drv_id, drv_auth = unpriv_driver.id, getattr(unpriv_driver, 'auth_version', 1)

    # Driver cannot manage fleet trucks or driver assignments
    with app.test_client() as drv_client:
        with drv_client.session_transaction() as sess:
            sess['user_id'] = drv_id
            sess['username'] = '9111000051'
            sess['role'] = 'DRIVER'
            sess['auth_version'] = drv_auth
        assert drv_client.get('/api/trucks').status_code in (401, 403)
        assert drv_client.post('/api/trucks', json={'truck_id': 1}).status_code in (401, 403)
        assert drv_client.post('/api/admin_set_driver_truck', json={'driver_id': drv_id, 'truck_id': 1}).status_code in (401, 403)

    # Limited admin with zero permissions is denied (403)
    with app.test_client() as lim_client:
        with lim_client.session_transaction() as sess:
            sess['user_id'] = lim_id
            sess['username'] = 'dup_fix_limited'
            sess['role'] = 'ADMIN'
            sess['is_superadmin'] = False
            sess['auth_version'] = lim_auth
        assert lim_client.get('/api/drivers').status_code == 403
        assert lim_client.post('/api/trucks', json={'truck_id': 9}).status_code == 403

        # Grant required permissions
        with app.app_context():
            for perm in ('drivers.view', 'trucks.view', 'trucks.create', 'drivers.create', 'drivers.assign_truck'):
                db.session.add(UserPermission(user_id=lim_id, permission=perm))
            db.session.commit()

        assert lim_client.get('/api/drivers').status_code == 200
        assert lim_client.post('/api/trucks', json={'truck_id': 9}).status_code == 201


def test_12_route_assignment_and_stale_gps_isolation_on_reassignment(client):
    with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')), \
         patch('waste_route_optimizer.get_firebase_token', return_value='fake_tok'), \
         patch('requests.put') as mock_put, \
         patch('requests.patch') as mock_patch, \
         patch('requests.delete') as mock_del:
        mock_put.return_value.status_code = 200
        mock_patch.return_value.status_code = 200
        mock_del.return_value.status_code = 200

        client.post('/api/trucks', json={'truck_id': 1})
        r_a = client.post('/api/admin_create_driver', json={
            'name': 'Driver Alpha', 'username': '9111000061', 'password': 'Pass@123', 'truck_id': 1
        })
        r_b = client.post('/api/admin_create_driver', json={
            'name': 'Driver Beta', 'username': '9111000062', 'password': 'Pass@123'
        })
        alpha_id = r_a.get_json()['id']
        beta_id = r_b.get_json()['id']

        with app.app_context():
            now_ms = int(time.time() * 1000)
            upsert_driver_live_state(
                driver_id=alpha_id, truck_id=1, status='online', location_available=True,
                latitude=23.045, longitude=72.567, heartbeat_at=now_ms, location_at=now_ms, commit=True
            )
            tpl = SavedTemplate(
                name='GeoDupTestRoute',
                metadata_json=json.dumps({'start_coords': json.dumps(['23.02, 72.57']), 'end_coords': json.dumps(['23.02, 72.57'])}),
                customers_json=json.dumps([{'id': 501, 'name': 'Stop 1', 'lat': 23.03, 'lng': 72.58, 'truck_id': 1, 'stop_number': 1}]),
                is_assigned_instance=False
            )
            db.session.add(tpl)
            db.session.commit()
            tpl_id = tpl.id

        # Deploy saved template -> stays unassigned
        dep_res = client.post(f'/api/deploy_template/{tpl_id}?mode=deploy')
        assert dep_res.status_code == 200
        data_un = client.get('/api/data').get_json()
        assert data_un['unassigned_count'] == 1
        assert data_un['assigned_count'] == 0
        rk = data_un['route_groups'][0]['route_key']

        # Release Truck 1 from Alpha, then assign Truck 1 to Beta
        assert client.post('/api/admin_set_driver_truck', json={'driver_id': alpha_id, 'truck_id': None}).status_code == 200
        assert client.post('/api/admin_set_driver_truck', json={'driver_id': beta_id, 'truck_id': 1}).status_code == 200

        # Assign unassigned route to Beta -> uses Beta's Truck 1
        assign_res = client.post('/api/assign_driver', json={'route_key': rk, 'driver_id': beta_id})
        assert assign_res.status_code == 200
        assert assign_res.get_json()['truck_id'] == 1

        # Verify Alpha's old GPS coords do NOT appear as Truck 1 live location
        fleet = client.get('/api/live_fleet_status').get_json()['fleet_telemetry']
        assert '1' in fleet
        assert fleet['1']['driverName'] == 'Driver Beta'
        assert fleet['1']['currentLat'] is None
        assert fleet['1']['currentLng'] is None
        assert fleet['1']['lastKnownLat'] is None
        assert fleet['1']['lastKnownLng'] is None
        assert fleet['1']['location_available'] is False
        assert fleet['1']['hasFreshGps'] is False


def test_driver_management_ui_playwright_e2e(client):
    """Full Playwright browser test verifying Driver Management Unassigned display, conflict resolution, and dropdown filtering."""
    playwright_sync = pytest.importorskip('playwright.sync_api')

    with app.app_context():
        db.session.execute(text("DROP INDEX IF EXISTS uq_users_active_driver_truck;"))
        db.session.add_all([
            User(username='9111000071', password_hash='x', role='DRIVER', name='Anil', truck_id=1, is_active=True),
            User(username='9111000072', password_hash='x', role='DRIVER', name='Jainam', truck_id=1, is_active=True),
        ])
        db.session.commit()
        admin = User.query.filter_by(username='dup_fix_superadmin').first()
        admin_id, admin_auth = admin.id, getattr(admin, 'auth_version', 1)

    with app.test_request_context():
        pass

    server = make_server('127.0.0.1', 0, app, threaded=True)
    port = server.server_port
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        from urllib.parse import quote
        from waste_route_optimizer import generate_auth_token
        with app.app_context():
            tok = generate_auth_token(db.session.get(User, admin_id))

        with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')), \
             patch('waste_route_optimizer.get_firebase_token', return_value='fake_tok'), \
             patch('requests.patch') as mock_patch, \
             patch('requests.delete') as mock_del:
            mock_patch.return_value.status_code = 200
            mock_del.return_value.status_code = 200

            with playwright_sync.sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(viewport={'width': 1280, 'height': 900})
                page = context.new_page()

                next_enc = quote('/dashboard?tab=drivers', safe='')
                page.goto(f'http://127.0.0.1:{port}/api/admin_token_auth?token={tok}&next={next_enc}', wait_until='domcontentloaded')
                page.wait_for_selector('#driver-conflict-banner', state='visible', timeout=10000)

                # Conflict banner detects Anil + Jainam sharing Truck 1
                banner_txt = page.locator('#driver-conflict-banner').inner_text()
                assert 'Truck 1' in banner_txt and 'Anil' in banner_txt and 'Jainam' in banner_txt

                # Resolve conflict selecting Anil to retain Truck 1
                page.click('#driver-conflict-banner button:has-text("Resolve Conflict")')
                page.wait_for_selector('#resolve-conflict-modal', state='visible')
                anil_opt = page.locator('#resolve-conflict-keep-select option:has-text("Keep Anil")').get_attribute('value')
                page.select_option('#resolve-conflict-keep-select', value=anil_opt)
                page.click('#btn-confirm-resolve-conflict')
                page.wait_for_selector('#driver-conflict-banner', state='hidden', timeout=10000)

                # Anil shows Truck 1, Jainam shows Unassigned (NOT Truck 1!)
                anil_row = page.locator('#driver-list .driver-item:has-text("Anil")')
                jainam_row = page.locator('#driver-list .driver-item:has-text("Jainam")')
                assert 'Truck 1' in anil_row.inner_text()
                assert 'Unassigned' in jainam_row.inner_text()
                assert 'Truck 1' not in jainam_row.inner_text()

                # Add Truck 2 via UI
                page.click('#btn-add-truck')
                page.fill('#new-truck-number', '2')
                page.click('#btn-submit-truck')
                page.wait_for_selector('#fleet-trucks-bar:has-text("Truck 2")', timeout=10000)

                # Open Add Driver modal -> Truck 1 is occupied, only Truck 2 + Unassigned selectable
                page.click('#btn-add-driver')
                page.wait_for_selector('#add-driver-modal', state='visible')
                opt_values = page.locator('#new-driver-truck option').all_inner_texts()
                assert any('Truck 2' in t for t in opt_values)
                assert not any('Truck 1' in t for t in opt_values)

                page.fill('#new-driver-name', 'Ramesh')
                page.fill('#new-driver-phone', '9111000073')
                page.fill('#new-driver-pass', 'Pass@123')
                page.select_option('#new-driver-truck', value='2')
                page.click('#btn-submit-driver')
                page.wait_for_selector('#driver-list .driver-item:has-text("Ramesh"):has-text("Truck 2")', timeout=10000)

                # Open Add Driver modal again when all trucks occupied -> hint shown, creates Unassigned
                page.click('#btn-add-driver')
                page.wait_for_selector('#new-driver-truck-hint', state='visible')
                assert 'Unassigned' in page.locator('#new-driver-truck-hint').inner_text()
                page.fill('#new-driver-name', 'Suresh')
                page.fill('#new-driver-phone', '9111000074')
                page.fill('#new-driver-pass', 'Pass@123')
                page.click('#btn-submit-driver')
                page.wait_for_selector('#driver-list .driver-item:has-text("Suresh"):has-text("Unassigned")', timeout=10000)

                # Release Truck 1 from Anil via UI button (auto-accept confirm), then assign Truck 1 to Jainam via Edit modal
                page.on('dialog', lambda d: d.accept())
                page.locator('#driver-list .driver-item:has-text("Anil") button:has-text("Release")').click()
                page.wait_for_selector('#driver-list .driver-item:has-text("Anil"):has-text("Unassigned")', timeout=10000)

                page.locator('#driver-list .driver-item:has-text("Jainam") button:has-text("Assign Truck")').click()
                page.wait_for_selector('#edit-driver-truck-modal', state='visible')
                edit_opts = page.locator('#edit-driver-truck-select option').all_inner_texts()
                assert any('Truck 1' in t for t in edit_opts)
                assert not any('Truck 2' in t for t in edit_opts)
                page.select_option('#edit-driver-truck-select', value='1')
                page.click('#btn-save-driver-truck')
                page.wait_for_selector('#driver-list .driver-item:has-text("Jainam"):has-text("Truck 1")', timeout=10000)

                browser.close()
    finally:
        server.shutdown()
