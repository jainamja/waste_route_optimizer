import json
import os
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from werkzeug.serving import make_server

from waste_route_optimizer import (
    Customer,
    DriverLiveState,
    SavedTemplate,
    User,
    app,
    db,
    generate_auth_token,
    get_or_compute_route_geometry,
    sync_firebase_to_sql,
    upsert_driver_live_state,
)


def _create_leaflet_mock_js():
    """Minimal Leaflet + MarkerCluster mock that tracks every layer add/remove and icon update."""
    return """
    (function() {
      window._leafletMetrics = {
        markerCreates: 0,
        markerClasses: [],
        divIconCreates: 0,
        setIconCalls: 0,
        polylineCreates: 0,
        geoJsonCreates: 0,
        layerAdds: 0,
        layerRemoves: 0,
        flyToCalls: 0,
        fitBoundsCalls: 0
      };
      function makeLayer(kind, data) {
        const layer = {
          _kind: kind,
          _data: data || {},
          _handlers: {},
          _popup: null,
          _latlng: data && data.latlng ? data.latlng : [23.02, 72.57],
          _animFrameId: null,
          _currentBearing: 0,
          _currentTargetLatLng: null,
          addTo: function(m) { if (m && m.addLayer) m.addLayer(this); return this; },
          on: function(ev, fn) { this._handlers[ev] = this._handlers[ev] || []; this._handlers[ev].push(fn); return this; },
          off: function(ev, fn) { if (ev && this._handlers[ev]) this._handlers[ev] = this._handlers[ev].filter(f => f !== fn); return this; },
          bindPopup: function(html) {
            this._popup = {
              _html: html,
              _open: false,
              getContent: () => this._popup._html,
              setContent: (h) => { this._popup._html = h; }
            };
            return this;
          },
          getPopup: function() { return this._popup; },
          openPopup: function() { if (this._popup) this._popup._open = true; return this; },
          isPopupOpen: function() { return Boolean(this._popup && this._popup._open); },
          setLatLng: function(ll) { this._latlng = ll; return this; },
          getLatLng: function() { return { lat: this._latlng[0], lng: this._latlng[1] }; },
          setIcon: function(ic) { window._leafletMetrics.setIconCalls++; this._icon = ic; return this; },
          setStyle: function() { return this; },
          getElement: function() { return null; },
          getBounds: function() { return { isValid: () => true }; },
          bringToFront: function() { return this; }
        };
        return layer;
      }
      window.L = {
        latLngBounds: function(pts) {
          const list = Array.isArray(pts) ? pts.slice() : [];
          return {
            _pts: list,
            extend: function(pt) { if (pt) list.push(pt); return this; },
            pad: function() { return this; },
            isValid: function() { return list.length > 0; }
          };
        },
        DomEvent: {
          stopPropagation: function() {},
          disableClickPropagation: function() {},
          disableScrollPropagation: function() {}
        },
        DomUtil: {
          create: function(tag, cls, container) {
            const el = document.createElement(tag || 'div');
            if (cls) el.className = cls;
            if (container && container.appendChild) container.appendChild(el);
            return el;
          }
        },
        Control: {
          extend: function(proto) {
            function Ctor() {}
            Ctor.prototype = proto || {};
            Ctor.prototype.addTo = function(m) {
              if (this.onAdd) {
                const el = this.onAdd(m);
                const mc = document.getElementById('map');
                if (el && mc && !el.parentNode) mc.appendChild(el);
              }
              return this;
            };
            return Ctor;
          }
        },
        control: { zoom: function() { return { addTo: function() { return this; } }; } },
        tileLayer: function() { return { addTo: function() { return this; } }; },
        divIcon: function(opts) {
          window._leafletMetrics.divIconCreates++;
          return Object.assign({}, opts || {});
        },
        marker: function(ll, opts) {
          window._leafletMetrics.markerCreates++;
          window._leafletMetrics.markerClasses.push((opts && opts.icon && opts.icon.className) || 'unknown');
          return makeLayer('marker', { latlng: ll, icon: opts && opts.icon });
        },
        polyline: function(pts, opts) {
          window._leafletMetrics.polylineCreates++;
          return makeLayer('polyline', { pts: pts, opts: opts });
        },
        geoJSON: function(geo, opts) {
          window._leafletMetrics.geoJsonCreates++;
          return makeLayer('geoJSON', { geo: geo, opts: opts });
        },
        markerClusterGroup: function() {
          const clusterLayer = {
            _kind: 'cluster',
            _children: new Set(),
            addLayer: function(m) { this._children.add(m); return this; },
            removeLayer: function(m) { this._children.delete(m); return this; },
            clearLayers: function() { this._children.clear(); return this; },
            getChildCount: function() { return this._children.size; }
          };
          return clusterLayer;
        },
        map: function() {
          const layers = new Set();
          const mapObj = {
            _layersSet: layers,
            setView: function() { return this; },
            getZoom: function() { return 14; },
            getCenter: function() { return { lat: 23.0225, lng: 72.5714 }; },
            addLayer: function(l) {
              if (l && !layers.has(l)) {
                layers.add(l);
                window._leafletMetrics.layerAdds++;
              }
              return this;
            },
            removeLayer: function(l) {
              if (l && layers.has(l)) {
                layers.delete(l);
                window._leafletMetrics.layerRemoves++;
              }
              return this;
            },
            hasLayer: function(l) { return Boolean(l && layers.has(l)); },
            on: function() { return this; },
            flyTo: function() { window._leafletMetrics.flyToCalls++; return this; },
            fitBounds: function() { window._leafletMetrics.fitBoundsCalls++; return this; },
            flyToBounds: function() { window._leafletMetrics.fitBoundsCalls++; return this; },
            invalidateSize: function() { return this; },
            remove: function() { layers.clear(); }
          };
          return mapObj;
        }
      };
    })();
    """


