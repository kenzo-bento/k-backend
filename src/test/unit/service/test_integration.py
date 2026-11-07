"""service.integration: OAuth, credentials, sync/reconciliation, pushes,
watch channels and disconnect. Google is a FakeCalendar (see conftest)."""

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import google_auth_oauthlib.flow as oauth_flow
import pytest
from google.auth.exceptions import RefreshError
from oauthlib.oauth2.rfc6749.errors import InvalidGrantError

import data.integration as integration_data
import data.mapping as mapping
import data.task as task_data
import data.watch_channels as watch_channels
import data.xtasks as xtasks
import service.integration as google
from error import Missing
from model.task import TaskUpdate

UTC = timezone.utc


def links(conn, user_id) -> dict[str, int]:
    rows = conn.execute("select google_event_id, task_id from map where user_id = %s", (user_id,))
    return dict(rows.fetchall())


def task_names(conn, user_id) -> list[str]:
    return sorted(t.name for t in task_data.get_all(conn, user_id))


# --- OAuth ---------------------------------------------------------------------

@pytest.fixture
def google_token(monkeypatch):
    """Stub the code exchange; records the PKCE verifier it was given."""
    seen = {}

    def fetch_token(self, **kwargs):
        if seen.get("reject"):
            raise InvalidGrantError()
        seen["code"] = kwargs.get("code")
        seen["code_verifier"] = self.code_verifier
        self.oauth2session.token = {
            "access_token": "access", "token_type": "Bearer", "expires_at": 9_999_999_999,
            **({"refresh_token": seen["refresh_token"]} if seen.get("refresh_token") else {}),
        }

    seen["refresh_token"] = "refresh-from-google"
    monkeypatch.setattr(oauth_flow.Flow, "fetch_token", fetch_token)
    return seen


def start_oauth(user_id):
    url, binding = google.get_authorization_url(user_id)
    query = parse_qs(urlparse(url).query)
    return query, binding


def test_authorization_url_requests_offline_access_with_pkce(user):
    query, binding = start_oauth(user.user_id)

    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["code_challenge_method"] == ["S256"]
    assert google.state_serializer.loads(query["state"][0])["user_id"] == user.user_id
    # The verifier lives only in the cookie binding, never in the URL.
    verifier = google.binding_serializer.loads(binding)["code_verifier"]
    assert verifier not in urlparse(google.get_authorization_url(user.user_id)[0]).query


def test_callback_stores_encrypted_token_and_watches(conn, user, google_token, fake_google):
    query, binding = start_oauth(user.user_id)

    user_id = google.handle_oauth_callback(conn, "the-code", query["state"][0], binding)

    assert user_id == user.user_id
    assert google_token["code"] == "the-code"
    assert google_token["code_verifier"] == google.binding_serializer.loads(binding)["code_verifier"]
    stored = integration_data.get_integration(conn, user.user_id)
    assert stored["refresh_token"] != "refresh-from-google"
    assert google._decrypt_token(stored["refresh_token"]) == "refresh-from-google"
    assert watch_channels.get_by_user_id(conn, user.user_id) is not None
    # The first sync is the web layer's job (background task), not this one.
    assert fake_google.called("list") == []


def test_callback_without_binding_cookie(conn, user, google_token):
    query, _ = start_oauth(user.user_id)
    with pytest.raises(google.OAuthError):
        google.handle_oauth_callback(conn, "code", query["state"][0], None)


def test_callback_with_another_browsers_state(conn, make_user, google_token):
    # An attacker starts the flow for their account and sends the link to a
    # victim, whose browser holds a different binding.
    attacker, victim = make_user("attacker"), make_user("victim")
    attacker_query, _ = start_oauth(attacker.user_id)
    _, victim_binding = start_oauth(victim.user_id)

    with pytest.raises(google.OAuthError):
        google.handle_oauth_callback(conn, "code", attacker_query["state"][0], victim_binding)
    assert integration_data.get_integration(conn, attacker.user_id) is None


def test_callback_with_tampered_state(conn, user, google_token):
    query, binding = start_oauth(user.user_id)
    with pytest.raises(google.OAuthError):
        google.handle_oauth_callback(conn, "code", query["state"][0] + "x", binding)


