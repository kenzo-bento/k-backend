import logging
import os
import secrets
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from data import Connection
from typing import Any

from google_auth_oauthlib.flow import Flow
from google.oauth2.credentials import Credentials
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from oauthlib.oauth2.rfc6749.errors import OAuth2Error

from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from cryptography.fernet import Fernet, InvalidToken
import requests

import uuid
import data.integration as google_data
import data.mapping as mapping
import data.task as task_data
from data import get_db
from helper.time import resolve_timezone
from model.task import Task, TaskCreate, TaskUpdate
from error import Missing

import data.watch_channels as watch_channels
import data.xtasks as xtasks

logger = logging.getLogger(__name__)


# --------------------------------------------------
# Configuration
# --------------------------------------------------

CLIENT_ID = os.environ["GOOGLE_CLIENT_ID"]
CLIENT_SECRET = os.environ["GOOGLE_CLIENT_SECRET"]
REDIRECT_URI = os.environ["GOOGLE_REDIRECT_URI"]

OAUTH_STATE_SECRET = os.environ["OAUTH_STATE_SECRET"]
TOKEN_ENCRYPTION_KEY = os.environ["GOOGLE_TOKEN_ENCRYPTION_KEY"]

SCOPES = [
    "https://www.googleapis.com/auth/calendar.events"
]

CALENDAR_ID = "primary"

TOKEN_URI = "https://oauth2.googleapis.com/token"
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
REVOKE_URI = "https://oauth2.googleapis.com/revoke"

# How long the user has to finish Google's consent screen.
OAUTH_MAX_AGE = 600

# Default window for event listing when no end is given.
DEFAULT_EVENT_WINDOW = timedelta(days=30)

# Watch channels expiring within this window are renewed by the scheduled job.
CHANNEL_RENEWAL_WINDOW = timedelta(hours=24)

# Private extended property marking events K. itself created, holding the
# task ID. It lets the sync recognise its own events even before the
# task/event link has been stored.
K_TASK_PROPERTY = "k_task_id"

# The same for recurring events, holding the recurring task ID. Every
# instance of a recurring event inherits its properties, so a series can't
# use K_TASK_PROPERTY: all its instances would claim the same task.
K_RECURRING_PROPERTY = "k_recurring_id"

# Defaults for tasks imported from Google events. Priority is on the 1-5
# scale used by the scheduler; Google events are fixed commitments.
IMPORTED_PRIORITY = 3
IMPORTED_CATEGORY = "personal"
IMPORTED_NAME = "Busy"

state_serializer = URLSafeTimedSerializer(
    OAUTH_STATE_SECRET,
    salt="google-calendar-oauth"
)

binding_serializer = URLSafeTimedSerializer(
    OAUTH_STATE_SECRET,
    salt="google-calendar-oauth-binding"
)

cipher = Fernet(TOKEN_ENCRYPTION_KEY.encode())


class OAuthError(Exception):
    """The OAuth callback could not be completed."""

    def __init__(self, msg: str):
        self.msg = msg


class GoogleAPIError(Exception):
    """Google Calendar rejected or failed a request."""

    def __init__(self, msg: str, status: int | None = None):
        self.msg = msg
        self.status = status


# --------------------------------------------------
# OAuth helpers
# --------------------------------------------------

def task_to_google_event(task: Task) -> dict:
    return {
        "summary": task.name,
        "start": {
            "dateTime": task.start_time.isoformat(),
        },
        "end": {
            "dateTime": task.end_time.isoformat(),
        },
        "extendedProperties": {
            "private": {K_TASK_PROPERTY: str(task.id)},
        },
    }


def _client_config() -> dict:
    """Google OAuth client configuration."""

    return {
        "web": {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "auth_uri": AUTH_URI,
            "token_uri": TOKEN_URI,
            "redirect_uris": [REDIRECT_URI],
        }
    }


def _flow(state: str, code_verifier: str) -> Flow:
    """Build a Flow with an explicit PKCE verifier.

    The verifier must be the same when building the authorization URL and
    when exchanging the code, so it is never auto-generated.
    """

    flow = Flow.from_client_config(
        _client_config(),
        scopes=SCOPES,
        state=state,
        code_verifier=code_verifier,
        autogenerate_code_verifier=False,
    )

    flow.redirect_uri = REDIRECT_URI

    return flow


def _encrypt_token(token: str) -> str:
    """Encrypt refresh token before database storage."""

    return cipher.encrypt(token.encode()).decode()


def _decrypt_token(token: str) -> str:
    """Decrypt stored refresh token."""

    return cipher.decrypt(token.encode()).decode()


def _execute(request) -> Any:
    """Run a Google API request, translating its errors."""

    try:
        return request.execute()
    except HttpError as exc:
        raise GoogleAPIError(
            f"Google Calendar request failed: {exc.reason}",
            status=exc.status_code,
        ) from exc


def _rfc3339(value: datetime) -> str:
    """Format a datetime for the Calendar API; naive values are UTC."""

    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)

    return value.isoformat()


# --------------------------------------------------
# OAuth flow
# --------------------------------------------------

# Where the callback sends a flow the iPhone app started: the app's
# system sign-in sheet (ASWebAuthenticationSession) catches this scheme.
NATIVE_CALLBACK_SCHEME = "com.kenneth.k"
NATIVE_CALLBACK_URL = f"{NATIVE_CALLBACK_SCHEME}://google-callback"


def get_authorization_url(user_id: int, native: bool = False) -> tuple[str, str]:
    """
    Generate Google's authorization URL.

    Returns the URL and a binding token. The caller must store the binding
    token in an HttpOnly cookie on the user's browser and hand it back to
    ``handle_oauth_callback``. It ties the signed state to the browser that
    started the flow, so a link generated for one K. user cannot be used to
    attach someone else's Google account to it. It also carries the PKCE
    verifier, which never appears in a URL.

    ``native``: the iPhone app started it. Its web view and the sign-in
    sheet don't share cookies, so the app keeps the binding itself and
    finishes the flow with ``handle_oauth_callback(..., expected_user_id=)``
    from a signed-in request; the callback only hands the code back to the
    app (``is_native_state``).
    """

    nonce = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)

    state = state_serializer.dumps({
        "user_id": user_id,
        "nonce": nonce,
        "native": native,
    })

    binding = binding_serializer.dumps({
        "nonce": nonce,
        "code_verifier": code_verifier,
    })

    authorization_url, _ = _flow(state, code_verifier).authorization_url(
        access_type="offline",
        prompt="consent",
        include_granted_scopes="true",
    )

    return authorization_url, binding


