import csv
import io
import json
import os
from unittest.mock import patch

import openpyxl
import pytest

import waste_route_optimizer as wro
from waste_route_optimizer import (
    Customer,
    DriverLiveState,
    DriverRouteAssignment,
    MasterCustomer,
    SavedTemplate,
    Truck,
    User,
    app,
    db,
    generate_auth_token,
    migrate_saved_template_customers_to_master,
)


@pytest.fixture
def three_features_client():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    with app.app_context():
        db.create_all()
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        Customer.query.delete()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username.in_(['f3_adm', 'f3_drv1', 'f3_drv2'])).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([1, 2])).delete(synchronize_session=False)
        db.session.commit()

        adm = User(username='f3_adm', name='F3 Admin', role='ADMIN', is_active=True, is_superadmin=True)
        adm.set_password('F3AdmPass!')
        t1 = Truck(id=1, name='Truck 1', is_active=True)
        t2 = Truck(id=2, name='Truck 2', is_active=True)
        drv1 = User(username='f3_drv1', name='F3 Driver 1', role='DRIVER', truck_id=1, is_active=True)
        drv1.set_password('F3DrvPass!')
        drv2 = User(username='f3_drv2', name='F3 Driver 2', role='DRIVER', truck_id=2, is_active=True)
        drv2.set_password('F3DrvPass!')
        db.session.add_all([adm, t1, t2, drv1, drv2])
        db.session.commit()
        ids = {'adm_id': adm.id, 'drv1_id': drv1.id, 'drv2_id': drv2.id}

    client = app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = ids['adm_id']
        sess['role'] = 'ADMIN'
        sess['username'] = 'f3_adm'

    try:
        yield client, ids
    finally:
        with app.app_context():
            DriverRouteAssignment.query.delete()
            DriverLiveState.query.delete()
            Customer.query.delete()
            MasterCustomer.query.delete()
            SavedTemplate.query.delete()
            User.query.filter(User.username.in_(['f3_adm', 'f3_drv1', 'f3_drv2'])).delete(synchronize_session=False)
            Truck.query.filter(Truck.id.in_([1, 2])).delete(synchronize_session=False)
            db.session.commit()


# ============================================================================
# PART A — MASTER CUSTOMER EXPORT (EXCEL & CSV)
# ============================================================================

def test_part_a_master_customer_export_excel_csv_filters_and_security(three_features_client):
    client, ids = three_features_client

    # Empty dataset export
    r_empty = client.get('/api/master_customers/export?format=csv')
    assert r_empty.status_code == 200
    rows_empty = list(csv.reader(io.StringIO(r_empty.data.decode('utf-8-sig'))))
    assert len(rows_empty) == 1  # Header only

    with app.app_context():
        bulk = []
        for i in range(65):
            bulk.append(MasterCustomer(
                id=100 + i,
                name=f'Export Cust {i:02d}' + (' SpecialCo' if i in (5, 55) else ''),
                phone=f'980000{i:04d}',
                address=f'{i} Export Ave',
                google_maps_url=f'https://maps.google.com/?q=23.{i:04d},72.5000',
                lat=23.0 + i * 0.001,
                lng=72.5,
                customer_status='ACTIVE',
            ))
        bulk.append(MasterCustomer(id=900, name='Legacy Null', phone='9800000900', address='Null Rd', customer_status=None))
        bulk.append(MasterCustomer(id=901, name='Archived Only', phone='9800000901', address='Old Rd', customer_status='ARCHIVED'))
        db.session.add_all(bulk)
        db.session.commit()

    # Complete ACTIVE export (>50 rows across multiple pages, includes NULL status = 66 rows)
    r_xlsx = client.get('/api/master_customers/export?format=excel&status=ACTIVE')
    assert r_xlsx.status_code == 200
    assert 'spreadsheetml' in r_xlsx.headers['Content-Type']
    assert 'TrashTrekyx_Master_Customers_' in r_xlsx.headers['Content-Disposition']
    wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.data))
    ws = wb.active
    assert ws.max_row == 67  # 1 header + 66 active/null rows

    r_csv = client.get('/api/master_customers/export?format=csv&status=ACTIVE')
    assert r_csv.status_code == 200
    rows_csv = list(csv.reader(io.StringIO(r_csv.data.decode('utf-8-sig'))))
    assert len(rows_csv) == 67

    # Search filter across all pages (matches row 5 and row 55)
    r_q = client.get('/api/master_customers/export?format=csv&q=SpecialCo')
    rows_q = list(csv.reader(io.StringIO(r_q.data.decode('utf-8-sig'))))
    assert len(rows_q) == 3  # 1 header + 2 rows

    # ARCHIVED & ALL filters
    r_arch = client.get('/api/master_customers/export?format=csv&status=ARCHIVED')
    assert len(list(csv.reader(io.StringIO(r_arch.data.decode('utf-8-sig'))))) == 2
    r_all = client.get('/api/master_customers/export?format=csv&status=ALL')
    assert len(list(csv.reader(io.StringIO(r_all.data.decode('utf-8-sig'))))) == 68

    # Unauthorized & DRIVER rejected
    assert app.test_client().get('/api/master_customers/export?format=csv').status_code in (302, 401, 403)
    drv_client = app.test_client()
    with drv_client.session_transaction() as s:
        s['user_id'] = ids['drv1_id']
        s['role'] = 'DRIVER'
        s['username'] = 'f3_drv1'
    assert drv_client.get('/api/master_customers/export?format=csv').status_code == 403

    # DB count untouched
    with app.app_context():
        assert MasterCustomer.query.count() == 67


