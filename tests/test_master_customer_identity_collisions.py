import json
import pytest

from waste_route_optimizer import (
    Customer,
    MasterCustomer,
    SavedTemplate,
    User,
    app,
    db,
    migrate_saved_template_customers_to_master,
)


@pytest.fixture
def collision_env():
    app.config['TESTING'] = True
    app.config['ENABLE_RTDB_SYNC_IN_TESTS'] = False
    with app.app_context():
        db.create_all()
        Customer.query.delete()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username.in_(['col_adm', 'col_drv1', 'col_drv2'])).delete(synchronize_session=False)
        db.session.commit()

        adm = User(username='col_adm', name='Col Admin', role='ADMIN', is_active=True, is_superadmin=True)
        adm.set_password('ColAdm!1')
        drv1 = User(username='col_drv1', name='Col Driver 1', role='DRIVER', is_active=True, truck_id=101)
        drv1.set_password('ColDrv1!1')
        drv2 = User(username='col_drv2', name='Col Driver 2', role='DRIVER', is_active=True, truck_id=102)
        drv2.set_password('ColDrv2!1')
        db.session.add_all([adm, drv1, drv2])
        db.session.commit()

        yield {'adm_id': adm.id, 'drv1_id': drv1.id, 'drv2_id': drv2.id}

        Customer.query.delete()
        MasterCustomer.query.delete()
        SavedTemplate.query.delete()
        User.query.filter(User.username.in_(['col_adm', 'col_drv1', 'col_drv2'])).delete(synchronize_session=False)
        db.session.commit()


def _adm_client(adm_id):
    c = app.test_client()
    with c.session_transaction() as s:
        s['user_id'] = adm_id
        s['username'] = 'col_adm'
        s['role'] = 'ADMIN'
    return c


def test_assign_driver_never_derives_master_id_from_local_customer_id(collision_env):
    with app.app_context():
        mc = MasterCustomer(
            id=1,
            name='Existing Master One',
            address='10 Master Street',
            phone='9800000001',
            customer_status='ACTIVE',
        )
        t1 = SavedTemplate(
            name='Col_T1',
            is_assigned_instance=False,
            customers_json=json.dumps([
                {
                    'id': 1,
                    'name': 'Unrelated Stop A',
                    'address': '101 Alpha Road',
                    'phone': '9811111111',
                    'lat': 23.01,
                    'lng': 72.51,
                    'truck_id': 1,
                    'stop_number': 1,
                }
            ]),
        )
        t2 = SavedTemplate(
            name='Col_T2',
            is_assigned_instance=False,
            customers_json=json.dumps([
                {
                    'id': 1,
                    'name': 'Unrelated Stop B',
                    'address': '202 Beta Road',
                    'phone': '9822222222',
                    'lat': 23.02,
                    'lng': 72.52,
                    'truck_id': 1,
                    'stop_number': 1,
                }
            ]),
        )
        db.session.add_all([mc, t1, t2])
        db.session.commit()
        t1_id, t2_id = t1.id, t2.id

    client = _adm_client(collision_env['adm_id'])
    r1 = client.post('/api/assign_route', json={'driver_id': collision_env['drv1_id'], 'template_id': t1_id, 'truck_id': 101})
    assert r1.status_code == 200
    r2 = client.post('/api/assign_route', json={'driver_id': collision_env['drv2_id'], 'template_id': t2_id, 'truck_id': 102})
    assert r2.status_code == 200

    with app.app_context():
        c1 = Customer.query.filter_by(truck_id=101).first()
        c2 = Customer.query.filter_by(truck_id=102).first()
        assert c1 is not None and c2 is not None
        assert c1.master_customer_id is None
        assert c2.master_customer_id is None


