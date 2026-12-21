import json
import os
import socket
from unittest.mock import patch

import pytest
import requests

import waste_route_optimizer as wro
from waste_route_optimizer import (
    DEFAULT_PRODUCTION_FIREBASE_RTDB_URL,
    Customer,
    DriverRouteAssignment,
    SavedTemplate,
    Truck,
    User,
    app,
    db,
    get_firebase_rtdb_url,
)


def test_rtdb_url_resolver_emulator_production_and_validation():
    # Default / missing config -> production default
    assert get_firebase_rtdb_url(env={}) == DEFAULT_PRODUCTION_FIREBASE_RTDB_URL

    # Explicit valid FIREBASE_RTDB_URL
    assert (
        get_firebase_rtdb_url(env={'FIREBASE_RTDB_URL': 'https://custom-rtdb.firebaseio.com/'})
        == 'https://custom-rtdb.firebaseio.com'
    )
    assert (
        get_firebase_rtdb_url(env={'FIREBASE_RTDB_URL': 'http://127.0.0.1:9000'})
        == 'http://127.0.0.1:9000'
    )

    # Explicit local emulator overrides FIREBASE_RTDB_URL and production default
    assert (
        get_firebase_rtdb_url(
            env={
                'FIREBASE_DATABASE_EMULATOR_HOST': '127.0.0.1:9000',
                'FIREBASE_RTDB_URL': DEFAULT_PRODUCTION_FIREBASE_RTDB_URL,
            }
        )
        == 'http://127.0.0.1:9000'
    )
    assert (
        get_firebase_rtdb_url(env={'FIREBASE_DATABASE_EMULATOR_HOST': 'localhost:9000'})
        == 'http://localhost:9000'
    )
    assert (
        get_firebase_rtdb_url(env={'FIREBASE_DATABASE_EMULATOR_HOST': 'http://127.0.0.1:9000'})
        == 'http://127.0.0.1:9000'
    )

    # Reject non-loopback or malformed emulator hosts
    for bad_emu in (
        'evil.com:9000',
        '192.168.1.50:9000',
        'wasteroutelive-default-rtdb.firebaseio.com:443',
        '127.0.0.1',
        'https://127.0.0.1:9000',
        '127.0.0.1:9000/path',
    ):
        with pytest.raises(ValueError):
            get_firebase_rtdb_url(env={'FIREBASE_DATABASE_EMULATOR_HOST': bad_emu})

    # Reject invalid FIREBASE_RTDB_URL (never falls back to production)
    for bad_url in (
        'not-a-url',
        'http://remote.example.com',
        'ftp://wasteroutelive-default-rtdb.firebaseio.com',
        'https://user:pass@evil.com',
        'https://wasteroutelive-default-rtdb.firebaseio.com?foo=bar',
    ):
        with pytest.raises(ValueError):
            get_firebase_rtdb_url(env={'FIREBASE_RTDB_URL': bad_url})


def test_emulator_unavailable_never_falls_back_to_production(monkeypatch):
    # Pick an unused local port where nothing is listening
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        unused_port = s.getsockname()[1]

    monkeypatch.setenv('FIREBASE_DATABASE_EMULATOR_HOST', f'127.0.0.1:{unused_port}')
    app.config['TESTING'] = True
    prev_sync = app.config.get('ENABLE_RTDB_SYNC_IN_TESTS')
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = True

    seen_urls = []
    orig_patch = requests.patch

    def _spy_patch(url, *args, **kwargs):
        seen_urls.append(url)
        assert 'firebaseio.com' not in url
        assert f'127.0.0.1:{unused_port}' in url
        return orig_patch(url, *args, **kwargs)

    try:
        with patch('waste_route_optimizer.requests.patch', side_effect=_spy_patch):
            # Must fail safely (catch ConnectionError internally) without falling back to production
            wro._clear_firebase_truck_stale_gps(1, id_token='owner')
            wro._clear_firebase_driver_stale_gps(101, id_token='owner')
        assert len(seen_urls) == 2
    finally:
        app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = prev_sync


EMULATOR_HOST = os.environ.get('FIREBASE_DATABASE_EMULATOR_HOST', '').strip()


