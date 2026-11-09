"""Shared setup for the K. backend tests.

Tests run against the Postgres database at ``TEST_DATABASE_URL``, in their
own schema, ``k_test``. The schema is recreated and migrated when the session
starts, emptied before every test, and dropped when the session ends; no
other schema is touched, so the URL may point at the app's own database.

Environment variables are pinned here, before any app module is imported.
Modules read their configuration at import time, and ``load_dotenv`` never
overrides a variable that is already set, so ``.env`` cannot leak real
Google credentials, an Anthropic key or LangSmith tracing into a test run.
No test talks to Google or to a model: Google is replaced by
``FakeCalendar`` and the agent pipeline by stubs.
"""

import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from cryptography.fernet import Fernet

TEST_SCHEMA = "k_test"

os.environ.update({
    "DATABASE_URL": os.environ.get("TEST_DATABASE_URL", ""),
    "DATABASE_SCHEMA": TEST_SCHEMA,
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
    # An empty DSN disables Sentry, so test failures are never reported.
    "SENTRY_DSN": "",
    # No embeddings provider: tests that need vectors fake them.
    "GEMINI_API_KEY": "",
    "GOOGLE_API_KEY": "",
})

import pytest
from googleapiclient.errors import HttpError
from psycopg import sql

if not os.environ["DATABASE_URL"]:
    pytest.exit("Set TEST_DATABASE_URL to a Postgres URL to run the tests", returncode=4)

import data
import data.integration as integration_data
import data.task as task_data
import service.integration as integration_service
import service.user as user_service
from model.task import TaskCreate
from model.user import UserCreate

UTC = timezone.utc


def _run(statement) -> None:
    conn = data.get_db()
    try:
        with conn:
            conn.execute(statement)
    finally:
        conn.close()


def _drop_test_schema() -> None:
    _run(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(TEST_SCHEMA)))


# Importing main migrates the database, so the schema has to exist before
# any test module is collected, not just before the first test runs.
_drop_test_schema()
_run(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(TEST_SCHEMA)))
data.init_db()


@pytest.fixture(autouse=True)
def test_db():
    """Empty every table, and restart its ids, before each test."""
    conn = data.get_db()
    try:
        with conn:
            tables = [
                row[0] for row in conn.execute(
                    "SELECT tablename FROM pg_tables"
                    " WHERE schemaname = %s AND tablename <> 'schema_migrations'",
                    (TEST_SCHEMA,),
                )
            ]
            conn.execute(sql.SQL("TRUNCATE {} RESTART IDENTITY CASCADE").format(
                sql.SQL(", ").join(sql.Identifier(TEST_SCHEMA, name) for name in tables)
            ))
    finally:
        conn.close()
    yield


@pytest.fixture(scope="session", autouse=True)
def _cleanup_test_db():
    yield
    _drop_test_schema()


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


@pytest.fixture
def sse_events():
    """Parse a Server-Sent Events response body into [(event, data), ...].

    ``data`` is the JSON-decoded payload. /prompt streams its progress this
    way, so its tests read the whole stream and inspect the events.
    """

    def parse(response) -> list[tuple[str, object]]:
        events = []
        for block in response.text.replace("\r\n", "\n").split("\n\n"):
            event, data_lines = "message", []
            for line in block.splitlines():
                if line.startswith("event:"):
                    event = line[len("event:"):].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[len("data:"):].lstrip())
            if data_lines:
                events.append((event, json.loads("\n".join(data_lines))))
        return events

    return parse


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
        # Overrides of single instances of recurring events, by instance id.
        self.instances: dict[str, dict] = {}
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
            if eventId in self.store:
                self.store[eventId].update(body, updated=google_time(datetime.now(UTC)))
                return self.store[eventId]
            # An instance of a recurring event: "<series id>_<start>".
            series, _, start = eventId.rpartition("_")
            if series in self.store and "recurrence" in self.store[series]:
                override = {**self.instances.get(eventId, {}), **body, "id": eventId,
                            "recurringEventId": series, "updated": google_time(datetime.now(UTC))}
                self.instances[eventId] = override
                return override
            raise http_error(404)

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
