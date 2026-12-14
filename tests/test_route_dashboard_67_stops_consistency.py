import json
import os
import sys
import threading

import pytest
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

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
def route_67_client():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    with app.app_context():
        db.create_all()
        RouteDeployment.query.delete()
        DriverRouteAssignment.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        SavedTemplate.query.filter(
            SavedTemplate.name.in_(['Route 67 Stops', 'Route Alt 5 Stops', 'Active Tue Route'])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['r67_adm', 'r67_drv'])).delete(synchronize_session=False)
        Truck.query.filter(Truck.id == 1).delete(synchronize_session=False)
        db.session.commit()

        adm = User(
            username='r67_adm',
            password_hash=generate_password_hash('R67Adm@2026!'),
            role='ADMIN',
            is_superadmin=True,
            is_active=True,
            name='R67 Admin',
        )
        t1 = Truck(id=1, name='Truck 1', is_active=True)
        drv = User(
            username='r67_drv',
            password_hash=generate_password_hash('R67Drv@2026!'),
            role='DRIVER',
            is_active=True,
            name='R67 Driver',
            truck_id=1,
        )
        db.session.add_all([adm, t1, drv])
        db.session.commit()
        ids = {'adm_id': adm.id, 'drv_id': drv.id}

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['user_id'] = ids['adm_id']
            sess['role'] = 'ADMIN'
        yield client, ids

    with app.app_context():
        RouteDeployment.query.delete()
        DriverRouteAssignment.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        SavedTemplate.query.filter(
            SavedTemplate.name.in_(['Route 67 Stops', 'Route Alt 5 Stops', 'Active Tue Route'])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['r67_adm', 'r67_drv'])).delete(synchronize_session=False)
        Truck.query.filter(Truck.id == 1).delete(synchronize_session=False)
        db.session.commit()