def _create_firebase_mock_js(initial_rtdb_json, store_key=None):
    """Stateful RTDB + Firebase Auth compat mock supporting value listeners, dot-path update(), and optional sessionStorage persistence across reloads."""
    persist_init = f"""
      const storeKey = {json.dumps(store_key)};
      let loadedStore = null;
      if (storeKey) {{
        try {{
          const raw = sessionStorage.getItem(storeKey);
          if (raw) loadedStore = JSON.parse(raw);
        }} catch(e) {{}}
      }}
      window._fbStore = loadedStore || JSON.parse(JSON.stringify(initialData));
      function persistStore() {{
        if (!storeKey) return;
        try {{ sessionStorage.setItem(storeKey, JSON.stringify(window._fbStore)); }} catch(e) {{}}
      }}
    """
    return f"""
    (function() {{
      const initialData = {initial_rtdb_json};
      {persist_init}
      window._fbListeners = {{}};
      window._fbConnected = true;
      window._fbOfflineQueue = [];
      window._fbAuthStateCbs = [];
      window._fbCurrentUser = null;

      function normalizePath(p) {{
        return (p || '').replace(/^\\/+|\\/+$/g, '');
      }}
      function cloneVal(v) {{
        return v === undefined ? null : JSON.parse(JSON.stringify(v));
      }}
      function getPath(p) {{
        const np = normalizePath(p);
        if (!np) return cloneVal(window._fbStore);
        let cur = window._fbStore;
        for (const seg of np.split('/')) {{
          if (!cur || typeof cur !== 'object') return null;
          cur = cur[seg];
        }}
        return cloneVal(cur);
      }}
      function setSubPath(root, relPath, val) {{
        const parts = normalizePath(relPath).split('/').filter(Boolean);
        let cur = root;
        for (let i = 0; i < parts.length - 1; i++) {{
          if (!cur[parts[i]] || typeof cur[parts[i]] !== 'object') cur[parts[i]] = {{}};
          cur = cur[parts[i]];
        }}
        if (parts.length > 0) {{
          if (val === null) delete cur[parts[parts.length - 1]];
          else cur[parts[parts.length - 1]] = cloneVal(val);
        }}
      }}
      function notifyPathAndParents(changedPath) {{
        const np = normalizePath(changedPath);
        Object.keys(window._fbListeners).forEach(lPath => {{
          if (np === lPath || np.startsWith(lPath + '/') || lPath.startsWith(np + '/') || lPath === '') {{
            const val = getPath(lPath);
            (window._fbListeners[lPath] || []).forEach(entry => {{
              if (entry.ev === 'value') {{
                try {{ entry.cb({{ val: () => cloneVal(val) }}); }} catch(e) {{ console.error(e); }}
              }}
            }});
          }}
        }});
      }}
      window._setFbConnected = function(conn) {{
        window._fbConnected = Boolean(conn);
        notifyPathAndParents('.info/connected');
        if (conn && window._fbOfflineQueue.length > 0) {{
          const q = window._fbOfflineQueue.splice(0, window._fbOfflineQueue.length);
          q.forEach(item => applyUpdate(item.basePath, item.updates));
        }}
      }};
      function applyUpdate(basePath, updates) {{
        const np = normalizePath(basePath);
        let baseObj = window._fbStore;
        if (np) {{
          for (const seg of np.split('/')) {{
            if (!baseObj[seg] || typeof baseObj[seg] !== 'object') baseObj[seg] = {{}};
            baseObj = baseObj[seg];
          }}
        }}
        Object.keys(updates || {{}}).forEach(k => {{
          setSubPath(baseObj, k, updates[k]);
        }});
        persistStore();
        notifyPathAndParents(np);
      }}
      window._applyFbUpdate = applyUpdate;
      window._triggerFbPath = function(p, val) {{
        if (val === undefined) {{ notifyPathAndParents(p); return; }}
        setSubPath(window._fbStore, p, val);
        persistStore();
        notifyPathAndParents(p);
      }};

      window.firebase = {{
        initializeApp: function() {{}},
        auth: function() {{
          return {{
            get currentUser() {{ return window._fbCurrentUser; }},
            onAuthStateChanged: function(cb) {{
              window._fbAuthStateCbs.push(cb);
              if (window._fbCurrentUser) setTimeout(() => cb(window._fbCurrentUser), 5);
              return () => {{}};
            }},
            onIdTokenChanged: function(cb) {{
              window._fbAuthStateCbs.push(cb);
              return () => {{}};
            }},
            signInWithCustomToken: async function(tok) {{
              const payload = JSON.parse(atob(tok.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')));
              window._fbCurrentUser = {{
                uid: payload.uid || 'test_uid',
                getIdToken: async () => 'mock_id_token',
                getIdTokenResult: async () => ({{ claims: payload.claims || payload }})
              }};
              window._fbAuthStateCbs.forEach(cb => cb(window._fbCurrentUser));
              return {{ user: window._fbCurrentUser }};
            }}
          }};
        }},
        database: Object.assign(function() {{
          return {{
            goOnline: function() {{}},
            ref: function(path) {{
              const p = normalizePath(path);
              return {{
                on: function(ev, cb) {{
                  window._fbListeners[p] = window._fbListeners[p] || [];
                  const entry = {{ ev, cb }};
                  window._fbListeners[p].push(entry);
                  if (ev === 'value') {{
                    const val = p === '.info/connected' ? window._fbConnected : getPath(p);
                    setTimeout(() => cb({{ val: () => cloneVal(val) }}), 5);
                  }}
                  return cb;
                }},
                off: function(ev, cb) {{
                  if (!window._fbListeners[p]) return;
                  if (cb) window._fbListeners[p] = window._fbListeners[p].filter(x => x.cb !== cb);
                  else delete window._fbListeners[p];
                }},
                once: async function() {{
                  const val = p === '.info/connected' ? window._fbConnected : getPath(p);
                  return {{ val: () => cloneVal(val) }};
                }},
                update: async function(updates) {{
                  if (!window._fbConnected) {{
                    window._fbOfflineQueue.push({{ basePath: p, updates: cloneVal(updates) }});
                    // Firebase client SDK fires local latency-compensated snapshot immediately
                    applyUpdate(p, updates);
                    return Promise.resolve();
                  }}
                  applyUpdate(p, updates);
                  return Promise.resolve();
                }},
                set: async function(val) {{
                  setSubPath(window._fbStore, p, val);
                  notifyPathAndParents(p);
                  return Promise.resolve();
                }},
                child: function() {{
                  return {{
                    set: async () => {{}},
                    onDisconnect: function() {{ return {{ set: async () => {{}}, cancel: async () => {{}} }}; }}
                  }};
                }},
                onDisconnect: function() {{ return {{ set: async () => {{}}, cancel: async () => {{}} }}; }}
              }};
            }}
          }};
        }}, {{ ServerValue: {{ TIMESTAMP: Date.now() }} }})
      }};
    }})();
    """


@pytest.fixture
def route_persist_env():
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = False
    created = {}

    with app.app_context():
        db.create_all()
        adm = User.query.filter_by(username='persist_adm').first()
        if not adm:
            adm = User(
                username='persist_adm',
                role='ADMIN',
                name='Persist Admin',
                is_active=True,
                is_superadmin=True,
            )
            adm.set_password('PersistAdm@2026!')
            db.session.add(adm)

        drv1 = User.query.filter_by(username='persist_drv1').first()
        if not drv1:
            drv1 = User(
                username='persist_drv1',
                role='DRIVER',
                name='Persist Driver 1',
                truck_id=31,
                is_active=True,
            )
            drv1.set_password('Driver1@2026!')
            db.session.add(drv1)

        drv2 = User.query.filter_by(username='persist_drv2').first()
        if not drv2:
            drv2 = User(
                username='persist_drv2',
                role='DRIVER',
                name='Persist Driver 2',
                truck_id=32,
                is_active=True,
            )
            drv2.set_password('Driver2@2026!')
            db.session.add(drv2)

        db.session.flush()

        tpl1 = SavedTemplate(
            name='PersistRoute31',
            metadata_json=json.dumps({}),
            customers_json=json.dumps([]),
            is_assigned_instance=True,
        )
        tpl2 = SavedTemplate(
            name='PersistRoute32',
            metadata_json=json.dumps({}),
            customers_json=json.dumps([]),
            is_assigned_instance=True,
        )
        db.session.add_all([tpl1, tpl2])
        db.session.flush()
        drv1.assigned_template_id = tpl1.id
        drv1.truck_id = 31
        drv2.assigned_template_id = tpl2.id
        drv2.truck_id = 32

        Customer.query.filter(Customer.truck_id.in_([31, 32])).delete(synchronize_session=False)
        DriverLiveState.query.filter(DriverLiveState.truck_id.in_([31, 32])).delete(synchronize_session=False)

        # Truck 31: 75 stops + End Location / Depot (-3100)
        stops_31 = []
        for i in range(1, 76):
            conf = 'CANCELLED' if i == 5 else 'CONFIRMED'
            c = Customer(
                id=31000 + i,
                name=f'Cust 31-{i}',
                truck_id=31,
                stop_number=i,
                lat=round(23.0200 + i * 0.0008, 6),
                lng=round(72.5500 + (i % 7) * 0.0012, 6),
                address=f'{i} Persist St',
                phone=f'980000{i:04d}',
                confirmation=conf,
                deliver_bag=False,
                status='PENDING',
                customer_status='ACTIVE',
            )
            stops_31.append(c)
        depot_31 = Customer(
            id=-3100,
            name='End Location / Depot',
            truck_id=31,
            stop_number=76,
            lat=23.0150,
            lng=72.5450,
            address='Central Depot',
            confirmation='CONFIRMED',
            status='PENDING',
        )
        stops_31.append(depot_31)

        # Truck 32: 5 stops + Depot
        stops_32 = []
        for j in range(1, 6):
            c = Customer(
                id=32000 + j,
                name=f'Cust 32-{j}',
                truck_id=32,
                stop_number=j,
                lat=round(23.0400 + j * 0.0010, 6),
                lng=round(72.5800 + j * 0.0010, 6),
                address=f'{j} Side Rd',
                phone=f'970000{j:04d}',
                confirmation='CONFIRMED',
                status='PENDING',
                customer_status='ACTIVE',
            )
            stops_32.append(c)
        depot_32 = Customer(
            id=-3200,
            name='End Location / Depot',
            truck_id=32,
            stop_number=6,
            lat=23.0350,
            lng=72.5750,
            address='East Depot',
            confirmation='CONFIRMED',
            status='PENDING',
        )
        stops_32.append(depot_32)

        now_ms = int(time.time() * 1000)
        db.session.add_all(stops_31 + stops_32)
        db.session.commit()
        upsert_driver_live_state(
            driver_id=drv1.id,
            truck_id=31,
            status='online',
            location_available=True,
            gps_permission='granted',
            latitude=23.0205,
            longitude=72.5505,
            accuracy=8.0,
            speed=12.0,
            heartbeat_at=now_ms,
            location_at=now_ms,
            commit=True,
        )
        upsert_driver_live_state(
            driver_id=drv2.id,
            truck_id=32,
            status='online',
            location_available=True,
            gps_permission='granted',
            latitude=23.0405,
            longitude=72.5805,
            accuracy=9.0,
            speed=15.0,
            heartbeat_at=now_ms,
            location_at=now_ms,
            commit=True,
        )

        created['adm_id'] = adm.id
        created['drv1_id'] = drv1.id
        created['drv2_id'] = drv2.id
        created['tpl1_id'] = tpl1.id
        created['tpl2_id'] = tpl2.id
        created['drv1_tok'] = generate_auth_token(drv1)
        created['drv2_tok'] = generate_auth_token(drv2)
        created['now_ms'] = now_ms

    yield created

    with app.app_context():
        Customer.query.filter(Customer.truck_id.in_([31, 32])).delete(synchronize_session=False)
        DriverLiveState.query.filter(DriverLiveState.truck_id.in_([31, 32])).delete(synchronize_session=False)
        for uid in (created.get('drv1_id'), created.get('drv2_id')):
            u = db.session.get(User, uid)
            if u:
                u.assigned_template_id = None
        for tid in (created.get('tpl1_id'), created.get('tpl2_id')):
            t = db.session.get(SavedTemplate, tid)
            if t:
                db.session.delete(t)
        db.session.commit()


