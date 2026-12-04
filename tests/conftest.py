import os
import tempfile
import pytest

_TEST_DB_FD, _TEST_DB_PATH = tempfile.mkstemp(prefix='trashtrekyx_pytest_', suffix='.db')
os.close(_TEST_DB_FD)
os.environ.setdefault('DATABASE_URL', f'sqlite:///{_TEST_DB_PATH}')

from waste_route_optimizer import app, db, User, Truck


@pytest.fixture(autouse=True, scope='session')
def _cleanup_pytest_temp_db():
    yield
    try:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
    except Exception:
        pass
    try:
        if os.path.exists(_TEST_DB_PATH):
            os.remove(_TEST_DB_PATH)
    except Exception:
        pass


@pytest.fixture(autouse=True, scope='module')
def _isolate_module_drivers():
    """Ensure leftover DRIVER/Truck rows from earlier test modules do not collide on truck_id."""
    with app.app_context():
        User.query.filter(User.role == 'DRIVER').delete(synchronize_session=False)
        Truck.query.delete(synchronize_session=False)
        db.session.commit()
    yield


@pytest.fixture(autouse=True)
def app_testing_mode():
    orig_testing = app.config.get('TESTING', False)
    app.config['TESTING'] = True
    yield
    app.config['TESTING'] = orig_testing
