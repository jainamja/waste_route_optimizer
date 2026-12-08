import os
import sys
import time
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from waste_route_optimizer import (
    app,
    db,
    User,
    Customer,
    SavedTemplate,
    DriverLiveState,
    TruckTelemetryHistory,
    RevokedToken,
    generate_auth_token,
    sync_firebase_to_sql,
)


@pytest.fixture
def logout_client():
    app.config['TESTING'] = True
    with app.app_context():
        db.create_all()
        RevokedToken.query.delete()
        DriverLiveState.query.delete()
        TruckTelemetryHistory.query.delete()
        Customer.query.delete()
        SavedTemplate.query.filter_by(name='Logout Test Route').delete(synchronize_session=False)
        User.query.filter(User.username.in_(['logout_admin', '9111999888'])).delete(synchronize_session=False)
        db.session.commit()

        admin = User(
            username='logout_admin',
            password_hash=generate_password_hash('AdminPass123!'),
            role='ADMIN',
            is_superadmin=True,
            is_active=True,
            name='Logout Admin',
        )
        driver = User(
            username='9111999888',
            password_hash=generate_password_hash('DriverPass123!'),
            role='DRIVER',
            is_active=True,
            name='Logout Driver',
            truck_id=4,
        )
        db.session.add_all([admin, driver])
        db.session.commit()
        admin_id = admin.id
        driver_id = driver.id

    with app.test_client() as client:
        yield client, admin_id, driver_id


def test_driver_logout_revokes_token_clears_live_gps_and_blocks_stale_heartbeats(logout_client):
    client, admin_id, driver_id = logout_client

    with app.app_context():
        drv = db.session.get(User, driver_id)
        tok1 = generate_auth_token(drv)

    # 1 & 2. Driver sends online heartbeat with valid GPS -> appears ONLINE on /api/live_fleet_status
    hb_on = client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {tok1}'},
        json={
            'truck_id': 4,
            'status': 'online',
            'location_available': True,
            'gps_permission': 'granted',
            'latitude': 23.035,
            'longitude': 72.545,
            'accuracy': 8.0,
            'capture_time': int(time.time() * 1000),
        },
    )
    assert hb_on.status_code == 200

    with client.session_transaction() as sess:
        sess['user_id'] = admin_id
        sess['user_role'] = 'ADMIN'
        sess['username'] = 'logout_admin'
        sess['auth_version'] = 1

    fleet_on = client.get('/api/live_fleet_status').get_json()['fleet_telemetry']
    assert fleet_on['4']['status'] == 'online'
    assert fleet_on['4']['isOnline'] is True
    assert fleet_on['4']['hasFreshGps'] is True
    assert fleet_on['4']['currentLat'] == pytest.approx(23.035, abs=1e-5)

    # 3. Driver explicitly logs out
    out_res = client.post('/api/driver/logout', headers={'Authorization': f'Bearer {tok1}'})
    assert out_res.status_code == 200
    assert out_res.get_json()['logged_out'] is True
    assert out_res.get_json()['marked_offline'] is True

    # 4 & 5. Stale background heartbeat & telemetry sync from logged-out session are rejected (401)
    stale_hb = client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {tok1}'},
        json={
            'truck_id': 4,
            'status': 'online',
            'location_available': True,
            'latitude': 23.036,
            'longitude': 72.546,
            'capture_time': int(time.time() * 1000),
        },
    )
    assert stale_hb.status_code == 401

    stale_sync = client.post(
        '/api/driver/telemetry_sync',
        headers={'Authorization': f'Bearer {tok1}'},
        json={
            'records': [{
                'event_id': 'evt_after_logout_1',
                'truck_id': 4,
                'latitude': 23.037,
                'longitude': 72.547,
                'capture_time': int(time.time() * 1000),
            }]
        },
    )
    assert stale_sync.status_code == 401

    # Refresh Live Tracker -> remains OFFLINE with null live GPS
    fleet_off = client.get('/api/live_fleet_status').get_json()['fleet_telemetry']
    assert fleet_off['4']['status'] == 'offline'
    assert fleet_off['4']['isOnline'] is False
    assert fleet_off['4']['hasFreshGps'] is False
    assert fleet_off['4']['currentLat'] is None
    assert fleet_off['4']['currentLng'] is None

    # 6. Firebase reconnect does not restore ONLINE state
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        with app.app_context():
            sync_firebase_to_sql(force=True)
    fleet_reconn = client.get('/api/live_fleet_status').get_json()['fleet_telemetry']
    assert fleet_reconn['4']['status'] == 'offline'
    assert fleet_reconn['4']['isOnline'] is False

    # 8. Fresh login issues a new token and resumes ONLINE + live GPS tracking
    with app.app_context():
        drv = db.session.get(User, driver_id)
        tok2 = generate_auth_token(drv)

    hb_back = client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {tok2}'},
        json={
            'truck_id': 4,
            'status': 'online',
            'location_available': True,
            'gps_permission': 'granted',
            'latitude': 23.041,
            'longitude': 72.551,
            'accuracy': 6.0,
            'capture_time': int(time.time() * 1000),
        },
    )
    assert hb_back.status_code == 200
    fleet_back = client.get('/api/live_fleet_status').get_json()['fleet_telemetry']
    assert fleet_back['4']['status'] == 'online'
    assert fleet_back['4']['isOnline'] is True
    assert fleet_back['4']['currentLat'] == pytest.approx(23.041, abs=1e-5)


