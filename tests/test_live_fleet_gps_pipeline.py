import math
import time
import uuid
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash

from waste_route_optimizer import (
    app,
    db,
    User,
    Customer,
    SavedTemplate,
    TruckTelemetryHistory,
    DriverLiveState,
    generate_auth_token,
)


@pytest.fixture
def client():
    app.config['TESTING'] = True
    with app.app_context():
        db.create_all()
        DriverLiveState.query.delete()
        TruckTelemetryHistory.query.delete()

        admin = User.query.filter_by(username='admin_pipeline_test').first()
        if not admin:
            admin = User(
                username='admin_pipeline_test',
                password_hash=generate_password_hash('AdminPass@2026'),
                role='ADMIN',
                is_superadmin=True,
                name='Pipeline Admin'
            )
            db.session.add(admin)

        for uname, name, tid in [
            ('drv_pipeline_1', 'Driver Pipeline 1', 11),
            ('drv_pipeline_2', 'Driver Pipeline 2', 12),
        ]:
            drv = User.query.filter_by(username=uname).first()
            if not drv:
                drv = User(
                    username=uname,
                    password_hash=generate_password_hash('DriverPass@2026'),
                    role='DRIVER',
                    name=name,
                    truck_id=tid,
                )
                db.session.add(drv)
            else:
                drv.truck_id = tid
                drv.is_active = True

        db.session.commit()

    with app.test_client() as c:
        yield c


def _tokens():
    with app.app_context():
        admin = User.query.filter_by(username='admin_pipeline_test').first()
        d1 = User.query.filter_by(username='drv_pipeline_1').first()
        d2 = User.query.filter_by(username='drv_pipeline_2').first()
        return (
            generate_auth_token(admin),
            generate_auth_token(d1),
            d1.id,
            generate_auth_token(d2),
            d2.id,
        )


def test_1_online_driver_fresh_gps_and_numeric_timestamp(client):
    admin_tok, d1_tok, d1_id, _, _ = _tokens()
    now_ms = int(time.time() * 1000)

    patched_payloads = []

    def fake_patch(url, json=None, **kwargs):
        patched_payloads.append((url, json))
        resp = type('Resp', (), {'status_code': 200, 'text': 'ok', 'json': lambda s: {}})()
        return resp

    with patch('waste_route_optimizer.get_firebase_token', return_value='mock-fb-tok'), \
         patch('waste_route_optimizer.requests.get') as mock_get, \
         patch('waste_route_optimizer.requests.patch', side_effect=fake_patch):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {'timestamp': now_ms - 5000}

        res = client.post(
            '/api/driver/telemetry_sync',
            headers={'Authorization': f'Bearer {d1_tok}'},
            json={
                'records': [{
                    'event_id': str(uuid.uuid4()),
                    'driver_id': d1_id,
                    'truck_id': 11,
                    'latitude': 23.045123,
                    'longitude': 72.531456,
                    'accuracy': 7.5,
                    'speed': 18.0,
                    'bearing': 412.0,
                    'provider': 'fused',
                    'capture_time': now_ms,
                }]
            }
        )
        assert res.status_code == 200
        assert res.get_json()['synced_count'] == 1

    # Verify Firebase PATCH wrote numeric epoch lastUpdated (never UTC string) and normalized heading
    truck_patches = [p for u, p in patched_payloads if '/trucks/11.json' in u]
    assert len(truck_patches) == 1
    assert isinstance(truck_patches[0]['lastUpdated'], int)
    assert truck_patches[0]['lastUpdated'] == now_ms
    assert truck_patches[0]['status'] == 'online'
    assert 0.0 <= truck_patches[0]['heading'] < 360.0

    # Verify /api/live_fleet_status & /api/live_route_sync expose fresh GPS coordinates
    fleet_res = client.get('/api/live_fleet_status', headers={'Authorization': f'Bearer {admin_tok}'})
    assert fleet_res.status_code == 200
    t11 = fleet_res.get_json()['fleet_telemetry']['11']
    assert t11['status'] == 'online'
    assert t11['location_available'] is True
    assert abs(t11['currentLat'] - 23.045123) < 1e-6
    assert abs(t11['currentLng'] - 72.531456) < 1e-6


