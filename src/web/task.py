from sqlite3 import Connection

from fastapi import APIRouter, HTTPException, Depends
from model.task import Task, TaskUpdate, TaskCreate
from model.user import User
from auth import get_current_user
from data import db
import service.task as service
from error import Missing, Overlap

router = APIRouter(prefix = "/task")

@router.get("")
def get_all(
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> list[Task]:
    return service.get_all(conn, current_user.user_id)

@router.get("/week")
def get_next_week(
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> list[Task]:
    return service.get_next_week(conn, current_user.user_id)

@router.get("/{id}")
def get_one(
    id: int,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> Task:
    try:
        return service.get_one(conn, id, current_user.user_id)
    except Missing as exc:
        raise HTTPException(status_code = 404, detail=exc.msg)

@router.post("", status_code = 201)
def create(
    task: TaskCreate,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> Task:
    try:
        return service.create(
            conn, current_user.user_id, task, current_user.timezone
        )
    except Overlap as exc:
        raise HTTPException(status_code = 409, detail = exc.msg)


@router.patch("/{id}")
def modify(
    id: int,
    task: TaskUpdate,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> Task:
    try:
        return service.modify(
            conn, id, task, current_user.user_id, current_user.timezone
        )
    except Missing as exc:
        raise HTTPException(status_code = 404, detail=exc.msg)

@router.delete("/{id}")
def delete(
    id: int,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> None:
    try:
        return service.delete(conn, id, current_user.user_id)
    except Missing as exc:
        raise HTTPException(status_code = 404, detail = exc.msg)