def test_callback_with_expired_state(conn, user, google_token, monkeypatch):
    query, binding = start_oauth(user.user_id)
    monkeypatch.setattr(google, "OAUTH_MAX_AGE", -1)
    with pytest.raises(google.OAuthError):
        google.handle_oauth_callback(conn, "code", query["state"][0], binding)


def test_callback_when_google_rejects_the_code(conn, user, google_token):
    google_token["reject"] = True
    query, binding = start_oauth(user.user_id)
    with pytest.raises(google.OAuthError):
        google.handle_oauth_callback(conn, "code", query["state"][0], binding)


def test_callback_without_refresh_token_and_no_previous_one(conn, user, google_token):
    google_token["refresh_token"] = None
    query, binding = start_oauth(user.user_id)
    with pytest.raises(google.OAuthError):
        google.handle_oauth_callback(conn, "code", query["state"][0], binding)


def test_callback_without_refresh_token_keeps_the_previous_one(conn, user, google_token, fake_google,
                                                               connect_google):
    connect_google(user.user_id, "old-refresh")
    google_token["refresh_token"] = None
    query, binding = start_oauth(user.user_id)

    google.handle_oauth_callback(conn, "code", query["state"][0], binding)

    stored = integration_data.get_integration(conn, user.user_id)
    assert google._decrypt_token(stored["refresh_token"]) == "old-refresh"


def test_reconnecting_resets_sync_state(conn, user, google_token, fake_google, connect_google):
    connect_google(user.user_id)
    with conn:
        integration_data.set_sync_token(conn, user.user_id, "old-token")
        mapping.create(conn, user.user_id, 1, "old-event")
        watch_channels.create(conn, user.user_id, "old-channel", "res", "tok", 1)
    query, binding = start_oauth(user.user_id)

    google.handle_oauth_callback(conn, "code", query["state"][0], binding)

    assert ("stop", "old-channel") in fake_google.calls
    assert links(conn, user.user_id) == {}
    assert integration_data.get_integration(conn, user.user_id)["sync_token"] is None
    assert watch_channels.get_by_user_id(conn, user.user_id)["channel_id"] != "old-channel"


def test_callback_survives_a_failed_watch(conn, user, google_token, fake_google):
    fake_google.fail["watch"] = 500
    query, binding = start_oauth(user.user_id)

    assert google.handle_oauth_callback(conn, "code", query["state"][0], binding) == user.user_id
    assert integration_data.get_integration(conn, user.user_id) is not None


# --- credentials ---------------------------------------------------------------

def test_revoked_refresh_token_removes_the_integration(conn, user, connect_google, monkeypatch):
    connect_google(user.user_id)

    def refuse(self, request):
        raise RefreshError("invalid_grant")

    monkeypatch.setattr(google.Credentials, "refresh", refuse)

    with pytest.raises(Missing):
        google.get_calendar_service(conn, user.user_id)
    conn.rollback()  # the request's transaction would roll back; the delete must survive
    assert integration_data.get_integration(conn, user.user_id) is None


def test_undecryptable_token_removes_the_integration(conn, user):
    with conn:
        integration_data.upsert_integration(conn, user.user_id, "not-a-fernet-token", "primary")
    with pytest.raises(Missing):
        google.get_calendar_service(conn, user.user_id)
    assert integration_data.get_integration(conn, user.user_id) is None


def test_rotated_refresh_token_is_stored(conn, user, connect_google, monkeypatch):
    connect_google(user.user_id, "first")

    def rotate(self, request):
        self.token = "access"
        self._refresh_token = "second"

    monkeypatch.setattr(google.Credentials, "refresh", rotate)
    google.get_calendar_service(conn, user.user_id)

    stored = integration_data.get_integration(conn, user.user_id)
    assert google._decrypt_token(stored["refresh_token"]) == "second"


def test_not_connected(conn, user):
    assert google.get_connection_status(conn, user.user_id) == {"connected": False}
    with pytest.raises(Missing):
        google.get_calendar_service(conn, user.user_id)