def test_2_online_driver_without_gps_permission(client):
    admin_tok, d1_tok, d1_id, _, _ = _tokens()
    res = client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {d1_tok}'},
        json={
            'truck_id': 11,
            'driver_id': d1_id,
            'status': 'online',
            'location_available': False,
            'gps_permission': 'denied',
            'gps_error': 'Location permission denied',
        }
    )
    assert res.status_code == 200
    st = res.get_json()['state']
    assert st['status'] == 'online'
    assert st['location_available'] is False
    assert st['gps_permission'] == 'denied'
    assert st['currentLat'] is None
    assert st['currentLng'] is None

    fleet_res = client.get('/api/live_fleet_status', headers={'Authorization': f'Bearer {admin_tok}'})
    t11 = fleet_res.get_json()['fleet_telemetry']['11']
    assert t11['status'] == 'online'
    assert t11['location_available'] is False
    assert t11['currentLat'] is None


def test_3_online_driver_with_gps_unavailable(client):
    admin_tok, d1_tok, d1_id, _, _ = _tokens()
    res = client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {d1_tok}'},
        json={
            'truck_id': 11,
            'driver_id': d1_id,
            'status': 'online',
            'location_available': False,
            'gps_permission': 'granted',
            'gps_error': 'Waiting for GPS satellite fix',
        }
    )
    assert res.status_code == 200
    fleet_res = client.get('/api/live_fleet_status', headers={'Authorization': f'Bearer {admin_tok}'})
    t11 = fleet_res.get_json()['fleet_telemetry']['11']
    assert t11['status'] == 'online'
    assert t11['location_available'] is False
    assert t11['gps_permission'] == 'granted'
    assert t11['currentLat'] is None


def test_4_online_driver_with_firebase_write_failure_uses_backend_fallback(client):
    admin_tok, d1_tok, d1_id, _, _ = _tokens()
    now_ms = int(time.time() * 1000)

    with patch('waste_route_optimizer.get_firebase_token', return_value='mock-tok'), \
         patch('waste_route_optimizer.requests.get', side_effect=ConnectionError('RTDB down')), \
         patch('waste_route_optimizer.requests.patch', side_effect=ConnectionError('RTDB down')):
        res = client.post(
            '/api/driver/telemetry_sync',
            headers={'Authorization': f'Bearer {d1_tok}'},
            json={
                'records': [{
                    'event_id': str(uuid.uuid4()),
                    'driver_id': d1_id,
                    'truck_id': 11,
                    'latitude': 23.0611,
                    'longitude': 72.5811,
                    'accuracy': 9.0,
                    'capture_time': now_ms,
                }]
            }
        )
        assert res.status_code == 200
        assert res.get_json()['synced_count'] == 1

    # /api/live_route_sync (used by /live fallback) still has exact latest truck coordinates
    sync_res = client.get('/api/live_route_sync', headers={'Authorization': f'Bearer {admin_tok}'})
    assert sync_res.status_code == 200
    t11 = sync_res.get_json()['fleet_telemetry']['11']
    assert abs(t11['currentLat'] - 23.0611) < 1e-6
    assert abs(t11['currentLng'] - 72.5811) < 1e-6


def test_5_offline_driver_with_old_location_record(client):
    admin_tok, d1_tok, d1_id, _, _ = _tokens()
    two_hours_ago = int(time.time() * 1000) - (2 * 3600 * 1000)

    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        client.post(
            '/api/driver/telemetry_sync',
            headers={'Authorization': f'Bearer {d1_tok}'},
            json={
                'records': [{
                    'event_id': str(uuid.uuid4()),
                    'driver_id': d1_id,
                    'truck_id': 11,
                    'latitude': 23.0201,
                    'longitude': 72.5701,
                    'accuracy': 10.0,
                    'capture_time': two_hours_ago,
                }]
            }
        )

    fleet_res = client.get('/api/live_fleet_status', headers={'Authorization': f'Bearer {admin_tok}'})
    t11 = fleet_res.get_json()['fleet_telemetry']['11']
    assert t11['status'] == 'offline'
    assert t11['location_available'] is False
    assert t11['currentLat'] is None


