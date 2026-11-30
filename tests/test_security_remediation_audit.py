import unittest
import json
import time
from unittest.mock import patch, MagicMock
from werkzeug.security import generate_password_hash
from waste_route_optimizer import (
    app, db, User, Customer, LoginAttemptTracker,
    generate_auth_token, verify_auth_token
)

class TestSecurityRemediationAudit(unittest.TestCase):
    """
    Comprehensive Security Regression Test Suite covering all audit findings
    from the November 30, 2026 TrashTrekyx Security Audit.
    """

    @classmethod
    def setUpClass(cls):
        app.config['TESTING'] = True
        app.config['WTF_CSRF_ENABLED'] = False
        app.config['SERVER_NAME'] = 'localhost'

    def setUp(self):
        self.app = app
        self.client = self.app.test_client()
        self.ctx = self.app.app_context()
        self.ctx.push()

        db.create_all()

        # Clean slate for test tracking and attempts
        LoginAttemptTracker.query.delete()
        Customer.query.filter(Customer.truck_id.in_([201, 202])).delete()

        # Admin user
        admin = User.query.filter_by(username='sec_audit_admin').first()
        if not admin:
            admin = User(
                username='sec_audit_admin',
                password_hash=generate_password_hash('SecAdminPass@123'),
                role='ADMIN',
                name='Security Audit Admin',
                is_active=True,
                is_superadmin=True,
                auth_version=1
            )
            db.session.add(admin)
        else:
            admin.password_hash = generate_password_hash('SecAdminPass@123')
            admin.role = 'ADMIN'
            admin.is_active = True
            admin.is_superadmin = True
            admin.auth_version = 1
        db.session.commit()
        self.admin = admin

        # Driver 1 (Truck 201)
        d1 = User.query.filter_by(username='sec_driver_201').first()
        if not d1:
            d1 = User(
                username='sec_driver_201',
                password_hash=generate_password_hash('Driver201Pass'),
                role='DRIVER',
                name='Driver 201',
                truck_id=201,
                is_active=True,
                auth_version=1
            )
            db.session.add(d1)
        else:
            d1.truck_id = 201
            d1.password_hash = generate_password_hash('Driver201Pass')
            d1.role = 'DRIVER'
            d1.is_active = True
            d1.auth_version = 1
        db.session.commit()
        self.driver1 = d1

        # Driver 2 (Truck 202)
        d2 = User.query.filter_by(username='sec_driver_202').first()
        if not d2:
            d2 = User(
                username='sec_driver_202',
                password_hash=generate_password_hash('Driver202Pass'),
                role='DRIVER',
                name='Driver 202',
                truck_id=202,
                is_active=True,
                auth_version=1
            )
            db.session.add(d2)
        else:
            d2.truck_id = 202
            d2.password_hash = generate_password_hash('Driver202Pass')
            d2.role = 'DRIVER'
            d2.is_active = True
            d2.auth_version = 1
        db.session.commit()
        self.driver2 = d2

        # Create test customer for Truck 201
        c1 = Customer(
            id=88201,
            name='Stop Truck 201',
            truck_id=201,
            stop_number=1,
            lat=23.01,
            lng=72.51,
            status='PENDING',
            customer_status='ACTIVE'
        )
        # Create test customer for Truck 202
        c2 = Customer(
            id=88202,
            name='Stop Truck 202',
            truck_id=202,
            stop_number=1,
            lat=23.02,
            lng=72.52,
            status='PENDING',
            customer_status='ACTIVE'
        )
        db.session.add_all([c1, c2])
        db.session.commit()
        self.cust1 = c1
        self.cust2 = c2

    def tearDown(self):
        try:
            Customer.query.filter(Customer.truck_id.in_([201, 202])).delete()
            LoginAttemptTracker.query.delete()
            db.session.commit()
        except Exception:
            db.session.rollback()
        self.ctx.pop()

    # =========================================================================
    # PHASE 1: Critical Endpoint Authorization & Role Verification
    # =========================================================================

    def test_unauthenticated_live_route_sync_rejected(self):
        """Audit finding A: /api/live_route_sync must require authentication (returns 401)."""
        res = self.client.get('/api/live_route_sync')
        self.assertEqual(res.status_code, 401)
        data = res.get_json()
        self.assertIn('error', data)

    def test_unauthenticated_route_geometry_rejected(self):
        """Audit finding B: /api/route_geometry/<truck_id> must require authentication (returns 401)."""
        res = self.client.get('/api/route_geometry/201')
        self.assertEqual(res.status_code, 401)
        data = res.get_json()
        self.assertIn('error', data)

    def test_unauthenticated_driver_page_redirects_to_login(self):
        """Audit finding C: /driver must be server-side protected and redirect unauthenticated users to /login."""
        res = self.client.get('/driver')
        self.assertEqual(res.status_code, 302)
        location = res.headers.get('Location', '')
        self.assertIn('/login', location)
        self.assertIn('next=', location)

    def test_driver_cannot_access_database_repair(self):
        """Audit finding D: /api/admin/repair_database must return 403 Forbidden to drivers."""
        driver_token = generate_auth_token(self.driver1)
        res = self.client.post(
            '/api/admin/repair_database',
            headers={'X-Driver-Token': driver_token},
            json={'dry_run': True}
        )
        self.assertEqual(res.status_code, 403)
        data = res.get_json()
        self.assertIn('Forbidden', data.get('error', ''))

    # =========================================================================
    # PHASE 2: Driver Multi-Tenant Isolation & Cross-Truck IDOR Prevention
    # =========================================================================

    def test_driver_live_route_sync_isolation(self):
        """Driver 1 must receive ONLY stops for truck 201 and NOT stops for truck 202."""
        driver_token = generate_auth_token(self.driver1)
        res = self.client.get(
            '/api/live_route_sync',
            headers={'Authorization': f'Bearer {driver_token}'}
        )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data.get('success'))
        stops = data.get('stops', [])
        # Verify no stop belongs to truck 202
        truck_ids = {s.get('truck_id') for s in stops if s.get('id', 0) > 0}
        self.assertNotIn(202, truck_ids)
        self.assertTrue(all(tid == 201 for tid in truck_ids if tid is not None))

    def test_driver_cross_truck_route_geometry_forbidden(self):
        """Driver 1 (truck 201) accessing truck 202's geometry must be rejected with 403."""
        driver_token = generate_auth_token(self.driver1)
        # Attempt access to truck 202
        res = self.client.get(
            '/api/route_geometry/202',
            headers={'X-Driver-Token': driver_token}
        )
        self.assertEqual(res.status_code, 403)
        data = res.get_json()
        self.assertIn('Forbidden', data.get('error', ''))

    def test_driver_cross_truck_data_endpoint_forbidden(self):
        """Driver 1 (truck 201) querying /api/data?truck_id=202 must return 403."""
        driver_token = generate_auth_token(self.driver1)
        res = self.client.get(
            '/api/data?truck_id=202',
            headers={'X-Driver-Token': driver_token}
        )
        self.assertEqual(res.status_code, 403)

    def test_driver_cross_truck_mark_completed_forbidden(self):
        """Driver 1 (truck 201) marking completed for a customer on truck 202 must return 403."""
        driver_token = generate_auth_token(self.driver1)
        res = self.client.post(
            f'/api/mark_completed/{self.cust2.id}',
            headers={'X-Driver-Token': driver_token}
        )
        self.assertEqual(res.status_code, 403)
        data = res.get_json()
        self.assertIn('Forbidden', data.get('error', ''))

    def test_driver_cross_truck_update_customer_status_forbidden(self):
        """Driver 1 (truck 201) updating status of customer on truck 202 must return 403."""
        driver_token = generate_auth_token(self.driver1)
        res = self.client.post(
            '/api/update_customer_status',
            headers={'X-Driver-Token': driver_token},
            json={'id': self.cust2.id, 'customer_status': 'COMPLETED'}
        )
        self.assertEqual(res.status_code, 403)

    # =========================================================================
    # PHASE 3: Query Parameter Token Elimination & Open Redirect Prevention
    # =========================================================================

    def test_query_param_admin_token_strictly_ignored(self):
        """Passing ?admin_token=... in URL query string must NOT authenticate."""
        token = generate_auth_token(self.admin)

        # /api/templates must return 401
        res = self.client.get(f'/api/templates?admin_token={token}')
        self.assertEqual(res.status_code, 401)

        # /api/master_customers must return 401
        res = self.client.get(f'/api/master_customers?admin_token={token}')
        self.assertEqual(res.status_code, 401)

        # /download_excel must redirect to /login (302)
        res = self.client.get(f'/download_excel?admin_token={token}')
        self.assertEqual(res.status_code, 302)
        self.assertIn('/login', res.headers.get('Location', ''))

    def test_admin_token_auth_open_redirect_prevention(self):
        """
        /api/admin_token_auth must:
        1. Reject external domain redirects (e.g. https://evil.com, //evil.com, \\evil.com).
        2. Cleanly redirect to relative path without leaking token in URL query parameter.
        """
        token = generate_auth_token(self.admin)

        # External URL must default to safe /dashboard
        res_evil = self.client.get(f'/api/admin_token_auth?token={token}&next=https://attacker.com/evil')
        self.assertEqual(res_evil.status_code, 302)
        self.assertEqual(res_evil.headers.get('Location'), '/dashboard')
        self.assertNotIn('attacker.com', res_evil.headers.get('Location', ''))
        self.assertNotIn('token=', res_evil.headers.get('Location', ''))

        # Protocol-relative URL must default to /dashboard
        res_proto = self.client.get(f'/api/admin_token_auth?token={token}&next=//attacker.com')
        self.assertEqual(res_proto.status_code, 302)
        self.assertEqual(res_proto.headers.get('Location'), '/dashboard')

        # Legitimate relative URL must redirect to relative target WITHOUT query token
        res_valid = self.client.get(f'/api/admin_token_auth?token={token}&next=/live')
        self.assertEqual(res_valid.status_code, 302)
        self.assertEqual(res_valid.headers.get('Location'), '/live')
        self.assertNotIn('token=', res_valid.headers.get('Location', ''))

    # =========================================================================
    # PHASE 4: Rate Limiting, Account Enumeration & Session Hardening
    # =========================================================================

    def test_login_rate_limiting_after_repeated_failures(self):
        """5 consecutive failed logins must trigger 429 Too Many Requests."""
        test_ip = '192.168.100.99'
        for i in range(5):
            res = self.client.post(
                '/login',
                data={'username': 'sec_audit_admin', 'password': 'WrongPassword123!'},
                headers={'X-Forwarded-For': test_ip}
            )
            self.assertEqual(res.status_code, 200)  # Re-renders login template with error

        # 6th attempt from same IP must be rate-limited with HTTP 429
        res_blocked = self.client.post(
            '/login',
            data={'username': 'sec_audit_admin', 'password': 'WrongPassword123!'},
            headers={'X-Forwarded-For': test_ip}
        )
        self.assertEqual(res_blocked.status_code, 429)

    def test_failed_login_generic_error_message(self):
        """Failed login must return identical generic message for valid vs invalid usernames."""
        res_wrong_pw = self.client.post(
            '/login',
            data={'username': 'sec_audit_admin', 'password': 'IncorrectPassword'},
            headers={'X-Forwarded-For': '10.0.0.1'}
        )
        self.assertIn(b'Invalid username or password', res_wrong_pw.data)

        res_wrong_user = self.client.post(
            '/login',
            data={'username': 'non_existent_user_9999', 'password': 'IncorrectPassword'},
            headers={'X-Forwarded-For': '10.0.0.2'}
        )
        self.assertIn(b'Invalid username or password', res_wrong_user.data)

    def test_logout_clears_session_and_sets_clear_site_data(self):
        """Logout must clear session and deliver Clear-Site-Data header."""
        with self.client.session_transaction() as sess:
            sess['user_id'] = self.admin.id
            sess['auth_version'] = 1

        res = self.client.get('/logout')
        self.assertEqual(res.status_code, 302)
        self.assertEqual(res.headers.get('Location'), '/login')
        self.assertIn('Clear-Site-Data', res.headers)
        self.assertEqual(res.headers['Clear-Site-Data'], '"cache", "cookies", "storage"')

        # Verify session is empty
        with self.client.session_transaction() as sess:
            self.assertIsNone(sess.get('user_id'))

    # =========================================================================
    # PHASE 5: CSRF Protection Verification
    # =========================================================================

    def test_csrf_protection_on_cookie_session(self):
        """Cookie-authenticated state-changing POST without CSRF token must fail with 403."""
        try:
            self.app.config['ENFORCE_CSRF_IN_TEST'] = True
            with self.client.session_transaction() as sess:
                sess['user_id'] = self.admin.id
                sess['auth_version'] = 1
                sess['csrf_token'] = 'valid_test_csrf_token_1234567890abcdef'

            # 1. State-changing request without CSRF token header -> 403 Forbidden
            res_no_csrf = self.client.post(
                '/api/master_customers',
                json={'name': 'CSRF Customer', 'address': '123 Test St'}
            )
            self.assertEqual(res_no_csrf.status_code, 403)
            data = res_no_csrf.get_json()
            self.assertIn('CSRF validation failed', data.get('error', ''))

            # 2. Request with matching X-CSRF-Token header passes CSRF check
            res_with_csrf = self.client.post(
                '/api/master_customers',
                headers={'X-CSRF-Token': 'valid_test_csrf_token_1234567890abcdef'},
                json={
                    'name': 'CSRF Customer Valid',
                    'address': '123 Test St Valid',
                    'phone': '9876543299',
                    'google_maps_url': 'https://maps.google.com/?q=23.05,72.56'
                }
            )
            self.assertIn(res_with_csrf.status_code, [200, 201])
        finally:
            self.app.config.pop('ENFORCE_CSRF_IN_TEST', None)

if __name__ == '__main__':
    unittest.main()