def test_67_stops_route_consistency_map_list_and_total_stops(route_67_client):
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright
    client, ids = route_67_client

    with app.app_context():
        # Active Tuesday assignment on Truck 1 must remain isolated
        tue_tpl = SavedTemplate(
            name='Active Tue Route',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps([
                {'id': 9101, 'name': 'Tue Active Stop', 'address': '1 Tue St', 'lat': 23.01, 'lng': 72.51, 'truck_id': 1, 'stop_number': 1}
            ]),
            is_assigned_instance=False,
        )
        # Build 67-stop template:
        # - 16 stops share master_customer_id=500 (previously silently dropped by seen_master_in_slot!)
        # - 2 stops share duplicate raw id=7001
        # - Stop 67 has missing coordinates (lat=None, lng=None)
        # - Plus 1 End Location / Depot (-1011)
        stops_67 = []
        for i in range(67):
            s = {
                'id': 7001 if i in (0, 1) else (7000 + i),
                'name': f'Customer {i + 1}',
                'address': f'{i + 1} Route St',
                'lat': None if i == 66 else (23.000 + i * 0.0004),
                'lng': None if i == 66 else (72.500 + i * 0.0004),
                'truck_id': 1,
                'stop_number': i + 1,
                'confirmation': 'CANCELLED' if i == 3 else ('CONFIRMED' if i % 2 == 0 else 'NOT_CONFIRMED'),
            }
            if i < 16:
                s['master_customer_id'] = 500
            stops_67.append(s)
        stops_67.append({
            'id': -1011,
            'name': 'End Location / Depot',
            'address': 'Depot',
            'lat': 23.0225,
            'lng': 72.5714,
            'truck_id': 1,
            'stop_number': 68,
        })

        tpl_67 = SavedTemplate(
            name='Route 67 Stops',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps(stops_67),
            is_assigned_instance=False,
        )
        tpl_alt = SavedTemplate(
            name='Route Alt 5 Stops',
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps([
                {'id': 8000 + k, 'name': f'Alt Cust {k + 1}', 'address': f'{k + 1} Alt Rd', 'lat': 23.10 + k * 0.001, 'lng': 72.60 + k * 0.001, 'truck_id': 1, 'stop_number': k + 1}
                for k in range(5)
            ]),
            is_assigned_instance=False,
        )
        db.session.add_all([tue_tpl, tpl_67, tpl_alt])
        db.session.commit()
        tue_id, tpl67_id, tpl_alt_id = tue_tpl.id, tpl_67.id, tpl_alt.id

    # Start Tuesday active route for driver on Truck 1
    r_asg = client.post('/api/admin/driver_assignments', json={
        'driver_id': ids['drv_id'],
        'template_id': tue_id,
        'day_label': 'Tuesday',
    })
    assert r_asg.status_code in (200, 201)
    tue_aid = r_asg.get_json()['assignment']['id']
    with app.app_context():
        drv_tok = generate_auth_token(db.session.get(User, ids['drv_id']))
    assert client.post(
        f'/api/driver/routes/{tue_aid}/start',
        headers={'Authorization': f'Bearer {drv_tok}'},
    ).status_code == 200

    # Deploy 67-stop template -> backend MUST preserve all 67 customers + 1 depot
    r_dep = client.post(f'/api/deploy_template/{tpl67_id}?mode=deploy')
    assert r_dep.status_code == 200
    assert r_dep.get_json()['success'] is True

    # Mark Stop 1 COMPLETED and Stop 2 SKIPPED in DB to confirm completed/skipped remain visible
    with app.app_context():
        dep_custs = Customer.query.filter(
            Customer.deployed_route_key == f'unassigned_{tpl67_id}_1'
        ).order_by(Customer.stop_number.asc()).all()
        real_custs = [c for c in dep_custs if c.id > -1000 and c.name != 'End Location / Depot']
        assert len(real_custs) == 67
        real_custs[0].status = 'COMPLETED'
        real_custs[1].status = 'SKIPPED'
        db.session.commit()

    # Verify /api/data returns all 67 real customers + 1 depot
    r_data = client.get('/api/data')
    assert r_data.status_code == 200
    d_json = r_data.get_json()
    real_api_custs = [c for c in d_json['customers'] if c['id'] > -1000 and c['name'] != 'End Location / Depot']
    assert len(real_api_custs) == 67

    # Playwright UI verification on desktop (1366x860) and mobile (390x844)
    server = make_server('127.0.0.1', 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f'http://127.0.0.1:{server.server_port}'
    page_errors = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={'width': 1366, 'height': 860})
            ctx.route('**/*', lambda r: r.abort() if ('firebase' in r.request.url or 'osrm' in r.request.url or 'openstreetmap' in r.request.url) else r.continue_())
            page = ctx.new_page()
            page.on('pageerror', lambda e: page_errors.append(str(e)))

            page.goto(f'{base_url}/login', wait_until='domcontentloaded')
            page.fill('input[name="username"]', 'r67_adm')
            page.fill('input[name="password"]', 'R67Adm@2026!')
            page.click('button[type="submit"]')
            page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

            page.goto(f'{base_url}/routes', wait_until='domcontentloaded')
            page.wait_for_function("() => document.getElementById('stat-stops') && document.getElementById('stat-stops').innerText === '67'", timeout=15000)

            for vp in [{'width': 1366, 'height': 860}, {'width': 390, 'height': 844}]:
                page.set_viewport_size(vp)
                page.wait_for_timeout(150)
                ui_stats = page.evaluate("""() => {
                    const totalText = document.getElementById('stat-stops').innerText.trim();
                    const items = Array.from(document.querySelectorAll('.stop-item'));
                    const names = items.map(el => (el.querySelector('.stop-name') || {}).innerText || '');
                    const customerItems = names.filter(n => !n.includes('End Location / Depot'));
                    const depotItems = names.filter(n => n.includes('End Location / Depot'));
                    const markers = Array.from(document.querySelectorAll('.custom-div-icon')).map(el => el.innerText.trim()).filter(Boolean);
                    const hasNoGpsBadge = document.body.innerText.includes('NO GPS COORDS');
                    const overflowX = document.documentElement.scrollWidth > window.innerWidth + 2;
                    return { totalText, customerCount: customerItems.length, depotCount: depotItems.length, markerCount: markers.length, lastCust: customerItems[customerItems.length - 1] || '', hasNoGpsBadge, overflowX };
                }""")
                assert ui_stats['totalText'] == '67'
                assert ui_stats['customerCount'] == 67
                assert ui_stats['depotCount'] == 1
                # Stop 67 has missing coordinates -> 66 numbered map markers with valid coords
                assert ui_stats['markerCount'] == 66
                assert ui_stats['lastCust'].startswith('Stop 67:')
                assert ui_stats['hasNoGpsBadge'] is True
                assert ui_stats['overflowX'] is False

            # Switch to 5-stop alternate template -> counts switch cleanly to 5 without mixing
            assert client.post(f'/api/deploy_template/{tpl_alt_id}?mode=deploy').status_code == 200
            page.reload(wait_until='domcontentloaded')
            page.wait_for_function("() => document.getElementById('stat-stops') && document.getElementById('stat-stops').innerText === '5'", timeout=15000)
            assert page_errors == []
            browser.close()
    finally:
        server.shutdown()

    # Active Tuesday driver assignment remains intact
    with app.app_context():
        asg = db.session.get(DriverRouteAssignment, tue_aid)
        assert asg.status == 'IN_PROGRESS'
        assert asg.is_active_session is True
        tue_custs = Customer.query.filter_by(truck_id=1).all()
        assert len(tue_custs) == 1
        assert tue_custs[0].name == 'Tue Active Stop'