def test_6_driver_reconnect_after_network_loss_and_assignment_sync(client):
    admin_tok, d1_tok, d1_id, _, _ = _tokens()
    now_ms = int(time.time() * 1000)

    # First reconnect sync: older offline backlog then fresh live point
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        res = client.post(
            '/api/driver/telemetry_sync',
            headers={'Authorization': f'Bearer {d1_tok}'},
            json={
                'records': [
                    {
                        'event_id': str(uuid.uuid4()),
                        'truck_id': 11,
                        'latitude': 23.0100,
                        'longitude': 72.5100,
                        'accuracy': 11.0,
                        'capture_time': now_ms - 45_000,
                    },
                    {
                        'event_id': str(uuid.uuid4()),
                        'truck_id': 11,
                        'latitude': 23.0333,
                        'longitude': 72.5555,
                        'accuracy': 6.0,
                        'capture_time': now_ms - 1000,
                    },
                ]
            }
        )
        assert res.status_code == 200
        assert res.get_json()['synced_count'] == 2

    fleet_res = client.get('/api/live_fleet_status', headers={'Authorization': f'Bearer {admin_tok}'})
    t11 = fleet_res.get_json()['fleet_telemetry']['11']
    assert t11['status'] == 'online'
    assert abs(t11['currentLat'] - 23.0333) < 1e-6

    # Also verify /api/driver_login triggers best-effort RTDB assignment sync when enabled
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = True
    try:
        with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')) as mock_sync:
            login_res = client.post('/api/driver_login', json={'username': 'drv_pipeline_1', 'password': 'DriverPass@2026'})
            assert login_res.status_code == 200
            assert mock_sync.called
    finally:
        app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False


def test_7_driver_changing_assigned_truck(client):
    admin_tok, d1_tok, d1_id, _, _ = _tokens()
    now_ms = int(time.time() * 1000)

    # Report active location while assigned to truck 11
    client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {d1_tok}'},
        json={'truck_id': 11, 'status': 'online', 'location_available': True, 'latitude': 23.03, 'longitude': 72.56, 'capture_time': now_ms}
    )

    # Admin reassigns driver 1 to truck 15
    with patch('waste_route_optimizer.set_driver_rtdb_assignment', return_value=(True, 'OK')), \
         patch('waste_route_optimizer.get_firebase_token', return_value=None):
        re_res = client.post(
            '/api/admin_set_driver_truck',
            headers={'Authorization': f'Bearer {admin_tok}'},
            json={'driver_id': d1_id, 'truck_id': 15}
        )
        assert re_res.status_code == 200

    # Truck 11 must no longer carry active location for reassigned driver
    fleet_res = client.get('/api/live_fleet_status', headers={'Authorization': f'Bearer {admin_tok}'})
    ft = fleet_res.get_json()['fleet_telemetry']
    assert '11' not in ft

    # Old truck 11 submission from driver 1 must now be rejected
    rej_res = client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {d1_tok}'},
        json={'truck_id': 11, 'status': 'online', 'latitude': 23.03, 'longitude': 72.56}
    )
    assert rej_res.status_code == 403

    # New truck 15 heartbeat succeeds cleanly
    ok_res = client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {d1_tok}'},
        json={'truck_id': 15, 'status': 'online', 'location_available': True, 'latitude': 23.0911, 'longitude': 72.5911}
    )
    assert ok_res.status_code == 200
    ft2 = client.get('/api/live_fleet_status', headers={'Authorization': f'Bearer {admin_tok}'}).get_json()['fleet_telemetry']
    assert abs(ft2['15']['currentLat'] - 23.0911) < 1e-6


def test_8_invalid_coordinates_rejected(client):
    admin_tok, d1_tok, d1_id, _, _ = _tokens()

    hb = client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {d1_tok}'},
        json={'truck_id': 11, 'status': 'online', 'latitude': 999.0, 'longitude': 72.5}
    )
    assert hb.status_code == 200
    assert hb.get_json()['state']['currentLat'] is None

    hb_zero = client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {d1_tok}'},
        json={'truck_id': 11, 'status': 'online', 'latitude': 0.0, 'longitude': 0.0}
    )
    assert hb_zero.status_code == 200
    assert hb_zero.get_json()['state']['currentLat'] is None

    sync = client.post(
        '/api/driver/telemetry_sync',
        headers={'Authorization': f'Bearer {d1_tok}'},
        json={
            'records': [
                {'event_id': str(uuid.uuid4()), 'truck_id': 11, 'latitude': float('nan') if False else 95.0, 'longitude': 72.5},
                {'event_id': str(uuid.uuid4()), 'truck_id': 11, 'latitude': 0.0, 'longitude': 0.0},
                {'event_id': str(uuid.uuid4()), 'truck_id': 11, 'latitude': 23.0, 'longitude': -181.0},
                {'event_id': str(uuid.uuid4()), 'truck_id': 11, 'latitude': 'bad', 'longitude': None},
            ]
        }
    )
    assert sync.status_code == 200
    assert sync.get_json()['synced_count'] == 0
    assert sync.get_json()['rejected_count'] == 4


