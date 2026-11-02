"""End-to-end tests through ``main.app`` on the test database.

Everything is real (routers, auth, services, data, validation) except the
two external systems: Google Calendar (FakeCalendar) and the language
models (agent stubs). The app's lifespan, which starts the channel-renewal
scheduler, is not run.
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main
from limiter import limiter

PASSWORD = "correct-horse-battery"
FULL_DIR = Path(__file__).parent


def pytest_collection_modifyitems(items):
    # This hook sees every collected test, not just this folder's.
    for item in items:
        if FULL_DIR in item.path.parents:
            item.add_marker(pytest.mark.integration)


@pytest.fixture
def password() -> str:
    return PASSWORD


@pytest.fixture
def client():
    limiter.reset()
    return TestClient(main.app, base_url="http://localhost:8000", follow_redirects=False)


@pytest.fixture
def register(client):
    """Register a user over HTTP and log in; returns (user json, auth headers)."""

    def make(name: str = "alice", timezone: str = "UTC"):
        response = client.post("/user/", json={
            "name": name, "email": f"{name}@example.com", "password": PASSWORD, "timezone": timezone,
        })
        assert response.status_code == 201, response.text
        token = client.post("/user/token", data={"username": name, "password": PASSWORD})
        assert token.status_code == 200, token.text
        return response.json(), {"Authorization": f"Bearer {token.json()['access_token']}"}

    return make
