import csv
import io
import json
import threading

import pytest
from werkzeug.serving import make_server

from waste_route_optimizer import (
    MasterCustomer,
    SavedTemplate,
    User,
    app,
    db,
)


@pytest.fixture
def list_same_society_client():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    with app.app_context():
        db.create_all()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username.in_(['list_soc_adm', 'list_soc_drv'])).delete(synchronize_session=False)
        db.session.commit()

        adm = User(username='list_soc_adm', name='List Society Admin', role='ADMIN', is_active=True, is_superadmin=True)
        adm.set_password('ListSocAdmPass!')
        drv = User(username='list_soc_drv', name='List Society Driver', role='DRIVER', truck_id=1, is_active=True)
        drv.set_password('ListSocDrvPass!')
        db.session.add_all([adm, drv])
        db.session.commit()
        ids = {'adm_id': adm.id, 'drv_id': drv.id}

    client = app.test_client()
    with client.session_transaction() as s:
        s['user_id'] = ids['adm_id']
        s['role'] = 'ADMIN'
        s['username'] = 'list_soc_adm'

    try:
        yield client, ids
    finally:
        with app.app_context():
            MasterCustomer.query.delete()
            SavedTemplate.query.delete()
            User.query.filter(User.username.in_(['list_soc_adm', 'list_soc_drv'])).delete(synchronize_session=False)
            db.session.commit()