def test_9_expired_and_invalid_tokens_rejected(client):
    expired_tok = 'invalid.expired.token_xyz'
    assert client.post('/api/driver/heartbeat', headers={'Authorization': f'Bearer {expired_tok}'}, json={'truck_id': 11}).status_code == 401
    assert client.post('/api/driver/telemetry_sync', headers={'Authorization': f'Bearer {expired_tok}'}, json={'records': []}).status_code == 401
    assert client.get('/api/live_fleet_status', headers={'Authorization': f'Bearer {expired_tok}'}).status_code == 401
    assert client.get(f'/api/resolve_token?token={expired_tok}').status_code == 401


def test_10_multiple_drivers_reporting_simultaneously(client):
    admin_tok, d1_tok, d1_id, d2_tok, d2_id = _tokens()
    now_ms = int(time.time() * 1000)

    r1 = client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {d1_tok}'},
        json={'truck_id': 11, 'status': 'online', 'location_available': True, 'latitude': 23.0211, 'longitude': 72.5211, 'capture_time': now_ms}
    )
    r2 = client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {d2_tok}'},
        json={'truck_id': 12, 'status': 'online', 'location_available': True, 'latitude': 23.0522, 'longitude': 72.5822, 'capture_time': now_ms}
    )
    assert r1.status_code == 200 and r2.status_code == 200

    ft = client.get('/api/live_fleet_status', headers={'Authorization': f'Bearer {admin_tok}'}).get_json()['fleet_telemetry']
    assert abs(ft['11']['currentLat'] - 23.0211) < 1e-6
    assert abs(ft['12']['currentLat'] - 23.0522) < 1e-6


def test_11_driver_logout_stops_reporting_and_marks_offline(client):
    admin_tok, d1_tok, d1_id, _, _ = _tokens()
    now_ms = int(time.time() * 1000)

    client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {d1_tok}'},
        json={'truck_id': 11, 'status': 'online', 'location_available': True, 'latitude': 23.031, 'longitude': 72.531, 'capture_time': now_ms}
    )

    logout_res = client.post(
        '/api/driver/heartbeat',
        headers={'Authorization': f'Bearer {d1_tok}'},
        json={'truck_id': 11, 'status': 'offline', 'location_available': False}
    )
    assert logout_res.status_code == 200
    st = logout_res.get_json()['state']
    assert st['status'] == 'offline'
    assert st['currentLat'] is None

    ft = client.get('/api/live_fleet_status', headers={'Authorization': f'Bearer {admin_tok}'}).get_json()['fleet_telemetry']
    assert ft['11']['status'] == 'offline'
    assert ft['11']['currentLat'] is None


def test_12_live_tracking_template_status_and_marker_contracts():
    import os
    tpl_path = os.path.join(os.path.dirname(__file__), '..', 'templates', 'live_tracking.html')
    with open(tpl_path, 'r', encoding='utf-8') as f:
        html = f.read()

    assert 'function evaluateTruckTrackingState(' in html
    assert "state: 'location_unavailable'" in html
    assert "state: 'stale'" in html
    assert "state: 'offline'" in html
    assert 'parseTimestamp(' in html
    assert 'formatRelativeAge(' in html
    assert 'classifyRouteStops(' in html
    assert 'window.liveTruckMarkers = liveTruckMarkers;' in html
    assert 'window.lastKnownMarkers = lastKnownMarkers;' in html
    assert 'id="stat-denom"' in html
    assert 'map-layers-legend' in html
    # getTruckCoords must never fall back to Ahmedabad center defaults
    coords_fn = html.split('function getTruckCoords(')[1].split('function getValidLastKnownCoords(')[0]
    assert '23.0225' not in coords_fn
    assert '72.5714' not in coords_fn