def is_native_state(state: str | None) -> bool:
    """Whether ``state`` is a valid state of a flow the iPhone app started."""
    if not state:
        return False
    try:
        return bool(state_serializer.loads(state, max_age=OAUTH_MAX_AGE).get("native"))
    except (BadSignature, SignatureExpired):
        return False


def handle_oauth_callback(
    conn: Connection,
    code: str,
    state: str,
    binding: str | None,
    expected_user_id: int | None = None,
) -> int:
    """
    Exchange authorization code for Google credentials.

    Validate the OAuth state against the browser binding, obtain a refresh
    token, encrypt it, and persist the integration.
    """

    if not binding:
        raise OAuthError("Missing OAuth session; start the connection again")

    try:
        state_data = state_serializer.loads(state, max_age=OAUTH_MAX_AGE)
        binding_data = binding_serializer.loads(binding, max_age=OAUTH_MAX_AGE)
    except (BadSignature, SignatureExpired) as exc:
        raise OAuthError("Invalid or expired OAuth state") from exc

    if not secrets.compare_digest(state_data["nonce"], binding_data["nonce"]):
        raise OAuthError("OAuth state does not belong to this browser")

    user_id = state_data["user_id"]

    # The app finishes its flow from a signed-in request: the flow must be
    # this user's own, so a link someone else started can't be completed
    # here. Web flows are tied to the browser by the binding cookie instead.
    if state_data.get("native") and expected_user_id is None:
        raise OAuthError("This connection was started in the K. app; finish it there")
    if expected_user_id is not None and user_id != expected_user_id:
        raise OAuthError("This connection was started by another account")

    flow = _flow(state, binding_data["code_verifier"])

    try:
        flow.fetch_token(code=code)
    except OAuth2Error as exc:
        raise OAuthError(f"Google rejected the authorization: {exc.error}") from exc

    credentials = flow.credentials

    # Google may not return a new refresh token if one
    # already exists for this user.
    existing = google_data.get_integration(conn, user_id)

    refresh_token = credentials.refresh_token

    if not refresh_token and existing:
        refresh_token = _decrypt_token(existing["refresh_token"])

    if not refresh_token:
        raise OAuthError("Google did not provide a refresh token")

    with _user_sync_lock(user_id):
        if existing:
            # Reconnecting, possibly to a different Google account: the old
            # channel, links and sync token may not belong to this one.
            _clear_sync_state(conn, user_id)

        with conn:
            google_data.upsert_integration(
                conn=conn,
                user_id=user_id,
                refresh_token=_encrypt_token(refresh_token),
                calendar_id=CALENDAR_ID,
            )

    # The account is connected at this point, so a failed watch must not
    # turn the connection into an error.
    try:
        watch_google_calendar(conn, user_id)
    except Exception:
        logger.exception("Could not watch Google Calendar for user %s", user_id)

    # The first (full) sync can take a while on a large calendar; the caller
    # runs it in the background with ``run_incremental_sync(user_id)``.
    return user_id


# --------------------------------------------------
# Credential management
# --------------------------------------------------

def _get_integration(conn: Connection, user_id: int) -> dict:
    integration = google_data.get_integration(conn, user_id)

    if not integration:
        raise Missing(msg="Google Calendar is not connected")

    return integration


def _get_credentials(conn: Connection, integration: dict) -> Credentials:
    """
    Obtain a valid access token from the stored refresh token.

    If Google no longer honours the refresh token (the user revoked access,
    or the key changed), the integration is removed and ``Missing`` raised
    so the user is asked to reconnect.
    """

    user_id = integration["user_id"]

    try:
        refresh_token = _decrypt_token(integration["refresh_token"])
    except InvalidToken:
        # Usually a changed GOOGLE_TOKEN_ENCRYPTION_KEY, which disconnects
        # every user, so it is reported rather than handled quietly.
        logger.exception("Could not decrypt the Google refresh token for user %s", user_id)
        refresh_token = None

    credentials = None

    if refresh_token:
        credentials = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri=TOKEN_URI,
            client_id=CLIENT_ID,
            client_secret=CLIENT_SECRET,
            scopes=SCOPES,
        )

        try:
            credentials.refresh(Request())
        except RefreshError:
            logger.exception("Google refused to refresh the token for user %s", user_id)
            credentials = None

    if credentials is None:
        # Commit now: the request's own transaction is rolled back when
        # the Missing below propagates.
        with conn:
            google_data.delete_integration(conn, user_id)

        raise Missing(
            msg="Google Calendar access has expired; please reconnect"
        )

    # Preserve a newly rotated refresh token if Google
    # supplies one.
    if credentials.refresh_token and credentials.refresh_token != refresh_token:
        with conn:
            google_data.upsert_integration(
                conn=conn,
                user_id=user_id,
                refresh_token=_encrypt_token(credentials.refresh_token),
                calendar_id=integration["calendar_id"],
            )

    return credentials


def get_calendar_service(conn: Connection, user_id: int) -> tuple[Any, str]:
    """
    Build an authenticated Google Calendar API client.

    Returns the client and the user's calendar ID.
    """

    integration = _get_integration(conn, user_id)
    credentials = _get_credentials(conn, integration)

    return _build_service(credentials), integration["calendar_id"]


def _build_service(credentials: Credentials):
    return build(
        "calendar",
        "v3",
        credentials=credentials,
        cache_discovery=False,
    )


# --------------------------------------------------
# Connection status
# --------------------------------------------------

def get_connection_status(conn: Connection, user_id: int) -> dict:
    """Check whether the user has connected Google Calendar."""

    integration = google_data.get_integration(conn, user_id)

    return {
        "connected": integration is not None
    }