def test_migration_splits_collided_same_template_shared_location_stops_and_is_idempotent(collision_env):
    with app.app_context():
        # Pre-existing MasterCustomer #10 for Flat 101 at Shared Society
        mc = MasterCustomer(
            id=10,
            name='Resident 101',
            address='Flat 101, Shared Society',
            phone='9800000101',
            location_url='https://www.google.com/maps?q=23.0500,72.5500',
            google_maps_url='https://www.google.com/maps?q=23.0500,72.5500',
            lat=23.0500,
            lng=72.5500,
            customer_status='ACTIVE',
        )
        # Same template has 3 distinct flats all sharing coords/Maps URL AND accidentally pointing to master_customer_id=10
        tpl = SavedTemplate(
            name='Col_SameSoc',
            is_assigned_instance=False,
            customers_json=json.dumps([
                {
                    'id': 10,
                    'master_customer_id': 10,
                    'name': 'Resident 101',
                    'address': 'Flat 101, Shared Society',
                    'phone': '9800000101',
                    'location_url': 'https://www.google.com/maps?q=23.0500,72.5500',
                    'google_maps_url': 'https://www.google.com/maps?q=23.0500,72.5500',
                    'lat': 23.0500,
                    'lng': 72.5500,
                    'stop_number': 1,
                },
                {
                    'id': 11,
                    'master_customer_id': 10,
                    'name': 'Resident 102',
                    'address': 'Flat 102, Shared Society',
                    'phone': '9800000102',
                    'location_url': 'https://www.google.com/maps?q=23.0500,72.5500',
                    'google_maps_url': 'https://www.google.com/maps?q=23.0500,72.5500',
                    'lat': 23.0500,
                    'lng': 72.5500,
                    'stop_number': 2,
                },
                {
                    'id': 12,
                    'master_customer_id': 10,
                    'name': 'Resident 103',
                    'address': 'Flat 103, Shared Society',
                    'phone': '9800000103',
                    'location_url': 'https://www.google.com/maps?q=23.0500,72.5500',
                    'google_maps_url': 'https://www.google.com/maps?q=23.0500,72.5500',
                    'lat': 23.0500,
                    'lng': 72.5500,
                    'stop_number': 3,
                },
            ]),
        )
        db.session.add_all([mc, tpl])
        db.session.commit()

        stats1 = migrate_saved_template_customers_to_master()
        assert stats1['success'] is True

        mcs = MasterCustomer.query.order_by(MasterCustomer.id.asc()).all()
        assert len(mcs) == 3
        assert {m.name for m in mcs} == {'Resident 101', 'Resident 102', 'Resident 103'}
        assert {m.address for m in mcs} == {
            'Flat 101, Shared Society',
            'Flat 102, Shared Society',
            'Flat 103, Shared Society',
        }

        refreshed = SavedTemplate.query.filter_by(name='Col_SameSoc').first()
        stops = json.loads(refreshed.customers_json)
        assert len({s['master_customer_id'] for s in stops}) == 3
        assert stops[0]['master_customer_id'] == 10

        # Re-running migration must be strictly idempotent (no new records created)
        stats2 = migrate_saved_template_customers_to_master()
        assert stats2['success'] is True
        assert stats2['total_created'] == 0
        assert MasterCustomer.query.count() == 3


def test_sync_master_customer_does_not_overwrite_unrelated_collided_stop(collision_env):
    with app.app_context():
        mc = MasterCustomer(
            id=20,
            name='True Owner',
            address='20 True Lane',
            phone='9833333333',
            customer_status='ACTIVE',
        )
        tpl = SavedTemplate(
            name='Col_SyncGuard',
            is_assigned_instance=False,
            customers_json=json.dumps([
                {'id': 20, 'master_customer_id': 20, 'name': 'True Owner', 'address': '20 True Lane', 'phone': '9833333333'},
                {'id': 21, 'master_customer_id': 20, 'name': 'Collided Other', 'address': '21 Other Lane', 'phone': '9844444444'},
            ]),
        )
        db.session.add_all([mc, tpl])
        db.session.commit()

    client = _adm_client(collision_env['adm_id'])
    resp = client.put('/api/master_customers/20', json={'name': 'True Owner Updated', 'phone': '9833333339'})
    assert resp.status_code == 200

    with app.app_context():
        tpl = SavedTemplate.query.filter_by(name='Col_SyncGuard').first()
        stops = json.loads(tpl.customers_json)
        assert stops[0]['name'] == 'True Owner Updated'
        assert stops[0]['phone'] == '9833333339'
        assert stops[1]['name'] == 'Collided Other'
        assert stops[1]['address'] == '21 Other Lane'
        assert stops[1]['phone'] == '9844444444'


