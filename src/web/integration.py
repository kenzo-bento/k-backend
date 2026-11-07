import logging
import os
from datetime import datetime
from data import Connection
from urllib.parse import urlencode

from fastapi import APIRouter, BackgroundTasks, Cookie, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel
from fastapi.responses import RedirectResponse

import service.integration as service
from auth import get_current_user
from data import db
from error import Missing
from model.user import User

logger = logging.getLogger(__name__)

FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:5173")

# Ties an OAuth flow to the browser that started it; see
# service.get_authorization_url.
BINDING_COOKIE = "google_oauth_binding"

router = APIRouter(
    prefix="/google",
    tags=["Google Calendar"]
)


def _binding_cookie_attrs() -> dict:
    """Attributes for setting and deleting the binding cookie.

    Deployed, the frontend is on another site, and its cross-site fetch can
    only set a SameSite=None cookie, which browsers accept only when Secure.
    Plain-http local development can't send Secure cookies everywhere, and
    its frontend and backend share a site, so it keeps Lax.
    """
    secure = service.REDIRECT_URI.startswith("https://")
    return {
        "path": router.prefix,
        "httponly": True,
        "secure": secure,
        "samesite": "none" if secure else "lax",
    }


def _settings_redirect(connected: bool, reason: str | None = None) -> RedirectResponse:
    params = {"google_connected": str(connected).lower()}

    if reason:
        params["reason"] = reason

    response = RedirectResponse(f"{FRONTEND_URL}/settings?{urlencode(params)}")
    response.delete_cookie(BINDING_COOKIE, **_binding_cookie_attrs())

    return response


def _google_error(exc: service.GoogleAPIError) -> HTTPException:
    return HTTPException(status_code=502, detail=exc.msg)


@router.get("/connect")
def connect_google(
    response: Response,
    native: bool = Query(False, description="The iPhone app is connecting (see /google/native-callback)."),
    current_user: User = Depends(get_current_user),
) -> dict:
    """
    Start the Google OAuth flow.

    Returns Google's authorization URL for the frontend to navigate to, and
    sets an HttpOnly cookie the callback checks. The frontend must call this
    with ``credentials: "include"`` so the browser keeps the cookie.

    With ``native``, no cookie is set: the binding is returned to the app,
    which opens the URL in the system sign-in sheet and hands the binding
    back to /google/native-callback with Google's code.
    """
    authorization_url, binding = service.get_authorization_url(
        user_id=current_user.user_id, native=native,
    )

    if native:
        return {"authorization_url": authorization_url, "binding": binding,
                "callback_scheme": service.NATIVE_CALLBACK_SCHEME}

    response.set_cookie(
        BINDING_COOKIE,
        binding,
        max_age=service.OAUTH_MAX_AGE,
        **_binding_cookie_attrs(),
    )

    return {"authorization_url": authorization_url}


@router.get("/callback")
def google_callback(
    background_tasks: BackgroundTasks,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    binding: str | None = Cookie(default=None, alias=BINDING_COOKIE),
    conn: Connection = Depends(db),
) -> RedirectResponse:
    """
    Handle Google's OAuth callback and send the user back to settings.

    Google calls this with ``error`` instead of ``code`` when the user
    declines consent. The first sync runs after the redirect is sent, so
    the user is not kept waiting on a full calendar import.
    """
    # A flow the iPhone app started goes back to the app, which finishes it
    # from a signed-in request (/google/native-callback).
    if service.is_native_state(state):
        params = {"code": code, "state": state} if code and not error else {"error": error or "invalid_request"}
        return RedirectResponse(f"{service.NATIVE_CALLBACK_URL}?{urlencode(params)}")

    if error or not code or not state:
        return _settings_redirect(False, error or "invalid_request")

    try:
        user_id = service.handle_oauth_callback(
            conn=conn,
            code=code,
            state=state,
            binding=binding,
        )
    except service.OAuthError as exc:
        logger.warning("Google OAuth callback rejected: %s", exc.msg)
        return _settings_redirect(False, "oauth_failed")

    background_tasks.add_task(service.run_incremental_sync, user_id)

    return _settings_redirect(True)


class NativeCallback(BaseModel):
    """What the app's sign-in sheet caught, plus the binding /connect gave it."""
    code: str
    state: str
    binding: str


@router.post("/native-callback")
def native_callback(
    body: NativeCallback,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> dict:
    """Finish a connection the iPhone app started. The flow must have been
    started by this same user; 400 otherwise. Starts the first sync."""
    try:
        user_id = service.handle_oauth_callback(
            conn=conn, code=body.code, state=body.state, binding=body.binding,
            expected_user_id=current_user.user_id,
        )
    except service.OAuthError as exc:
        logger.warning("Google OAuth (app) rejected: %s", exc.msg)
        raise HTTPException(status_code=400, detail="Google Calendar couldn't be connected. Try again.")

    background_tasks.add_task(service.run_incremental_sync, user_id)
    return {"connected": True}


@router.get("/status")
def get_google_status(
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> dict:
    """
    Check whether the user has connected Google Calendar.
    """
    return service.get_connection_status(conn, current_user.user_id)


@router.get("/events")
def get_google_events(
    time_min: datetime | None = None,
    time_max: datetime | None = None,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> list[dict]:
    """
    Retrieve the user's Google Calendar events.

    Defaults to the next 30 days.
    """
    try:
        return service.fetch_google_events(
            conn,
            current_user.user_id,
            time_min=time_min,
            time_max=time_max,
        )
    except Missing as exc:
        raise HTTPException(status_code=409, detail=exc.msg)
    except service.GoogleAPIError as exc:
        raise _google_error(exc)


@router.post("/sync")
def sync_google_calendar(
    current_user: User = Depends(get_current_user),
) -> None:
    """
    Synchronize Google Calendar with K.

    Not implemented yet: syncing needs a stored link between K. tasks and
    Google event IDs.
    """
    raise HTTPException(
        status_code=501,
        detail="Google Calendar sync is not implemented yet"
    )


@router.delete("/disconnect")
def disconnect_google(
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> dict:
    """
    Disconnect Google Calendar.
    """
    service.disconnect(conn, current_user.user_id)

    return {"message": "Google Calendar disconnected"}


### watcher

@router.post("/webhook", status_code=204)
def google_calendar_webhook(
    background_tasks: BackgroundTasks,
    channel_id: str | None = Header(default=None, alias="X-Goog-Channel-ID"),
    resource_id: str | None = Header(default=None, alias="X-Goog-Resource-ID"),
    channel_token: str | None = Header(default=None, alias="X-Goog-Channel-Token"),
    resource_state: str | None = Header(default=None, alias="X-Goog-Resource-State"),
    conn: Connection = Depends(db),
) -> Response:
    """
    Receive Google Calendar push notifications.

    Google only says that something changed, not what; the body is empty.
    Any non-2xx response makes Google retry with backoff, so this answers
    204 quickly and leaves the actual work to an incremental sync.
    """
    user_id = service.verify_watch_notification(
        conn,
        channel_id=channel_id,
        resource_id=resource_id,
        channel_token=channel_token,
    )

    if user_id is None:
        # Unknown, replaced, or forged channel. Still 2xx: a stale channel
        # keeps firing until it expires, and retries would not help.
        logger.warning("Ignoring Google notification for channel %s", channel_id)
        return Response(status_code=204)

    if resource_state == "sync":
        # Sent once when the channel is created; nothing has changed yet.
        return Response(status_code=204)

    if resource_state == "exists":
        # Runs after the response is sent, on its own connection.
        background_tasks.add_task(service.run_incremental_sync, user_id)

    return Response(status_code=204)
