from data import Connection
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Depends, Form, Request, Response
from fastapi.security import OAuth2PasswordRequestForm
from model.user import User, UserCreate
from auth import get_current_user
from data import db
import service.user as service
from error import IncorrectPassword, Missing, Duplicate
from pydantic import BaseModel
from web.auth import clear_refresh_cookie
from limiter import client_ip, limiter
import service.auth_tokens as auth_tokens
from web.auth import access_token_body, set_refresh_cookie

router = APIRouter(prefix = "/user")

def unauthed():
    raise HTTPException(
        status_code = 401,
        detail = "Incorrect username or password",
        headers = {"WWW-Authenticate":"Bearer"}
    )


@router.post("/token")
@limiter.limit("5/minute")
def create_access_token(
    request: Request,
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(),
    remember_me: bool = Form(True),
    conn: Connection = Depends(db),
):
    """Log in with the OAuth password form.

    Returns a short-lived access token and sets the HttpOnly k_refresh
    cookie that renews it (/user/auth/refresh): persistent for 30 days of
    inactivity (at most 90) with ``remember_me``, a session cookie good for
    12 hours without.
    """
    user = service.auth_user(conn, form_data.username, form_data.password)
    if not user:
        unauthed()
    issued = auth_tokens.issue(
        conn, user.user_id, persistent=remember_me,
        user_agent=request.headers.get("user-agent"), ip=client_ip(request),
    )
    set_refresh_cookie(response, issued)
    return access_token_body(user.user_id)

# CRUD

@router.get("/me")
def get(current_user: User = Depends(get_current_user)) -> User:
    return current_user

@router.post("/", status_code = 201)
def create(
    user: UserCreate,
    conn: Connection = Depends(db),
) -> User:
    try:
        return service.create(conn, user)
    except Duplicate as exc:
        raise HTTPException(status_code=409, detail = exc.msg)

@router.patch("/me")
def modify(
    new_name: str | None = None,
    timezone: str | None = None,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> User:
    """Rename the user and/or set the IANA timezone their times are read in.

    The timezone is what "11 pm" means for this user: naive timestamps are
    read as wall-clock times in it. Changing it does not rewrite times that
    are already scheduled.
    """
    if new_name is None and timezone is None:
        raise HTTPException(
            status_code = 422,
            detail = "Provide new_name, timezone, or both",
        )

    if timezone is not None:
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(status_code = 422, detail = "Invalid timezone")

    try:
        return service.modify(
            conn,
            current_user.user_id,
            new_name = new_name,
            timezone = timezone,
        )
    except Duplicate as exc:
        raise HTTPException(status_code = 409, detail = exc.msg)
    except Missing as exc:
        raise HTTPException(status_code = 404, detail = exc.msg)

class AccountDelete(BaseModel):
    """The account's password, to confirm deleting it."""
    password: str


@router.delete("/me", status_code = 204)
@limiter.limit("5/minute")
def delete(
    request: Request,
    response: Response,
    body: AccountDelete,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> None:
    """Delete the account and all its data, for good. Needs the password;
    403 if it's wrong. Google is disconnected; events already in Google
    Calendar stay. Clears this browser's refresh cookie."""
    try:
        service.delete(conn, current_user.user_id, body.password)
    except IncorrectPassword:
        raise HTTPException(status_code = 403, detail = "Incorrect password")
    except Missing as exc:
        raise HTTPException(status_code = 404, detail = exc.msg)
    clear_refresh_cookie(response)