# ============================================================================
# PART B — MASTER CUSTOMER DEDUPLICATION (NO LOCATION-ONLY OR PHONE-ONLY MERGE)
# ============================================================================

def test_part_b_deduplication_prevents_location_only_and_phone_only_merges(three_features_client):
    with app.app_context():
        mc_orig = MasterCustomer(
            id=501,
            name='Shop Alpha',
            phone='9998887771',
            address='Suite 101 Commercial Complex',
            google_maps_url='https://maps.google.com/?q=23.0225,72.5714',
            lat=23.0225,
            lng=72.5714,
            customer_status='ACTIVE',
        )
        db.session.add(mc_orig)

        tpl = SavedTemplate(
            name='Dedup Audit Route',
            is_assigned_instance=False,
            customers_json=json.dumps([
                # 1. Exact same coords & URL, DIFFERENT name & address -> separate customer + manual review (NOT merged!)
                {'id': 101, 'name': 'Shop Beta', 'phone': '9998887772', 'address': 'Suite 102 Commercial Complex', 'google_maps_url': 'https://maps.google.com/?q=23.0225,72.5714', 'lat': 23.0225, 'lng': 72.5714},
                # 2. Same phone, DIFFERENT name -> separate customer + manual review (NOT merged!)
                {'id': 102, 'name': 'Shop Gamma', 'phone': '+91 99988-87771', 'address': '99 Other Ave', 'google_maps_url': 'https://maps.google.com/?q=23.0500,72.5900', 'lat': 23.0500, 'lng': 72.5900},
                # 3. Same normalized name + same address -> Duplicate of Shop Alpha (already_existing)
                {'id': 103, 'name': '  shop   alpha ', 'phone': '9998887771', 'address': 'Suite 101, Commercial Complex'},
                # 4. Same name, DIFFERENT address and location -> Separate clean customer (newly_added)
                {'id': 104, 'name': 'Shop Alpha', 'phone': '9998887799', 'address': '777 West Wing Rd', 'google_maps_url': 'https://maps.google.com/?q=23.0800,72.6100', 'lat': 23.0800, 'lng': 72.6100},
            ]),
        )
        snap = SavedTemplate(
            name='Internal Snap Excluded',
            is_assigned_instance=True,
            customers_json=json.dumps([{'id': 999, 'name': 'Snap Cust', 'phone': '9111111111', 'address': 'Snap Rd', 'lat': 23.01, 'lng': 72.51}]),
        )
        db.session.add_all([tpl, snap])
        db.session.commit()

        stats1 = migrate_saved_template_customers_to_master()
        assert stats1['templates_scanned'] == 1
        assert stats1['excluded_snapshots'] == 1
        assert stats1['processed'] == 4
        assert stats1['already_existing'] == 1
        assert stats1['newly_added'] == 1
        assert stats1['requires_manual_review'] == 2
        assert stats1['duplicates_skipped'] == 0
        assert (
            stats1['newly_added']
            + stats1['already_existing']
            + stats1['duplicates_skipped']
            + stats1['requires_manual_review']
        ) == stats1['processed']

        # Shop Beta and Shop Gamma were NOT merged into Shop Alpha
        assert MasterCustomer.query.filter_by(name='Shop Beta').first() is not None
        assert MasterCustomer.query.filter_by(name='Shop Gamma').first() is not None
        assert MasterCustomer.query.filter_by(name='Shop Alpha').count() == 2

        # Second sync is idempotent
        stats2 = migrate_saved_template_customers_to_master()
        assert stats2['newly_added'] == 0
        assert stats2['requires_manual_review'] == 0
        assert stats2['already_existing'] == 4


# ============================================================================
# PART C — DRIVER ROUTE SELECTION -> EXECUTION -> COMPLETION LOCK
# ============================================================================