def watch_google_calendar(
    conn: Connection,
    user_id: int,
) -> dict:
    service, calendar_id = get_calendar_service(conn, user_id)
    return _watch(conn, service, calendar_id, user_id)


def _watch(conn: Connection, service, calendar_id: str, user_id: int) -> dict:
    """Open a push channel on the calendar and store it, replacing any old one."""

    channel_id = str(uuid.uuid4())
    channel_token = secrets.token_urlsafe(32)

    body = {
        "id": channel_id,
        "type": "web_hook",
        "address": os.environ["GOOGLE_WEBHOOK_URL"],
        "token": channel_token,
    }

    response = _execute(
        service.events().watch(
            calendarId=calendar_id,
            body=body,
        )
    )

    with conn:
        watch_channels.create(
            conn,
            user_id=user_id,
            channel_id=response["id"],
            resource_id=response["resourceId"],
            channel_token=channel_token,
            expiration=int(response["expiration"]),
        )

    return response


def _stop_channel(service, channel: dict) -> None:
    """Ask Google to stop a channel; best effort, it expires anyway."""

    try:
        _execute(service.channels().stop(body={
            "id": channel["channel_id"],
            "resourceId": channel["resource_id"],
        }))
    except GoogleAPIError as exc:
        logger.warning(
            "Could not stop Google channel %s: %s", channel["channel_id"], exc.msg
        )


def verify_watch_notification(
    conn: Connection,
    channel_id: str | None,
    resource_id: str | None,
    channel_token: str | None,
) -> int | None:
    """
    Check a push notification against the stored watch channel.

    Returns the owning user's ID, or None if the channel is unknown or the
    resource ID or token does not match. The token is the secret set in
    ``watch_google_calendar``; it is what proves the request came from the
    channel Google created for us.
    """

    if not channel_id or not resource_id or not channel_token:
        return None

    channel = watch_channels.get_by_channel_id(conn, channel_id)

    if channel is None:
        return None

    if channel["resource_id"] != resource_id:
        return None

    if not secrets.compare_digest(channel["channel_token"], channel_token):
        return None

    return channel["user_id"]

# --------------------------------------------------
# Retrieve calendar events
# --------------------------------------------------

def fetch_google_events(
    conn: Connection,
    user_id: int,
    time_min: datetime | None = None,
    time_max: datetime | None = None,
) -> list[dict[str, Any]]:
    """
    Retrieve events from the user's Google Calendar.

    Defaults to the next 30 days from ``time_min`` (or now).
    Supports pagination.
    """

    if time_min is None:
        time_min = datetime.now(timezone.utc)

    if time_max is None:
        time_max = time_min + DEFAULT_EVENT_WINDOW

    service, calendar_id = get_calendar_service(conn, user_id)

    events = []
    page_token = None

    while True:
        response = _execute(service.events().list(
            calendarId=calendar_id,
            timeMin=_rfc3339(time_min),
            timeMax=_rfc3339(time_max),
            maxResults=2500,
            singleEvents=True,
            orderBy="startTime",
            pageToken=page_token,
        ))

        events.extend(response.get("items", []))

        page_token = response.get("nextPageToken")

        if not page_token:
            break

    return events


# --------------------------------------------------
# Create Google Calendar event
# --------------------------------------------------

def create_google_event(
    conn: Connection,
    user_id: int,
    task: Task,
) -> dict:
    """
    Create a new Google Calendar event.

    event should contain summary, start, and end.
    """

    service, calendar_id = get_calendar_service(conn, user_id)

    return _insert_event(service, calendar_id, task)


def _insert_event(service, calendar_id: str, task: Task) -> dict:
    return _execute(service.events().insert(
        calendarId=calendar_id,
        body=task_to_google_event(task),
    ))


# --------------------------------------------------
# Update Google Calendar event
# --------------------------------------------------

def update_google_event(
    conn: Connection,
    user_id: int,
    event_id: str,
    task: Task,
) -> dict:
    """Update an existing Google Calendar event."""

    service, calendar_id = get_calendar_service(conn, user_id)

    return _patch_event(service, calendar_id, event_id, task)


def _patch_event(service, calendar_id: str, event_id: str, task: Task) -> dict:
    """Write the task's fields onto the event.

    A patch, not an update: an update replaces the whole event and would
    wipe fields K. does not track, such as attendees, location and notes.
    """
    return _execute(service.events().patch(
        calendarId=calendar_id,
        eventId=event_id,
        body=task_to_google_event(task),
    ))


# --------------------------------------------------
# Delete Google Calendar event
# --------------------------------------------------

def delete_google_event(
    conn: Connection,
    user_id: int,
    event_id: str,
) -> None:
    """Delete an event from Google Calendar."""

    service, calendar_id = get_calendar_service(conn, user_id)

    _delete_event(service, calendar_id, event_id)


def _delete_event(service, calendar_id: str, event_id: str) -> None:
    """Delete an event; one that is already gone counts as deleted."""

    try:
        _execute(service.events().delete(
            calendarId=calendar_id,
            eventId=event_id,
        ))
    except GoogleAPIError as exc:
        if exc.status not in (404, 410):
            raise


# --------------------------------------------------
# Push K. changes to Google (best effort)
# --------------------------------------------------
# Called after the K. change has been committed. A failure is logged and
# never undoes the K. change; the next sync reconciles on updated_at.

def push_task(conn: Connection, user_id: int, task: Task) -> None:
    """
    Mirror a created or modified task to Google Calendar.

    Patches the linked event; creates and links one if the task has none
    yet, or if its event has been deleted in Google.
    """

    if not get_connection_status(conn, user_id)["connected"]:
        return

    try:
        service, calendar_id = get_calendar_service(conn, user_id)

        try:
            event_id = mapping.get_google_event_id(conn, user_id, task.id)
        except Missing:
            event_id = None

        if event_id is not None:
            try:
                _patch_event(service, calendar_id, event_id, task)
                return
            except GoogleAPIError as exc:
                if exc.status not in (404, 410):
                    raise

            with conn:
                mapping.delete_by_event(conn, user_id, event_id)

        created = _insert_event(service, calendar_id, task)

        with conn:
            mapping.create(conn, user_id=user_id, task_id=task.id, google_event_id=created["id"])
    except Missing:
        # Disconnected meanwhile, or access revoked.
        pass
    except Exception:
        logger.exception("Failed to push task %s to Google Calendar", task.id)