def test_backend_stop_completion_preserves_route_data_and_concurrent_gps(route_persist_env):
    """
    Bug 3 & Tests 6-9 (Backend):
    Completing or skipping stops (including via customer_id or partial updates dict) must NEVER wipe
    truck_id, coordinates, stop_number, driver assignment, or conflict with concurrent GPS syncs.
    """
    client = app.test_client()
    drv2_headers = {'Authorization': f"Bearer {route_persist_env['drv2_tok']}"}

    # 1. Driver completes Stop 1 via /api/mark_stop_status using partial updates
    fb_patches = []
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = True
    try:
        with patch('waste_route_optimizer.get_firebase_token', return_value='mock-fb'), \
             patch('waste_route_optimizer.requests.patch', side_effect=lambda u, **kw: fb_patches.append((u, kw.get('json'))) or MagicMock(status_code=200)), \
             patch('waste_route_optimizer.requests.delete', side_effect=AssertionError("Must never DELETE route on stop completion")):
            res = client.post(
                '/api/mark_stop_status',
                headers=drv2_headers,
                json={
                    'truck_id': 32,
                    'driver_id': route_persist_env['drv2_id'],
                    'stop_id': 32001,
                    'status': 'COMPLETED',
                    'updates': {'32001/status': 'COMPLETED'},
                },
            )
            assert res.status_code == 200
            assert res.get_json()['success'] is True

            # Concurrent GPS telemetry sync at the same time
            gps_res = client.post(
                '/api/driver/telemetry_sync',
                headers=drv2_headers,
                json={
                    'records': [{
                        'event_id': f"evt-conc-{int(time.time() * 1000)}",
                        'driver_id': route_persist_env['drv2_id'],
                        'truck_id': 32,
                        'latitude': 23.0415,
                        'longitude': 72.5815,
                        'accuracy': 7.5,
                        'speed': 14.0,
                        'capture_time': int(time.time() * 1000),
                    }]
                },
            )
            assert gps_res.status_code == 200

            # Also support legacy customer_id payload
            res2 = client.post(
                '/api/mark_stop_status',
                headers=drv2_headers,
                json={'customer_id': 32002, 'status': 'SKIPPED'},
            )
            assert res2.status_code == 200
    finally:
        app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False

    # Verify Firebase patches ONLY modified {sid}/status (never whole route object)
    stop_patches = [p for u, p in fb_patches if '/routes/route_32/stops.json' in u]
    assert len(stop_patches) == 2
    assert stop_patches[0] == {'32001/status': 'COMPLETED'}
    assert stop_patches[1] == {'32002/status': 'SKIPPED'}

    # Verify stop actions touch lastStopAction without overwriting lastUpdated / GPS timestamps
    trk_touches = [p for u, p in fb_patches if '/trucks/32.json' in u and 'currentLat' not in p]
    gps_patches = [p for u, p in fb_patches if '/trucks/32.json' in u and 'currentLat' in p]
    assert len(trk_touches) == 2 and all('lastStopAction' in p and 'lastUpdated' not in p for p in trk_touches)
    assert len(gps_patches) == 1 and gps_patches[0].get('locationAvailable') is True

    # Verify SQL intact: all 5 customers + depot still assigned to Truck 32, coordinates & sequence untouched
    with app.app_context():
        rows = Customer.query.filter_by(truck_id=32).order_by(Customer.stop_number.asc()).all()
        assert len(rows) == 6
        c1 = next(r for r in rows if r.id == 32001)
        c2 = next(r for r in rows if r.id == 32002)
        c3 = next(r for r in rows if r.id == 32003)
        assert c1.status == 'COMPLETED' and c1.stop_number == 1 and abs(c1.lat - 23.0410) < 1e-6
        assert c2.status == 'SKIPPED' and c2.stop_number == 2 and abs(c2.lat - 23.0420) < 1e-6
        assert c3.status == 'PENDING' and c3.stop_number == 3
        drv2 = db.session.get(User, route_persist_env['drv2_id'])
        assert drv2.truck_id == 32 and drv2.assigned_template_id == route_persist_env['tpl2_id']

    # Verify Driver mode='active' still returns ALL non-cancelled stops regardless of COMPLETED/SKIPPED status,
    # while Admin mode='remaining' returns ONLY remaining PENDING stops + depot in original sequence!
    with app.app_context():
        with patch('requests.get', side_effect=Exception("OSRM mocked offline")):
            geo_driver = get_or_compute_route_geometry(32, mode='active', force_refresh=True)
            assert geo_driver['success'] is True
            assert len(geo_driver['stops']) == 6
            assert len(geo_driver['geometry']['coordinates']) == 6

            geo_rem = get_or_compute_route_geometry(32, mode='remaining', force_refresh=True)
            assert geo_rem['success'] is True
            rem_ids = [s['id'] for s in geo_rem['stops']]
            assert rem_ids == [32003, 32004, 32005, -3200]
            assert 32001 not in rem_ids and 32002 not in rem_ids
            assert len(geo_rem['geometry']['coordinates']) == 4
            assert all(abs(pt[1] - 23.0410) > 1e-5 and abs(pt[1] - 23.0420) > 1e-5 for pt in geo_rem['geometry']['coordinates'])

        # Middle stop completed (32004) -> excluded from remaining geometry, 32003 -> 32005 -> depot remain
        c4_mid = db.session.get(Customer, 32004)
        c4_mid.status = 'COMPLETED'
        db.session.commit()
        with patch('requests.get', side_effect=Exception("OSRM mocked offline")):
            geo_mid = get_or_compute_route_geometry(32, mode='remaining', force_refresh=True)
            assert [s['id'] for s in geo_mid['stops']] == [32003, 32005, -3200]
            # Driver mode='active' STILL retains all 6 stops
            assert len(get_or_compute_route_geometry(32, mode='active', force_refresh=True)['stops']) == 6
        c4_mid.status = 'PENDING'
        db.session.commit()

    # Verify /api/driver_finish_route refuses to wipe route while stops 3..5 remain pending
    fin_blocked = client.post(
        '/api/driver_finish_route',
        headers=drv2_headers,
        json={'truck_id': 32},
    )
    assert fin_blocked.status_code == 400
    with app.app_context():
        assert Customer.query.filter_by(truck_id=32).count() == 6

    # Verify sync_firebase_to_sql ignores corrupted invalid lat/lng/sequence (0, 0 or negative seq)
    with app.app_context():
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {
            'route_32': {
                'stops': {
                    '32003': {'status': 'COMPLETED', 'sequence': -5, 'lat': 0, 'lng': 0, 'address': ''}
                }
            }
        }
        with patch('waste_route_optimizer.get_firebase_token', return_value='mock-fb'), \
             patch('waste_route_optimizer._fb_http_get', return_value=mock_resp):
            sync_firebase_to_sql(force=True)
            db.session.commit()
            c3_after = db.session.get(Customer, 32003)
            assert c3_after.status == 'COMPLETED'
            assert c3_after.stop_number == 3
            assert abs(c3_after.lat - 23.0430) < 1e-6
            assert c3_after.address == '3 Side Rd'


