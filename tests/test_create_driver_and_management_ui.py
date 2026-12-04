import os
import sys
import threading
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from waste_route_optimizer import app, db, User, Truck


@pytest.fixture
def driver_ui_env():
    app.config['TESTING'] = True
    with app.app_context():
        db.create_all()
        User.query.filter(
            User.username.in_(['drv_ui_admin', '9800001001', '9800001002', '9800001003', '9800001004'])
        ).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([1, 2])).delete(synchronize_session=False)

        admin = User(
            username='drv_ui_admin',
            password_hash=generate_password_hash('DrvUiAdmin@2026!'),
            role='ADMIN',
            is_superadmin=True,
            is_active=True,
            name='UI Admin',
        )
        t1 = Truck(id=1, name='Truck 1', is_active=True)
        t2 = Truck(id=2, name='Truck 2', is_active=True)
        d1 = User(
            username='9800001001',
            password_hash=generate_password_hash('Pass@123'),
            role='DRIVER',
            is_active=True,
            name='Anil Patel',
            truck_id=1,
        )
        db.session.add_all([admin, t1, t2, d1])
        db.session.commit()

    server = make_server('127.0.0.1', 0, app, threaded=True)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    yield f'http://127.0.0.1:{server.server_port}'
    server.shutdown()

    with app.app_context():
        User.query.filter(
            User.username.in_(['drv_ui_admin', '9800001001', '9800001002', '9800001003', '9800001004'])
        ).delete(synchronize_session=False)
        Truck.query.filter(Truck.id.in_([1, 2])).delete(synchronize_session=False)
        db.session.commit()


