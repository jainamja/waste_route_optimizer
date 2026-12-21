import json
import os
import sys
import threading
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from waste_route_optimizer import (
    app,
    db,
    User,
    Customer,
    SavedTemplate,
    Metadata,
    RouteDeployment,
    DriverRouteAssignment,
    DriverLiveState,
    generate_auth_token,
    sync_firebase_to_sql,
)


@pytest.fixture
def admin_impr_client():
    app.config['TESTING'] = True

    with app.app_context():
        db.create_all()
        RouteDeployment.query.delete()
        Customer.query.delete()
        Metadata.query.delete()
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        SavedTemplate.query.filter(
            SavedTemplate.name.in_(['Impr Tuesday Route', 'Impr Thursday Route'])
        ).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['impr_admin', 'impr_jainam'])).delete(synchronize_session=False)
        db.session.commit()

        admin = User(
            username='impr_admin',
            password_hash=generate_password_hash('ImprAdmin@2026!'),
            role='ADMIN',
            name='Impr Admin',
            is_superadmin=True,
            is_active=True,
        )
        drv = User(
            username='impr_jainam',
            password_hash=generate_password_hash('DrvPass@2026!'),
            role='DRIVER',
            name='jainam',
            truck_id=2,
            is_active=True,
        )
        db.session.add_all([admin, drv])
        db.session.commit()
        admin_id = admin.id
        drv_id = drv.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['user_id'] = admin_id
            sess['role'] = 'ADMIN'
        yield client, admin_id, drv_id

    with app.app_context():
        DriverRouteAssignment.query.delete()
        DriverLiveState.query.delete()
        Customer.query.delete()
        SavedTemplate.query.filter(SavedTemplate.name.like('Impr %')).delete(synchronize_session=False)
        SavedTemplate.query.filter_by(is_assigned_instance=True).delete(synchronize_session=False)
        User.query.filter(User.username.in_(['impr_admin', 'impr_jainam'])).delete(synchronize_session=False)
        db.session.commit()


def _seed_tpl(name, stops):
    with app.app_context():
        t = SavedTemplate(
            name=name,
            metadata_json=json.dumps({'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'}),
            customers_json=json.dumps(stops),
            is_assigned_instance=False,
        )
        db.session.add(t)
        db.session.commit()
        return t.id