def test_capacitor_driver_assets_in_sync_and_contracts():
    """
    Ensure Capacitor bundled driver web assets (src/index.html and android public/index.html)
    stay synced with templates/driver_view.html so Android APK never ships stale pre-fix JS.
    """
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    with open(os.path.join(root, 'templates', 'driver_view.html'), encoding='utf-8') as f:
        tpl_html = f.read()
    with open(os.path.join(root, 'src', 'index.html'), encoding='utf-8') as f:
        src_html = f.read()
    with open(os.path.join(root, 'android', 'app', 'src', 'main', 'assets', 'public', 'index.html'), encoding='utf-8') as f:
        apk_html = f.read()

    expected_standalone = tpl_html.replace('/static/logo.jpg', 'logo.png')
    assert src_html == expected_standalone
    assert apk_html == expected_standalone
    # Verify critical fixes are present in the APK-bundled HTML too
    assert 'window._activeRouteRef' in apk_html
    assert 'window._plannedRouteSig' in apk_html
    assert 'startWebViewFallback' in apk_html
    assert 'if (!hasNativeBgPlugin)' in apk_html


def test_e2e_driver_and_admin_route_persistence_and_75_stop_perf(route_persist_env):
    """
    Tests 1-10 (Route Persistence across Driver App & Admin Live Tracker) + Performance Test (75 stops + 2 trucks):
    - Completing 1st customer, 2nd/3rd/4th, skipping, refreshing, offline/reconnect, and finishing all stops
      NEVER deletes or hides the planned route line on /driver or /live.
    - Completed & skipped stops remain part of the route with updated styling and preserved numbering.
    - Admin /live reuses truck markers, stop markers (only updating changed pins), truck DOM cards, and planned polyline.
    """
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright

    app.config['TESTING'] = True
    server = make_server('127.0.0.1', 0, app, threaded=True)
    port = server.server_port
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base_url = f'http://127.0.0.1:{port}'

    with app.app_context():
        # Build clean RTDB mirror matching SQL setup
        rtdb_routes = {}
        for tid in (31, 32):
            rows = Customer.query.filter_by(truck_id=tid).order_by(Customer.stop_number.asc()).all()
            stops_dict = {}
            for c in rows:
                stops_dict[str(c.id)] = {
                    'id': c.id,
                    'name': c.name,
                    'status': c.status or 'PENDING',
                    'confirmation': c.confirmation or 'CONFIRMED',
                    'deliver_bag': False,
                    'sequence': c.stop_number,
                    'lat': c.lat,
                    'lng': c.lng,
                    'address': c.address or '',
                    'phone': c.phone or '',
                    'customer_status': c.customer_status or 'ACTIVE',
                }
            rtdb_routes[f'route_{tid}'] = {'stops': stops_dict}

    now_ms = route_persist_env['now_ms']
    initial_rtdb = {
        'trucks': {
            '31': {
                'truckId': 31, 'driverId': route_persist_env['drv1_id'], 'driverName': 'Persist Driver 1',
                'status': 'online', 'currentLat': 23.0205, 'currentLng': 72.5505,
                'accuracy': 8, 'speed': 12, 'locationAvailable': True,
                'gpsTimestamp': now_ms, 'timestamp': now_ms, 'lastUpdated': now_ms
            },
            '32': {
                'truckId': 32, 'driverId': route_persist_env['drv2_id'], 'driverName': 'Persist Driver 2',
                'status': 'online', 'currentLat': 23.0405, 'currentLng': 72.5805,
                'accuracy': 9, 'speed': 15, 'locationAvailable': True,
                'gpsTimestamp': now_ms, 'timestamp': now_ms, 'lastUpdated': now_ms
            },
        },
        'driver_locations': {
            str(route_persist_env['drv1_id']): {
                'truckId': 31, 'driverId': route_persist_env['drv1_id'],
                'status': 'online', 'currentLat': 23.0205, 'currentLng': 72.5505,
                'accuracy': 8, 'speed': 12, 'locationAvailable': True,
                'gpsTimestamp': now_ms, 'timestamp': now_ms, 'lastUpdated': now_ms
            },
            str(route_persist_env['drv2_id']): {
                'truckId': 32, 'driverId': route_persist_env['drv2_id'],
                'status': 'online', 'currentLat': 23.0405, 'currentLng': 72.5805,
                'accuracy': 9, 'speed': 15, 'locationAvailable': True,
                'gpsTimestamp': now_ms, 'timestamp': now_ms, 'lastUpdated': now_ms
            },
        },
        'routes': rtdb_routes,
        'messages': {},
    }

    leaflet_js = _create_leaflet_mock_js()
    fb_mock_js = _create_firebase_mock_js(json.dumps(initial_rtdb), store_key='persist_test_rtdb_v1')
    page_errors = []
    route_geo_hits = {'count': 0}

    def _make_route_handler(mock_osrm_ok=False):
        def _handler(route):
            u = route.request.url
            if 'leaflet.js' in u and 'markercluster' not in u:
                route.fulfill(status=200, content_type='application/javascript', body=leaflet_js)
            elif 'leaflet.markercluster.js' in u:
                route.fulfill(status=200, content_type='application/javascript', body='/* cluster mocked */')
            elif 'firebase-app-compat.js' in u:
                route.fulfill(status=200, content_type='application/javascript', body=fb_mock_js)
            elif 'firebase-auth-compat.js' in u or 'firebase-database-compat.js' in u:
                route.fulfill(status=200, content_type='application/javascript', body='/* mocked */')
            elif u.endswith('.css') or 'fonts.googleapis.com' in u or 'google.com/vt' in u or 'firebaseio.com' in u:
                route.abort()
            elif 'router.project-osrm.org' in u:
                if mock_osrm_ok:
                    coords_out = [[72.5505, 23.0205], [72.5550, 23.0400], [72.5450, 23.0150]]
                    if '/driving/' in u:
                        try:
                            raw_pts = u.split('/driving/', 1)[1].split('?', 1)[0].split(';')
                            parsed_pts = [[float(x.split(',')[0]), float(x.split(',')[1])] for x in raw_pts if ',' in x]
                            if len(parsed_pts) >= 2:
                                coords_out = parsed_pts
                        except Exception:
                            pass
                    route.fulfill(
                        status=200,
                        content_type='application/json',
                        headers={'Access-Control-Allow-Origin': '*'},
                        body=json.dumps({
                            'code': 'Ok',
                            'routes': [{
                                'geometry': {
                                    'type': 'LineString',
                                    'coordinates': coords_out,
                                }
                            }]
                        }),
                    )
                else:
                    # Simulate realistic OSRM failure/throttle in WebView so fallback & persistent geometry are tested
                    route.abort()
            elif 'waste-route-optimizer-190z.onrender.com' in u:
                # Proxy production Render URL calls in driver_view to the local test Flask server
                import urllib.request
                path_and_q = u.split('waste-route-optimizer-190z.onrender.com', 1)[1]
                req_obj = route.request
                if req_obj.method == 'OPTIONS':
                    route.fulfill(
                        status=204,
                        headers={
                            'Access-Control-Allow-Origin': '*',
                            'Access-Control-Allow-Headers': '*',
                            'Access-Control-Allow-Methods': 'GET, POST, PUT, PATCH, OPTIONS',
                        },
                        body=b'',
                    )
                    return
                req_headers = {k: v for k, v in req_obj.headers.items() if k.lower() not in ('host', 'content-length')}
                body_bytes = req_obj.post_data_buffer if req_obj.method in ('POST', 'PUT', 'PATCH') else None
                ur = urllib.request.Request(base_url + path_and_q, data=body_bytes, headers=req_headers, method=req_obj.method)
                try:
                    with urllib.request.urlopen(ur, timeout=5) as resp:
                        resp_body = resp.read()
                        resp_status = resp.status
                        resp_ct = resp.headers.get('Content-Type', 'application/json')
                except urllib.error.HTTPError as he:
                    resp_body = he.read()
                    resp_status = he.code
                    resp_ct = he.headers.get('Content-Type', 'application/json')
                if '/api/route_geometry/' in path_and_q:
                    route_geo_hits['count'] += 1
                route.fulfill(
                    status=resp_status,
                    content_type=resp_ct,
                    headers={
                        'Access-Control-Allow-Origin': '*',
                        'Access-Control-Allow-Headers': '*',
                    },
                    body=resp_body,
                )
            else:
                if '/api/route_geometry/' in u:
                    route_geo_hits['count'] += 1
                route.continue_()
        return _handler

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)

            # ================= PART 1: DRIVER VIEW (/driver) =================
            d_ctx = browser.new_context(viewport={'width': 412, 'height': 915})
            d_ctx.route('**/*', _make_route_handler())
            d_page = d_ctx.new_page()
            d_page.on('pageerror', lambda exc: page_errors.append(f'driver: {exc}'))

            # Mock /api/route_geometry client-side offline via abort? Let SQL server return fallback geometry cleanly
            with patch('waste_route_optimizer.get_firebase_token', return_value=''), \
                 patch('requests.get', side_effect=Exception("OSRM offline")):
                d_page.goto(f"{base_url}/driver?token={route_persist_env['drv2_tok']}", wait_until='domcontentloaded')
                d_page.wait_for_function(
                    "() => typeof stops !== 'undefined' && stops.length >= 6 && typeof routeLine !== 'undefined' && routeLine && map && map.hasLayer(routeLine)",
                    timeout=15000,
                )

                # Reset layer counters right after initial route draw
                d_page.evaluate("""() => {
                    window._routeLineRefInitial = routeLine;
                    window._leafletMetrics.polylineCreates = 0;
                    window._leafletMetrics.geoJsonCreates = 0;
                    window._leafletMetrics.layerRemoves = 0;
                    window._leafletMetrics.markerCreates = 0;
                }""")

                # Test 1: Complete FIRST customer (Cust 32-1) -> Route stays visible, #1 preserved, Cust 32-2 becomes current
                d_page.click("button:has-text('Complete')")
                d_page.wait_for_function("() => currentIndex === 1", timeout=5000)

                after_c1 = d_page.evaluate("""() => ({
                    hasRouteLine: Boolean(routeLine && map.hasLayer(routeLine)),
                    sameRouteLineReused: routeLine === window._routeLineRefInitial,
                    polylineCreates: window._leafletMetrics.polylineCreates,
                    geoJsonCreates: window._leafletMetrics.geoJsonCreates,
                    markerCreates: window._leafletMetrics.markerCreates,
                    curTitle: document.getElementById('current-stop-container').innerText,
                    stopListHtml: document.getElementById('stop-list-container').innerText
                })""")
                assert after_c1['hasRouteLine'] is True
                assert after_c1['sameRouteLineReused'] is True
                assert after_c1['polylineCreates'] == 0
                assert after_c1['geoJsonCreates'] == 0
                assert after_c1['markerCreates'] == 0  # Reused existing markers!
                assert 'Cust 32-2' in after_c1['curTitle']
                assert 'Cust 32-1' in after_c1['stopListHtml']

                # Test 2 & 6: Skip Cust 32-2, complete Cust 32-3 & Cust 32-4 -> Planned route NEVER disappears
                d_page.click("button:has-text('Skip')")
                d_page.wait_for_function("() => currentIndex === 2", timeout=5000)
                d_page.click("button:has-text('Complete')")
                d_page.wait_for_function("() => currentIndex === 3", timeout=5000)
                d_page.click("button:has-text('Complete')")
                d_page.wait_for_function("() => currentIndex === 4", timeout=5000)

                after_multi = d_page.evaluate("""() => ({
                    hasRouteLine: Boolean(routeLine && map.hasLayer(routeLine)),
                    sameRouteLineReused: routeLine === window._routeLineRefInitial,
                    polylineCreates: window._leafletMetrics.polylineCreates,
                    markerCreates: window._leafletMetrics.markerCreates,
                    flyToCalls: window._leafletMetrics.flyToCalls
                })""")
                assert after_multi['hasRouteLine'] is True
                assert after_multi['sameRouteLineReused'] is True
                assert after_multi['polylineCreates'] == 0
                assert after_multi['markerCreates'] == 0

                # Test 5: Simulate Firebase offline disconnect during completion of Cust 32-5, then reconnect
                d_page.evaluate("() => window._setFbConnected(false)")
                d_page.click("button:has-text('Complete')")
                d_page.wait_for_function("() => currentIndex === 5", timeout=5000)
                assert d_page.evaluate("() => Boolean(routeLine && map.hasLayer(routeLine))") is True
                d_page.evaluate("() => window._setFbConnected(true)")
                d_page.wait_for_timeout(150)
                assert d_page.evaluate("() => Boolean(routeLine && map.hasLayer(routeLine))") is True

                # Test 4: Page reload -> Reloads persisted completed stops (from SQL) and renders full route
                d_page.wait_for_timeout(250)  # Let REST /api/mark_stop_status finish
                d_page.reload(wait_until='domcontentloaded')
                d_page.wait_for_function(
                    "() => typeof stops !== 'undefined' && stops.length >= 6 && routeLine && map.hasLayer(routeLine)",
                    timeout=15000,
                )
                assert d_page.evaluate("() => currentIndex >= 5 && Boolean(routeLine && map.hasLayer(routeLine))") is True

            d_ctx.close()

            # Reset Truck 32 back to PENDING before Admin multi-truck persistence & performance test
            with app.app_context():
                Customer.query.filter_by(truck_id=32).update({'status': 'PENDING'}, synchronize_session=False)
                db.session.commit()
                now_ms_admin = int(time.time() * 1000)
                upsert_driver_live_state(
                    driver_id=route_persist_env['drv1_id'],
                    truck_id=31,
                    status='online',
                    location_available=True,
                    gps_permission='granted',
                    latitude=23.0205,
                    longitude=72.5505,
                    accuracy=8.0,
                    speed=12.0,
                    heartbeat_at=now_ms_admin,
                    location_at=now_ms_admin,
                    commit=True,
                )
                upsert_driver_live_state(
                    driver_id=route_persist_env['drv2_id'],
                    truck_id=32,
                    status='online',
                    location_available=True,
                    gps_permission='granted',
                    latitude=23.0405,
                    longitude=72.5805,
                    accuracy=9.0,
                    speed=15.0,
                    heartbeat_at=now_ms_admin,
                    location_at=now_ms_admin,
                    commit=True,
                )

            # ================= PART 2: ADMIN LIVE TRACKER (/live) =================
            a_ctx = browser.new_context(viewport={'width': 1366, 'height': 860})
            a_ctx.route('**/*', _make_route_handler(mock_osrm_ok=True))
            a_page = a_ctx.new_page()
            a_page.on('pageerror', lambda exc: page_errors.append(f'admin: {exc}'))

            a_page.goto(f'{base_url}/login', wait_until='domcontentloaded')
            a_page.fill('input[name="username"]', 'persist_adm')
            a_page.fill('input[name="password"]', 'PersistAdm@2026!')
            a_page.click('button[type="submit"]')
            a_page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

            with patch('waste_route_optimizer.get_firebase_token', return_value='mock-fb'), \
                 patch('requests.get') as mock_req_get:
                mock_osrm_resp = MagicMock(status_code=200)
                mock_osrm_resp.json.return_value = {
                    'code': 'Ok',
                    'routes': [{
                        'geometry': {
                            'type': 'LineString',
                            'coordinates': [[72.5505, 23.0205], [72.5550, 23.0400], [72.5450, 23.0150]],
                        }
                    }]
                }
                mock_req_get.return_value = mock_osrm_resp
                a_page.goto(f'{base_url}/live', wait_until='domcontentloaded')
                a_page.wait_for_function(
                    "() => window._firebaseAuthReady === true && window.liveTruckMarkers && window.liveTruckMarkers['31'] && document.querySelector('[data-truck-card-slot=\"31\"] .btn-route-toggle')",
                    timeout=15000,
                )
                a_page.click('[data-truck-card-slot="31"] .btn-route-toggle')
                a_page.wait_for_function(
                    "() => typeof activeRouteLayers !== 'undefined' && activeRouteLayers['31'] && activeRouteLayers['31'].stopsLine && Object.keys(activeRouteLayers['31'].stopMarkers || {}).length >= 74 && window.liveTruckMarkers && window.liveTruckMarkers['32']",
                    timeout=15000,
                )
                a_page.wait_for_timeout(200)

                # Snapshot baselines right after initial render
                route_geo_hits['count'] = 0
                a_page.evaluate("""() => {
                    window._route31LineInitial = activeRouteLayers['31'].stopsLine;
                    window._pin1MarkerInitial = activeRouteLayers['31'].stopMarkers['31001'].marker;
                    window._pin2MarkerInitial = activeRouteLayers['31'].stopMarkers['31002'].marker;
                    window._truck31MarkerInitial = window.liveTruckMarkers['31'];
                    window._truck32MarkerInitial = window.liveTruckMarkers['32'];
                    window._card31SlotInitial = document.querySelector('[data-truck-card-slot="31"]');
                    window._card32SlotInitial = document.querySelector('[data-truck-card-slot="32"]');
                    window._leafletMetrics.divIconCreates = 0;
                    window._leafletMetrics.markerCreates = 0;
                    window._leafletMetrics.markerClasses = [];
                    window._leafletMetrics.polylineCreates = 0;
                    window._leafletMetrics.geoJsonCreates = 0;
                    window._leafletMetrics.layerRemoves = 0;
                    window._leafletMetrics.setIconCalls = 0;
                }""")
                # Cancelled stop (#5 = 31005) must NOT appear on map initially
                assert a_page.evaluate("() => Boolean(activeRouteLayers['31'].stopMarkers['31005'])") is False

                # Complete Stop 1 -> marker removed immediately, remaining markers reused with zero recreates, route stays visible
                a_page.evaluate("""() => {
                    window._applyFbUpdate('routes/route_31/stops', {
                        '31001/status': 'COMPLETED'
                    });
                }""")
                a_page.wait_for_function(
                    "() => typeof truckStats !== 'undefined' && truckStats['31'] && truckStats['31'].comp === 1 && activeRouteLayers['31'] && activeRouteLayers['31'].stopsLine",
                    timeout=12000,
                )

                admin_after_first = a_page.evaluate("""() => {
                    const st = activeRouteLayers['31'];
                    const pin1 = st.stopMarkers['31001'];
                    const pin2 = st.stopMarkers['31002'];
                    return {
                        hasRouteVisible: Boolean(st && ((st.stopsLine && map.hasLayer(st.stopsLine)) || (st.prelimLine && map.hasLayer(st.prelimLine)))),
                        pin1Removed: !pin1 && !map.hasLayer(window._pin1MarkerInitial),
                        samePin2MarkerReused: Boolean(pin2 && pin2.marker === window._pin2MarkerInitial && map.hasLayer(pin2.marker)),
                        markerCreates: window._leafletMetrics.markerCreates,
                        divIconCreates: window._leafletMetrics.divIconCreates,
                        setIconCalls: window._leafletMetrics.setIconCalls,
                        stats: truckStats['31'],
                        stopMarkerCount: Object.keys(st.stopMarkers || {}).length,
                        hasNoLegend: document.getElementById('map-layers-legend') === null
                    };
                }""")
                assert admin_after_first['hasNoLegend'] is True
                assert admin_after_first['hasRouteVisible'] is True
                assert admin_after_first['pin1Removed'] is True
                assert admin_after_first['samePin2MarkerReused'] is True
                assert admin_after_first['markerCreates'] == 0, f"Unexpected markerCreates: {admin_after_first}"
                assert admin_after_first['divIconCreates'] == 0
                assert admin_after_first['setIconCalls'] == 0
                assert admin_after_first['stats']['comp'] == 1
                assert admin_after_first['stats']['canc'] == 1
                assert admin_after_first['stats']['left'] == 73
                assert admin_after_first['stopMarkerCount'] == 73

                # Complete Stop 2 (lowercase alias) & Skip Stop 3 + Skip Middle Stop 40 -> markers & remaining route geometry update!
                a_page.evaluate("""() => {
                    window._applyFbUpdate('routes/route_31/stops', {
                        '31002/status': 'completed',
                        '31003/status': 'skipped',
                        '31040/status': 'SKIPPED'
                    });
                }""")
                a_page.wait_for_function(
                    "() => truckStats['31'].comp === 2 && truckStats['31'].skip === 2 && truckStats['31'].left === 70",
                    timeout=5000,
                )
                a_page.wait_for_function(
                    "() => activeRouteLayers['31'] && activeRouteLayers['31'].stopsLine && !activeRouteLayers['31'].stopMarkers['31040']",
                    timeout=12000,
                )
                after_skip = a_page.evaluate("""() => {
                    const st = activeRouteLayers['31'];
                    const coords = st.stopsRoadCoords || [];
                    const hasStopCoord = (lat) => coords.some(pt => Math.abs(pt[0] - lat) < 0.0002);
                    return {
                        pin2Removed: !st.stopMarkers['31002'] && !map.hasLayer(window._pin2MarkerInitial),
                        pin3Removed: !st.stopMarkers['31003'],
                        pin40Removed: !st.stopMarkers['31040'],
                        pin4Present: Boolean(st.stopMarkers['31004'] && map.hasLayer(st.stopMarkers['31004'].marker)),
                        hasRouteVisible: Boolean(st && ((st.stopsLine && map.hasLayer(st.stopsLine)) || (st.prelimLine && map.hasLayer(st.prelimLine)))),
                        stopMarkerCount: Object.keys(st.stopMarkers || {}).length,
                        firstGeoCoordExcluded: !hasStopCoord(23.0208) && !hasStopCoord(23.0216) && !hasStopCoord(23.0224),
                        midGeoCoordExcluded: !hasStopCoord(23.0520),
                        pending50GeoCoordIncluded: hasStopCoord(23.0600),
                        roadCoordCount: coords.length
                    };
                }""")
                assert after_skip['pin2Removed'] is True
                assert after_skip['pin3Removed'] is True
                assert after_skip['pin40Removed'] is True
                assert after_skip['pin4Present'] is True
                assert after_skip['hasRouteVisible'] is True
                assert after_skip['stopMarkerCount'] == 70
                assert after_skip['roadCoordCount'] > 0
                assert after_skip['firstGeoCoordExcluded'] is True
                assert after_skip['midGeoCoordExcluded'] is True
                assert after_skip['pending50GeoCoordIncluded'] is True

                # Performance Test (75 stops + multi-truck while actively on route): 15 rapid GPS updates on Truck 31 & Truck 32
                a_page.evaluate("""() => {
                    window._route31LineAfterSkip = activeRouteLayers['31'].stopsLine;
                    window._leafletMetrics.divIconCreates = 0;
                    window._leafletMetrics.markerCreates = 0;
                    window._leafletMetrics.markerClasses = [];
                    window._leafletMetrics.polylineCreates = 0;
                    window._leafletMetrics.geoJsonCreates = 0;
                    window._leafletMetrics.fitBoundsCalls = 0;
                    window._leafletMetrics.flyToCalls = 0;
                }""")
                perf = a_page.evaluate("""() => {
                    const t0 = performance.now();
                    for (let k = 1; k <= 15; k++) {
                        const ts = Date.now() + k * 1000;
                        window._applyFbUpdate('trucks/31', {
                            currentLat: 23.021 + k * 0.0002,
                            currentLng: 72.551 + k * 0.0002,
                            gpsTimestamp: ts,
                            timestamp: ts,
                            lastUpdated: ts,
                            speed: 18,
                            accuracy: 6,
                            status: 'online'
                        });
                        window._applyFbUpdate('trucks/32', {
                            currentLat: 23.041 + k * 0.00015,
                            currentLng: 72.581 + k * 0.00015,
                            gpsTimestamp: ts,
                            timestamp: ts,
                            lastUpdated: ts,
                            speed: 14,
                            accuracy: 8,
                            status: 'online'
                        });
                        window.renderProgress();
                    }
                    return {
                        elapsedMs: performance.now() - t0,
                        sameTruck31Marker: window.liveTruckMarkers['31'] === window._truck31MarkerInitial,
                        sameTruck32Marker: window.liveTruckMarkers['32'] === window._truck32MarkerInitial,
                        sameCard31Slot: document.querySelector('[data-truck-card-slot="31"]') === window._card31SlotInitial,
                        sameCard32Slot: document.querySelector('[data-truck-card-slot="32"]') === window._card32SlotInitial,
                        sameRoute31Line: activeRouteLayers['31'].stopsLine === window._route31LineAfterSkip,
                        divIconCreates: window._leafletMetrics.divIconCreates,
                        markerCreates: window._leafletMetrics.markerCreates,
                        fitBoundsCalls: window._leafletMetrics.fitBoundsCalls,
                        flyToCalls: window._leafletMetrics.flyToCalls,
                        listenerCount: Object.keys(window.activeFirebaseListeners || {}).length,
                        duplicateRouteStopListeners: Object.keys(window.activeFirebaseListeners || {}).filter(x => x.startsWith('route_stops_')).length
                    };
                }""")
                assert perf['sameTruck31Marker'] is True
                assert perf['sameTruck32Marker'] is True
                assert perf['sameCard31Slot'] is True  # No sidebar card DOM teardown across GPS updates!
                assert perf['sameCard32Slot'] is True
                assert perf['sameRoute31Line'] is True
                assert perf['divIconCreates'] == 0
                assert perf['markerCreates'] == 0
                assert perf['fitBoundsCalls'] == 0
                assert perf['flyToCalls'] == 0
                assert perf['duplicateRouteStopListeners'] == 0
                assert perf['elapsedMs'] < 1500

                # Test 5: Disconnect & Reconnect on Admin /live -> zero duplicate listeners & removed markers do NOT return
                listeners_before = perf['listenerCount']
                a_page.evaluate("""() => {
                    window._setFbConnected(false);
                    window._setFbConnected(true);
                    window.renderProgress();
                }""")
                assert a_page.evaluate("() => Object.keys(window.activeFirebaseListeners || {}).length") == listeners_before
                assert a_page.evaluate("""() => {
                    const st = activeRouteLayers['31'];
                    return !st.stopMarkers['31001'] && !st.stopMarkers['31002'] && !st.stopMarkers['31003'] && !st.stopMarkers['31005'] && !st.stopMarkers['31040'] && Object.keys(st.stopMarkers).length === 70;
                }""") is True

                # Test 7: Complete ALL remaining actionable stops on Truck 31 -> 0 stop markers remain & route completes cleanly
                all_done_patch = {f"{31000 + i}/status": "COMPLETED" for i in range(4, 76) if i not in (5, 40)}
                a_page.evaluate("(patch) => window._applyFbUpdate('routes/route_31/stops', patch)", all_done_patch)
                a_page.wait_for_function(
                    "() => truckStats['31'].left === 0 && truckStats['31'].comp === 72 && truckStats['31'].skip === 2",
                    timeout=5000,
                )
                assert a_page.evaluate("""() => {
                    const st = activeRouteLayers['31'];
                    return Boolean(st && Object.keys(st.stopMarkers || {}).length === 0 && !st.stopsLine && !st.prelimLine);
                }""") is True

                a_page.evaluate("() => window.cleanupLiveTracking()")
            a_ctx.close()
            browser.close()
    finally:
        server.shutdown()

    assert page_errors == []