def test_create_driver_form_validation_truck_rules_and_login_e2e(driver_ui_env):
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright
    base_url = driver_ui_env
    page_errors = []

    with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')), \
         patch('waste_route_optimizer.get_firebase_token', return_value=None), \
         sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={'width': 1366, 'height': 860})
        page = ctx.new_page()
        page.on('pageerror', lambda exc: page_errors.append(str(exc)))

        # Login as Admin & switch to Driver Management
        page.goto(f'{base_url}/login', wait_until='domcontentloaded')
        page.fill('input[name="username"]', 'drv_ui_admin')
        page.fill('input[name="password"]', 'DrvUiAdmin@2026!')
        page.click('button[type="submit"]')
        page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

        # Verify Light Mode enforced and no dark-mode toggle button exists
        assert page.evaluate("() => document.documentElement.getAttribute('data-theme')") == 'light'
        assert page.locator('.theme-toggle-btn, button:has-text("Dark")').count() == 0

        page.click('#tab-btn-drivers')
        page.wait_for_selector('#driver-list .driver-item:has-text("Anil Patel")', timeout=10000)

        # Password must never be exposed in Driver Management listing
        list_text = page.locator('#driver-list').inner_text()
        assert 'Pass@123' not in list_text
        assert 'Password:' not in list_text
        assert '9800001001' in list_text
        assert 'Truck 1' in list_text

        # 1. Open Create Driver modal & check labels, password masking & eye toggle
        page.click('#btn-add-driver')
        page.wait_for_selector('#add-driver-modal', state='visible', timeout=10000)
        assert page.locator('label[for="new-driver-name"]').is_visible()
        assert page.locator('label[for="new-driver-phone"]').is_visible()
        assert page.locator('label[for="new-driver-pass"]').is_visible()
        assert page.locator('label[for="new-driver-truck"]').is_visible()
        assert page.locator('#new-driver-pass').get_attribute('type') == 'password'
        page.click('#btn-toggle-driver-pass')
        assert page.locator('#new-driver-pass').get_attribute('type') == 'text'
        page.click('#btn-toggle-driver-pass')
        assert page.locator('#new-driver-pass').get_attribute('type') == 'password'

        # 2. Missing / invalid inputs show inline validation messages without closing modal
        page.fill('#new-driver-name', 'A')
        page.fill('#new-driver-phone', 'abc')
        page.fill('#new-driver-pass', '12')
        page.click('#btn-submit-driver')
        page.wait_for_selector('#add-driver-error', state='visible', timeout=5000)
        assert page.locator('#err-new-driver-name').is_visible()
        assert page.locator('#err-new-driver-phone').is_visible()
        assert page.locator('#err-new-driver-pass').is_visible()
        assert page.locator('#add-driver-modal').is_visible()

        # 3. Truck dropdown shows ONLY genuinely available trucks (Truck 2 + Unassigned, NOT occupied Truck 1)
        opts_text = page.locator('#new-driver-truck option').all_inner_texts()
        assert any('Unassigned' in o for o in opts_text)
        assert any('Truck 2' in o for o in opts_text)
        assert not any('Truck 1' in o for o in opts_text)

        # 4. Create driver WITHOUT a truck (Unassigned)
        page.fill('#new-driver-name', 'Kiranbhai With A Very Long Name That Wraps Cleanly')
        page.fill('#new-driver-phone', '9800001002')
        page.fill('#new-driver-pass', 'DriverPass@1')
        page.select_option('#new-driver-truck', value='')
        page.click('#btn-submit-driver')
        page.wait_for_selector('#driver-list .driver-item:has-text("Kiranbhai"):has-text("Unassigned")', timeout=10000)
        assert '9800001002' in page.locator('#driver-list').inner_text()

        # 5. Create driver WITH available Truck 2
        page.click('#btn-add-driver')
        page.wait_for_selector('#add-driver-modal', state='visible')
        page.fill('#new-driver-name', 'Mahesh Solanki')
        page.fill('#new-driver-phone', '9800001003')
        page.fill('#new-driver-pass', 'DriverPass@2')
        page.select_option('#new-driver-truck', value='2')
        page.click('#btn-submit-driver')
        page.wait_for_selector('#driver-list .driver-item:has-text("Mahesh Solanki"):has-text("Truck 2")', timeout=10000)

        # 6. Attempt to assign an occupied truck (inject stale Truck 1 option and try submit -> clear validation error)
        page.click('#btn-add-driver')
        page.wait_for_selector('#add-driver-modal', state='visible')
        page.wait_for_selector('#new-driver-truck-hint', state='visible')
        assert 'Unassigned' in page.locator('#new-driver-truck-hint').inner_text()
        page.fill('#new-driver-name', 'Rakesh Parmar')
        page.fill('#new-driver-phone', '9800001004')
        page.fill('#new-driver-pass', 'DriverPass@3')
        page.evaluate("""() => {
            const sel = document.getElementById('new-driver-truck');
            const opt = document.createElement('option');
            opt.value = '1';
            opt.text = 'Truck 1 (Stale)';
            sel.appendChild(opt);
            sel.value = '1';
        }""")
        page.click('#btn-submit-driver')
        page.wait_for_selector('#add-driver-error', state='visible', timeout=5000)
        assert 'already assigned' in page.locator('#add-driver-error').inner_text().lower()
        page.click('#add-driver-modal .driver-modal-close')
        page.wait_for_selector('#add-driver-modal', state='hidden')

        # 7. Verify existing and newly created driver login works via /api/driver_login
        with app.test_client() as api_client:
            login_res = api_client.post('/api/driver_login', json={'username': '9800001003', 'password': 'DriverPass@2'})
            assert login_res.status_code == 200
            assert login_res.get_json()['role'] == 'DRIVER'
            assert login_res.get_json()['truck_id'] == '2'

            # Backend direct occupied-truck guard also rejects Truck 1
            conflict_res = api_client.post('/api/admin_create_driver', json={
                'name': 'Rakesh Parmar', 'username': '9800001004', 'password': 'DriverPass@3', 'truck_id': 1
            })
            # Unauthenticated api_client gets 401; verify authenticated session rejects with 409
            with api_client.session_transaction() as sess:
                admin = User.query.filter_by(username='drv_ui_admin').first()
                sess['user_id'] = admin.id
                sess['role'] = 'ADMIN'
                sess['is_superadmin'] = True
            conflict_res2 = api_client.post('/api/admin_create_driver', json={
                'name': 'Rakesh Parmar', 'username': '9800001004', 'password': 'DriverPass@3', 'truck_id': 1
            })
            assert conflict_res2.status_code == 409

        # 8. Responsive layout checks across Desktop, Tablet, and Mobile (zero horizontal overflow & zero overlap)
        for vp in [{'width': 1366, 'height': 860}, {'width': 768, 'height': 1024}, {'width': 390, 'height': 844}]:
            page.set_viewport_size(vp)
            overflow = page.evaluate("() => document.documentElement.scrollWidth > document.documentElement.clientWidth")
            assert overflow is False

            page.click('#btn-add-driver')
            page.wait_for_selector('#add-driver-modal', state='visible')
            modal_metrics = page.evaluate("""() => {
                const box = document.querySelector('#add-driver-modal .modal-content').getBoundingClientRect();
                const nameBox = document.getElementById('new-driver-name').getBoundingClientRect();
                const phoneBox = document.getElementById('new-driver-phone').getBoundingClientRect();
                const passBox = document.getElementById('new-driver-pass').getBoundingClientRect();
                const truckBox = document.getElementById('new-driver-truck').getBoundingClientRect();
                const btnBox = document.getElementById('btn-submit-driver').getBoundingClientRect();
                return {
                    fitsWidth: box.left >= 0 && box.right <= window.innerWidth + 1,
                    fitsHeight: box.top >= 0 && box.bottom <= window.innerHeight + 1,
                    inputsFullWidthAligned: Math.abs(nameBox.width - truckBox.width) <= 2 && Math.abs(phoneBox.width - truckBox.width) <= 2,
                    noVerticalOverlap: nameBox.bottom <= phoneBox.top && phoneBox.bottom <= passBox.top && passBox.bottom <= truckBox.top && truckBox.bottom <= btnBox.top
                };
            }""")
            assert modal_metrics['fitsWidth'] is True
            assert modal_metrics['fitsHeight'] is True
            assert modal_metrics['inputsFullWidthAligned'] is True
            assert modal_metrics['noVerticalOverlap'] is True
            page.click('#add-driver-modal .driver-modal-close')
            page.wait_for_selector('#add-driver-modal', state='hidden')

        # Delete created driver via UI button cleanly
        page.on('dialog', lambda d: d.accept())
        page.locator('#driver-list .driver-item:has-text("Mahesh Solanki") .btn-driver-delete').click()
        page.wait_for_selector('#driver-list .driver-item:has-text("Mahesh Solanki")', state='detached', timeout=10000)

        browser.close()

    assert page_errors == []