def test_connected(conn, user, connect_google):
    connect_google(user.user_id)
    assert google.get_connection_status(conn, user.user_id) == {"connected": True}


# --- events API wrappers -------------------------------------------------------

def test_task_to_google_event_marks_the_k_task(make_task, user):
    task = make_task(user.user_id, "Essay")
    event = google.task_to_google_event(task)
    assert event["summary"] == "Essay"
    assert event["extendedProperties"]["private"]["k_task_id"] == str(task.id)
    assert datetime.fromisoformat(event["start"]["dateTime"]) == task.start_time


def test_update_google_event_patches_instead_of_replacing(conn, user, make_task, fake_google, connect_google):
    connect_google(user.user_id)
    task = make_task(user.user_id)
    created = google.create_google_event(conn, user.user_id, task)
    fake_google.store[created["id"]]["attendees"] = [{"email": "sam@example.com"}]

    google.update_google_event(conn, user.user_id, created["id"], task)

    assert fake_google.store[created["id"]]["attendees"] == [{"email": "sam@example.com"}]


def test_api_errors_become_google_api_error(conn, user, make_task, fake_google, connect_google):
    connect_google(user.user_id)
    fake_google.fail["insert"] = 403
    with pytest.raises(google.GoogleAPIError) as exc:
        google.create_google_event(conn, user.user_id, make_task(user.user_id))
    assert exc.value.status == 403


def test_delete_of_an_already_deleted_event_is_fine(conn, user, fake_google, connect_google):
    connect_google(user.user_id)
    fake_google.fail["delete"] = 410
    google.delete_google_event(conn, user.user_id, "gone")


def test_fetch_events_defaults_to_the_next_30_days(conn, user, connect_google, monkeypatch):
    connect_google(user.user_id)
    seen = []

    class Pages:
        def events(self):
            return self

        def list(self, **params):
            seen.append(params)
            page = 1 if params["pageToken"] is None else 2
            response = {"items": [{"id": f"p{page}"}]}
            if page == 1:
                response["nextPageToken"] = "next"
            return type("R", (), {"execute": lambda self: response})()

    monkeypatch.setattr(google, "_get_credentials", lambda conn, integration: object())
    monkeypatch.setattr(google, "_build_service", lambda credentials: Pages())

    events = google.fetch_google_events(conn, user.user_id)

    assert [e["id"] for e in events] == ["p1", "p2"]
    start = datetime.fromisoformat(seen[0]["timeMin"])
    end = datetime.fromisoformat(seen[0]["timeMax"])
    assert end - start == timedelta(days=30)


# --- webhook verification ------------------------------------------------------

@pytest.fixture
def channel(conn, user):
    with conn:
        return watch_channels.create(conn, user.user_id, "ch-1", "res-1", "secret-token", 1)


def test_valid_notification(conn, user, channel):
    assert google.verify_watch_notification(conn, "ch-1", "res-1", "secret-token") == user.user_id


@pytest.mark.parametrize("channel_id, resource_id, token", [
    ("ch-unknown", "res-1", "secret-token"),
    ("ch-1", "res-other", "secret-token"),
    ("ch-1", "res-1", "wrong-token"),
    (None, "res-1", "secret-token"),
    ("ch-1", None, "secret-token"),
    ("ch-1", "res-1", None),
])
def test_rejected_notification(conn, channel, channel_id, resource_id, token):
    assert google.verify_watch_notification(conn, channel_id, resource_id, token) is None


# --- incremental sync: importing -----------------------------------------------

@pytest.fixture
def connected(user, connect_google, fake_google):
    connect_google(user.user_id)
    return fake_google


def sync(conn, user):
    return google.sync_google_changes(conn, user.user_id)


def test_first_sync_is_a_full_listing_and_stores_the_token(conn, user, connected):
    sync(conn, user)
    assert connected.called("list") == [("list", None)]
    token = integration_data.get_integration(conn, user.user_id)["sync_token"]
    assert token

    sync(conn, user)
    assert connected.called("list")[-1] == ("list", token)


