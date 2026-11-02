"""Web-layer unit tests: each router on a bare app, services stubbed.

These check HTTP behaviour only (status codes, redirects, cookies, auth).
Business logic is covered by the service tests and, end to end, by the
tests in ``test/full``.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from auth import get_current_user
from limiter import limiter
from model.user import User

CURRENT_USER = User(user_id=1, name="alice", email="alice@example.com", timezone="Europe/London")


@pytest.fixture
def client_for():
    """A TestClient for ``router``, logged in as CURRENT_USER unless ``authed=False``."""

    def make(router, authed: bool = True) -> TestClient:
        app = FastAPI()
        app.state.limiter = limiter
        app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
        app.include_router(router)
        if authed:
            app.dependency_overrides[get_current_user] = lambda: CURRENT_USER
        limiter.reset()
        return TestClient(app, base_url="http://localhost:8000", follow_redirects=False)

    return make


@pytest.fixture
def stub(monkeypatch):
    """Replace ``module.name`` with a function returning or raising ``result``.

    Returns the list of (args, kwargs) the stub was called with.
    """

    def install(module, name, result=None):
        calls = []

        def fake(*args, **kwargs):
            calls.append((args, kwargs))
            if isinstance(result, BaseException):
                raise result
            return result

        monkeypatch.setattr(module, name, fake)
        return calls

    return install
