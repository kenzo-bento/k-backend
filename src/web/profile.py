from sqlite3 import Connection

from fastapi import APIRouter, HTTPException, Depends
from model.profile import Profile, ProfileUpdate, ProfileCreate
from model.user import User
from auth import get_current_user
from data import db
import service.profile as service
from error import Missing, Duplicate

router = APIRouter(prefix = "/profile")

@router.post('/onboarding')
def create(
    profile: ProfileCreate,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> Profile:
    try: 
        return service.create(conn, current_user.user_id, profile)
    except Duplicate as exc:
        raise HTTPException(status_code = 409, detail=exc.msg)
    

@router.get("/me")
def get(
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> Profile:
    try:
        return service.get(conn, current_user.user_id)
    except Missing as exc:
        raise HTTPException(status_code = 404, detail = exc.msg)

@router.patch("/me")
def modify(
    profile: ProfileUpdate,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> Profile:
    try:
        return service.modify(
            conn, profile, current_user.user_id
        )
    except Missing as exc:
        raise HTTPException(status_code = 404, detail=exc.msg)

@router.delete("/me")
def delete(
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> None:
    try:
        return service.delete(conn, current_user.user_id)
    except Missing as exc:
        raise HTTPException(status_code = 404, detail = exc.msg)