def test_synthetic_production_pattern_19_groups_74_occurrences_244_distinct_stops(collision_env):
    """
    Reproduce the exact production collision topology:
    - 189 initial MasterCustomer records
    - 19 shared-location groups totaling 74 source occurrences (55 collided onto those 19 IDs)
    - 170 single-occurrence stops
    - 244 distinct stops overall across 3 source templates
    Verify migration resolves all 244 distinct stops to 244 distinct MasterCustomer IDs.
    """
    group_sizes = [3, 6, 3, 2, 2, 11, 2, 2, 2, 2, 3, 2, 7, 2, 5, 5, 11, 2, 2]
    assert len(group_sizes) == 19
    assert sum(group_sizes) == 74

    with app.app_context():
        mcs = []
        tpl_stops = [[], [], []]
        next_mc_id = 1
        stop_seq = 1

        # 19 shared-location groups (9 in T0, 6 in T1, 4 in T2)
        group_tpl_map = [0]*9 + [1]*6 + [2]*4
        for g_idx, (size, t_idx) in enumerate(zip(group_sizes, group_tpl_map), start=1):
            lat = 23.0200 + g_idx * 0.001
            lng = 72.5200 + g_idx * 0.001
            url = f'https://www.google.com/maps?q={lat:.4f},{lng:.4f}'
            primary_id = next_mc_id
            next_mc_id += 1
            mcs.append(MasterCustomer(
                id=primary_id,
                name=f'Group {g_idx} Flat 1',
                address=f'Flat 1, Society {g_idx}',
                phone=f'980{g_idx:02d}00001',
                location_url=url,
                google_maps_url=url,
                lat=lat,
                lng=lng,
                customer_status='ACTIVE',
            ))
            for flat_num in range(1, size + 1):
                tpl_stops[t_idx].append({
                    'id': stop_seq,
                    'master_customer_id': primary_id,  # All flats in group collided onto primary_id
                    'name': f'Group {g_idx} Flat {flat_num}',
                    'address': f'Flat {flat_num}, Society {g_idx}',
                    'phone': f'980{g_idx:02d}{flat_num:05d}',
                    'location_url': url,
                    'google_maps_url': url,
                    'lat': lat,
                    'lng': lng,
                    'stop_number': len(tpl_stops[t_idx]) + 1,
                })
                stop_seq += 1

        # 170 single-occurrence stops distributed across the 3 templates
        for s_idx in range(1, 171):
            mc_id = next_mc_id
            next_mc_id += 1
            lat = 23.1000 + s_idx * 0.0005
            lng = 72.6000 + s_idx * 0.0005
            url = f'https://www.google.com/maps?q={lat:.4f},{lng:.4f}'
            mcs.append(MasterCustomer(
                id=mc_id,
                name=f'Single Stop {s_idx}',
                address=f'{s_idx} Standalone Ave',
                phone=f'98900{s_idx:05d}',
                location_url=url,
                google_maps_url=url,
                lat=lat,
                lng=lng,
                customer_status='ACTIVE',
            ))
            t_idx = s_idx % 3
            tpl_stops[t_idx].append({
                'id': stop_seq,
                'master_customer_id': mc_id,
                'name': f'Single Stop {s_idx}',
                'address': f'{s_idx} Standalone Ave',
                'phone': f'98900{s_idx:05d}',
                'location_url': url,
                'google_maps_url': url,
                'lat': lat,
                'lng': lng,
                'stop_number': len(tpl_stops[t_idx]) + 1,
            })
            stop_seq += 1

        assert len(mcs) == 189
        assert sum(len(x) for x in tpl_stops) == 244

        db.session.add_all(mcs)
        for t_idx, stops in enumerate(tpl_stops):
            db.session.add(SavedTemplate(
                name=f'ProdPattern_T{t_idx + 1}',
                is_assigned_instance=False,
                customers_json=json.dumps(stops),
            ))
        db.session.commit()

        stats = migrate_saved_template_customers_to_master()
        assert stats['success'] is True
        assert stats['processed'] == 244
        assert MasterCustomer.query.count() == 244

        all_template_mids = set()
        for t_idx in range(3):
            t = SavedTemplate.query.filter_by(name=f'ProdPattern_T{t_idx + 1}').first()
            for s in json.loads(t.customers_json):
                all_template_mids.add(s['master_customer_id'])
        assert len(all_template_mids) == 244

        # Idempotent re-run
        stats_again = migrate_saved_template_customers_to_master()
        assert stats_again['total_created'] == 0
        assert MasterCustomer.query.count() == 244
