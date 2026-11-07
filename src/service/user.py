from datetime import timedelta, datetime, timezone
import os
import uuid
from data import Connection
from jose import jwt 
from model.user import User, UserCreate, UserHashed
from error import Missing
from data import user as data

from pwdlib import PasswordHash
from pwdlib.exceptions import UnknownHashError


password_hash = PasswordHash.recommended()

SECRET_KEY = os.getenv("SECRET_KEY")
ALGORITHM = "HS256"

# Access tokens are short-lived; the HttpOnly refresh cookie renews them
# (service.auth_tokens). The only lifetime constant for them.
ACCESS_TOKEN_TTL = timedelta(minutes=15)

# The "type" claim every access token carries. A JWT without it (or with
# another type) is not an access token and is rejected.
ACCESS_TOKEN_TYPE = "access"

def verify_password(plain: str, hash:str) -> bool:
    """Hash <plain> and compare with <has> from database"""
    try:
        return password_hash.verify(plain, hash)
    except (UnknownHashError):
        return False

def get_hash(plain:str) -> str:
    """Return hash of a <plain> string"""
    return password_hash.hash(plain)

def get_jwt_user_id(token:str)->int|None:
    """Return the user ID from a JWT access <token>, or None.

    Only tokens issued by ``create_access_token`` count: they must carry
    ``type == "access"`` and must not have expired.
    """
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms = [ALGORITHM], options={
                "require_exp": True,
                "require_sub": True,
                "require_iat": True,
                "require_jti": True,
            },)
        if payload.get("type") != ACCESS_TOKEN_TYPE:
            return None

        sub = payload.get("sub")

        if not isinstance(sub, str) or not sub.isdigit():
            return None

        user_id = int(sub)

        if user_id <= 0:
            return None

        return user_id

    except (jwt.JWTError, TypeError, ValueError):
        return None

def lookup_user_by_name(conn: Connection, name: str) -> UserHashed | None:
    try:
        return data.get_one_hashed(conn, name)
    except Missing:
        return None


def lookup_user_by_id(conn: Connection, user_id: int) -> UserHashed | None:
    try:
        return data.get_one_by_id_hashed(conn, user_id)
    except Missing:
        return None

def get_current_user(conn: Connection, token:str) -> UserHashed | None:
    """Decode an OAuth access <token> and return the User"""
    if not (user_id := get_jwt_user_id(token)):
        return None
    if (user := lookup_user_by_id(conn, user_id)):
        public_user = User(
            user_id = user.user_id,
            name = user.name,
            email = user.email,
            timezone = user.timezone,
        )
        return public_user
    return None

def auth_user(conn: Connection, name:str, plain:str) -> User | None:
    """Authenticate user <name> and <plain> password"""
    if not (user := lookup_user_by_name(conn, name)):
        return None
    if not verify_password(plain, user.hash):
        return None
    return user

def create_access_token(data:dict,
                        expires: timedelta | None = None):
    """Return a JWT access token, valid for ``expires`` (default
    ACCESS_TOKEN_TTL). It always carries type, iat and a unique jti."""
    src = data.copy()
    now = datetime.now(timezone.utc)
    if expires is None:
        expires = ACCESS_TOKEN_TTL
    src.update({
        "exp": now + expires,
        "iat": now,
        "jti": uuid.uuid4().hex,
        "type": ACCESS_TOKEN_TYPE,
    })
    encoded_jwt = jwt.encode(src, SECRET_KEY, algorithm = ALGORITHM)
    return encoded_jwt

def create(conn: Connection, user: UserCreate) -> User:
    hashed = get_hash(user.password)

    with conn:
        new_user = data.create_user(
            conn,
            {
                "name" : user.name,
                "email" : user.email,
                "hash" : hashed,
                "timezone" : user.timezone,
            },
        )

    return new_user

def modify(
    conn: Connection,
    user_id: int,
    new_name: str | None = None,
    timezone: str | None = None,
) -> User:
    """Rename the user and/or set the timezone their times are read in.

    A new timezone doesn't move anything already scheduled (tasks are
    instants; weekly series keep their own zone), but all-day reminders go
    out at a local time of day, so the reminder queue is brought in line.
    """
    with conn:
        updated = data.modify(conn, user_id, new_name, timezone)
    if timezone is not None:
        import service.notifications as notifications
        notifications.sync_after_commit(conn, user_id)
    return updated

def delete(conn: Connection, user_id: int, password: str) -> None:
    """Delete the user's account and everything in it, for good.

    ``password`` must be the account's password (``IncorrectPassword``
    otherwise). Google Calendar is disconnected and its access revoked
    first; events already in the user's Google Calendar stay there. Then
    every row of theirs is deleted in one transaction. Nothing is kept.
    """
    import logging
    import service.integration as integration
    from error import IncorrectPassword

    user = data.get_one_by_id_hashed(conn, user_id)
    if not verify_password(password, user.hash):
        raise IncorrectPassword()

    try:
        integration.disconnect(conn, user_id)
    except Exception:
        # Best effort: the erase below removes the stored credentials anyway.
        logging.getLogger(__name__).exception("Google disconnect failed while deleting user %s", user_id)

    with conn:
        data.erase(conn, user_id)
