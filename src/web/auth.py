"""Refresh, logout and logout-all: the endpoints the k_refresh cookie is for.

The cookie is HttpOnly and scoped to Path=/user/auth, so the browser sends
it only here. Deployed, the frontend calls these through its own origin
(Vercel rewrites /user/* to the backend), so the cookie is first-party and
SameSite=Lax. Every endpoint also requires the ``X-K-Refresh: 1`` header: a
cross-site form or link can't add a custom header, so a forged request is
refused even though Lax would let a top-level POST carry the cookie.
"""

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response

import service.auth_tokens as tokens
import service.user as user_service
from auth import get_current_user
from data import Connection, db
from limiter import client_ip, limiter
from model.user import User

router = APIRouter(prefix="/user/auth")

REFRESH_COOKIE = "k_refresh"
CSRF_HEADER = "X-K-Refresh"


def _secure() -> bool:
    """Secure when deployed: the same rule as the Google binding cookie."""
    import service.integration as integration
    return integration.REDIRECT_URI.startswith("https://")


def _cookie_attrs() -> dict:
    return {"path": router.prefix, "httponly": True, "secure": _secure(), "samesite": "lax"}


def set_refresh_cookie(response: Response, result: tokens.Refreshed) -> None:
    """Set the cookie for a new refresh token: persistent for "keep me
    signed in" (expiring with the token), a session cookie otherwise."""
    max_age = int(tokens.REMEMBER_IDLE.total_seconds()) if result.persistent else None
    response.set_cookie(REFRESH_COOKIE, result.token, max_age=max_age, **_cookie_attrs())


def clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(REFRESH_COOKIE, **_cookie_attrs())


def access_token_body(user_id: int) -> dict:
    return {
        "access_token": user_service.create_access_token({"sub": str(user_id)}),
        "token_type": "bearer",
        "expires_in": int(user_service.ACCESS_TOKEN_TTL.total_seconds()),
    }


def require_csrf_header(x_k_refresh: str | None = Header(default=None, alias=CSRF_HEADER)) -> None:
    if x_k_refresh != "1":
        raise HTTPException(status_code=403, detail=f"Missing {CSRF_HEADER} header")


def _unauthorized(response_detail: str) -> HTTPException:
    return HTTPException(status_code=401, detail=response_detail, headers={"WWW-Authenticate": "Bearer"})


@router.post("/refresh", dependencies=[Depends(require_csrf_header)])
@limiter.limit("30/minute")
def refresh(request: Request, response: Response, conn: Connection = Depends(db)) -> dict:
    """Exchange the refresh cookie for a new access token, rotating the cookie."""
    try:
        result = tokens.refresh(
            conn,
            request.cookies.get(REFRESH_COOKIE),
            user_agent=request.headers.get("user-agent"),
            ip=client_ip(request),
        )
    except tokens.RefreshRateLimited:
        raise HTTPException(status_code=429, detail="Too many refreshes")
    except tokens.InvalidRefreshToken as exc:
        error = _unauthorized(exc.msg)
        # The cookie is useless now; clear it. HTTPException drops the
        # response object's cookies, so set the header on the error.
        cleared = Response()
        clear_refresh_cookie(cleared)
        error.headers = {**error.headers, "set-cookie": cleared.headers["set-cookie"]}
        raise error

    if result.token is not None:
        set_refresh_cookie(response, result)
    return access_token_body(result.user_id)


@router.post("/logout", status_code=204, dependencies=[Depends(require_csrf_header)])
@limiter.limit("10/minute")
def logout(request: Request, response: Response, conn: Connection = Depends(db)) -> None:
    """Revoke this browser's refresh token and clear the cookie."""
    tokens.revoke(conn, request.cookies.get(REFRESH_COOKIE))
    clear_refresh_cookie(response)


@router.post("/logout-all", status_code=204, dependencies=[Depends(require_csrf_header)])
@limiter.limit("10/minute")
def logout_all(
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> None:
    """Revoke every refresh token of the user: signed out on every device
    once their current access tokens (at most 15 minutes) run out."""
    tokens.revoke_all(conn, current_user.user_id)
    # Signed out everywhere means no reminders anywhere either, until a
    # device signs in again and re-registers.
    import data.notifications as push_devices
    with conn:
        push_devices.deactivate_all(conn, current_user.user_id)
    clear_refresh_cookie(response)
