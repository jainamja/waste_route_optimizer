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
    sanitize_formula_injection,
)


EXPECTED_HEADERS = [
    'ID', 'Name', 'Phone', 'Address', 'Google Maps URL',
    'Latitude', 'Longitude', 'Deliver Bag', 'Status',
    'Saved Routes', 'Geocode Quality', 'Coord Source', 'Created At',
]


@pytest.fixture
def export_sec_env():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False
    with app.app_context():
        db.create_all()
        MasterCustomer.query.delete()
        SavedTemplate.query.filter(SavedTemplate.name == '=EVIL_ROUTE()').delete(synchronize_session=False)
        User.query.filter(User.username.in_(['exp_super', 'exp_driver'])).delete(synchronize_session=False)
        db.session.commit()

        sup = User(username='exp_super', name='Export Super', role='ADMIN', is_active=True, is_superadmin=True)
        sup.set_password('ExpSuper!1')
        drv = User(username='exp_driver', name='Export Driver', role='DRIVER', is_active=True, is_superadmin=False)
        drv.set_password('ExpDriver!1')
        db.session.add_all([sup, drv])

        payloads = [
            ('=1+1', '+1+1', '-1+1', 'ACTIVE'),
            ('@SUM(1,1)', '\t=1+1', '\r=1+1', 'ACTIVE'),
            ('  =1+1', '9876543210', '  +2+2', 'ACTIVE'),
            ('હેમા શર્મા', '9898001122', 'નવરંગપુરા, અમદાવાદ', 'ACTIVE'),
            ('Normal Customer', '9811122233', '123 Main Street', 'ARCHIVED'),
        ]
        created_ids = []
        for idx, (nm, ph, addr, st) in enumerate(payloads, start=1):
            mc = MasterCustomer(
                name=nm,
                phone=ph,
                address=addr,
                lat=23.01 + idx * 0.001,
                lng=72.51 + idx * 0.001,
                customer_status=st,
            )
            db.session.add(mc)
            db.session.flush()
            created_ids.append(mc.id)

        tmpl = SavedTemplate(
            name='=EVIL_ROUTE()',
            is_assigned_instance=False,
            customers_json=json.dumps([{'master_customer_id': created_ids[0], 'name': '=1+1'}]),
        )
        db.session.add(tmpl)
        db.session.commit()

        env = {'sup_id': sup.id, 'drv_id': drv.id, 'mc_ids': created_ids}

    yield env

    with app.app_context():
        MasterCustomer.query.delete()
        SavedTemplate.query.filter(SavedTemplate.name == '=EVIL_ROUTE()').delete(synchronize_session=False)
        User.query.filter(User.username.in_(['exp_super', 'exp_driver'])).delete(synchronize_session=False)
        db.session.commit()


def _admin_client(sup_id):
    c = app.test_client()
    with c.session_transaction() as s:
        s['user_id'] = sup_id
        s['username'] = 'exp_super'
        s['role'] = 'ADMIN'
    return c


def test_sanitizer_no_double_sanitization_and_preserves_unicode():
    for payload in ('=1+1', '+1+1', '-1+1', '@SUM(1,1)', '\t=1+1', '\r=1+1', '  =1+1', '  +2+2'):
        once = sanitize_formula_injection(payload)
        assert once == f"'{payload}"
        assert sanitize_formula_injection(once) == once
    assert sanitize_formula_injection('હેમા શર્મા') == 'હેમા શર્મા'
    assert sanitize_formula_injection('Normal Name') == 'Normal Name'
    assert sanitize_formula_injection(23.01) == 23.01


