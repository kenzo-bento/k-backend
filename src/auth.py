from sqlite3 import Connection

from fastapi import Depends, HTTPException
from fastapi.security import OAuth2PasswordBearer

from data import db
import service.user as service

oauth2_dep = OAuth2PasswordBearer(
    tokenUrl="/user/token"
)

def get_current_user(
    token: str = Depends(oauth2_dep),
    conn: Connection = Depends(db),
):
    user = service.get_current_user(conn, token)

    if user is None:
        raise HTTPException(
            status_code=401,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return user