def test_13_timestamp_units_and_future_timestamp_rejected(client):
    admin_tok, d1_tok, d1_id, _, _ = _tokens()
    now_s = int(time.time())
    future_ms = int(time.time() * 1000) + (3600 * 1000)

    # 1. Future timestamp must be rejected in telemetry_sync & never become Live
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        fut_sync = client.post(
            '/api/driver/telemetry_sync',
            headers={'Authorization': f'Bearer {d1_tok}'},
            json={
                'records': [{
                    'event_id': str(uuid.uuid4()),
                    'truck_id': 11,
                    'latitude': 23.0500,
                    'longitude': 72.5500,
                    'capture_time': future_ms,
                }]
            }
        )
        assert fut_sync.status_code == 200
        assert fut_sync.get_json()['synced_count'] == 0
        assert fut_sync.get_json()['rejected_count'] == 1

        # Future capture_time in heartbeat must not be accepted as fresh coordinates
        fut_hb = client.post(
            '/api/driver/heartbeat',
            headers={'Authorization': f'Bearer {d1_tok}'},
            json={
                'truck_id': 11,
                'status': 'online',
                'latitude': 23.0500,
                'longitude': 72.5500,
                'capture_time': future_ms,
            }
        )
        assert fut_hb.status_code == 200
        hb_st = fut_hb.get_json()['state']
        assert hb_st['location_available'] is False
        assert hb_st['currentLat'] is None

        # 2. 10-digit Unix seconds timestamp must normalize cleanly to epoch milliseconds
        sec_sync = client.post(
            '/api/driver/telemetry_sync',
            headers={'Authorization': f'Bearer {d1_tok}'},
            json={
                'records': [{
                    'event_id': str(uuid.uuid4()),
                    'truck_id': 11,
                    'latitude': 23.0512,
                    'longitude': 72.5512,
                    'accuracy': 45.0,
                    'speed': 12.0,
                    'capture_time': now_s,
                }]
            }
        )
        assert sec_sync.status_code == 200
        assert sec_sync.get_json()['synced_count'] == 1

    ft = client.get('/api/live_fleet_status', headers={'Authorization': f'Bearer {admin_tok}'}).get_json()['fleet_telemetry']['11']
    assert ft['gpsTimestamp'] >= 1_000_000_000_000
    assert ft['trackingState'] == 'weak'  # accuracy 45m > 30m threshold
    assert ft['hasFreshGps'] is True
    assert abs(ft['currentLat'] - 23.0512) < 1e-6


def test_14_five_minute_stale_vs_23_hour_offline_and_offline_old_record(client):
    admin_tok, d1_tok, d1_id, d2_tok, d2_id = _tokens()
    now_ms = int(time.time() * 1000)
    five_min_ago = now_ms - (5 * 60 * 1000)
    twenty_three_h_ago = now_ms - (23 * 3600 * 1000)

    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        # Truck 11: 5-minute-old GPS update -> STALE (no live currentLat, preserves lastKnownLat, no live speed)
        r1 = client.post(
            '/api/driver/telemetry_sync',
            headers={'Authorization': f'Bearer {d1_tok}'},
            json={
                'records': [{
                    'event_id': str(uuid.uuid4()),
                    'truck_id': 11,
                    'latitude': 23.0401,
                    'longitude': 72.5401,
                    'speed': 0.0,
                    'capture_time': five_min_ago,
                }]
            }
        )
        assert r1.status_code == 200 and r1.get_json()['synced_count'] == 1

        # Truck 12: 23-hour-old GPS update -> OFFLINE (never online or live, speed is None)
        r2 = client.post(
            '/api/driver/telemetry_sync',
            headers={'Authorization': f'Bearer {d2_tok}'},
            json={
                'records': [{
                    'event_id': str(uuid.uuid4()),
                    'truck_id': 12,
                    'latitude': 23.0701,
                    'longitude': 72.5701,
                    'speed': 0.0,
                    'capture_time': twenty_three_h_ago,
                }]
            }
        )
        assert r2.status_code == 200 and r2.get_json()['synced_count'] == 1

    ft = client.get('/api/live_fleet_status', headers={'Authorization': f'Bearer {admin_tok}'}).get_json()['fleet_telemetry']
    t11 = ft['11']
    assert t11['trackingState'] == 'stale'
    assert t11['status'] == 'stale'
    assert t11['isOnline'] is False
    assert t11['hasFreshGps'] is False
    assert t11['currentLat'] is None
    assert t11['speed'] is None
    assert abs(t11['lastKnownLat'] - 23.0401) < 1e-6

    t12 = ft['12']
    assert t12['trackingState'] == 'offline'
    assert t12['status'] == 'offline'
    assert t12['isOnline'] is False
    assert t12['hasFreshGps'] is False
    assert t12['currentLat'] is None
    assert t12['speed'] is None

    # Explicit offline heartbeat when an old 5-minute record exists must keep truck offline
    with patch('waste_route_optimizer.get_firebase_token', return_value=None):
        off_hb = client.post(
            '/api/driver/heartbeat',
            headers={'Authorization': f'Bearer {d1_tok}'},
            json={'truck_id': 11, 'status': 'offline', 'location_available': False}
        )
        assert off_hb.status_code == 200
        assert off_hb.get_json()['state']['trackingState'] == 'offline'
        assert off_hb.get_json()['state']['currentLat'] is None