def test_imports_future_timed_events_as_fixed_tasks(conn, user, connected, make_event):
    connected.changes = [make_event("evt-1", hours=5, summary="Dentist")]

    assert sync(conn, user) == {"imported": 1}

    [task] = task_data.get_all(conn, user.user_id)
    assert (task.name, task.fixed, task.priority, task.category) == ("Dentist", True, 3, "personal")
    assert task.source == "evt-1"
    assert links(conn, user.user_id) == {"evt-1": task.id}


def test_untitled_event_is_imported_as_busy(conn, user, connected, make_event):
    connected.changes = [make_event("evt-1", summary="")]
    sync(conn, user)
    assert task_names(conn, user.user_id) == ["Busy"]


def test_skips_what_a_task_cannot_hold(conn, user, connected, make_event):
    connected.changes = [
        make_event("past", hours=-48),
        make_event("zero-length", length=0),
        make_event("deleted-unknown", status="cancelled"),
    ]

    assert sync(conn, user) == {"ignored": 3}
    assert task_data.get_all(conn, user.user_id) == []


def test_an_all_day_event_is_imported_as_an_all_day_task_not_a_timed_one(conn, user, connected, make_event):
    import data.all_day as all_day_data
    connected.changes = [make_event("all-day", all_day=True)]

    assert sync(conn, user) == {"imported": 1}
    assert task_data.get_all(conn, user.user_id) == []
    [item] = all_day_data.get_all(conn, user.user_id)
    assert (item.name, item.source) == ("all-day", "all-day")


def test_replaying_the_same_changes_is_harmless(conn, user, connected, make_event):
    connected.changes = [make_event("evt-1")]
    sync(conn, user)
    assert sync(conn, user) == {"unchanged": 1}
    assert len(task_data.get_all(conn, user.user_id)) == 1


def test_expired_sync_token_triggers_a_full_sync(conn, user, connected, make_event):
    sync(conn, user)
    connected.token_gone = True
    connected.changes = [make_event("evt-1")]

    assert sync(conn, user) == {"imported": 1}
    assert connected.called("list")[-1] == ("list", None)


def test_failed_listing_keeps_the_old_token(conn, user, connected):
    sync(conn, user)
    token = integration_data.get_integration(conn, user.user_id)["sync_token"]
    connected.fail["list"] = 500

    with pytest.raises(google.GoogleAPIError):
        sync(conn, user)
    assert integration_data.get_integration(conn, user.user_id)["sync_token"] == token


def test_sync_when_not_connected(conn, user):
    with pytest.raises(Missing):
        sync(conn, user)


def test_run_incremental_sync_never_raises(user, monkeypatch):
    def boom(conn, user_id):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(google, "sync_google_changes", boom)
    google.run_incremental_sync(user.user_id)  # logged, not raised
    google.run_incremental_sync(999)


# --- incremental sync: reconciling linked events -------------------------------

@pytest.fixture
def imported(conn, user, connected, make_event, now):
    """One event imported at ``now``; returns the task."""
    connected.changes = [make_event("evt-1", hours=5, summary="Dentist", updated=now)]
    sync(conn, user)
    return task_data.get_by_source(conn, user.user_id, "evt-1")


def test_google_newer_is_pulled(conn, user, connected, make_event, imported, now):
    later = now + timedelta(hours=1)
    connected.changes = [make_event("evt-1", hours=8, summary="Dentist (moved)", updated=later)]

    assert sync(conn, user) == {"pulled": 1}

    task = task_data.get_one(conn, imported.id, user.user_id)
    assert task.name == "Dentist (moved)"
    assert task.start_time == now + timedelta(hours=8)
    assert task.updated_at == later


def test_k_newer_is_pushed(conn, user, connected, make_event, imported, now):
    with conn:
        task_data.modify(conn, imported.id, TaskUpdate(name="Renamed in K", fixed=True), user.user_id,
                         updated_at=now + timedelta(hours=2))
    connected.store["evt-1"] = {"id": "evt-1"}
    connected.changes = [make_event("evt-1", summary="Dentist", updated=now + timedelta(hours=1))]

    assert sync(conn, user) == {"pushed": 1}

    [(_, event_id, body)] = connected.called("patch")
    assert (event_id, body["summary"]) == ("evt-1", "Renamed in K")
    task = task_data.get_one(conn, imported.id, user.user_id)
    pushed_at = datetime.fromisoformat(connected.store["evt-1"]["updated"])
    assert task.updated_at == pushed_at


