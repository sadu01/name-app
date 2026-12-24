import os

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["FRONTEND_ORIGINS"] = "http://testserver"
os.environ["HOTEL_JWT_SECRET_KEY"] = "test-only-hotel-jwt-secret-key-at-least-32-bytes"

import pytest
from fastapi.testclient import TestClient

from main import app


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client
