import base64
import concurrent.futures
import json
import os
import time

import pytest
import requests


EMULATOR_HOST = os.environ.get('FIREBASE_DATABASE_EMULATOR_HOST', '').strip()
NS = 'wasteroutelive-default-rtdb'

pytestmark = pytest.mark.skipif(
    not EMULATOR_HOST,
    reason='FIREBASE_DATABASE_EMULATOR_HOST not set; run via firebase emulators:exec',
)


def _b64url(data: dict) -> str:
    raw = json.dumps(data, separators=(',', ':')).encode('utf-8')
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _emu_jwt(uid: str, role=None, driver_id=None) -> str:
    now = int(time.time())
    header = {'alg': 'none', 'typ': 'JWT'}
    payload = {
        'iss': 'https://securetoken.google.com/wasteroutelive',
        'aud': 'wasteroutelive',
        'sub': uid,
        'user_id': uid,
        'uid': uid,
        'auth_time': now,
        'iat': now,
        'exp': now + 3600,
    }
    if role is not None:
        payload['role'] = role
    if driver_id is not None:
        payload['driver_id'] = driver_id
    return f'{_b64url(header)}.{_b64url(payload)}.'


def _url(path: str, auth: str = None) -> str:
    assert EMULATOR_HOST.startswith('127.0.0.1:') or EMULATOR_HOST.startswith('localhost:'), (
        f'Refusing non-local emulator host: {EMULATOR_HOST}'
    )
    base = f'http://{EMULATOR_HOST}/{path.lstrip("/")}.json?ns={NS}'
    if auth is not None:
        base += f'&auth={auth}'
    return base


@pytest.fixture
def fb_emu_seed():
    # Seed isolated emulator data using emulator owner bypass
    seed_data = {
        'driver_assignments': {'101': 1, '102': 2},
        'trucks': {
            '1': {'status': 'online', 'currentLat': 23.01, 'currentLng': 72.51},
            '2': {'status': 'online', 'currentLat': 23.02, 'currentLng': 72.52},
        },
        'driver_locations': {
            '101': {'status': 'online', 'currentLat': 23.01, 'currentLng': 72.51},
            '102': {'status': 'online', 'currentLat': 23.02, 'currentLng': 72.52},
        },
        'routes': {
            'route_1': {
                'stops': {
                    '101': {'name': 'Emu Cust 1', 'status': 'PENDING'},
                    '102': {'name': 'Emu Cust 2', 'status': 'COMPLETED'},
                }
            },
            'route_2': {
                'stops': {
                    '201': {'name': 'Emu Cust 3', 'status': 'PENDING'},
                }
            },
        },
        'system_status': {'healthy': True},
        'settings': {'company': 'Test'},
    }
    r = requests.put(_url(''), headers={'Authorization': 'Bearer owner'}, json=seed_data, timeout=10)
    assert r.status_code == 200
    yield {
        'admin': _emu_jwt('admin_1', role='ADMIN'),
        'drv1': _emu_jwt('drv_101', role='DRIVER', driver_id='101'),
        'drv2': _emu_jwt('drv_102', role='DRIVER', driver_id='102'),
        'unassigned': _emu_jwt('drv_999', role='DRIVER', driver_id='999'),
        'revoked': _emu_jwt('drv_rev', role=None, driver_id='101'),
    }
    requests.delete(_url(''), headers={'Authorization': 'Bearer owner'}, timeout=10)


def test_fb_01_unauthenticated_reads_and_writes_denied(fb_emu_seed):
    assert requests.get(_url('')).status_code == 401
    assert requests.get(_url('trucks/1')).status_code == 401
    assert requests.get(_url('routes/route_1')).status_code == 401
    assert requests.put(_url('trucks/1/currentLat'), json=23.99).status_code == 401
    assert requests.put(_url('driver_assignments/101'), json=2).status_code == 401


def test_fb_02_03_04_driver_own_vs_other_gps_and_route_isolation(fb_emu_seed):
    d1 = fb_emu_seed['drv1']
    # Own GPS read/write allowed
    assert requests.get(_url('trucks/1', d1)).status_code == 200
    assert requests.get(_url('driver_locations/101', d1)).status_code == 200
    assert requests.put(_url('trucks/1/currentLat', d1), json=23.05).status_code == 200
    assert requests.put(_url('driver_locations/101/currentLat', d1), json=23.05).status_code == 200

    # Another driver's GPS & route denied
    assert requests.get(_url('trucks/2', d1)).status_code == 401
    assert requests.get(_url('driver_locations/102', d1)).status_code == 401
    assert requests.put(_url('trucks/2/currentLat', d1), json=23.99).status_code == 401
    assert requests.put(_url('driver_locations/102/currentLat', d1), json=23.99).status_code == 401
    assert requests.get(_url('routes/route_2', d1)).status_code == 401
    assert requests.put(_url('routes/route_2/stops/201/status', d1), json='COMPLETED').status_code == 401