def test_cancelled_in_google_deletes_and_archives(conn, user, connected, make_event, imported, now):
    connected.changes = [{"id": "evt-1", "status": "cancelled",
                          "updated": (now + timedelta(hours=1)).isoformat()}]

    assert sync(conn, user) == {"deleted": 1}

    with pytest.raises(Missing):
        task_data.get_one(conn, imported.id, user.user_id)
    assert xtasks.is_deleted_event(conn, user.user_id, "evt-1")
    assert links(conn, user.user_id) == {}


def test_cancelled_in_google_without_timestamp_still_deletes(conn, user, connected, imported):
    connected.changes = [{"id": "evt-1", "status": "cancelled"}]
    assert sync(conn, user) == {"deleted": 1}


def test_cancelled_in_google_but_edited_later_in_k_is_recreated(conn, user, connected, imported, now):
    with conn:
        task_data.modify(conn, imported.id, TaskUpdate(name="Still needed", fixed=True), user.user_id,
                         updated_at=now + timedelta(hours=2))
    connected.changes = [{"id": "evt-1", "status": "cancelled",
                          "updated": (now + timedelta(hours=1)).isoformat()}]

    assert sync(conn, user) == {"pushed": 1}

    [(_, new_event_id, body)] = connected.called("insert")
    assert body["summary"] == "Still needed"
    assert links(conn, user.user_id) == {new_event_id: imported.id}


def test_linked_event_turned_all_day_becomes_an_all_day_task(conn, user, connected, make_event, imported, now):
    import data.all_day as all_day_data
    connected.changes = [make_event("evt-1", all_day=True, updated=now + timedelta(hours=1))]

    assert sync(conn, user) == {"converted": 1}
    assert task_data.get_all(conn, user.user_id) == []
    [item] = all_day_data.get_all(conn, user.user_id)
    assert (item.name, item.fixed) == ("evt-1", imported.fixed)
    assert links(conn, user.user_id) == {}

    # The event stays linked to the new item: the next sync sees no change.
    assert sync(conn, user) == {"unchanged": 1}


# --- incremental sync: K-created events, deletions, reconnects -----------------

def test_k_created_event_is_linked_not_imported(conn, user, connected, make_task, make_event, now):
    # The push stored no link yet (e.g. the sync ran first); the private
    # k_task_id property identifies the task.
    task = make_task(user.user_id, "Essay", updated_at=now)
    connected.changes = [make_event("evt-k", summary="Essay", k_task_id=task.id, updated=now)]

    assert sync(conn, user) == {"unchanged": 1}
    assert links(conn, user.user_id) == {"evt-k": task.id}
    assert task_names(conn, user.user_id) == ["Essay"]


def test_event_of_a_task_deleted_in_k_is_deleted_in_google(conn, user, connected, imported, make_event, now):
    # The delete push failed at deletion time; the sync retries it.
    connected.fail["delete"] = 500
    from service import task as task_service
    task_service.delete(conn, imported.id, user.user_id)
    del connected.fail["delete"]
    connected.calls.clear()
    connected.changes = [make_event("evt-1", summary="Dentist", updated=now + timedelta(hours=1))]

    assert sync(conn, user) == {"deleted_remote": 1}
    assert connected.called("delete") == [("delete", "evt-1")]
    assert task_data.get_all(conn, user.user_id) == []


def test_cancelled_event_of_a_deleted_task_is_ignored(conn, user, connected, imported):
    from service import task as task_service
    task_service.delete(conn, imported.id, user.user_id)
    connected.changes = [{"id": "evt-1", "status": "cancelled"}]
    assert sync(conn, user) == {"ignored": 1}


def test_k_property_pointing_at_a_missing_task_is_not_imported(conn, user, connected, make_event):
    connected.changes = [make_event("evt-k", k_task_id=12345)]
    assert sync(conn, user) == {"unlinked": 1}
    assert task_data.get_all(conn, user.user_id) == []