def test_part_c_strict_driver_route_selection_lock_and_completion(three_features_client):
    client, ids = three_features_client

    with app.app_context():
        wed_tpl = SavedTemplate(
            name='Wednesday Route',
            is_assigned_instance=False,
            customers_json=json.dumps([
                {'id': 701, 'name': 'Wed Stop 1', 'address': '1 Wed St', 'lat': 23.02, 'lng': 72.57, 'truck_id': 1, 'stop_number': 1},
                {'id': 702, 'name': 'Wed Stop 2', 'address': '2 Wed St', 'lat': 23.03, 'lng': 72.58, 'truck_id': 1, 'stop_number': 2},
            ]),
        )
        thu_tpl = SavedTemplate(
            name='Thursday Route',
            is_assigned_instance=False,
            customers_json=json.dumps([
                {'id': 801, 'name': 'Thu Stop 1', 'address': '1 Thu St', 'lat': 23.04, 'lng': 72.59, 'truck_id': 1, 'stop_number': 1},
            ]),
        )
        db.session.add_all([wed_tpl, thu_tpl])
        db.session.commit()
        wed_tid, thu_tid = wed_tpl.id, thu_tpl.id
        drv1_tok = generate_auth_token(db.session.get(User, ids['drv1_id']))
        drv2_tok = generate_auth_token(db.session.get(User, ids['drv2_id']))

    hdr1 = {'Authorization': f'Bearer {drv1_tok}'}
    hdr2 = {'Authorization': f'Bearer {drv2_tok}'}

    r_w = client.post('/api/admin/driver_assignments', json={'driver_id': ids['drv1_id'], 'template_id': wed_tid, 'day_label': 'Wednesday'})
    r_t = client.post('/api/admin/driver_assignments', json={'driver_id': ids['drv1_id'], 'template_id': thu_tid, 'day_label': 'Thursday'})
    assert r_w.status_code == 201 and r_t.status_code == 201
    wed_aid = r_w.get_json()['assignment']['id']
    thu_aid = r_t.get_json()['assignment']['id']

    # 1. Login/list shows both ASSIGNED routes, active_assignment_id is None
    r_list = client.get('/api/driver/routes', headers=hdr1).get_json()
    assert len(r_list['assignments']) == 2
    assert r_list['active_assignment_id'] is None

    # 2. Start Wednesday -> locked to Wednesday, Thursday stays ASSIGNED
    r_start = client.post(f'/api/driver/routes/{wed_aid}/start', headers=hdr1)
    assert r_start.status_code == 200
    wed_sess = r_start.get_json()['route_session_id']

    # 3. Cannot switch to Thursday or access another driver's route
    r_sw = client.post(f'/api/driver/routes/{thu_aid}/start', headers=hdr1)
    assert r_sw.status_code == 409 and r_sw.get_json()['code'] == 'ROUTE_ALREADY_IN_PROGRESS'
    assert client.post(f'/api/driver/routes/{thu_aid}/start', headers=hdr2).status_code == 403

    # 4. Complete stop 1 -> route stays IN_PROGRESS; complete stop 2 -> COMPLETED & Thursday unlocks
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        with app.app_context():
            c_rows = Customer.query.filter(Customer.truck_id == 1, Customer.id > -1000).order_by(Customer.stop_number.asc()).all()
            s1_id, s2_id = c_rows[0].id, c_rows[1].id
        m1 = client.post('/api/mark_stop_status', headers=hdr1, json={'truck_id': 1, 'stop_id': s1_id, 'status': 'COMPLETED', 'assignment_id': wed_aid, 'route_session_id': wed_sess})
        assert m1.status_code == 200 and m1.get_json()['route_completed'] is False
        m2 = client.post('/api/mark_stop_status', headers=hdr1, json={'truck_id': 1, 'stop_id': s2_id, 'status': 'COMPLETED', 'assignment_id': wed_aid, 'route_session_id': wed_sess})
        assert m2.status_code == 200 and m2.get_json()['route_completed'] is True

    # 5. Thursday is now selectable and starts cleanly
    r_list_after = client.get('/api/driver/routes', headers=hdr1).get_json()
    assert [a['id'] for a in r_list_after['assignments']] == [thu_aid]
    assert client.post(f'/api/driver/routes/{thu_aid}/start', headers=hdr1).status_code == 200

    # 6. Verify driver_view.html enforces route-selection lock
    drv_html_path = os.path.join(os.path.dirname(wro.__file__), 'templates', 'driver_view.html')
    with open(drv_html_path, 'r', encoding='utf-8') as f:
        drv_html = f.read()
    assert 'const openDirectMapView = Boolean(activeAssign || (hasDeepLinkToken && truckId && data.has_assigned_route));' in drv_html
    assert 'if (window.activeInProgressAssignment && !window.isAdminViewActive)' in drv_html
