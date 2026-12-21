import csv
import io
import json

import openpyxl
import pytest

from waste_route_optimizer import (
    MasterCustomer,
    SavedTemplate,
    User,
    app,
    db,
    migrate_saved_template_customers_to_master,
)


@pytest.fixture
def mc_244_env():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False
    with app.app_context():
        db.create_all()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username.in_(['rec244_adm', 'rec244_drv'])).delete(synchronize_session=False)
        db.session.commit()

        adm = User(username='rec244_adm', name='Rec Admin', role='ADMIN', is_active=True, is_superadmin=True)
        adm.set_password('RecAdm!1')
        drv = User(username='rec244_drv', name='Rec Driver', role='DRIVER', is_active=True, is_superadmin=False)
        drv.set_password('RecDrv!1')
        db.session.add_all([adm, drv])
        db.session.commit()

        ids = {'adm_id': adm.id, 'drv_id': drv.id}

    yield ids

    with app.app_context():
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username.in_(['rec244_adm', 'rec244_drv'])).delete(synchronize_session=False)
        db.session.commit()


def _adm_client(adm_id):
    c = app.test_client()
    with c.session_transaction() as s:
        s['user_id'] = adm_id
        s['username'] = 'rec244_adm'
        s['role'] = 'ADMIN'
    return c


def test_244_unique_stops_migration_pagination_filters_and_exports(mc_244_env):
    # Build 244 distinct stops across 4 templates, including shared phones, shared coords,
    # shared society addresses, missing GPS, missing phone, and formula-like name.
    with app.app_context():
        stops = []
        for i in range(1, 245):
            if i == 1:
                name = '=1+1'
            else:
                name = f'Stop Customer {i:03d}'
            phone = '9800000001' if i <= 30 else ('' if i <= 50 else f'9810000{i:03d}')
            addr = 'Shared Society Alpha' if i <= 25 else f'Flat {i}, Road {i}'
            lat = None if 51 <= i <= 70 else (23.0225 if i <= 40 else 23.0 + i * 0.0001)
            lng = None if 51 <= i <= 70 else (72.5714 if i <= 40 else 72.5 + i * 0.0001)
            stops.append({
                'id': 5000 + i,
                'name': name,
                'phone': phone,
                'address': addr,
                'lat': lat,
                'lng': lng,
                'truck_id': 1,
                'stop_number': i,
            })

        for idx, chunk in enumerate((stops[0:65], stops[65:130], stops[130:190], stops[190:244]), start=1):
            db.session.add(SavedTemplate(
                name=f'Reconcile244_Day{idx}',
                is_assigned_instance=False,
                customers_json=json.dumps(chunk),
            ))
        db.session.commit()

        stats = migrate_saved_template_customers_to_master()
        assert stats['success'] is True
        assert stats['processed'] == 244

        all_mcs = MasterCustomer.query.order_by(MasterCustomer.id.asc()).all()
        assert len(all_mcs) == 244
        assert len({mc.id for mc in all_mcs}) == 244

        # Set 2 records to NULL and '' status to verify ACTIVE filter includes them
        all_mcs[10].customer_status = None
        all_mcs[11].customer_status = ''
        db.session.commit()

    c = _adm_client(mc_244_env['adm_id'])

    # Pagination across all pages (limit=50 -> 5 pages) returns all 244 unique IDs
    seen_ids = []
    for page in range(1, 6):
        r = c.get(f'/api/master_customers?page={page}&limit=50&status=ACTIVE')
        assert r.status_code == 200
        d = r.get_json()
        assert d['total'] == 244
        assert d['total_pages'] == 5
        seen_ids.extend(item['id'] for item in d['customers'])
    assert len(seen_ids) == 244
    assert len(set(seen_ids)) == 244

    # Search works across pages
    r_q = c.get('/api/master_customers?q=Stop%20Customer%20244&status=ACTIVE')
    assert r_q.status_code == 200 and r_q.get_json()['total'] == 1

    # ARCHIVED & ALL filters
    target_id = seen_ids[0]
    assert c.delete(f'/api/master_customers/{target_id}').status_code == 200
    assert c.get('/api/master_customers?status=ACTIVE').get_json()['total'] == 243
    assert c.get('/api/master_customers?status=ARCHIVED').get_json()['total'] == 1
    assert c.get('/api/master_customers?status=ALL').get_json()['total'] == 244

    # CSV export includes all 244 records (status=ALL) and neutralizes '=1+1'
    r_csv = c.get('/api/master_customers/export?format=csv&status=ALL')
    assert r_csv.status_code == 200
    csv_rows = list(csv.reader(io.StringIO(r_csv.data.decode('utf-8-sig'))))
    assert len(csv_rows) == 245
    assert any(row[1] == "'=1+1" for row in csv_rows[1:])

    # Excel export includes all 244 records (status=ALL) and neutralizes '=1+1'
    r_xlsx = c.get('/api/master_customers/export?format=excel&status=ALL')
    assert r_xlsx.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.data))
    ws_rows = list(wb['Master Customers'].iter_rows(min_row=2, values_only=True))
    assert len(ws_rows) == 244
    assert any(row[1] == "'=1+1" for row in ws_rows)

    # DRIVER cannot access protected Master Customer endpoints
    d_client = app.test_client()
    with d_client.session_transaction() as s:
        s['user_id'] = mc_244_env['drv_id']
        s['username'] = 'rec244_drv'
        s['role'] = 'DRIVER'
    assert d_client.get('/api/master_customers').status_code == 403
    assert d_client.get('/api/master_customers/export').status_code == 403
    assert d_client.post('/api/admin/migrate_template_customers', json={}).status_code == 403