def test_reconnect_relinks_imported_tasks_by_source(conn, user, connected, imported, make_event, now):
    google.disconnect(conn, user.user_id)
    with conn:
        integration_data.upsert_integration(conn, user.user_id, google._encrypt_token("new"), "primary")
    connected.changes = [make_event("evt-1", hours=5, summary="Dentist", updated=now)]

    assert sync(conn, user) == {"unchanged": 1}
    assert len(task_data.get_all(conn, user.user_id)) == 1
    assert links(conn, user.user_id) == {"evt-1": imported.id}


# --- pushing K. changes --------------------------------------------------------

def test_push_task_when_not_connected_does_nothing(conn, user, make_task, fake_google):
    google.push_task(conn, user.user_id, make_task(user.user_id))
    assert fake_google.calls == []


def test_push_task_creates_and_links_then_patches(conn, user, make_task, connected):
    task = make_task(user.user_id)

    google.push_task(conn, user.user_id, task)
    [(_, event_id, _)] = connected.called("insert")
    assert links(conn, user.user_id) == {event_id: task.id}

    google.push_task(conn, user.user_id, task)
    assert [c[1] for c in connected.called("patch")] == [event_id]
    assert len(connected.called("insert")) == 1


def test_push_task_recreates_an_event_deleted_in_google(conn, user, make_task, connected):
    task = make_task(user.user_id)
    with conn:
        mapping.create(conn, user.user_id, task.id, "vanished")

    google.push_task(conn, user.user_id, task)

    [(_, event_id, _)] = connected.called("insert")
    assert links(conn, user.user_id) == {event_id: task.id}


def test_push_task_failure_is_swallowed(conn, user, make_task, connected):
    connected.fail["insert"] = 500
    google.push_task(conn, user.user_id, make_task(user.user_id))
    assert links(conn, user.user_id) == {}


def test_push_task_delete(conn, user, connected):
    google.push_task_delete(conn, user.user_id, None)
    assert connected.calls == []

    google.push_task_delete(conn, user.user_id, "evt-1")
    assert connected.called("delete") == [("delete", "evt-1")]

    connected.fail["delete"] = 500
    google.push_task_delete(conn, user.user_id, "evt-2")  # logged, not raised


def test_archive_task(conn, user, make_task):
    task = make_task(user.user_id)
    with conn:
        mapping.create(conn, user.user_id, task.id, "evt-1")
        assert google.archive_task(conn, user.user_id, task.id) == "evt-1"

    assert xtasks.is_deleted_event(conn, user.user_id, "evt-1")
    assert links(conn, user.user_id) == {}
    with pytest.raises(Missing):
        google.archive_task(conn, user.user_id, task.id)


# --- watch channel renewal -----------------------------------------------------

def expiring_in(conn, user_id, hours, channel_id):
    when = datetime.now(UTC) + timedelta(hours=hours)
    with conn:
        watch_channels.create(conn, user_id, channel_id, "res", "tok", int(when.timestamp() * 1000))


def test_renews_only_channels_expiring_within_24_hours(conn, make_user, connect_google, fake_google):
    soon, later = make_user(), make_user()
    for u in (soon, later):
        connect_google(u.user_id)
    expiring_in(conn, soon.user_id, 3, "ch-soon")
    expiring_in(conn, later.user_id, 72, "ch-later")

    assert google.renew_expiring_channels() == {"renewed": 1}

    assert watch_channels.get_by_user_id(conn, soon.user_id)["channel_id"] != "ch-soon"
    assert watch_channels.get_by_user_id(conn, later.user_id)["channel_id"] == "ch-later"
    # New channel first, then the old one is stopped.
    assert [c[0] for c in fake_google.calls] == ["watch", "stop"]
    assert fake_google.called("stop") == [("stop", "ch-soon")]


def test_renewal_removes_channels_of_disconnected_users(conn, user, fake_google):
    expiring_in(conn, user.user_id, 1, "orphan")
    assert google.renew_expiring_channels() == {"removed": 1}
    assert watch_channels.get_by_user_id(conn, user.user_id) is None