def test_csv_export_neutralizes_formulas_and_preserves_structure(export_sec_env):
    c = _admin_client(export_sec_env['sup_id'])
    r = c.get('/api/master_customers/export?format=csv&status=ALL')
    assert r.status_code == 200
    assert r.data.startswith(b'\xef\xbb\xbf')  # UTF-8 BOM preserved

    text = r.data.decode('utf-8-sig')
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == EXPECTED_HEADERS
    assert len(rows) == 6

    by_id = {int(row[0]): row for row in rows[1:]}
    r1 = by_id[export_sec_env['mc_ids'][0]]
    assert r1[1] == "'=1+1"
    assert r1[2] == "'+1+1"
    assert r1[3] == "'-1+1"
    assert r1[9] == "'=EVIL_ROUTE()"

    r2 = by_id[export_sec_env['mc_ids'][1]]
    assert r2[1] == "'@SUM(1,1)"
    assert r2[2] == "'\t=1+1"
    assert r2[3] == "'\r=1+1"

    r3 = by_id[export_sec_env['mc_ids'][2]]
    assert r3[1] == "'  =1+1"
    assert r3[2] == '9876543210'
    assert r3[3] == "'  +2+2"

    r4 = by_id[export_sec_env['mc_ids'][3]]
    assert r4[1] == 'હેમા શર્મા'
    assert r4[3] == 'નવરંગપુરા, અમદાવાદ'


def test_xlsx_export_neutralizes_formulas_and_keeps_db_unchanged(export_sec_env):
    c = _admin_client(export_sec_env['sup_id'])
    r = c.get('/api/master_customers/export?format=excel&status=ALL')
    assert r.status_code == 200

    wb = openpyxl.load_workbook(io.BytesIO(r.data))
    ws = wb['Master Customers']
    headers = [ws.cell(row=1, column=i).value for i in range(1, len(EXPECTED_HEADERS) + 1)]
    assert headers == EXPECTED_HEADERS

    rows = list(ws.iter_rows(min_row=2, values_only=True))
    assert len(rows) == 5
    by_id = {int(row[0]): row for row in rows}

    assert by_id[export_sec_env['mc_ids'][0]][1] == "'=1+1"
    assert by_id[export_sec_env['mc_ids'][0]][2] == "'+1+1"
    assert by_id[export_sec_env['mc_ids'][0]][3] == "'-1+1"
    assert by_id[export_sec_env['mc_ids'][0]][9] == "'=EVIL_ROUTE()"
    assert isinstance(by_id[export_sec_env['mc_ids'][0]][5], float)

    assert by_id[export_sec_env['mc_ids'][1]][1] == "'@SUM(1,1)"
    assert by_id[export_sec_env['mc_ids'][2]][1] == "'  =1+1"
    assert by_id[export_sec_env['mc_ids'][3]][1] == 'હેમા શર્મા'
    assert by_id[export_sec_env['mc_ids'][4]][1] == 'Normal Customer'

    # Database records remain untouched
    with app.app_context():
        mc0 = db.session.get(MasterCustomer, export_sec_env['mc_ids'][0])
        assert mc0.name == '=1+1'
        assert mc0.phone == '+1+1'
        assert mc0.address == '-1+1'


def test_export_filters_search_and_rbac_preserved(export_sec_env):
    c = _admin_client(export_sec_env['sup_id'])

    # ACTIVE filter excludes ARCHIVED
    r_act = c.get('/api/master_customers/export?format=csv&status=ACTIVE')
    assert r_act.status_code == 200
    assert 'Normal Customer' not in r_act.data.decode('utf-8-sig')

    # ARCHIVED filter returns only ARCHIVED
    r_arch = c.get('/api/master_customers/export?format=csv&status=ARCHIVED')
    assert r_arch.status_code == 200
    rows_arch = list(csv.reader(io.StringIO(r_arch.data.decode('utf-8-sig'))))
    assert len(rows_arch) == 2
    assert rows_arch[1][1] == 'Normal Customer'

    # Search filter works
    r_q = c.get('/api/master_customers/export?format=csv&status=ALL&q=હેમા')
    assert r_q.status_code == 200
    rows_q = list(csv.reader(io.StringIO(r_q.data.decode('utf-8-sig'))))
    assert len(rows_q) == 2
    assert rows_q[1][1] == 'હેમા શર્મા'

    # DRIVER remains denied (403)
    d = app.test_client()
    with d.session_transaction() as s:
        s['user_id'] = export_sec_env['drv_id']
        s['username'] = 'exp_driver'
        s['role'] = 'DRIVER'
    assert d.get('/api/master_customers/export?format=csv').status_code == 403
    assert d.get('/api/master_customers/export?format=excel').status_code == 403
