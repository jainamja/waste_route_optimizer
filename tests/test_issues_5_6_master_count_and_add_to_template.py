import json
import os
import threading

import pytest
from werkzeug.serving import make_server

from waste_route_optimizer import (
    Customer,
    DriverRouteAssignment,
    MasterCustomer,
    SavedTemplate,
    User,
    app,
    db,
)


@pytest.fixture
def issues_5_6_client():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    with app.app_context():
        db.create_all()
        DriverRouteAssignment.query.delete()
        Customer.query.delete()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username.in_(['adm_56', 'drv_56'])).delete(synchronize_session=False)
        db.session.commit()

        adm = User(username='adm_56', name='Admin 56', role='ADMIN', is_active=True, is_superadmin=True)
        adm.set_password('Adm56Pass!')
        drv = User(username='drv_56', name='Driver 56', role='DRIVER', truck_id=1, is_active=True)
        drv.set_password('Drv56Pass!')
        db.session.add_all([adm, drv])
        db.session.commit()
        ids = {'adm_id': adm.id, 'drv_id': drv.id}

    client = app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = ids['adm_id']
        sess['role'] = 'ADMIN'
        sess['username'] = 'adm_56'

    try:
        yield client, ids
    finally:
        with app.app_context():
            DriverRouteAssignment.query.delete()
            Customer.query.delete()
            MasterCustomer.query.delete()
            SavedTemplate.query.delete()
            User.query.filter(User.username.in_(['adm_56', 'drv_56'])).delete(synchronize_session=False)
            db.session.commit()


# ============================================================================
# ISSUE 5 — MASTER CUSTOMER LIST COUNT & PAGINATION CONSISTENCY
# ============================================================================

def test_issue5_master_customer_counts_pagination_filters_and_mutations(issues_5_6_client):
    client, _ = issues_5_6_client

    # Empty state
    r0 = client.get('/api/master_customers?page=1&limit=50')
    assert r0.status_code == 200
    d0 = r0.get_json()
    assert d0['total'] == 0
    assert d0['total_pages'] == 1
    assert d0['customers'] == []

    # Fewer than 50 (e.g. 23) + 2 ARCHIVED + 1 legacy NULL status
    with app.app_context():
        rows = []
        for i in range(23):
            rows.append(MasterCustomer(
                id=100 + i,
                name=f'Alpha Cust {i:02d}',
                phone=f'970000{i:04d}',
                address=f'{i} Market St',
                lat=23.01 + i * 0.001,
                lng=72.51 + i * 0.001,
                customer_status='ACTIVE',
            ))
        rows.append(MasterCustomer(id=200, name='Legacy Null Status', phone='9700009999', address='9 Legacy Rd', lat=23.02, lng=72.52, customer_status=None))
        rows.append(MasterCustomer(id=201, name='Archived One', phone='9700008888', address='1 Old Rd', lat=23.02, lng=72.52, customer_status='ARCHIVED'))
        rows.append(MasterCustomer(id=202, name='Archived Two', phone='9700007777', address='2 Old Rd', lat=23.02, lng=72.52, customer_status='ARCHIVED'))
        db.session.add_all(rows)
        db.session.commit()

    r_lt50 = client.get('/api/master_customers?page=1&limit=50')
    assert r_lt50.get_json()['total'] == 24
    assert r_lt50.get_json()['total_pages'] == 1
    assert len(r_lt50.get_json()['customers']) == 24

    # Add 26 more -> exactly 50 ACTIVE customers
    with app.app_context():
        db.session.add_all([
            MasterCustomer(id=300 + i, name=f'Beta Cust {i:02d}', phone=f'960000{i:04d}', address=f'{i} Beta Rd', lat=23.03, lng=72.53, customer_status='ACTIVE')
            for i in range(26)
        ])
        db.session.commit()

    r_eq50 = client.get('/api/master_customers?page=1&limit=50')
    assert r_eq50.get_json()['total'] == 50
    assert r_eq50.get_json()['total_pages'] == 1
    assert len(r_eq50.get_json()['customers']) == 50

    # Add 65 more -> 115 ACTIVE (3 pages)
    with app.app_context():
        db.session.add_all([
            MasterCustomer(id=400 + i, name=f'Gamma Cust {i:02d}', phone=f'950000{i:04d}', address=f'{i} Gamma Rd', lat=23.04, lng=72.54, customer_status='ACTIVE')
            for i in range(65)
        ])
        db.session.commit()

    r_p1 = client.get('/api/master_customers?page=1&limit=50').get_json()
    r_p2 = client.get('/api/master_customers?page=2&limit=50').get_json()
    r_p3 = client.get('/api/master_customers?page=3&limit=50').get_json()
    assert r_p1['total'] == 115 and r_p1['total_pages'] == 3 and len(r_p1['customers']) == 50
    assert r_p2['total'] == 115 and len(r_p2['customers']) == 50
    assert r_p3['total'] == 115 and len(r_p3['customers']) == 15

    # Search filter & clearing filter
    r_search = client.get('/api/master_customers?page=1&limit=50&q=Alpha').get_json()
    assert r_search['total'] == 23
    assert len(r_search['customers']) == 23
    r_arch = client.get('/api/master_customers?page=1&limit=50&status=ARCHIVED').get_json()
    assert r_arch['total'] == 2

    # Add customer via API -> total increments to 116
    r_add = client.post('/api/master_customers', json={
        'name': 'New API Customer',
        'phone': '9998887776',
        'address': '100 New Ave',
        'google_maps_url': 'https://maps.app.goo.gl/FQv6v3te77gMxJow9',
        'lat': 23.05,
        'lng': 72.55,
    })
    assert r_add.status_code in (200, 201)
    new_id = r_add.get_json()['customer']['id']
    assert client.get('/api/master_customers?page=1&limit=50').get_json()['total'] == 116

    # Archive customer via API -> total returns to 115
    r_del = client.delete(f'/api/master_customers/{new_id}')
    assert r_del.status_code == 200
    assert client.get('/api/master_customers?page=1&limit=50').get_json()['total'] == 115