def test_20_customer_upcoming_route_acceptance_and_refresh(route_persist_env):
    """
    20-customer Acceptance Test:
    - Route with 20 customers + depot.
    - Complete 5 stops (#1, #2, #3, #6, #10) and skip 2 stops (#4, #7) via /api/mark_stop_status.
    - Admin /live shows ONLY the 13 upcoming stops in original assigned sequence (#5, #8, #9, #11..#20),
      with approachLine starting at the driver's latest valid GPS location and stopsLine excluding completed/skipped segments.
    - Verified across page refresh, Firebase reconnect, Driver route preservation, and final all-complete cleanup.
    """
    playwright = pytest.importorskip('playwright.sync_api')
    sync_playwright = playwright.sync_playwright

    with app.app_context():
        from waste_route_optimizer import Metadata
        drv_acc = User.query.filter_by(username='persist_drv_20').first()
        if not drv_acc:
            drv_acc = User(username='persist_drv_20', password_hash='x', role='DRIVER', truck_id=33, assigned_template_id=route_persist_env['tpl1_id'], is_active=True)
            db.session.add(drv_acc)
        else:
            drv_acc.truck_id = 33
            drv_acc.assigned_template_id = route_persist_env['tpl1_id']
        Customer.query.filter_by(truck_id=33).delete(synchronize_session=False)
        Metadata.query.filter(Metadata.key.like('route_geo_33_%')).delete(synchronize_session=False)
        db.session.flush()

        stops_33 = []
        for i in range(1, 21):
            stops_33.append(Customer(
                id=33000 + i,
                name=f'Cust 33-{i}',
                address=f'{i} Elm St',
                lat=round(23.1000 + i * 0.0010, 6),
                lng=round(72.6000 + (i % 5) * 0.0012, 6),
                truck_id=33,
                stop_number=i,
                confirmation='CONFIRMED',
                status='PENDING',
                customer_status='ACTIVE',
            ))
        stops_33.append(Customer(
            id=-3300,
            name='End Location / Depot',
            address='North Depot',
            lat=23.1250,
            lng=72.6060,
            truck_id=33,
            stop_number=21,
            confirmation='CONFIRMED',
            status='PENDING',
        ))
        db.session.add_all(stops_33)
        now_ms = int(time.time() * 1000)
        db.session.commit()
        upsert_driver_live_state(
            driver_id=drv_acc.id,
            truck_id=33,
            status='online',
            location_available=True,
            gps_permission='granted',
            latitude=23.1025,
            longitude=72.6010,
            accuracy=7.0,
            speed=18.0,
            heartbeat_at=now_ms,
            location_at=now_ms,
            commit=True,
        )
        drv20_token = generate_auth_token(drv_acc)

    app.config['TESTING'] = True
    server = make_server('127.0.0.1', 0, app, threaded=True)
    port = server.server_port
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base_url = f'http://127.0.0.1:{port}'

    completed_ids = [33001, 33002, 33003, 33006, 33010]
    skipped_ids = [33004, 33007]
    expected_remaining_ids = [33000 + i for i in range(1, 21) if (33000 + i) not in completed_ids and (33000 + i) not in skipped_ids]
    assert len(expected_remaining_ids) == 13

    try:
        with app.test_client() as client:
            for cid in completed_ids:
                r = client.post(
                    '/api/mark_stop_status',
                    headers={'X-Driver-Token': drv20_token, 'Authorization': f'Bearer {drv20_token}'},
                    json={'customer_id': cid, 'status': 'COMPLETED'},
                )
                assert r.status_code == 200
            for cid in skipped_ids:
                r = client.post(
                    '/api/mark_stop_status',
                    headers={'X-Driver-Token': drv20_token, 'Authorization': f'Bearer {drv20_token}'},
                    json={'customer_id': cid, 'status': 'SKIPPED'},
                )
                assert r.status_code == 200

        with app.app_context():
            # Driver mode='active' STILL retains all 20 stops + depot
            with patch('requests.get', side_effect=Exception("OSRM offline")):
                drv_geo = get_or_compute_route_geometry(33, mode='active', force_refresh=True)
                rem_geo = get_or_compute_route_geometry(33, mode='remaining', force_refresh=True)
            assert len(drv_geo['stops']) == 21
            assert [s['id'] for s in rem_geo['stops']] == expected_remaining_ids + [-3300]

            rows33 = Customer.query.filter_by(truck_id=33).order_by(Customer.stop_number.asc()).all()
            rtdb_stops = {
                str(c.id): {
                    'id': c.id, 'name': c.name, 'status': c.status, 'confirmation': c.confirmation,
                    'deliver_bag': False, 'sequence': c.stop_number, 'lat': c.lat, 'lng': c.lng,
                    'address': c.address or '', 'phone': '', 'customer_status': 'ACTIVE',
                }
                for c in rows33
            }

        initial_rtdb = {
            'trucks': {
                '33': {
                    'truckId': 33, 'driverId': drv_acc.id, 'driverName': 'persist_drv_20',
                    'status': 'online', 'currentLat': 23.1025, 'currentLng': 72.6010,
                    'accuracy': 7, 'speed': 18, 'locationAvailable': True,
                    'gpsTimestamp': now_ms, 'timestamp': now_ms, 'lastUpdated': now_ms,
                }
            },
            'routes': {'route_33': {'stops': rtdb_stops}},
            'messages': {},
        }
        leaflet_js = _create_leaflet_mock_js()
        fb_mock_js = _create_firebase_mock_js(json.dumps(initial_rtdb), store_key='accept_20_rtdb_v1')

        def _route_handler(route):
            u = route.request.url
            if 'leaflet.js' in u and 'markercluster' not in u:
                route.fulfill(status=200, content_type='application/javascript', body=leaflet_js)
            elif 'leaflet.markercluster.js' in u:
                route.fulfill(status=200, content_type='application/javascript', body='/* mocked */')
            elif 'firebase-app-compat.js' in u:
                route.fulfill(status=200, content_type='application/javascript', body=fb_mock_js)
            elif 'firebase-auth-compat.js' in u or 'firebase-database-compat.js' in u:
                route.fulfill(status=200, content_type='application/javascript', body='/* mocked */')
            elif u.endswith('.css') or 'fonts.googleapis.com' in u or 'google.com/vt' in u or 'firebaseio.com' in u:
                route.abort()
            elif 'router.project-osrm.org' in u:
                coords_out = [[72.6010, 23.1025], [72.6012, 23.1050]]
                if '/driving/' in u:
                    raw_pts = u.split('/driving/', 1)[1].split('?', 1)[0].split(';')
                    parsed_pts = [[float(x.split(',')[0]), float(x.split(',')[1])] for x in raw_pts if ',' in x]
                    if len(parsed_pts) >= 2:
                        coords_out = parsed_pts
                route.fulfill(
                    status=200,
                    content_type='application/json',
                    headers={'Access-Control-Allow-Origin': '*'},
                    body=json.dumps({'code': 'Ok', 'routes': [{'geometry': {'type': 'LineString', 'coordinates': coords_out}}]}),
                )
            else:
                route.continue_()

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={'width': 1280, 'height': 900})
            ctx.route('**/*', _route_handler)
            page = ctx.new_page()
            page.goto(f'{base_url}/login', wait_until='domcontentloaded')
            page.fill('input[name="username"]', 'persist_adm')
            page.fill('input[name="password"]', 'PersistAdm@2026!')
            page.click('button[type="submit"]')
            page.wait_for_url('**/admin**', wait_until='domcontentloaded', timeout=15000)

            with patch('waste_route_optimizer.get_firebase_token', return_value='mock-fb'), \
                 patch('requests.get', side_effect=Exception("Use mocked browser OSRM")):
                page.goto(f'{base_url}/live', wait_until='domcontentloaded')
                page.wait_for_function(
                    "() => window._firebaseAuthReady === true && document.querySelector('[data-truck-card-slot=\"33\"] .btn-route-toggle')",
                    timeout=12000,
                )
                page.click('[data-truck-card-slot="33"] .btn-route-toggle')
                page.wait_for_function(
                    "() => typeof activeRouteLayers !== 'undefined' && activeRouteLayers['33'] && activeRouteLayers['33'].stopsLine && activeRouteLayers['33'].approachLine",
                    timeout=12000,
                )

                def _check_20_state():
                    return page.evaluate("""() => {
                        const st = activeRouteLayers['33'];
                        const markerIds = Object.keys(st.stopMarkers || {}).sort();
                        const coords = st.stopsRoadCoords || [];
                        const approach = st.approachRoadCoords || [];
                        return {
                            markerIds,
                            markerCount: markerIds.length,
                            hasStopsLine: Boolean(st.stopsLine && map.hasLayer(st.stopsLine)),
                            hasApproachLine: Boolean(st.approachLine && map.hasLayer(st.approachLine)),
                            approachStartLat: approach.length ? approach[0][0] : null,
                            approachStartLng: approach.length ? approach[0][1] : null,
                            hasDone1: coords.some(pt => Math.abs(pt[0] - 23.1010) < 0.0002),
                            hasDone2: coords.some(pt => Math.abs(pt[0] - 23.1020) < 0.0002),
                            hasDone6: coords.some(pt => Math.abs(pt[0] - 23.1060) < 0.0002),
                            hasSkip4: coords.some(pt => Math.abs(pt[0] - 23.1040) < 0.0002),
                            hasSkip7: coords.some(pt => Math.abs(pt[0] - 23.1070) < 0.0002),
                            hasPend5: coords.some(pt => Math.abs(pt[0] - 23.1050) < 0.0002),
                            hasPend20: coords.some(pt => Math.abs(pt[0] - 23.1200) < 0.0002),
                            stats: truckStats['33'],
                        };
                    }""")

                st_init = _check_20_state()
                assert st_init['markerCount'] == 13
                assert st_init['markerIds'] == sorted(str(x) for x in expected_remaining_ids)
                assert st_init['hasStopsLine'] is True
                assert st_init['hasApproachLine'] is True
                assert abs(st_init['approachStartLat'] - 23.1025) < 0.001
                assert st_init['hasDone1'] is False and st_init['hasDone2'] is False and st_init['hasDone6'] is False
                assert st_init['hasSkip4'] is False and st_init['hasSkip7'] is False
                assert st_init['hasPend5'] is True and st_init['hasPend20'] is True
                assert st_init['stats']['comp'] == 5 and st_init['stats']['skip'] == 2 and st_init['stats']['left'] == 13

                # Repeat after Firebase reconnect
                page.evaluate("() => { window._setFbConnected(false); window._setFbConnected(true); window.renderProgress(); }")
                st_reconn = _check_20_state()
                assert st_reconn['markerCount'] == 13 and st_reconn['hasDone1'] is False and st_reconn['hasSkip4'] is False

                # Repeat after full page reload
                page.reload(wait_until='domcontentloaded')
                page.wait_for_function(
                    "() => window._firebaseAuthReady === true && document.querySelector('[data-truck-card-slot=\"33\"] .btn-route-toggle')",
                    timeout=12000,
                )
                page.click('[data-truck-card-slot="33"] .btn-route-toggle')
                page.wait_for_function(
                    "() => typeof activeRouteLayers !== 'undefined' && activeRouteLayers['33'] && activeRouteLayers['33'].stopsLine && activeRouteLayers['33'].approachLine",
                    timeout=12000,
                )
                st_reload = _check_20_state()
                assert st_reload['markerCount'] == 13 and st_reload['hasDone1'] is False and st_reload['hasSkip7'] is False

                # Complete all remaining 13 stops -> remaining route & markers clear cleanly
                all_rem_patch = {f"{cid}/status": "COMPLETED" for cid in expected_remaining_ids}
                page.evaluate("(patch) => window._applyFbUpdate('routes/route_33/stops', patch)", all_rem_patch)
                page.wait_for_function(
                    "() => truckStats['33'] && truckStats['33'].left === 0 && !activeRouteLayers['33'].stopsLine && !activeRouteLayers['33'].approachLine",
                    timeout=8000,
                )
                page.evaluate("() => window.cleanupLiveTracking()")
            ctx.close()
            browser.close()
    finally:
        server.shutdown()
        with app.app_context():
            Customer.query.filter_by(truck_id=33).delete(synchronize_session=False)
            DriverLiveState.query.filter_by(truck_id=33).delete(synchronize_session=False)
            Metadata.query.filter(Metadata.key.like('route_geo_33_%')).delete(synchronize_session=False)
            db.session.commit()
