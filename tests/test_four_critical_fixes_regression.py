import json
import os
import re
import socket
import tempfile
import threading
from unittest.mock import MagicMock, patch

import pytest
import requests

import waste_route_optimizer as wro
from waste_route_optimizer import (
    Customer,
    DriverRouteAssignment,
    MasterCustomer,
    SavedTemplate,
    UrlCoordinateCache,
    User,
    app,
    db,
    generate_auth_token,
    migrate_saved_template_customers_to_master,
    resolve_gmaps_url,
    validate_google_maps_url,
)


class _FakeHttpResp:
    def __init__(self, status_code=200, headers=None, url='', body=b'', encoding='utf-8'):
        self.status_code = status_code
        self.headers = headers or {}
        self.url = url
        self._body = body
        self.text = body.decode(encoding, errors='replace') if isinstance(body, (bytes, bytearray)) else str(body)
        self.encoding = encoding

    def iter_content(self, chunk_size=65536):
        if self._body:
            yield self._body

    def close(self):
        pass


@pytest.fixture
def isolated_app_client():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    with app.app_context():
        db.create_all()
        DriverRouteAssignment.query.delete()
        Customer.query.delete()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        UrlCoordinateCache.query.delete()
        User.query.filter(User.username.in_(['adm_4fix', 'drv_4fix_1', 'drv_4fix_2'])).delete(synchronize_session=False)
        db.session.commit()

        adm = User(username='adm_4fix', name='Admin 4Fix', role='ADMIN', is_active=True, is_superadmin=True)
        adm.set_password('AdmPass123!')
        drv1 = User(username='drv_4fix_1', name='Driver One', role='DRIVER', truck_id=1, is_active=True)
        drv1.set_password('DrvPass123!')
        drv2 = User(username='drv_4fix_2', name='Driver Two', role='DRIVER', truck_id=2, is_active=True)
        drv2.set_password('DrvPass123!')
        db.session.add_all([adm, drv1, drv2])
        db.session.commit()
        ids = {'adm_id': adm.id, 'drv1_id': drv1.id, 'drv2_id': drv2.id}

    client = app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = ids['adm_id']
        sess['role'] = 'ADMIN'
        sess['username'] = 'adm_4fix'

    try:
        yield client, ids
    finally:
        with app.app_context():
            DriverRouteAssignment.query.delete()
            Customer.query.delete()
            MasterCustomer.query.delete()
            SavedTemplate.query.delete()
            UrlCoordinateCache.query.delete()
            User.query.filter(User.username.in_(['adm_4fix', 'drv_4fix_1', 'drv_4fix_2'])).delete(synchronize_session=False)
            db.session.commit()


# ============================================================================
# ISSUE 1 — GOOGLE MAPS SHORT URL VALIDATION & SSRF PROTECTION
# ============================================================================

def test_issue1_url_validation_accepts_legitimate_and_rejects_malicious():
    # Exact supplied short URL & legitimate formats
    valid_urls = [
        'https://maps.app.goo.gl/FQv6v3te77gMxJow9',
        'https://goo.gl/maps/abc123XYZ',
        'https://maps.google.com/?q=23.0225,72.5714',
        'https://maps.google.co.in/maps?q=Ahmedabad',
        'https://google.com/maps/place/Test/@23.0225,72.5714,17z',
        'https://www.google.com/maps/search/?api=1&query=23.0225,72.5714',
        'https://www.google.co.uk/search?q=London',
    ]
    for u in valid_urls:
        ok, _ = validate_google_maps_url(u)
        assert ok is True, f"Expected valid URL to pass: {u}"

    invalid_urls = [
        '',
        None,
        'http://maps.app.goo.gl/FQv6v3te77gMxJow9',
        'http://maps.google.com/?q=23.02,72.57',
        'javascript:alert(1)',
        'file:///etc/passwd',
        'https://evil.com/maps',
        'https://maps.app.goo.gl.evil.com/FQv6v3te77gMxJow9',
        'https://google.evil.com/maps',
        'https://maps.google.com@evil.com/maps',
        'https://maps.google.com:8443/maps',
        'https://goo.gl/notmaps',
        'https://maps.app.goo.gl/FQv6v3te77gMxJow9 extra',
        'https://maps.app.goo.gl/FQv6v3te77gMxJow9\nhttps://evil.com',
    ]
    for u in invalid_urls:
        ok, _ = validate_google_maps_url(u)
        assert ok is False, f"Expected invalid URL to be rejected: {u!r}"


