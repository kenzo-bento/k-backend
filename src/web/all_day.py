"""All-day tasks: ``/all-day`` and ``/all-day/{id}``.

Dates are the user's local calendar dates (``YYYY-MM-DD``); ``end_date``
is inclusive. Range reads take both bounds inclusive too.
"""

from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query

import service.all_day as service
from auth import get_current_user
from data import Connection, db
from error import Missing
from model.all_day import AllDayTask, AllDayTaskCreate, AllDayTaskUpdate
from model.user import User

router = APIRouter(prefix="/all-day")

# Same cap as /calendar.
MAX_RANGE = timedelta(days=400)


def _errors(call):
    try:
        return call()
    except Missing as exc:
        raise HTTPException(status_code=404, detail=exc.msg)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("")
def get_range(
    start: date = Query(description="First day, inclusive."),
    end: date = Query(description="Last day, inclusive."),
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> list[AllDayTask]:
    """All-day tasks covering any day in ``start``..``end``."""
    if end < start:
        raise HTTPException(status_code=422, detail="end must be on or after start")
    if end - start > MAX_RANGE:
        raise HTTPException(status_code=422, detail="The range may be at most 400 days")
    return service.get_range(conn, current_user.user_id, start, end)


@router.get("/{id}")
def get_one(
    id: int,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> AllDayTask:
    return _errors(lambda: service.get_one(conn, id, current_user.user_id))


@router.post("", status_code=201)
def create(
    task: AllDayTaskCreate,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> AllDayTask:
    return _errors(lambda: service.create(conn, current_user.user_id, task))


@router.patch("/{id}")
def modify(
    id: int,
    update: AllDayTaskUpdate,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> AllDayTask:
    return _errors(lambda: service.modify(conn, id, update, current_user.user_id))


@router.delete("/{id}")
def delete(
    id: int,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> None:
    _errors(lambda: service.delete(conn, id, current_user.user_id))


@router.post("/{id}/complete")
def complete(
    id: int,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> AllDayTask:
    return _errors(lambda: service.complete(conn, id, current_user.user_id, True))


@router.delete("/{id}/complete")
def uncomplete(
    id: int,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> AllDayTask:
    return _errors(lambda: service.complete(conn, id, current_user.user_id, False))