def push_task_delete(conn: Connection, user_id: int, google_event_id: str | None) -> None:
    """
    Delete a deleted task's event from Google Calendar.

    If this fails, the deletion is still recorded in ``xtasks``: the sync
    will not import the event and retries the delete when it sees it.
    """

    if google_event_id is None:
        return

    if not get_connection_status(conn, user_id)["connected"]:
        return

    try:
        service, calendar_id = get_calendar_service(conn, user_id)
        _delete_event(service, calendar_id, google_event_id)
    except Missing:
        pass
    except Exception:
        logger.exception("Failed to delete Google event %s", google_event_id)


# --------------------------------------------------
# Recurring tasks as recurring Google events
# --------------------------------------------------
# Each recurring task is one recurring Google event (RRULE weekly). Its
# exceptions are overrides of single instances, addressed by Google's
# instance id: the series' event id plus the instance's original start in
# UTC. service.recurring imports this module, so it is imported lazily.

WEEKDAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


def _google_basic_utc(value: datetime) -> str:
    """RFC 5545 basic UTC form, as RRULE UNTIL and instance ids use it."""
    return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _local_event_time(value: datetime, timezone_name: str) -> dict:
    """An event time as wall clock plus zone, so Google expands the series
    in local time across daylight-saving changes."""
    local = value.astimezone(resolve_timezone(timezone_name)).replace(tzinfo=None)
    return {"dateTime": local.isoformat(timespec="seconds"), "timeZone": timezone_name}


def series_to_google_event(rule) -> dict | None:
    """The recurring Google event for a recurring task; None if the rule has
    no occurrence at all (it ended before its first one)."""
    from service import recurring

    first_dates = recurring.occurrence_dates(rule, rule.start_date, rule.start_date + timedelta(days=6))
    if not first_dates:
        return None
    first = recurring.occurrence_task(rule, first_dates[0])

    rrule = f"RRULE:FREQ=WEEKLY;BYDAY={WEEKDAYS[rule.day_of_week]}"
    if rule.end_date is not None:
        last_dates = recurring.occurrence_dates(rule, rule.end_date - timedelta(days=6), rule.end_date)
        if not last_dates:
            return None
        last = recurring.occurrence_task(rule, last_dates[-1])
        rrule += f";UNTIL={_google_basic_utc(last.start_time)}"

    return {
        "summary": rule.title,
        "start": _local_event_time(first.start_time, rule.timezone),
        "end": _local_event_time(first.end_time, rule.timezone),
        "recurrence": [rrule],
        "extendedProperties": {"private": {K_RECURRING_PROPERTY: str(rule.id)}},
    }


def instance_id(event_id: str, rule, day) -> str:
    """Google's id for the series instance originally on ``day``."""
    from service import recurring
    return f"{event_id}_{_google_basic_utc(recurring.occurrence_task(rule, day).start_time)}"


def _push_instance(service, calendar_id: str, event_id: str, rule, day, exception) -> None:
    """Make one instance of the series match the occurrence: cancelled, or
    at its (possibly moved) times."""
    from service import recurring

    item = recurring.occurrence(rule, day, exception)
    if item is None:
        body = {"status": "cancelled"}
    else:
        body = {
            "status": "confirmed",
            "start": _local_event_time(item.start_time, rule.timezone),
            "end": _local_event_time(item.end_time, rule.timezone),
        }

    try:
        _execute(service.events().patch(
            calendarId=calendar_id, eventId=instance_id(event_id, rule, day), body=body,
        ))
    except GoogleAPIError as exc:
        # An instance Google doesn't have (outside the series' range).
        if exc.status not in (404, 410):
            raise


def push_series(conn: Connection, user_id: int, recurring_task_id: int) -> None:
    """
    Mirror a recurring task, and every exception of it, to Google.

    Patches the linked recurring event, or creates and links one. A rule
    that no longer exists or has no occurrence left has its event deleted.
    Exceptions are re-applied each time, since changing a series'
    recurrence in Google can drop its instance overrides.
    """
    import data.exceptions as exceptions_data
    import data.recurring as recurring_data
    import data.recurring_google as recurring_google

    if not get_connection_status(conn, user_id)["connected"]:
        return

    try:
        service, calendar_id = get_calendar_service(conn, user_id)

        try:
            event_id = recurring_google.get_event_id(conn, user_id, recurring_task_id)
        except Missing:
            event_id = None

        try:
            rule = recurring_data.get_one(conn, recurring_task_id, user_id)
            body = series_to_google_event(rule)
        except Missing:
            body = None

        if body is None:
            if event_id is not None:
                _delete_event(service, calendar_id, event_id)
                with conn:
                    recurring_google.delete_by_rule(conn, user_id, recurring_task_id)
            return

        if event_id is not None:
            try:
                _execute(service.events().patch(calendarId=calendar_id, eventId=event_id, body=body))
            except GoogleAPIError as exc:
                if exc.status not in (404, 410):
                    raise
                event_id = None

        if event_id is None:
            created = _execute(service.events().insert(calendarId=calendar_id, body=body))
            event_id = created["id"]
            with conn:
                recurring_google.create(conn, user_id, recurring_task_id, event_id)

        for exception in exceptions_data.get_for_rule(conn, user_id, recurring_task_id):
            _push_instance(service, calendar_id, event_id, rule, exception.occurrence_date, exception)
    except Missing:
        pass
    except Exception:
        logger.exception("Failed to push recurring task %s to Google Calendar", recurring_task_id)


def push_occurrence(conn: Connection, user_id: int, recurring_task_id: int, day) -> None:
    """Mirror one occurrence's current state to its Google instance."""
    import data.exceptions as exceptions_data
    import data.recurring as recurring_data
    import data.recurring_google as recurring_google

    if not get_connection_status(conn, user_id)["connected"]:
        return

    try:
        try:
            event_id = recurring_google.get_event_id(conn, user_id, recurring_task_id)
        except Missing:
            # Not in Google yet: pushing the series applies every exception.
            push_series(conn, user_id, recurring_task_id)
            return

        service, calendar_id = get_calendar_service(conn, user_id)
        rule = recurring_data.get_one(conn, recurring_task_id, user_id)
        exception = exceptions_data.get_one(conn, user_id, recurring_task_id, day)
        _push_instance(service, calendar_id, event_id, rule, day, exception)
    except Missing:
        pass
    except Exception:
        logger.exception("Failed to push occurrence %s/%s to Google Calendar", recurring_task_id, day)