def test_issue1_resolver_handles_supplied_short_url_and_blocks_ssrf(isolated_app_client):
    public_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('142.250.190.46', 443))]
    private_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 443))]
    link_local_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('169.254.169.254', 443))]

    # 1. Exact supplied short URL redirects cleanly to Google Maps coordinates
    def fake_get_ok(url, **kwargs):
        assert kwargs.get('allow_redirects') is False
        if url == 'https://maps.app.goo.gl/FQv6v3te77gMxJow9':
            return _FakeHttpResp(
                302,
                headers={'Location': 'https://www.google.com/maps/place/Test/@23.0225,72.5714,17z'},
                url=url,
            )
        return _FakeHttpResp(200, url=url, body=b'<html></html>')

    with patch('socket.getaddrinfo', return_value=public_addr), \
         patch('waste_route_optimizer.requests.get', side_effect=fake_get_ok):
        lat, lng = resolve_gmaps_url('https://maps.app.goo.gl/FQv6v3te77gMxJow9')
        assert lat == pytest.approx(23.0225)
        assert lng == pytest.approx(72.5714)

    # 2. Redirect to unrelated domain must be blocked
    def fake_get_evil_redirect(url, **kwargs):
        return _FakeHttpResp(302, headers={'Location': 'https://evil.com/steal'}, url=url)

    with patch('socket.getaddrinfo', return_value=public_addr), \
         patch('waste_route_optimizer.requests.get', side_effect=fake_get_evil_redirect):
        lat, lng = resolve_gmaps_url('https://maps.app.goo.gl/evilRedirectTest')
        assert (lat, lng) == (None, None)

    # 3. Redirect or DNS resolving to private / loopback / link-local IP must be blocked
    with patch('socket.getaddrinfo', return_value=private_addr), \
         patch('waste_route_optimizer.requests.get') as mock_req:
        assert resolve_gmaps_url('https://maps.app.goo.gl/privateIpTest') == (None, None)
        mock_req.assert_not_called()

    with patch('socket.getaddrinfo', return_value=link_local_addr), \
         patch('waste_route_optimizer.requests.get') as mock_req:
        assert resolve_gmaps_url('https://maps.app.goo.gl/linkLocalTest') == (None, None)
        mock_req.assert_not_called()

    # 4. Timeout & malformed response must fail safely without crashing
    with patch('socket.getaddrinfo', return_value=public_addr), \
         patch('waste_route_optimizer.requests.get', side_effect=requests.Timeout('timed out')), \
         patch('waste_route_optimizer.time.sleep'):
        assert resolve_gmaps_url('https://maps.app.goo.gl/timeoutTest') == (None, None)


# ============================================================================
# ISSUE 2 — MASTER CUSTOMER MAP DATA & INDIVIDUAL VISIBILITY
# ============================================================================