def test_master_customer_list_same_society_exact_ids_and_pagination(list_same_society_client):
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright
    client, ids = list_same_society_client

    expected_active_ids = set()
    expected_archived_ids = set()

    with app.app_context():
        rows = []
        cid = 1
        # 10 different customers from Society A (sharing exact address & coords; two share a phone number)
        for i in range(1, 11):
            rows.append(MasterCustomer(
                id=cid,
                name=f'Society A Member {i:02d}',
                phone='9800000001' if i in (1, 2) else f'98000001{i:02d}',
                address='Plot 10, Society A Residency',
                lat=23.0225,
                lng=72.5714,
                customer_status='ACTIVE',
            ))
            expected_active_ids.add(cid)
            cid += 1

        # 8 different customers from Society B (sharing exact address & coords)
        for i in range(1, 9):
            rows.append(MasterCustomer(
                id=cid,
                name=f'Society B Member {i:02d}',
                phone=f'98000002{i:02d}',
                address='Plot 20, Society B Residency',
                lat=23.0350,
                lng=72.5850,
                customer_status='ACTIVE',
            ))
            expected_active_ids.add(cid)
            cid += 1

        # 5 different customers from Society C
        for i in range(1, 6):
            rows.append(MasterCustomer(
                id=cid,
                name=f'Society C Member {i:02d}',
                phone=f'98000003{i:02d}',
                address='Plot 30, Society C Residency',
                lat=23.0450,
                lng=72.5950,
                customer_status='ACTIVE',
            ))
            expected_active_ids.add(cid)
            cid += 1

        # Duplicate names with different IDs, legacy NULL, empty '', lowercase 'active'
        for name, st in [
            ('Duplicate Name Person', 'ACTIVE'),
            ('Duplicate Name Person', 'active '),
            ('Legacy Null Customer', None),
            ('Legacy Empty Customer', ''),
        ]:
            rows.append(MasterCustomer(
                id=cid, name=name, phone=f'98000009{cid:02d}', address=f'{cid} Legacy Lane',
                lat=23.05, lng=72.60, customer_status=st,
            ))
            expected_active_ids.add(cid)
            cid += 1

        # Extra customers to span >1 page (total active = 62 -> 2 pages of 50)
        for k in range(35):
            rows.append(MasterCustomer(
                id=cid, name=f'Extra Customer {k:02d}', phone=f'9700000{k:03d}',
                address=f'{k} Extra St', lat=23.06, lng=72.61, customer_status='ACTIVE',
            ))
            expected_active_ids.add(cid)
            cid += 1

        # 2 ARCHIVED customers
        for a in range(2):
            rows.append(MasterCustomer(
                id=cid, name=f'Archived Member {a + 1}', phone=f'960000000{a}',
                address='Archived Society', customer_status='ARCHIVED',
            ))
            expected_archived_ids.add(cid)
            cid += 1

        db.session.add_all(rows)
        db.session.commit()

    # 1. API ID parity across ALL pages
    p1 = client.get('/api/master_customers?page=1&limit=50&status=ACTIVE').get_json()
    p2 = client.get('/api/master_customers?page=2&limit=50&status=ACTIVE').get_json()
    assert p1['total'] == 62 and p1['total_pages'] == 2
    api_active_ids = {c['id'] for c in p1['customers']} | {c['id'] for c in p2['customers']}
    assert api_active_ids == expected_active_ids

    p_arch = client.get('/api/master_customers?page=1&limit=50&status=ARCHIVED').get_json()
    assert {c['id'] for c in p_arch['customers']} == expected_archived_ids
    p_all = client.get('/api/master_customers?page=1&limit=100&status=ALL').get_json()
    assert {c['id'] for c in p_all['customers']} == (expected_active_ids | expected_archived_ids)

    # Search within Society A
    r_search = client.get('/api/master_customers?page=1&limit=50&q=Society A').get_json()
    assert r_search['total'] == 10
    assert {c['id'] for c in r_search['customers']} == set(range(1, 11))

    # Export includes all 62 active customers
    r_csv = client.get('/api/master_customers/export?format=csv&status=ACTIVE')
    assert r_csv.status_code == 200
    csv_rows = list(csv.reader(io.StringIO(r_csv.data.decode('utf-8-sig'))))
    assert len(csv_rows) == 63  # header + 62 rows

    # RBAC: DRIVER rejected
    drv_client = app.test_client()
    with drv_client.session_transaction() as s:
        s['user_id'] = ids['drv_id']
        s['role'] = 'DRIVER'
        s['username'] = 'list_soc_drv'
    assert drv_client.get('/api/master_customers').status_code == 403

    # 2. Playwright browser List View DOM parity across both pages
    server = make_server('127.0.0.1', 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f'http://127.0.0.1:{server.server_port}'

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={'width': 1366, 'height': 860})
            ctx.route('**/*', lambda r: r.abort() if ('firebase' in r.request.url or 'openstreetmap' in r.request.url) else r.continue_())
            page = ctx.new_page()
            js_errors = []
            page.on('pageerror', lambda err: js_errors.append(str(err)))

            page.goto(f'{base_url}/login', wait_until='domcontentloaded')
            page.fill('input[name="username"]', 'list_soc_adm')
            page.fill('input[name="password"]', 'ListSocAdmPass!')
            page.click('button[type="submit"]')
            page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

            page.goto(f'{base_url}/master-customers', wait_until='domcontentloaded')
            page.wait_for_function("() => (document.getElementById('master-cust-page-info')?.innerText || '').includes('1-50 of 62 customers')", timeout=15000)
            dom_ids_p1 = page.evaluate("() => Array.from(document.querySelectorAll('#master-customer-list .cust-item')).map(el => Number(el.getAttribute('data-master-customer-id')))")

            page.click('#btn-cust-next')
            page.wait_for_function("() => (document.getElementById('master-cust-page-info')?.innerText || '').includes('51-62 of 62 customers')", timeout=15000)
            dom_ids_p2 = page.evaluate("() => Array.from(document.querySelectorAll('#master-customer-list .cust-item')).map(el => Number(el.getAttribute('data-master-customer-id')))")

            assert len(dom_ids_p1) == 50
            assert len(dom_ids_p2) == 12
            assert set(dom_ids_p1) | set(dom_ids_p2) == expected_active_ids
            assert len(set(dom_ids_p1) & set(dom_ids_p2)) == 0

            # Search Society A in List View -> all 10 IDs rendered
            page.fill('#master-cust-search', 'Society A')
            page.wait_for_function("() => (document.getElementById('master-cust-page-info')?.innerText || '').includes('1-10 of 10 customers')", timeout=10000)
            soc_a_dom_ids = page.evaluate("() => Array.from(document.querySelectorAll('#master-customer-list .cust-item')).map(el => Number(el.getAttribute('data-master-customer-id')))")
            assert set(soc_a_dom_ids) == set(range(1, 11))
            assert js_errors == []

            browser.close()
    finally:
        server.shutdown()
