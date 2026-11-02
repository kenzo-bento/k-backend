"""Shared setup for the K. backend tests.

Tests run against their own SQLite database, ``backend/db/test.db``. It is
recreated empty for every test and deleted when the session ends; the real
database (``db/k.db``) is never opened.

Environment variables are pinned here, before any app module is imported.
Modules read their configuration at import time, and ``load_dotenv`` never
overrides a variable that is already set, so ``.env`` cannot leak real
Google credentials, an Anthropic key or LangSmith tracing into a test run.
No test talks to Google or to a model: Google is replaced by
``FakeCalendar`` and the agent pipeline by stubs.
"""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from cryptography.fernet import Fernet

BACKEND_DIR = Path(__file__).resolve().parents[2]
TEST_DB = BACKEND_DIR / "db" / "test.db"

os.environ.update({
    "SQLITE_DB": str(TEST_DB),
    "SECRET_KEY": "test-secret-key-not-for-production",
    "ANTHROPIC_API_KEY": "test-anthropic-key",
    "LANGSMITH_TRACING": "false",
    "LANGCHAIN_TRACING_V2": "false",
    "GOOGLE_CLIENT_ID": "test-client-id",
    "GOOGLE_CLIENT_SECRET": "test-client-secret",
    "GOOGLE_REDIRECT_URI": "http://localhost:8000/google/callback",
    "OAUTH_STATE_SECRET": "test-oauth-state-secret-0123456789",
    "GOOGLE_TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode(),
    "GOOGLE_WEBHOOK_URL": "https://k.test/google/webhook",
    "FRONTEND_URL": "http://localhost:5173",
})

import pytest
from googleapiclient.errors import HttpError

import data
import data.integration as integration_data
import data.task as task_data
import service.integration as integration_service
import service.user as user_service
from model.task import TaskCreate
from model.user import UserCreate

UTC = timezone.utc


def _remove_test_db() -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(f"{TEST_DB}{suffix}").unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def test_db():
    """A fresh, empty test database for every test."""
    _remove_test_db()
    data.init_db()
    yield TEST_DB


@pytest.fixture(scope="session", autouse=True)
def _cleanup_test_db():
    yield
    _remove_test_db()


@pytest.fixture
def conn():
    connection = data.get_db()
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def now() -> datetime:
    """The current instant, truncated to the minute for readable times."""
    return datetime.now(UTC).replace(second=0, microsecond=0)


# --- users and tasks --------------------------------------------------------

@pytest.fixture
def make_user(conn):
    counter = iter(range(1, 10_000))

    def make(name: str | None = None, password: str = "correct-horse", tz: str = "UTC"):
        index = next(counter)
        name = name or f"user{index}"
        return user_service.create(
            conn,
            UserCreate(name=name, email=f"{name}@example.com", password=password, timezone=tz),
        )

    return make


@pytest.fixture
def user(make_user):
    return make_user("alice")


@pytest.fixture
def make_task(conn, now):
    """Insert a task starting ``hours`` from now and lasting ``length`` hours."""

    def make(
        user_id: int,
        name: str = "Task",
        hours: float = 24,
        length: float = 1,
        fixed: bool = False,
        priority: int = 3,
        category: str = "work",
        **kwargs,
    ):
        start = now + timedelta(hours=hours)
        new = TaskCreate(
            name=name,
            start_time=start,
            end_time=start + timedelta(hours=length),
            priority=priority,
            fixed=fixed,
            category=category,
        )
        with conn:
            return task_data.create(conn, [new], user_id, **kwargs)[0]

    return make


@pytest.fixture
def auth_headers():
    def headers(user) -> dict:
        token = user_service.create_access_token({"sub": str(user.user_id)})
        return {"Authorization": f"Bearer {token}"}

    return headers


# --- Google Calendar ---------------------------------------------------------

def google_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def http_error(status: int) -> HttpError:
    return HttpError(SimpleNamespace(status=status, reason=f"HTTP {status}"), b"")


class _Request:
    def __init__(self, run):
        self._run = run

    def execute(self):
        return self._run()