def test_route_history_retains_complete_customer_details_across_reassignments(admin_impr_client):
    client, admin_id, drv_id = admin_impr_client

    tue_tpl = _seed_tpl('Impr Tuesday Route', [
        {'id': 2101, 'master_customer_id': 2101, 'name': 'Alice SameAddr', 'phone': '9000011111', 'address': '10 Shared St', 'lat': 23.01, 'lng': 72.51, 'truck_id': 2, 'stop_number': 1},
        {'id': 2102, 'master_customer_id': 2102, 'name': 'Bob SameAddr', 'phone': '9000022222', 'address': '10 Shared St', 'lat': 23.01, 'lng': 72.51, 'truck_id': 2, 'stop_number': 2},
        {'id': 2103, 'master_customer_id': 2103, 'name': 'Charlie Skip', 'phone': '9000033333', 'address': '20 Skip Rd', 'lat': 23.02, 'lng': 72.52, 'truck_id': 2, 'stop_number': 3},
        {'id': 2104, 'master_customer_id': 2104, 'name': 'Diana Cancel', 'phone': '9000044444', 'address': '30 Cancel Ave', 'lat': 23.03, 'lng': 72.53, 'truck_id': 2, 'stop_number': 4, 'confirmation': 'CANCELLED', 'deliver_bag': False},
    ])
    thu_tpl = _seed_tpl('Impr Thursday Route', [
        {'id': 2201, 'master_customer_id': 2201, 'name': 'Thu New Cust', 'phone': '9000055555', 'address': '40 Thu Rd', 'lat': 23.04, 'lng': 72.54, 'truck_id': 2, 'stop_number': 1},
    ])

    r_tue = client.post('/api/admin/driver_assignments', json={'driver_id': drv_id, 'template_id': tue_tpl, 'day_label': 'Tuesday'})
    tue_aid = r_tue.get_json()['assignment']['id']

    with app.app_context():
        drv_tok = generate_auth_token(db.session.get(User, drv_id))

    with client.session_transaction() as sess:
        sess.clear()

    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        st = client.post(f'/api/driver/routes/{tue_aid}/start', headers={'Authorization': f'Bearer {drv_tok}'})
        assert st.status_code == 200
        tue_sess = st.get_json()['route_session_id']

        assert client.post('/api/mark_stop_status', json={
            'truck_id': 2, 'stop_id': 2101, 'status': 'COMPLETED', 'assignment_id': tue_aid, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'}).status_code == 200
        assert client.post('/api/mark_stop_status', json={
            'truck_id': 2, 'stop_id': 2102, 'status': 'COMPLETED', 'assignment_id': tue_aid, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'}).status_code == 200
        m3 = client.post('/api/mark_stop_status', json={
            'truck_id': 2, 'stop_id': 2103, 'status': 'SKIPPED', 'assignment_id': tue_aid, 'route_session_id': tue_sess,
        }, headers={'Authorization': f'Bearer {drv_tok}'})
        assert m3.status_code == 200 and m3.get_json()['route_completed'] is True

    # Assign & start Thursday on the same Truck 2 (replaces live Customer rows for Truck 2)
    with client.session_transaction() as sess:
        sess['user_id'] = admin_id
        sess['role'] = 'ADMIN'
    r_thu = client.post('/api/admin/driver_assignments', json={'driver_id': drv_id, 'template_id': thu_tpl, 'day_label': 'Thursday'})
    thu_aid = r_thu.get_json()['assignment']['id']

    # Trigger legacy/assigned_routes check + start Thursday -> Tuesday snapshot MUST survive!
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        assert client.get('/api/assigned_routes').status_code == 200
        with client.session_transaction() as sess:
            sess.clear()
        assert client.post(f'/api/driver/routes/{thu_aid}/start', headers={'Authorization': f'Bearer {drv_tok}'}).status_code == 200

    # Even after Firebase sync, Tuesday history keeps all 4 customers & exact counts
    with app.app_context():
        sync_firebase_to_sql(force=True)

    with client.session_transaction() as sess:
        sess['user_id'] = admin_id
        sess['role'] = 'ADMIN'

    list_res = client.get('/api/admin/route_history').get_json()
    tue_summary = next(h for h in list_res['history'] if h['id'] == tue_aid)
    assert tue_summary['total_stops'] == 4
    assert tue_summary['completed_stops'] == 2
    assert tue_summary['skipped_stops'] == 1
    assert tue_summary['cancelled_stops'] == 1

    det_res = client.get(f'/api/admin/route_history/{tue_aid}').get_json()
    assert det_res['success'] is True
    assert [c['name'] for c in det_res['completed_customers']] == ['Alice SameAddr', 'Bob SameAddr']
    assert [c['name'] for c in det_res['skipped_customers']] == ['Charlie Skip']
    assert [c['name'] for c in det_res['cancelled_customers']] == ['Diana Cancel']
    assert det_res['completed_customers'][0]['address'] == '10 Shared St'
    assert det_res['completed_customers'][0]['phone'] == '9000011111'
    assert det_res['completed_customers'][0]['completed_at'] is not None


def test_mobile_nav_and_chat_quick_dispatch_responsive_playwright(admin_impr_client):
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright

    server = make_server('127.0.0.1', 0, app, threaded=True)
    port = server.server_port
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base_url = f'http://127.0.0.1:{port}'

    try:
        with sync_playwright() as p:
            browser = None
            try:
                browser = p.chromium.launch(headless=True)
                ctx = browser.new_context(viewport={'width': 375, 'height': 812})
                ctx.route('**/*', lambda route: route.abort() if 'firebaseio.com' in route.request.url else route.continue_())
                page = ctx.new_page()

                page.goto(f'{base_url}/login', wait_until='domcontentloaded')
                page.fill('input[name="username"]', 'impr_admin')
                page.fill('input[name="password"]', 'ImprAdmin@2026!')
                page.click('button[type="submit"]')
                page.wait_for_url('**/admin', wait_until='domcontentloaded', timeout=10000)

                # 1. Mobile nav dropdown replaces 6 stacked buttons on 375px
                page.wait_for_selector('#admin-mobile-nav-trigger', state='visible')
                assert page.locator('.admin-nav-tabs').is_hidden()
                assert 'Overview' in page.locator('#admin-mobile-nav-current').inner_text()
                page.click('#admin-mobile-nav-trigger')
                page.wait_for_selector('#admin-mobile-nav-menu', state='visible')
                assert page.locator('.admin-mobile-nav-item').count() == 6
                page.click('#mobile-nav-item-history')
                assert page.locator('#pane-history').is_visible()
                assert page.locator('#admin-mobile-nav-menu').is_hidden()
                assert 'Route History' in page.locator('#admin-mobile-nav-current').inner_text()

                # Desktop restores horizontal 6-tab layout
                page.set_viewport_size({'width': 1366, 'height': 860})
                assert page.locator('.admin-nav-tabs').is_visible()
                assert page.locator('#admin-mobile-nav').is_hidden()

                # 2. Live Tracking Quick Dispatch chips wrap cleanly without clipping on 375px
                page.set_viewport_size({'width': 375, 'height': 812})
                page.goto(f'{base_url}/live', wait_until='domcontentloaded')
                page.wait_for_selector('#admin-chat-widget', state='attached', timeout=10000)
                page.evaluate("""() => {
                    const w = document.getElementById('admin-chat-widget');
                    if (w) w.style.display = 'flex';
                }""")
                clip_check = page.evaluate("""() => {
                    const w = document.getElementById('admin-chat-widget').getBoundingClientRect();
                    const chips = Array.from(document.querySelectorAll('.admin-quick-chip'));
                    const tops = new Set(chips.map(c => Math.round(c.getBoundingClientRect().top)));
                    const clipped = chips.filter(c => {
                        const r = c.getBoundingClientRect();
                        return r.right > w.right + 1 || r.left < w.left - 1 || r.width === 0 || r.height === 0;
                    });
                    const inp = document.getElementById('admin-chat-input').getBoundingClientRect();
                    const snd = document.getElementById('admin-chat-send-btn').getBoundingClientRect();
                    return {
                        chipCount: chips.length,
                        rowCount: tops.size,
                        clippedCount: clipped.length,
                        inputInView: inp.width > 50 && snd.right <= w.right + 1
                    };
                }""")
                assert clip_check['chipCount'] == 6
                assert clip_check['rowCount'] >= 2
                assert clip_check['clippedCount'] == 0
                assert clip_check['inputInView'] is True
            finally:
                if browser is not None:
                    browser.close()
    finally:
        server.shutdown()