@pytest.mark.skipif(not EMULATOR_HOST, reason='Requires active local Firebase RTDB Emulator')
def test_app_integration_with_live_local_firebase_emulator(monkeypatch):
    assert EMULATOR_HOST.startswith('127.0.0.1:') or EMULATOR_HOST.startswith('localhost:')
    emu_base = get_firebase_rtdb_url()
    assert emu_base.startswith('http://127.0.0.1:') or emu_base.startswith('http://localhost:')

    # Block any accidental non-local HTTP request to firebaseio.com
    orig_request = requests.Session.request

    def _guarded_request(self, method, url, *args, **kwargs):
        if 'firebaseio.com' in str(url):
            raise AssertionError(f'Blocked production Firebase request: {url}')
        return orig_request(self, method, url, *args, **kwargs)

    monkeypatch.setattr(requests.Session, 'request', _guarded_request)
    monkeypatch.setattr(wro, 'get_firebase_token', lambda: 'owner')

    app.config['TESTING'] = True
    prev_sync = app.config.get('ENABLE_RTDB_SYNC_IN_TESTS')
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = True

    try:
        # Reset emulator state
        requests.delete(f'{emu_base}/.json?access_token=owner', timeout=10)

        with app.app_context():
            db.create_all()
            DriverRouteAssignment.query.delete()
            Customer.query.delete()
            SavedTemplate.query.delete()
            User.query.filter(User.username.in_(['emu_adm', 'emu_drv'])).delete(synchronize_session=False)
            Truck.query.filter(Truck.id == 1).delete(synchronize_session=False)
            db.session.commit()

            adm = User(username='emu_adm', name='Emu Admin', role='ADMIN', is_active=True, is_superadmin=True)
            adm.set_password('EmuAdm!1')
            t1 = Truck(id=1, name='Truck 1', is_active=True)
            drv = User(username='emu_drv', name='Emu Driver', role='DRIVER', truck_id=1, is_active=True)
            drv.set_password('EmuDrv!1')
            db.session.add_all([adm, t1, drv])
            db.session.commit()

            snap = SavedTemplate(
                name='Emu Route',
                is_assigned_instance=True,
                customers_json=json.dumps([{'id': 501, 'name': 'Emu Stop', 'address': '1 Rd', 'lat': 23.01, 'lng': 72.51, 'truck_id': 1, 'stop_number': 1}]),
            )
            db.session.add(snap)
            db.session.commit()

            da = DriverRouteAssignment(driver_id=drv.id, truck_id=1, day_label='Monday', snapshot_template_id=snap.id, route_name='Emu Route', status='IN_PROGRESS', is_active_session=True, route_session_id='emu_s1')
            c1 = Customer(id=501, name='Emu Stop', address='1 Rd', lat=23.01, lng=72.51, truck_id=1, stop_number=1, status='PENDING')
            db.session.add_all([da, c1])
            db.session.commit()

            drv_tok = wro.generate_auth_token(drv)
            drv_id = drv.id

        # 1. GPS & stale-GPS clear writes directly to local emulator
        wro._clear_firebase_truck_stale_gps(1, id_token='owner')
        wro._clear_firebase_driver_stale_gps(drv_id, id_token='owner')
        r_trk = requests.get(f'{emu_base}/trucks/1.json?access_token=owner', timeout=10)
        assert r_trk.status_code == 200 and r_trk.json().get('status') == 'offline'
        r_dl = requests.get(f'{emu_base}/driver_locations/{drv_id}.json?access_token=owner', timeout=10)
        assert r_dl.status_code == 200 and r_dl.json().get('status') == 'offline'

        # 2. Stop status synchronization writes directly to local emulator
        client = app.test_client()
        r_stop = client.post(
            '/api/mark_stop_status',
            headers={'Authorization': f'Bearer {drv_tok}'},
            json={'truck_id': 1, 'stop_id': 501, 'status': 'COMPLETED'},
        )
        assert r_stop.status_code == 200
        r_fb_stop = requests.get(f'{emu_base}/routes/route_1/stops/501/status.json?access_token=owner', timeout=10)
        assert r_fb_stop.status_code == 200 and r_fb_stop.json() == 'COMPLETED'

        # 3. Route assignment sync writes directly to local emulator
        r_adm_assign = requests.put(f'{emu_base}/driver_assignments/{drv_id}.json?access_token=owner', json=1, timeout=10)
        assert r_adm_assign.status_code == 200
        assert requests.get(f'{emu_base}/driver_assignments/{drv_id}.json?access_token=owner', timeout=10).json() == 1
    finally:
        app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = prev_sync
        requests.delete(f'{emu_base}/.json?access_token=owner', timeout=10)
        with app.app_context():
            DriverRouteAssignment.query.delete()
            Customer.query.delete()
            SavedTemplate.query.delete()
            User.query.filter(User.username.in_(['emu_adm', 'emu_drv'])).delete(synchronize_session=False)
            Truck.query.filter(Truck.id == 1).delete(synchronize_session=False)
            db.session.commit()
