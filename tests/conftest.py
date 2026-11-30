import pytest
from waste_route_optimizer import app

@pytest.fixture(autouse=True)
def app_testing_mode():
    orig_testing = app.config.get('TESTING', False)
    app.config['TESTING'] = True
    yield
    app.config['TESTING'] = orig_testing