def test_renewal_failure_does_not_stop_the_others(conn, make_user, connect_google, fake_google, monkeypatch):
    first, second = make_user(), make_user()
    for u in (first, second):
        connect_google(u.user_id)
        expiring_in(conn, u.user_id, 1, f"ch-{u.user_id}")
    real_watch = google._watch

    def flaky(conn, service, calendar_id, user_id):
        if user_id == first.user_id:
            raise google.GoogleAPIError("boom", 500)
        return real_watch(conn, service, calendar_id, user_id)

    monkeypatch.setattr(google, "_watch", flaky)

    assert google.renew_expiring_channels() == {"failed": 1, "renewed": 1}


# --- disconnect ----------------------------------------------------------------

def test_disconnect_removes_every_trace_but_keeps_tasks(conn, user, connected, imported, make_task):
    deleted = make_task(user.user_id)
    with conn:
        google.archive_task(conn, user.user_id, deleted.id)
        integration_data.set_sync_token(conn, user.user_id, "tok")
        watch_channels.create(conn, user.user_id, "ch-1", "res", "tok", 1)

    google.disconnect(conn, user.user_id)

    assert integration_data.get_integration(conn, user.user_id) is None
    assert watch_channels.get_by_user_id(conn, user.user_id) is None
    assert links(conn, user.user_id) == {}
    assert ("stop", "ch-1") in connected.calls
    assert connected.revoked == ["refresh-token"]
    assert task_names(conn, user.user_id) == ["Dentist"]
    assert conn.execute("select count(*) from xtasks").fetchone()[0] == 1
    assert task_data.get_one(conn, imported.id, user.user_id).source == "evt-1"


def test_disconnect_when_not_connected_still_cleans_up(conn, user, fake_google):
    with conn:
        mapping.create(conn, user.user_id, 1, "stale")
        watch_channels.create(conn, user.user_id, "stale-ch", "res", "tok", 1)

    google.disconnect(conn, user.user_id)

    assert links(conn, user.user_id) == {}
    assert watch_channels.get_by_user_id(conn, user.user_id) is None
    assert fake_google.revoked == []


def test_disconnect_survives_revoke_failure(conn, user, connect_google, fake_google, monkeypatch):
    connect_google(user.user_id)

    def offline(*args, **kwargs):
        raise google.requests.ConnectionError()

    monkeypatch.setattr(google.requests, "post", offline)
    google.disconnect(conn, user.user_id)
    assert integration_data.get_integration(conn, user.user_id) is None


# --- exporting what K. already has, after connecting ---------------------------------

def inserted_names(fake):
    return sorted(body["summary"] for _, _, body in fake.called("insert"))


def test_first_sync_exports_existing_k_tasks(conn, user, connected, make_task):
    task = make_task(user.user_id, "Essay", hours=30)

    assert sync(conn, user) == {"exported": 1}

    [(_, event_id, body)] = connected.called("insert")
    assert body["extendedProperties"]["private"]["k_task_id"] == str(task.id)
    assert links(conn, user.user_id) == {event_id: task.id}

    # Incremental syncs don't export again.
    connected.calls.clear()
    assert sync(conn, user) == {}
    assert connected.called("insert") == []


def test_export_skips_what_is_over_or_came_from_google(conn, user, connected, make_task, make_event):
    make_task(user.user_id, "Yesterday", hours=-30)
    make_task(user.user_id, "Upcoming", hours=30)
    connected.changes = [make_event("evt-g", hours=40, summary="From Google")]

    assert sync(conn, user) == {"imported": 1, "exported": 1}
    assert inserted_names(connected) == ["Upcoming"]


def test_after_a_reconnect_k_events_are_relinked_not_exported_twice(conn, user, connected, make_task,
                                                                   make_event, now):
    task = make_task(user.user_id, "Essay", hours=30, updated_at=now)
    # Pushed under the previous connection: still in Google, carrying the task id.
    connected.changes = [make_event("evt-old", hours=30, summary="Essay", k_task_id=task.id, updated=now)]

    assert sync(conn, user) == {"unchanged": 1}
    assert connected.called("insert") == []
    assert links(conn, user.user_id) == {"evt-old": task.id}