def push_series_delete(conn: Connection, user_id: int, google_event_id: str | None) -> None:
    """Delete a deleted recurring task's event from Google Calendar."""
    push_task_delete(conn, user_id, google_event_id)


def archive_task(conn: Connection, user_id: int, task_id: int) -> str | None:
    """
    Delete a task, archiving it in ``xtasks``; the caller owns the transaction.

    Returns the Google event it was linked to (for ``push_task_delete``
    once the transaction commits), or None. Raises ``Missing`` if the task
    does not exist.
    """

    task = task_data.get_one(conn, task_id, user_id)

    try:
        event_id = mapping.get_google_event_id(conn, user_id, task_id)
    except Missing:
        event_id = None

    xtasks.create(conn, user_id, task, event_id)
    mapping.delete_by_task(conn, user_id, task_id)
    task_data.delete(conn, task_id, user_id)

    return event_id


# --------------------------------------------------
# Disconnect Google Calendar
# --------------------------------------------------

def _clear_sync_state(conn: Connection, user_id: int) -> None:
    """
    Stop the user's watch channel and forget every Google association.

    Removes the channel, all task/event links, and the sync token, so the
    next connection (to this or another Google account) starts from a full
    sync. Tasks and the ``xtasks`` archive are kept. The caller should hold
    the user's sync lock so a running sync cannot write links back.
    """

    channel = watch_channels.get_by_user_id(conn, user_id)

    if channel and google_data.get_integration(conn, user_id):
        try:
            service, _ = get_calendar_service(conn, user_id)
            _stop_channel(service, channel)
        except Missing:
            # Credentials already dead; the channel expires on its own.
            pass

    import data.all_day_google as all_day_links
    import data.recurring_google as recurring_google

    with conn:
        watch_channels.delete(conn, user_id)
        mapping.delete_all(conn, user_id)
        recurring_google.delete_all(conn, user_id)
        all_day_links.delete_all(conn, user_id)
        google_data.set_sync_token(conn, user_id, None)


def disconnect(conn: Connection, user_id: int) -> None:
    """
    Disconnect Google Calendar and remove every trace of the connection.

    Stops and deletes the watch channel, deletes all task/event links and
    the sync token, deletes the stored OAuth credentials, and revokes them
    at Google. K. tasks are kept. Revocation is best effort. Safe to call
    when not connected; leftover links and channels are still cleaned up.
    """

    with _user_sync_lock(user_id):
        integration = google_data.get_integration(conn, user_id)

        _clear_sync_state(conn, user_id)

        with conn:
            google_data.delete_integration(conn, user_id)

    if not integration:
        return

    try:
        refresh_token = _decrypt_token(integration["refresh_token"])
        requests.post(
            REVOKE_URI,
            params={"token": refresh_token},
            timeout=10,
        )
    except (InvalidToken, requests.RequestException):
        logger.warning("Could not revoke the Google token for user %s", user_id, exc_info=True)


# --------------------------------------------------
# Incremental sync (Google -> K., reconciled on updated_at)
# --------------------------------------------------

_sync_locks: dict[int, threading.Lock] = {}
_sync_locks_guard = threading.Lock()


def _user_sync_lock(user_id: int) -> threading.Lock:
    """One sync at a time per user.

    Notifications arrive in bursts. Two syncs running from the same sync
    token would both see a new event as unlinked and import it twice.
    """
    with _sync_locks_guard:
        return _sync_locks.setdefault(user_id, threading.Lock())