def test_issue2_master_customer_map_data_all_records_and_templates(isolated_app_client):
    client, _ = isolated_app_client

    with app.app_context():
        # Create 200 customers: unique, identical, nearby, missing, invalid + 1 archived
        bulk = []
        for i in range(195):
            bulk.append(MasterCustomer(
                id=1000 + i,
                name=f'Cust {i}',
                phone=f'980000{i:04d}',
                address=f'{i} Main Rd',
                lat=23.02 + (0.0 if i < 5 else i * 0.0001),
                lng=72.57 + (0.0 if i < 5 else i * 0.0001),
                customer_status='ACTIVE',
            ))
        bulk.append(MasterCustomer(id=1996, name='Missing A', address='No GPS 1', lat=None, lng=None, customer_status='ACTIVE'))
        bulk.append(MasterCustomer(id=1997, name='Missing B', address='No GPS 2', lat=None, lng=None, customer_status='ACTIVE'))
        bulk.append(MasterCustomer(id=1998, name='Invalid Coords', address='Bad GPS', lat=999.0, lng=999.0, customer_status='ACTIVE'))
        bulk.append(MasterCustomer(id=1999, name='Archived Cust', address='Old', lat=23.05, lng=72.55, customer_status='ARCHIVED'))
        db.session.add_all(bulk)
        db.session.commit()

    res = client.get('/api/master_customers/map_data')
    assert res.status_code == 200
    payload = res.get_json()
    assert payload['success'] is True
    # 198 ACTIVE customers (195 valid + 3 missing/invalid); ARCHIVED excluded
    assert payload['total_count'] == 198
    assert payload['missing_coords_count'] == 3
    assert len(payload['customers']) == 198

    # Search filter consistency
    res_q = client.get('/api/master_customers/map_data?q=Missing')
    assert res_q.status_code == 200
    q_data = res_q.get_json()
    assert q_data['total_count'] == 2
    assert q_data['missing_coords_count'] == 2

    # Verify frontend template has clustering, spiderfy, missing-coords panel & popup
    tpl_path = os.path.join(os.path.dirname(wro.__file__), 'templates', 'admin_dashboard.html')
    with open(tpl_path, 'r', encoding='utf-8') as f:
        html_src = f.read()
    assert 'CLUSTER_PX_RADIUS' in html_src
    assert 'layerPointToLatLng' in html_src
    assert 'map-missing-coords-panel' in html_src
    assert 'buildCustomerPopupHtml' in html_src


# ============================================================================
# ISSUE 3 — SYNC CUSTOMERS FROM SAVED TEMPLATES ACCOUNTING & IDEMPOTENCY
# ============================================================================

def test_issue3_sync_template_customers_accounting_and_exclusions(isolated_app_client):
    client, _ = isolated_app_client

    with app.app_context():
        # Pre-existing master customer
        mc_existing = MasterCustomer(
            id=501,
            name='Existing Store',
            phone='9991112222',
            address='10 Existing Rd',
            google_maps_url='https://maps.google.com/?q=23.01,72.51',
            lat=23.01,
            lng=72.51,
            customer_status='ACTIVE',
        )
        db.session.add(mc_existing)

        # Library Template 1: existing + new clean + needs review + depot
        t1 = SavedTemplate(
            name='Lib Route 1',
            is_assigned_instance=False,
            customers_json=json.dumps([
                {'id': 501, 'master_customer_id': 501, 'name': 'Existing Store', 'phone': '9991112222', 'address': '10 Existing Rd', 'google_maps_url': 'https://maps.google.com/?q=23.01,72.51', 'lat': 23.01, 'lng': 72.51},
                {'id': 601, 'name': 'Brand New Clean', 'phone': '9887766554', 'address': '20 Clean Ave', 'google_maps_url': 'https://maps.google.com/?q=23.02,72.52', 'lat': 23.02, 'lng': 72.52},
                {'id': 602, 'name': 'Needs Review Stop', 'lat': 23.03, 'lng': 72.53},
                {'id': -1001, 'name': 'End Location / Depot', 'lat': 23.0, 'lng': 72.5},
            ]),
        )
        # Library Template 2: duplicates Existing Store + invalid master_customer_id
        t2 = SavedTemplate(
            name='Lib Route 2',
            is_assigned_instance=False,
            customers_json=json.dumps([
                {'id': 701, 'master_customer_id': 'bad-id', 'name': 'Existing Store', 'phone': '9991112222', 'address': '10 Existing Rd'},
                {'id': 702, 'name': 'Brand New Clean', 'phone': '9887766554', 'address': '20 Clean Ave'},
            ]),
        )
        # Empty Library Template
        t3 = SavedTemplate(name='Empty Lib Route', is_assigned_instance=False, customers_json='[]')
        # Internal assigned snapshot — MUST be excluded from scanning
        snap_internal = SavedTemplate(
            name='Internal Assigned Snap',
            is_assigned_instance=True,
            customers_json=json.dumps([
                {'id': 999, 'name': 'Snapshot Only Customer', 'phone': '9111111111', 'address': '99 Snap St', 'lat': 23.09, 'lng': 72.59}
            ]),
        )
        db.session.add_all([t1, t2, t3, snap_internal])
        db.session.commit()

        stats1 = migrate_saved_template_customers_to_master()
        assert stats1['success'] is True
        assert stats1['templates_scanned'] == 3
        assert stats1['excluded_snapshots'] == 1
        assert stats1['excluded_stops'] == 1
        assert stats1['processed'] == 5
        assert stats1['newly_added'] == 1
        assert stats1['already_existing'] == 1
        assert stats1['duplicates_skipped'] == 2
        assert stats1['requires_manual_review'] == 1
        # Accounting invariant
        assert (
            stats1['newly_added']
            + stats1['already_existing']
            + stats1['duplicates_skipped']
            + stats1['requires_manual_review']
        ) == stats1['processed']
        # Internal snapshot customer was NOT imported
        assert MasterCustomer.query.filter_by(name='Snapshot Only Customer').first() is None

        # Second run must be idempotent
        stats2 = migrate_saved_template_customers_to_master()
        assert stats2['newly_added'] == 0
        assert stats2['requires_manual_review'] == 0
        assert (
            stats2['newly_added']
            + stats2['already_existing']
            + stats2['duplicates_skipped']
            + stats2['requires_manual_review']
        ) == stats2['processed']

    st_res = client.get('/api/admin/migrate_template_customers/status')
    assert st_res.status_code == 200
    st_json = st_res.get_json()
    assert st_json['saved_templates_count'] == 3
    assert st_json['assigned_snapshots_excluded'] == 1


