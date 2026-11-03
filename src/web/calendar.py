from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query

import service.calendar as service
from auth import get_current_user
from data import Connection, db
from data.task import request_to_utc
from helper.time import resolve_timezone
from model.task import CalendarItem
from model.user import User

router = APIRouter(prefix = "/calendar")

# A range longer than this is refused: occurrences are expanded per request.
MAX_RANGE = timedelta(days=400)


@router.get("")
def get_range(
    start: datetime = Query(description="Range start; without an offset, the user's local time."),
    end: datetime = Query(description="Range end, exclusive; same convention."),
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> list[CalendarItem]:
    """One-off tasks and recurring occurrences overlapping ``start``..``end``.

    Occurrences have ``kind="occurrence"``, no ``id``, and are identified by
    ``recurring_task_id`` and ``occurrence_date``; ``is_exception`` and
    ``moved`` say whether they differ from their series.
    """
    tz = resolve_timezone(current_user.timezone)
    start, end = request_to_utc(start, tz), request_to_utc(end, tz)
    if end <= start:
        raise HTTPException(status_code=422, detail="end must be after start")
    if end - start > MAX_RANGE:
        raise HTTPException(status_code=422, detail="The range may be at most 400 days")
    return service.get_items(conn, current_user.user_id, start, end)