def test_shared_phone_allowed_on_create_edit_and_bulk_import(mc_244_env):
    c = _adm_client(mc_244_env['adm_id'])

    # POST /api/master_customers allows two different customers sharing the same phone
    r1 = c.post('/api/master_customers', json={
        'name': 'Household Member One',
        'address': '101 Green Park',
        'phone': '9876500001',
        'google_maps_url': 'https://maps.google.com/?q=23.01,72.51',
    })
    assert r1.status_code == 201
    r2 = c.post('/api/master_customers', json={
        'name': 'Household Member Two',
        'address': '102 Green Park',
        'phone': '9876500001',
        'google_maps_url': 'https://maps.google.com/?q=23.01,72.51',
    })
    assert r2.status_code == 201
    id2 = r2.get_json()['customer']['id']

    # PUT /api/master_customers/<id> allows updating to a shared phone number
    r_upd = c.put(f'/api/master_customers/{id2}', json={
        'name': 'Household Member Two',
        'address': '102 Green Park',
        'phone': '9876500001',
        'google_maps_url': 'https://maps.google.com/?q=23.01,72.51',
    })
    assert r_upd.status_code == 200

    # Bulk Excel import preserves distinct customers sharing a phone number
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(['Name', 'Address', 'Phone', 'Google Maps Link', 'Latitude', 'Longitude'])
    ws.append(['Import Sibling A', '201 Blue Park', '9876500001', 'https://maps.google.com/?q=23.02,72.52', 23.02, 72.52])
    ws.append(['Import Sibling B', '202 Blue Park', '9876500001', 'https://maps.google.com/?q=23.02,72.52', 23.02, 72.52])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    r_prev = c.post(
        '/api/master_customers/import_preview',
        data={'file': (buf, 'siblings.xlsx')},
        content_type='multipart/form-data',
    )
    assert r_prev.status_code == 200
    pdata = r_prev.get_json()
    assert pdata['valid_count'] == 2
    assert pdata['duplicate_count'] == 0

    r_conf = c.post('/api/master_customers/import_confirm', json={'preview_id': pdata['preview_id'], 'skip_duplicates': True})
    assert r_conf.status_code == 200
    assert r_conf.get_json()['imported'] == 2
    assert c.get('/api/master_customers?status=ACTIVE').get_json()['total'] == 4