# ============================================================================
# ISSUE 6 — ADDING MASTER CUSTOMER TO SAVED TEMPLATE
# ============================================================================

def test_issue6_add_master_customer_to_saved_template_id_and_isolation(issues_5_6_client):
    client, ids = issues_5_6_client

    with app.app_context():
        # Two MasterCustomers, plus an existing stop in Template 1 whose local id happens to equal mc1.id!
        mc1 = MasterCustomer(id=10, name='Master Ten', phone='9811111110', address='10 Ten Rd', google_maps_url='https://maps.google.com/?q=23.01,72.51', lat=23.01, lng=72.51, customer_status='ACTIVE')
        mc2 = MasterCustomer(id=11, name='Master Eleven', phone='9811111111', address='11 Eleven Rd', google_maps_url='https://maps.google.com/?q=23.02,72.52', lat=23.02, lng=72.52, customer_status='ACTIVE')
        mc_arch = MasterCustomer(id=12, name='Archived MC', phone='9811111112', address='12 Arch Rd', lat=23.03, lng=72.53, customer_status='ARCHIVED')

        # Existing DB Customer with id=50 to ensure allocated template-local ID skips DB max too
        db.session.add(Customer(id=50, name='Live Stop', address='50 Live St', lat=23.0, lng=72.5, truck_id=1, stop_number=1, status='PENDING'))

        tpl1 = SavedTemplate(
            name='Template One',
            is_assigned_instance=False,
            metadata_json=json.dumps({'start_coord': '23.00, 72.50', 'end_coord': '23.00, 72.50'}),
            customers_json=json.dumps([
                {'id': 10, 'name': 'Existing Local Stop 10', 'address': '1 Existing St', 'lat': 23.005, 'lng': 72.505, 'truck_id': 1, 'stop_number': 1}
            ]),
        )
        tpl2 = SavedTemplate(
            name='Template Two',
            is_assigned_instance=False,
            metadata_json=json.dumps({'start_coord': '23.00, 72.50', 'end_coord': '23.00, 72.50'}),
            customers_json='[]',
        )
        # Assigned snapshot (must NOT be modifiable via /add_customer)
        snap = SavedTemplate(name='Assigned Snap', is_assigned_instance=True, customers_json='[]')
        db.session.add_all([mc1, mc2, mc_arch, tpl1, tpl2, snap])
        db.session.commit()
        t1_id, t2_id, snap_id = tpl1.id, tpl2.id, snap.id

        # Create active driver assignment on truck 1
        da = DriverRouteAssignment(
            driver_id=ids['drv_id'], truck_id=1, day_label='Tuesday',
            snapshot_template_id=snap_id, route_name='Assigned Snap',
            status='IN_PROGRESS', is_active_session=True, route_session_id='sess_56'
        )
        db.session.add(da)
        db.session.commit()
        da_id = da.id

    # 1. Add mc1 to Template One -> local id MUST NOT collide with 10 or 50!
    r1 = client.post(f'/api/templates/{t1_id}/add_customer', json={'customer_id': 10})
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1['success'] is True
    assert d1['customer']['master_customer_id'] == 10
    assert d1['customer']['id'] not in (10, 50)
    assert d1['customer']['name'] == 'Master Ten'

    # 2. Duplicate add to same template -> 409, no duplicate created
    r_dup = client.post(f'/api/templates/{t1_id}/add_customer', json={'customer_id': 10})
    assert r_dup.status_code == 409

    # 3. Same MasterCustomer CAN be added to Template Two
    r_t2 = client.post(f'/api/templates/{t2_id}/add_customer', json={'customer_id': 10})
    assert r_t2.status_code == 200
    assert r_t2.get_json()['customer']['master_customer_id'] == 10

    # 4. Concurrent insertion of mc2 & mc1 into Template One -> no lost updates or duplicates
    conc_results = []
    def _add_worker(cid):
        c = app.test_client()
        with c.session_transaction() as s:
            s['user_id'] = ids['adm_id']
            s['role'] = 'ADMIN'
            s['username'] = 'adm_56'
        resp = c.post(f'/api/templates/{t1_id}/add_customer', json={'customer_id': cid})
        conc_results.append((cid, resp.status_code))

    threads = [threading.Thread(target=_add_worker, args=(11,)) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(code for _, code in conc_results) == [200, 409, 409]

    # Verify Template One has 3 unique stops with unique local IDs and intact existing stop
    r_det = client.get(f'/api/templates/{t1_id}').get_json()
    stops = r_det['template']['customers']
    assert len(stops) == 3
    stop_ids = [s['id'] for s in stops]
    assert len(set(stop_ids)) == 3
    assert any(s['name'] == 'Existing Local Stop 10' and s['id'] == 10 for s in stops)
    assert [s['stop_number'] for s in stops] == [1, 2, 3]

    # 5. Missing/archived customer, missing/assigned snapshot, unauthorized driver
    assert client.post(f'/api/templates/{t1_id}/add_customer', json={'customer_id': 99999}).status_code == 404
    assert client.post(f'/api/templates/{t1_id}/add_customer', json={'customer_id': 12}).status_code == 404
    assert client.post(f'/api/templates/{snap_id}/add_customer', json={'customer_id': 10}).status_code == 404

    drv_client = app.test_client()
    with drv_client.session_transaction() as s:
        s['user_id'] = ids['drv_id']
        s['role'] = 'DRIVER'
        s['username'] = 'drv_56'
    assert drv_client.post(f'/api/templates/{t1_id}/add_customer', json={'customer_id': 10}).status_code in (401, 403)

    # 6. Active assignment & live stop untouched
    with app.app_context():
        da_after = db.session.get(DriverRouteAssignment, da_id)
        assert da_after.status == 'IN_PROGRESS' and da_after.is_active_session is True
        assert DriverRouteAssignment.query.count() == 1

    # 7. Deploy modified Template One -> HTTP 200 and Master Ten survives deployment
    r_dep = client.post(f'/api/deploy_template/{t1_id}?mode=deploy')
    assert r_dep.status_code == 200
    with app.app_context():
        deployed_names = [c.name for c in Customer.query.filter(Customer.truck_id.is_(None)).all()]
        assert 'Master Ten' in deployed_names and 'Master Eleven' in deployed_names


# ============================================================================
# PLAYWRIGHT BROWSER VERIFICATION OF PAGINATION & ADD TO TEMPLATE MODAL
# ============================================================================

def test_issues_5_6_browser_pagination_and_add_to_template(issues_5_6_client):
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright

    with app.app_context():
        db.session.add_all([
            MasterCustomer(id=700 + i, name=f'Browser MC {i:02d}', phone=f'940000{i:04d}', address=f'{i} Browser Rd', lat=23.01, lng=72.51, customer_status='ACTIVE')
            for i in range(55)
        ])
        tpl = SavedTemplate(name='Browser Template', is_assigned_instance=False, customers_json='[]')
        db.session.add(tpl)
        db.session.commit()
        tpl_id = tpl.id

    server = make_server('127.0.0.1', 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f'http://127.0.0.1:{server.server_port}'

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={'width': 1366, 'height': 860})
            ctx.route('**/*', lambda r: r.abort() if ('firebase' in r.request.url or 'openstreetmap' in r.request.url) else r.continue_())
            page = ctx.new_page()

            page.goto(f'{base_url}/login', wait_until='domcontentloaded')
            page.fill('input[name="username"]', 'adm_56')
            page.fill('input[name="password"]', 'Adm56Pass!')
            page.click('button[type="submit"]')
            page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

            page.goto(f'{base_url}/master-customers', wait_until='domcontentloaded')
            page.wait_for_function("() => (document.getElementById('master-cust-page-info')?.innerText || '').includes('1-50 of 55 customers')", timeout=15000)
            page.click('#btn-cust-next')
            page.wait_for_function("() => (document.getElementById('master-cust-page-info')?.innerText || '').includes('51-55 of 55 customers')", timeout=15000)

            # Open Add to Template modal and add first visible customer
            page.click('.cust-actions button:has-text("Add to Template")')
            page.wait_for_selector('#add-to-template-modal', state='visible', timeout=10000)
            page.select_option('#destination-template-select', str(tpl_id))
            page.click('#btn-confirm-add-template')
            page.wait_for_function("() => (document.getElementById('add-to-template-alert')?.innerText || '').includes('added to template')", timeout=10000)

            browser.close()
    finally:
        server.shutdown()