# ============================================================================
# ISSUE 4 — EDITING AN ALREADY-ASSIGNED ROUTE UPDATES EXISTING ASSIGNMENT
# ============================================================================

def test_issue4_edit_assigned_route_updates_existing_without_duplicates(isolated_app_client):
    client, ids = isolated_app_client

    with app.app_context():
        tue_tpl = SavedTemplate(
            name='Tuesday Route',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps([
                {'id': 801, 'name': 'Stop A', 'address': '1 A St', 'lat': 23.02, 'lng': 72.57, 'truck_id': 1, 'stop_number': 1, 'confirmation': 'NOT_CONFIRMED', 'deliver_bag': False},
                {'id': 802, 'name': 'Stop B', 'address': '2 B St', 'lat': 23.03, 'lng': 72.58, 'truck_id': 1, 'stop_number': 2, 'confirmation': 'NOT_CONFIRMED', 'deliver_bag': False},
            ]),
            is_assigned_instance=False,
        )
        wed_tpl = SavedTemplate(
            name='Wednesday Route',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps([
                {'id': 901, 'name': 'Wed Stop 1', 'address': '1 Wed St', 'lat': 23.04, 'lng': 72.59, 'truck_id': 1, 'stop_number': 1, 'confirmation': 'NOT_CONFIRMED', 'deliver_bag': False},
            ]),
            is_assigned_instance=False,
        )
        db.session.add_all([tue_tpl, wed_tpl])
        db.session.commit()
        tue_tid, wed_tid = tue_tpl.id, wed_tpl.id

    # 1. Assign Tuesday and Wednesday to Driver 1
    r_tue = client.post('/api/admin/driver_assignments', json={'driver_id': ids['drv1_id'], 'template_id': tue_tid, 'day_label': 'Tuesday'})
    r_wed = client.post('/api/admin/driver_assignments', json={'driver_id': ids['drv1_id'], 'template_id': wed_tid, 'day_label': 'Wednesday'})
    assert r_tue.status_code == 201 and r_wed.status_code == 201
    tue_aid = r_tue.get_json()['assignment']['id']
    wed_aid = r_wed.get_json()['assignment']['id']

    with app.app_context():
        total_before = DriverRouteAssignment.query.count()
        assert total_before == 2

    # 2. Edit Tuesday via Save & Assign (POST /api/assign_driver with assignment_id)
    r_sa1 = client.post('/api/assign_driver', json={
        'assignment_id': tue_aid,
        'driver_id': ids['drv1_id'],
        'confirmations': {'801': 'CONFIRMED', '802': 'NOT_CONFIRMED'},
        'deliver_bags': {'801': True, '802': False},
    })
    assert r_sa1.status_code == 200
    assert r_sa1.get_json()['assignment_id'] == tue_aid
    assert r_sa1.get_json()['updated_existing'] is True

    # Submit Save & Assign a second time -> still same assignment, no duplicate!
    r_sa2 = client.post('/api/assign_driver', json={
        'assignment_id': tue_aid,
        'driver_id': ids['drv1_id'],
        'confirmations': {'801': 'CONFIRMED', '802': 'CONFIRMED'},
        'deliver_bags': {'801': True, '802': True},
    })
    assert r_sa2.status_code == 200
    assert r_sa2.get_json()['assignment_id'] == tue_aid

    with app.app_context():
        assert DriverRouteAssignment.query.count() == 2
        tue_row = db.session.get(DriverRouteAssignment, tue_aid)
        assert tue_row.driver_id == ids['drv1_id']
        snap = db.session.get(SavedTemplate, tue_row.snapshot_template_id)
        custs = json.loads(snap.customers_json)
        assert custs[0]['confirmation'] == 'CONFIRMED' and custs[0]['deliver_bag'] is True
        assert custs[1]['confirmation'] == 'CONFIRMED' and custs[1]['deliver_bag'] is True

    # 3. Concurrent Save & Assign requests do not create duplicate assignments
    results = []
    def _worker():
        c = app.test_client()
        with c.session_transaction() as s:
            s['user_id'] = ids['adm_id']
            s['role'] = 'ADMIN'
            s['username'] = 'adm_4fix'
        resp = c.post('/api/assign_driver', json={
            'assignment_id': tue_aid,
            'driver_id': ids['drv1_id'],
            'confirmations': {'801': 'CONFIRMED', '802': 'NOT_CONFIRMED'},
        })
        results.append((resp.status_code, resp.get_json()))

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(code == 200 and body.get('assignment_id') == tue_aid for code, body in results)
    with app.app_context():
        assert DriverRouteAssignment.query.count() == 2

    # 4. Start Tuesday -> IN_PROGRESS; editing Wednesday (upcoming) must NOT touch Tuesday
    with app.app_context():
        drv_tok = generate_auth_token(db.session.get(User, ids['drv1_id']))
    assert client.post(f'/api/driver/routes/{tue_aid}/start', headers={'Authorization': f'Bearer {drv_tok}'}).status_code == 200

    r_wed_edit = client.post('/api/assign_driver', json={
        'assignment_id': wed_aid,
        'driver_id': ids['drv1_id'],
        'confirmations': {'901': 'CONFIRMED'},
        'deliver_bags': {'901': True},
    })
    assert r_wed_edit.status_code == 200
    assert r_wed_edit.get_json()['assignment_id'] == wed_aid

    # Attempting to reassign IN_PROGRESS Tuesday to Driver 2 or overwrite via save_template must return 409
    r_reassign_active = client.post('/api/assign_driver', json={
        'assignment_id': tue_aid,
        'driver_id': ids['drv2_id'],
        'confirmations': {'801': 'CONFIRMED'},
    })
    assert r_reassign_active.status_code == 409

    r_save_active = client.post('/api/save_template', json={
        'assignment_id': tue_aid,
        'name': 'Tuesday Route',
        'is_edit_assigned': True,
        'customers': [],
    })
    assert r_save_active.status_code == 409

    # 5. Page refresh (/api/data?assignment_id=wed_aid) retains Wednesday edits
    r_data_wed = client.get(f'/api/data?assignment_id={wed_aid}')
    assert r_data_wed.status_code == 200
    wed_custs = r_data_wed.get_json()['customers']
    assert wed_custs[0]['confirmation'] == 'CONFIRMED'

    # 6. Unauthorized DRIVER cannot call /api/assign_driver
    drv_client = app.test_client()
    with drv_client.session_transaction() as s:
        s['user_id'] = ids['drv1_id']
        s['role'] = 'DRIVER'
        s['username'] = 'drv_4fix_1'
    assert drv_client.post('/api/assign_driver', json={'assignment_id': wed_aid, 'confirmations': {}}).status_code in (401, 403)