def test_first_sync_exports_series_and_all_day_items(conn, user, connected):
    from datetime import date, time
    import data.all_day as all_day_data
    import data.all_day_google as all_day_links
    import data.recurring_google as recurring_google
    import service.recurring as recurring_service
    from model.all_day import AllDayTaskCreate
    from model.task import RecurringTaskCreate

    today = datetime.now(timezone.utc).date()
    with conn:
        [rule] = recurring_service.create(conn, user.user_id, [RecurringTaskCreate(
            title="Gym", day_of_week=0, start_time=time(18), end_time=time(19), fixed=False,
            start_date=today, category="personal", timezone="UTC")])
        [item] = all_day_data.create(conn, [AllDayTaskCreate(
            name="Trip", start_date=today + timedelta(days=3), category="personal")], user.user_id)
        all_day_data.create(conn, [AllDayTaskCreate(
            name="Old trip", start_date=today - timedelta(days=9), category="personal")], user.user_id)
    connected.calls.clear()

    assert sync(conn, user) == {"exported": 2}
    assert inserted_names(connected) == ["Gym", "Trip"]
    assert recurring_google.get_event_id(conn, user.user_id, rule.id)
    assert all_day_links.get_event_id(conn, user.user_id, item.id)


def test_an_expired_token_full_sync_exports_what_failed_before(conn, user, connected, make_task):
    connected.fail["insert"] = 500
    task = make_task(user.user_id, "Essay", hours=30)
    sync(conn, user)  # the export's push failed: still unlinked
    assert links(conn, user.user_id) == {}

    del connected.fail["insert"]
    connected.token_gone = True
    assert sync(conn, user) == {"exported": 1}
    assert list(links(conn, user.user_id).values()) == [task.id]


def test_startup_exports_for_every_connected_user(conn, make_user, connect_google, fake_google, make_task):
    alice, bob, carol = make_user("alice"), make_user("bob"), make_user("carol")
    connect_google(alice.user_id)
    connect_google(bob.user_id)
    make_task(alice.user_id, "Alice's essay", hours=30)
    make_task(bob.user_id, "Bob's essay", hours=30)
    make_task(carol.user_id, "Carol's essay", hours=30)  # not connected

    assert google.export_all_connected() == {"users": 2, "exported": 2}
    assert inserted_names(fake_google) == ["Alice's essay", "Bob's essay"]
    assert google.export_all_connected() == {"users": 2, "exported": 0}


# --- connecting from the iPhone app ------------------------------------------------------

def start_native_oauth(user_id):
    url, binding = google.get_authorization_url(user_id, native=True)
    return parse_qs(urlparse(url).query), binding


def test_an_app_flow_is_marked_native(user):
    query, _ = start_native_oauth(user.user_id)
    assert google.is_native_state(query["state"][0])
    web_query, _ = start_oauth(user.user_id)
    assert not google.is_native_state(web_query["state"][0])
    assert not google.is_native_state(query["state"][0] + "x")
    assert not google.is_native_state(None)


def test_the_app_finishes_its_own_flow(conn, user, google_token, fake_google):
    query, binding = start_native_oauth(user.user_id)
    assert google.handle_oauth_callback(conn, "code", query["state"][0], binding,
                                        expected_user_id=user.user_id) == user.user_id
    assert integration_data.get_integration(conn, user.user_id) is not None


def test_the_app_cannot_finish_someone_elses_flow(conn, make_user, google_token):
    # An attacker sends the victim a link they started; the victim's app
    # finishes it while signed in as the victim.
    attacker, victim = make_user("attacker"), make_user("victim")
    query, binding = start_native_oauth(attacker.user_id)
    with pytest.raises(google.OAuthError):
        google.handle_oauth_callback(conn, "code", query["state"][0], binding, expected_user_id=victim.user_id)
    assert integration_data.get_integration(conn, attacker.user_id) is None


def test_an_app_flow_cannot_be_finished_by_a_browser(conn, user, google_token):
    query, binding = start_native_oauth(user.user_id)
    with pytest.raises(google.OAuthError):
        google.handle_oauth_callback(conn, "code", query["state"][0], binding)