def test_driver_logout_preserves_route_history_and_rejects_invalid_tokens(logout_client):
    client, _, driver_id = logout_client

    with app.app_context():
        snap = SavedTemplate(
            name='Logout Test Route',
            metadata_json='{}',
            customers_json='[]',
            is_assigned_instance=True,
        )
        db.session.add(snap)
        db.session.flush()
        drv = db.session.get(User, driver_id)
        drv.assigned_template_id = snap.id
        db.session.add(Customer(
            id=9901,
            name='Completed Stop',
            address='10 Done Rd',
            lat=23.03,
            lng=72.53,
            status='COMPLETED',
            truck_id=4,
            stop_number=1,
        ))
        db.session.commit()
        snap_id = snap.id
        tok = generate_auth_token(drv)

    # Invalid / expired token rejected
    assert client.post('/api/driver/logout', headers={'Authorization': 'Bearer invalid.tok'}).status_code == 401

    # Valid logout succeeds and preserves route assignment, stop completion, and snapshot
    res = client.post('/api/driver/logout', headers={'Authorization': f'Bearer {tok}'})
    assert res.status_code == 200
    with app.app_context():
        assert db.session.get(User, driver_id).assigned_template_id == snap_id
        assert db.session.get(Customer, 9901).status == 'COMPLETED'
        assert db.session.get(SavedTemplate, snap_id) is not None


def test_multi_device_logout_does_not_mark_other_active_session_offline(logout_client):
    client, admin_id, driver_id = logout_client

    with app.app_context():
        drv = db.session.get(User, driver_id)
        tok_a = generate_auth_token(drv)
        tok_b = generate_auth_token(drv)

    # Device A logs in & updates GPS, then Device B logs in & becomes active_session_id
    assert client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {tok_a}'},
        json={'truck_id': 4, 'status': 'online', 'location_available': True, 'latitude': 23.03, 'longitude': 72.53},
    ).status_code == 200
    assert client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {tok_b}'},
        json={'truck_id': 4, 'status': 'online', 'location_available': True, 'latitude': 23.05, 'longitude': 72.55},
    ).status_code == 200

    # Device A logs out -> Device A is revoked (401), but Device B remains ONLINE
    out_a = client.post('/api/driver/logout', headers={'Authorization': f'Bearer {tok_a}'})
    assert out_a.status_code == 200
    assert out_a.get_json()['marked_offline'] is False
    assert out_a.get_json()['other_session_active'] is True

    assert client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {tok_a}'},
        json={'truck_id': 4, 'status': 'online'},
    ).status_code == 401

    with client.session_transaction() as sess:
        sess['user_id'] = admin_id
        sess['user_role'] = 'ADMIN'
        sess['username'] = 'logout_admin'
        sess['auth_version'] = 1
    fleet = client.get('/api/live_fleet_status').get_json()['fleet_telemetry']
    assert fleet['4']['status'] == 'online'
    assert fleet['4']['isOnline'] is True