class FakeCalendar:
    """In-memory stand-in for the Calendar API client.

    ``changes`` is what the next ``events().list`` returns. ``store`` holds
    events created or patched through the API. Set ``fail[method] = status``
    to make a method raise ``HttpError``, and ``token_gone`` to make any
    request carrying a sync token fail with 410.
    """

    def __init__(self):
        self.changes: list[dict] = []
        self.store: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.fail: dict[str, int] = {}
        self.token_gone = False
        self._next_id = 0

    def events(self):
        return self

    def channels(self):
        return self

    def called(self, method: str) -> list[tuple]:
        return [call for call in self.calls if call[0] == method]

    def _new_id(self, prefix: str) -> str:
        self._next_id += 1
        return f"{prefix}-{self._next_id}"

    def _maybe_fail(self, method: str):
        if method in self.fail:
            raise http_error(self.fail[method])

    def list(self, **params):
        self.calls.append(("list", params.get("syncToken")))

        def run():
            self._maybe_fail("list")
            if self.token_gone and params.get("syncToken"):
                raise http_error(410)
            return {"items": list(self.changes), "nextSyncToken": self._new_id("sync-token")}

        return _Request(run)

    def insert(self, calendarId, body):
        def run():
            self._maybe_fail("insert")
            event_id = self._new_id("evt")
            event = {**body, "id": event_id, "status": "confirmed",
                     "updated": google_time(datetime.now(UTC))}
            self.store[event_id] = event
            self.calls.append(("insert", event_id, body))
            return event

        return _Request(run)

    def patch(self, calendarId, eventId, body):
        def run():
            self.calls.append(("patch", eventId, body))
            self._maybe_fail("patch")
            if eventId not in self.store:
                raise http_error(404)
            self.store[eventId].update(body, updated=google_time(datetime.now(UTC)))
            return self.store[eventId]

        return _Request(run)

    def delete(self, calendarId, eventId):
        def run():
            self.calls.append(("delete", eventId))
            self._maybe_fail("delete")
            self.store.pop(eventId, None)

        return _Request(run)

    def watch(self, calendarId, body):
        def run():
            self.calls.append(("watch", body["id"]))
            self._maybe_fail("watch")
            expiration = datetime.now(UTC) + timedelta(days=7)
            return {"id": body["id"], "resourceId": "resource-1",
                    "expiration": str(int(expiration.timestamp() * 1000))}

        return _Request(run)

    def stop(self, body):
        def run():
            self.calls.append(("stop", body["id"]))

        return _Request(run)


@pytest.fixture
def fake_google(monkeypatch):
    """Route every Google call to a ``FakeCalendar``; record token revocations."""
    fake = FakeCalendar()
    fake.revoked = []

    monkeypatch.setattr(integration_service, "_get_credentials", lambda conn, integration: object())
    monkeypatch.setattr(integration_service, "_build_service", lambda credentials: fake)
    monkeypatch.setattr(
        integration_service.requests, "post",
        lambda url, params=None, timeout=None: fake.revoked.append(params["token"]),
    )
    return fake


@pytest.fixture
def connect_google(conn):
    """Store a Google integration for a user, as the OAuth callback would."""

    def connect(user_id: int, refresh_token: str = "refresh-token"):
        with conn:
            integration_data.upsert_integration(
                conn, user_id, integration_service._encrypt_token(refresh_token), "primary"
            )

    return connect


@pytest.fixture
def make_event(now):
    """Build a Calendar API event; ``hours`` is the start relative to now."""

    def make(
        event_id: str,
        hours: float = 24,
        length: float = 1,
        summary: str | None = None,
        updated: datetime | None = None,
        status: str = "confirmed",
        k_task_id: int | None = None,
        all_day: bool = False,
    ) -> dict:
        start = now + timedelta(hours=hours)
        end = start + timedelta(hours=length)
        event = {
            "id": event_id,
            "status": status,
            "summary": summary if summary is not None else event_id,
            "updated": google_time(updated or now),
        }
        if all_day:
            event["start"] = {"date": start.date().isoformat()}
            event["end"] = {"date": (start.date() + timedelta(days=1)).isoformat()}
        else:
            event["start"] = {"dateTime": google_time(start)}
            event["end"] = {"dateTime": google_time(end)}
        if k_task_id is not None:
            event["extendedProperties"] = {"private": {"k_task_id": str(k_task_id)}}
        return event

    return make
