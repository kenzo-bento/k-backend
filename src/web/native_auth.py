"""Login, refresh and logout for the native iOS app.

The same sessions as the browser's (service.auth_tokens): the same
refresh_token table, rotation, reuse detection and revocation, and the
same access tokens. Only the transport differs. The browser keeps its
refresh token in the HttpOnly k_refresh cookie (web.auth); the app keeps
it in the iOS Keychain and sends it in the request body here.

These routes never read or set the cookie, and the cookie (Path=/user/auth)
is never sent to them, so a browser session and an app session can't be
rotated through the same route. A token in the body isn't sent by a browser
on its own, so there is nothing for the X-K-Refresh CSRF header to protect.

Sign out everywhere is the shared /user/auth/logout-all: it revokes every
token of the user, the app's included.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel, Field

import service.auth_tokens as tokens
import service.user as user_service
from data import Connection, db
from limiter import client_ip, limiter
from web.auth import access_token_body

router = APIRouter(prefix="/user/native")

# Raw refresh tokens are 43 characters (32 bytes, URL-safe base64).
MAX_TOKEN_LENGTH = 512


class RefreshTokenBody(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=MAX_TOKEN_LENGTH)


def _no_store(response: Response) -> None:
    """Responses that carry tokens must not be cached (RFC 6749 §5.1)."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=401, detail=detail, headers={"WWW-Authenticate": "Bearer"})


@router.post("/token")
@limiter.limit("5/minute")
def login(
    request: Request,
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(),
    conn: Connection = Depends(db),
) -> dict:
    """Log in from the app: an access token plus the refresh token, in the body.

    The app always stays signed in (30 days of inactivity, at most 90), the
    browser's "keep me signed in". ``user_id`` lets the app notice when a
    different account signs in on the device.
    """
    user = user_service.auth_user(conn, form_data.username, form_data.password)
    if not user:
        raise _unauthorized("Incorrect username or password")
    issued = tokens.issue(
        conn, user.user_id, persistent=True,
        user_agent=request.headers.get("user-agent"), ip=client_ip(request),
    )
    _no_store(response)
    return {**access_token_body(user.user_id), "refresh_token": issued.token, "user_id": user.user_id}


@router.post("/refresh")
@limiter.limit("30/minute")
def refresh(
    request: Request,
    response: Response,
    body: RefreshTokenBody,
    conn: Connection = Depends(db),
) -> dict:
    """Rotate the app's refresh token and return a new access token.

    ``refresh_token`` is the token to keep from now on, or null when the
    same token was refreshed moments ago (the 10-second grace period):
    keep the token you have then. If that is the old one, because the
    earlier response never arrived, the next refresh rotates it again
    (service.auth_tokens, "a lost response").
    """
    try:
        result = tokens.refresh(
            conn, body.refresh_token,
            user_agent=request.headers.get("user-agent"), ip=client_ip(request),
        )
    except tokens.RefreshRateLimited:
        raise HTTPException(status_code=429, detail="Too many refreshes")
    except tokens.InvalidRefreshToken as exc:
        raise _unauthorized(exc.msg)

    _no_store(response)
    return {**access_token_body(result.user_id), "refresh_token": result.token, "user_id": result.user_id}


@router.post("/logout", status_code=204)
@limiter.limit("10/minute")
def logout(request: Request, body: RefreshTokenBody, conn: Connection = Depends(db)) -> None:
    """Revoke the app's refresh token. Succeeds whether or not it was valid,
    so the app can always finish signing out locally."""
    tokens.revoke(conn, body.refresh_token)