def test_fb_05_06_07_08_09_10_validation_rbac_and_paths(fb_emu_seed):
    d1 = fb_emu_seed['drv1']
    adm = fb_emu_seed['admin']
    unassigned = fb_emu_seed['unassigned']
    revoked = fb_emu_seed['revoked']

    # Unauthorized route/assignment/customer modifications by Driver 1
    assert requests.put(_url('driver_assignments/101', d1), json=2).status_code == 401
    assert requests.put(_url('routes/route_1/stops/101/name', d1), json='Hacked').status_code == 401
    assert requests.put(_url('routes/route_1/stops/101/status', d1), json='HACKED').status_code == 401

    # Admin full access
    assert requests.get(_url('driver_assignments', adm)).status_code == 200
    assert requests.get(_url('system_status', adm)).status_code == 200
    assert requests.put(_url('settings/testFlag', adm), json=True).status_code == 200

    # Unassigned / revoked / disabled accounts denied
    assert requests.get(_url('trucks/1', unassigned)).status_code == 401
    assert requests.put(_url('trucks/1/currentLat', unassigned), json=23.1).status_code == 401
    assert requests.get(_url('trucks/1', revoked)).status_code == 401
    assert requests.get(_url('routes/route_1', revoked)).status_code == 401

    # Unexpected paths & $other validation
    assert requests.get(_url('system_status', d1)).status_code == 401
    assert requests.get(_url('settings', d1)).status_code == 401
    assert requests.put(_url('arbitrary_node', d1), json={'x': 1}).status_code == 401
    assert requests.put(
        _url('trucks/1/messages/m1', d1),
        json={'sender': 'driver', 'text': 'hi', 'timestamp': 12345, 'extra': 'bad'},
    ).status_code == 401

    # Malformed / oversized / spoofed payloads
    assert requests.put(_url('trucks/1/currentLat', d1), json=999.0).status_code == 401
    assert requests.put(_url('trucks/1/speed', d1), json=9999).status_code == 401
    assert requests.put(_url('trucks/1/status', d1), json='hacked').status_code == 401
    assert requests.put(
        _url('trucks/1/messages/m2', d1),
        json={'sender': 'admin', 'text': 'spoof', 'timestamp': 12345},
    ).status_code == 401
    assert requests.put(
        _url('trucks/1/messages/m3', d1),
        json={'sender': 'driver', 'text': 'x' * 1001, 'timestamp': 12345},
    ).status_code == 401


def test_fb_11_12_13_14_logout_cleanup_completed_stop_and_concurrency(fb_emu_seed):
    d1 = fb_emu_seed['drv1']
    d2 = fb_emu_seed['drv2']
    adm = fb_emu_seed['admin']

    # 13. Completed-stop immutability in Firebase RTDB rules
    # Driver changes PENDING (stop 101) -> SKIPPED -> PENDING -> COMPLETED: allowed
    assert requests.put(_url('routes/route_1/stops/101/status', d1), json='SKIPPED').status_code == 200
    assert requests.put(_url('routes/route_1/stops/101/status', d1), json='PENDING').status_code == 200
    assert requests.put(_url('routes/route_1/stops/101/status', d1), json='COMPLETED').status_code == 200

    # Driver cannot revert COMPLETED stop (101 or 102) to PENDING, SKIPPED, or CANCELLED, nor delete it
    assert requests.put(_url('routes/route_1/stops/102/status', d1), json='PENDING').status_code == 401
    assert requests.put(_url('routes/route_1/stops/102/status', d1), json='SKIPPED').status_code == 401
    assert requests.put(_url('routes/route_1/stops/102/status', d1), json='CANCELLED').status_code == 401
    assert requests.delete(_url('routes/route_1/stops/102', d1)).status_code == 401
    assert requests.delete(_url('routes/route_1/stops/102/status', d1)).status_code == 401

    # Another driver cannot modify Driver 1's completed stop
    assert requests.put(_url('routes/route_1/stops/102/status', d2), json='PENDING').status_code == 401

    # Unauthenticated write to completed stop denied
    assert requests.put(_url('routes/route_1/stops/102/status'), json='PENDING').status_code == 401

    # Admin retains legitimate administrative override
    assert requests.put(_url('routes/route_1/stops/102/status', adm), json='PENDING').status_code == 200
    assert requests.put(_url('routes/route_1/stops/102/status', adm), json='COMPLETED').status_code == 200

    # Concurrent stop updates cannot revert a COMPLETED stop
    def _try_revert():
        return requests.put(_url('routes/route_1/stops/102/status', d1), json='PENDING').status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        results = [f.result() for f in [ex.submit(_try_revert) for _ in range(4)]]
    assert all(code == 401 for code in results)
    assert requests.get(_url('routes/route_1/stops/102/status', adm)).json() == 'COMPLETED'

    # 14. Concurrent updates isolated per driver
    def _write_d1():
        return requests.put(_url('trucks/1/currentLat', d1), json=23.11).status_code

    def _write_d2():
        return requests.put(_url('trucks/2/currentLat', d2), json=23.22).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f1, f2 = ex.submit(_write_d1), ex.submit(_write_d2)
        assert f1.result() == 200
        assert f2.result() == 200

    # 11 & 12. Route completion / logout cleanup: remove assignment -> driver immediately blocked
    assert requests.put(_url('driver_locations/101/status', d1), json='offline').status_code == 200
    assert requests.put(_url('driver_locations/101/routeCompleted', d1), json=True).status_code == 200
    assert requests.delete(_url('driver_assignments/101', adm)).status_code == 200
    assert requests.put(_url('trucks/1/status', d1), json='online').status_code == 401
    assert requests.put(_url('trucks/1/currentLat', d1), json=23.33).status_code == 401