def _parse_google_time(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def _event_times(event: dict) -> tuple[datetime, datetime] | None:
    """Start and end of a timed event; None for all-day events."""

    start = event.get("start", {}).get("dateTime")
    end = event.get("end", {}).get("dateTime")

    if not start or not end:
        return None

    return _parse_google_time(start), _parse_google_time(end)


def _list_changes(service, calendar_id: str, sync_token: str | None) -> tuple[list[dict], str]:
    """Every event changed since ``sync_token``, and the next token.

    Without a token this is a full listing, which is what yields the first
    token. Google forbids time bounds and ordering alongside a sync token,
    so both requests use the same plain parameters.
    """

    events = []
    page_token = None

    while True:
        params = {
            "calendarId": calendar_id,
            # Recurring events arrive as one series event plus the instances
            # that differ from it, which map onto recurring tasks and their
            # exceptions. A token issued for other parameters doesn't work
            # with these (migration 0004 reset them).
            "singleEvents": False,
            "showDeleted": True,
            "maxResults": 2500,
            "pageToken": page_token,
        }

        if sync_token:
            params["syncToken"] = sync_token

        response = _execute(service.events().list(**params))

        events.extend(response.get("items", []))

        page_token = response.get("nextPageToken")

        if not page_token:
            return events, response["nextSyncToken"]


def _linked_task(conn: Connection, user_id: int, event: dict) -> tuple[bool, Task | None]:
    """Whether the event belongs to a K. task, and that task if it still exists.

    An event K. created carries its task ID in a private property, so it is
    recognised (and linked) even if the sync runs before the push stored
    the link. ``(True, None)`` means the task was deleted in K.; its link is
    dropped. ``(False, None)`` means the event never belonged to a task.
    """

    event_id = event["id"]

    try:
        task_id = mapping.get_task_id(conn, user_id, event_id)
    except Missing:
        private = event.get("extendedProperties", {}).get("private", {})
        k_task_id = private.get(K_TASK_PROPERTY)

        if k_task_id is None or not k_task_id.isdigit():
            return False, None

        task_id = int(k_task_id)

    try:
        task = task_data.get_one(conn, task_id, user_id)
    except Missing:
        with conn:
            mapping.delete_by_event(conn, user_id, event_id)
        return True, None

    with conn:
        mapping.create(conn, user_id=user_id, task_id=task_id, google_event_id=event_id)

    return True, task


def _reconcile_event(
    conn: Connection,
    service,
    calendar_id: str,
    user_id: int,
    event: dict,
) -> str:
    """
    Apply one changed Google event to K. and return what happened.

    For an event linked to a task, the side with the later ``updated`` /
    ``updated_at`` wins: Google's version is written to the task, or the
    task is pushed back to Google. Whatever was applied, the task's
    ``updated_at`` is set to Google's ``updated`` so the next sync sees the
    two sides as equal. Unlinked events are imported as fixed tasks.
    """

    event_id = event["id"]
    cancelled = event.get("status") == "cancelled"
    # Deleted events may carry only id and status.
    event_updated = (
        _parse_google_time(event["updated"]) if event.get("updated") else None
    )

    # ---- Event of a task the user deleted in K.
    if xtasks.is_deleted_event(conn, user_id, event_id):
        if cancelled:
            return "ignored"

        # The delete pushed at deletion time did not land; retry it rather
        # than importing the event back.
        _delete_event(service, calendar_id, event_id)
        return "deleted_remote"

    linked, task = _linked_task(conn, user_id, event)

    if not linked:
        # After a reconnect the links are gone, but a task imported from
        # this event under the previous connection still carries it as its
        # source. Relink it and reconcile as usual instead of importing a
        # duplicate.
        task = task_data.get_by_source(conn, user_id, event_id)

        if task is not None:
            linked = True
            with conn:
                mapping.create(conn, user_id=user_id, task_id=task.id, google_event_id=event_id)

    if linked and task is None:
        # Deleted in K. K. records no deletion time, so it can't be weighed
        # against the event: the link is gone, the task stays deleted, and
        # the Google event is left alone rather than re-imported.
        return "unlinked"

    # ---- Event deleted in Google
    if cancelled:
        if task is None:
            return "ignored"

        if event_updated is not None and task.updated_at > event_updated:
            # Edited in K. after Google deleted it: K. wins, so the event
            # is recreated and the task relinked to it.
            created = _insert_event(service, calendar_id, task)

            with conn:
                mapping.delete_by_event(conn, user_id, event_id)
                mapping.create(conn, user_id=user_id, task_id=task.id, google_event_id=created["id"])
                task_data.modify(
                    conn, task.id, TaskUpdate(fixed=task.fixed), user_id,
                    updated_at=_parse_google_time(created["updated"]),
                )

            return "pushed"

        with conn:
            archive_task(conn, user_id, task.id)

        return "deleted"

    times = _event_times(event)

    # ---- Event never seen before: import it
    if task is None:
        if times is None:
            # All-day events (birthdays, holidays) don't map onto timed tasks.
            return "skipped"

        start, end = times

        if end <= start or end <= datetime.now(timezone.utc):
            return "ignored"

        new_task = TaskCreate(
            name=event.get("summary") or IMPORTED_NAME,
            start_time=start,
            end_time=end,
            priority=IMPORTED_PRIORITY,
            fixed=True,
            category=IMPORTED_CATEGORY,
        )

        with conn:
            created = task_data.create(
                conn, [new_task], user_id, updated_at=event_updated, source=event_id,
            )[0]
            mapping.create(conn, user_id=user_id, task_id=created.id, google_event_id=event_id)

        return "imported"

    # ---- Linked event changed: newer side wins
    if event_updated is None or task.updated_at == event_updated:
        return "unchanged"

    if task.updated_at > event_updated:
        patched = _patch_event(service, calendar_id, event_id, task)

        with conn:
            task_data.modify(
                conn, task.id, TaskUpdate(fixed=task.fixed), user_id,
                updated_at=_parse_google_time(patched["updated"]),
            )

        return "pushed"

    if times is None or times[1] <= times[0]:
        # Became all-day in Google: the task becomes an all-day task linked
        # to the same event. Anything else invalid is left alone.
        import service.all_day_google as all_day_google
        if times is None and all_day_google.to_all_day(conn, user_id, task, event, event_updated):
            return "converted"
        return "skipped"

    start, end = times

    with conn:
        task_data.modify(
            conn,
            task.id,
            TaskUpdate(
                name=event.get("summary") or task.name,
                start_time=start,
                end_time=end,
                fixed=task.fixed,
            ),
            user_id,
            updated_at=event_updated,
        )

    return "pulled"


# --------------------------------------------------
# Incremental sync of recurring events
# --------------------------------------------------
# K. is the source of truth for a series it owns: a change to the whole
# series made in Google is overwritten with K.'s version, and deleting the
# series in Google ends it. A change to one instance is the user's edit of
# that occurrence and becomes an exception. A recurring event the user made
# in Google is imported as a recurring task when it is weekly on a single
# weekday with a time of day; other recurrence patterns are skipped.

def _recurring_property(event: dict) -> int | None:
    value = event.get("extendedProperties", {}).get("private", {}).get(K_RECURRING_PROPERTY)
    return int(value) if value and value.isdigit() else None


def _is_recurring_event(conn: Connection, user_id: int, event: dict) -> bool:
    """A series event, an instance of one, or the deletion of a K. series
    (which may carry only its id and status)."""
    import data.recurring_google as recurring_google

    if "recurrence" in event or "recurringEventId" in event or _recurring_property(event) is not None:
        return True
    try:
        recurring_google.get_recurring_task_id(conn, user_id, event["id"])
        return True
    except Missing:
        return False


def _series_rule_id(conn: Connection, user_id: int, series_event_id: str, event: dict) -> int | None:
    """The recurring task a series belongs to, by link or by K.'s property."""
    import data.recurring_google as recurring_google

    try:
        return recurring_google.get_recurring_task_id(conn, user_id, series_event_id)
    except Missing:
        return _recurring_property(event)


def _same_instant(google_time: dict, ours: dict) -> bool:
    """Whether a Google event time and one K. would send are the same instant."""
    if not google_time.get("dateTime") or not ours.get("dateTime"):
        return False
    theirs = datetime.fromisoformat(google_time["dateTime"])
    if theirs.tzinfo is None:
        theirs = theirs.replace(tzinfo=resolve_timezone(google_time.get("timeZone") or ours["timeZone"]))
    mine = datetime.fromisoformat(ours["dateTime"]).replace(tzinfo=resolve_timezone(ours["timeZone"]))
    return theirs == mine


def _series_matches(event: dict, body: dict) -> bool:
    return (
        (event.get("summary") or "") == body["summary"]
        and event.get("recurrence") == body["recurrence"]
        and _same_instant(event.get("start", {}), body["start"])
        and _same_instant(event.get("end", {}), body["end"])
    )


def _reconcile_recurring_event(conn: Connection, service, calendar_id: str, user_id: int, event: dict) -> str:
    """Apply one changed recurring event (series or instance) to K."""
    if "recurringEventId" in event:
        return _reconcile_instance(conn, user_id, event)

    import data.recurring as recurring_data
    import data.recurring_google as recurring_google
    from service import recurring

    event_id = event["id"]
    cancelled = event.get("status") == "cancelled"
    rule_id = _series_rule_id(conn, user_id, event_id, event)

    if rule_id is not None:
        try:
            rule = recurring_data.get_one(conn, rule_id, user_id)
        except Missing:
            with conn:
                recurring_google.delete_by_rule(conn, user_id, rule_id)
            return "unlinked"

        if cancelled:
            # Deleted in Google: end the series. The event is gone, so the
            # change isn't pushed back.
            with conn:
                recurring_google.delete_by_rule(conn, user_id, rule_id)
                recurring.apply_delete(conn, rule_id, user_id)
            return "series_ended"

        with conn:
            recurring_google.create(conn, user_id, rule_id, event_id)
        body = series_to_google_event(rule)
        if body is None or _series_matches(event, body):
            return "unchanged"
        # Changed as a whole in Google: K.'s series wins.
        push_series(conn, user_id, rule_id)
        return "pushed"

    if cancelled:
        return "ignored"

    created = _import_series(conn, user_id, event)
    return "imported_series" if created else "skipped"


def _import_series(conn: Connection, user_id: int, event: dict) -> bool:
    """Import a recurring Google event the user made as a recurring task, if
    it is weekly on one weekday with a time of day. Returns whether it was."""
    import data.recurring as recurring_data
    import data.recurring_google as recurring_google
    from model.task import RecurringTaskCreate

    rules = [line for line in event.get("recurrence", []) if line.startswith("RRULE:")]
    start = event.get("start", {})
    end = event.get("end", {})
    if len(rules) != 1 or not start.get("dateTime") or not end.get("dateTime"):
        return False

    parts = dict(part.split("=", 1) for part in rules[0][len("RRULE:"):].split(";") if "=" in part)
    days = parts.get("BYDAY", "").split(",") if parts.get("BYDAY") else []
    if parts.get("FREQ") != "WEEKLY" or parts.get("INTERVAL", "1") != "1" or len(days) > 1 or "COUNT" in parts:
        return False

    zone = start.get("timeZone") or event.get("timeZone") or "UTC"
    tz = resolve_timezone(zone)
    local_start = datetime.fromisoformat(start["dateTime"])
    local_end = datetime.fromisoformat(end["dateTime"])
    if local_start.tzinfo is not None:
        local_start, local_end = local_start.astimezone(tz), local_end.astimezone(tz)
    if days and days[0] not in WEEKDAYS:
        return False
    weekday = WEEKDAYS.index(days[0]) if days else local_start.weekday()

    end_date = None
    if "UNTIL" in parts:
        until = parts["UNTIL"]
        until_at = (datetime.strptime(until, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).astimezone(tz)
                    if "T" in until else datetime.strptime(until, "%Y%m%d").replace(tzinfo=tz))
        end_date = until_at.date()
        if end_date < datetime.now(tz).date():
            return False  # already over

    with conn:
        [rule] = recurring_data.create(conn, [RecurringTaskCreate(
            title=event.get("summary") or IMPORTED_NAME,
            day_of_week=weekday,
            start_time=local_start.time().replace(tzinfo=None),
            end_time=local_end.time().replace(tzinfo=None),
            fixed=True,
            start_date=local_start.date(),
            end_date=end_date,
            category=IMPORTED_CATEGORY,
            timezone=tz.key,
        )], user_id)
        recurring_google.create(conn, user_id, rule.id, event["id"])
    return True


def _reconcile_instance(conn: Connection, user_id: int, event: dict) -> str:
    """One instance of a series changed in Google: make it an exception."""
    import data.exceptions as exceptions_data
    import data.recurring as recurring_data
    from service import recurring

    rule_id = _series_rule_id(conn, user_id, event["recurringEventId"], event)
    if rule_id is None:
        return "ignored"  # an instance of a series K. didn't import
    try:
        rule = recurring_data.get_one(conn, rule_id, user_id)
    except Missing:
        return "ignored"

    original = event.get("originalStartTime", {}).get("dateTime")
    if not original:
        return "skipped"
    day = _parse_google_time(original).astimezone(resolve_timezone(rule.timezone)).date()
    if not recurring.is_occurrence_date(rule, day):
        return "skipped"

    current = exceptions_data.get_one(conn, user_id, rule_id, day)

    if event.get("status") == "cancelled":
        if current is not None and current.kind == "cancelled":
            return "unchanged"
        with conn:
            recurring.apply_cancel(conn, user_id, rule_id, day)
        return "occurrence_cancelled"

    times = _event_times(event)
    if times is None or times[1] <= times[0]:
        return "skipped"

    before = recurring.occurrence(rule, day, current)
    with conn:
        if current is not None and current.kind == "cancelled":
            recurring.apply_restore(conn, user_id, rule_id, day)
        recurring.apply_move(conn, user_id, rule_id, day, *times)
    if before is not None and (before.start_time, before.end_time) == times:
        return "unchanged"
    return "occurrence_moved"


def sync_google_changes(conn: Connection, user_id: int) -> dict[str, int]:
    """
    Incrementally sync the user's Google Calendar into K.

    Lists only what changed since the stored sync token (everything, on the
    first run), reconciles each event with ``_reconcile_event``, then stores
    the new token. If Google has expired the token (410 Gone), the token is
    dropped and a full sync runs instead.

    The token is saved only after every event is applied. If an event
    fails, the error propagates and the next sync replays the same changes;
    each event is committed on its own and replaying is harmless, because
    linked events compare as unchanged and nothing is imported twice.

    After a full sync (the first one after connecting, or after Google
    expired the token), everything of K.'s that has no Google event yet is
    exported (``export_unlinked``). It runs after the events are applied, so
    events K. made under an earlier connection are relinked, not duplicated.

    Returns a count of outcomes, e.g. ``{"imported": 2, "pulled": 1}``.
    """

    with _user_sync_lock(user_id):
        integration = _get_integration(conn, user_id)
        service = _build_service(_get_credentials(conn, integration))
        calendar_id = integration["calendar_id"]
        sync_token = integration["sync_token"]
        full = sync_token is None

        try:
            events, next_token = _list_changes(service, calendar_id, sync_token)
        except GoogleAPIError as exc:
            if exc.status != 410 or sync_token is None:
                raise

            logger.info("Sync token expired for user %s; running a full sync", user_id)

            with conn:
                google_data.set_sync_token(conn, user_id, None)

            full = True
            events, next_token = _list_changes(service, calendar_id, None)

        import service.all_day_google as all_day_google

        def reconcile(event: dict) -> str:
            if _is_recurring_event(conn, user_id, event):
                return _reconcile_recurring_event(conn, service, calendar_id, user_id, event)
            if all_day_google.handles(conn, user_id, event):
                return all_day_google.reconcile(conn, service, calendar_id, user_id, event)
            return _reconcile_event(conn, service, calendar_id, user_id, event)

        outcomes = Counter(reconcile(event) for event in events)

        with conn:
            google_data.set_sync_token(conn, user_id, next_token)

        if full:
            exported = export_unlinked(conn, user_id)
            if exported:
                outcomes["exported"] += exported

    # Imported and updated events are tasks like any other: one reconcile
    # covers them all, and reminders are keyed by task, so re-importing an
    # event never adds a second reminder.
    if outcomes:
        import service.notifications as notifications
        notifications.sync_after_commit(conn, user_id)

    return dict(outcomes)


def export_unlinked(conn: Connection, user_id: int) -> int:
    """Push to Google everything of K.'s that has no Google event yet:
    timed tasks that haven't ended, weekly series still running, and
    all-day items not yet over. Items imported from Google are skipped
    (they already have an event). Each push is best effort, like any other,
    and only unlinked items are pushed, so running it again adds nothing.
    Returns how many items were pushed."""
    import data.all_day as all_day_data
    import data.all_day_google as all_day_links
    import data.recurring_google as recurring_google
    import data.user as user_data
    import service.all_day_google as all_day_google

    now = datetime.now(timezone.utc)
    try:
        today = datetime.now(resolve_timezone(user_data.get_one_by_id(conn, user_id).timezone)).date()
    except Missing:
        return 0

    pushed = 0
    for task in task_data.get_unlinked_upcoming(conn, user_id, now):
        push_task(conn, user_id, task)
        pushed += 1
    for rule_id in recurring_google.unlinked_active_rule_ids(conn, user_id, today):
        push_series(conn, user_id, rule_id)
        pushed += 1
    for item_id in all_day_links.unlinked_upcoming(conn, user_id, today):
        try:
            all_day_google.push(conn, user_id, all_day_data.get_one(conn, item_id, user_id))
            pushed += 1
        except Missing:
            pass
    if pushed:
        logger.info("Exported %s existing items to Google Calendar for user %s", pushed, user_id)
    return pushed


def export_all_connected() -> dict[str, int]:
    """Run at startup: ``export_unlinked`` for every user connected to
    Google, so items made before export existed (or whose push failed)
    reach their calendar. Idempotent and best effort."""
    conn = get_db()
    counts = {"users": 0, "exported": 0}
    try:
        user_ids = [row[0] for row in conn.execute("SELECT user_id FROM google_integration").fetchall()]
        for user_id in user_ids:
            try:
                with _user_sync_lock(user_id):
                    counts["exported"] += export_unlinked(conn, user_id)
                counts["users"] += 1
            except Exception:
                logger.exception("Exporting to Google failed for user %s; it runs again on the next start", user_id)
    finally:
        conn.close()
    logger.info("Google export at startup: %s", counts)
    return counts


def run_incremental_sync(user_id: int) -> None:
    """
    Sync one user on a connection of its own.

    For background use (webhook notifications): the request's connection
    is closed by the time this runs, and failures can only be logged.
    """

    conn = get_db()

    try:
        outcomes = sync_google_changes(conn, user_id)
        logger.info("Google sync for user %s: %s", user_id, outcomes)
    except Missing as exc:
        logger.info("Google sync skipped for user %s: %s", user_id, exc.msg)
    except Exception:
        logger.exception("Google sync failed for user %s", user_id)
    finally:
        conn.close()


# --------------------------------------------------
# Watch channel renewal (scheduled)
# --------------------------------------------------

def renew_expiring_channels() -> dict[str, int]:
    """
    Replace every watch channel that expires within the next 24 hours.

    Scheduled every 12 hours, so each channel gets at least one attempt
    before it lapses. For each channel a new one is opened first and the
    old one stopped afterwards, so notifications never go uncovered.
    Channels whose Google access is gone are deleted. One user's failure
    does not stop the others; it is retried on the next run.
    """

    conn = get_db()
    counts = Counter()

    try:
        cutoff = datetime.now(timezone.utc) + CHANNEL_RENEWAL_WINDOW

        for channel in watch_channels.get_expiring(conn, cutoff):
            user_id = channel["user_id"]

            try:
                service, calendar_id = get_calendar_service(conn, user_id)
                _watch(conn, service, calendar_id, user_id)
                _stop_channel(service, channel)
                counts["renewed"] += 1
            except Missing:
                with conn:
                    watch_channels.delete(conn, user_id)
                counts["removed"] += 1
            except Exception:
                logger.exception("Could not renew Google channel for user %s", user_id)
                counts["failed"] += 1
    finally:
        conn.close()

    logger.info("Google channel renewal: %s", dict(counts))

    return dict(counts)

