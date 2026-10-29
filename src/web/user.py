from sqlite3 import Connection
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Depends, Request
from fastapi.security import OAuth2PasswordRequestForm
from model.user import User, UserCreate
from auth import get_current_user
from data import db
import service.user as service
from error import Missing, Duplicate
from datetime import timedelta
from limiter import limiter

router = APIRouter(prefix = "/user")

# Authentication Details
ACCESS_TOKEN_EXPIRE_MINUTES = 30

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
    form_data: OAuth2PasswordRequestForm = Depends(),
    conn: Connection = Depends(db),
):
    """Get username and password from OAuth form,
        return access token"""
    user = service.auth_user(conn, form_data.username, form_data.password)
    if not user:
        unauthed()
    expires = timedelta(minutes = ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = service.create_access_token(
        data = {"sub" : str(user.user_id)}, expires = expires
    )
    return {"access_token" : access_token, "token_type" : "bearer"}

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

@router.delete("/me")
def delete(
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> None:
    try:
        return service.delete(conn, current_user.user_id)
    except Duplicate as exc:
        raise HTTPException(status_code = 409, detail = exc.msg)
    except Missing as exc:
        raise HTTPException(status_code = 404, detail = exc.msg)
