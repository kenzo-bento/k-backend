"""Recurring tasks: the whole series, and single occurrences of it.

An occurrence is addressed by its series and its date:
``/recurring/{id}/occurrences/{YYYY-MM-DD}``.
"""

from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, model_validator

import service.recurring as service
from auth import get_current_user
from data import Connection, db
from data.recurring import get_all as get_all_rules
from data.task import request_to_utc
from error import Missing, Overlap
from helper.time import resolve_timezone
from model.task import CalendarItem, RecurringTask, RecurringTaskUpdate, Task, TaskUpdate
from model.user import User

router = APIRouter(prefix = "/recurring")


class OccurrenceTimes(BaseModel):
    """New times for one occurrence; without an offset, the user's local time."""
    start_time: datetime
    end_time: datetime

    @model_validator(mode="after")
    def validate_time_range(self):
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        return self


def _errors(call):
    try:
        return call()
    except Missing as exc:
        raise HTTPException(status_code=404, detail=exc.msg)
    except Overlap as exc:
        raise HTTPException(status_code=409, detail=exc.msg)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


def _occurrence(conn, user_id, id, day) -> CalendarItem | None:
    import data.recurring as recurring_data
    rule = recurring_data.get_one(conn, id, user_id)
    item = service.get_occurrence(conn, user_id, rule, day)
    return CalendarItem.from_occurrence(item) if item else None


@router.get("")
def get_all(
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> list[RecurringTask]:
    """Every recurring task the user has, ended ones included."""
    return get_all_rules(conn, current_user.user_id)


@router.patch("/{id}")
def modify(
    id: int,
    update: RecurringTaskUpdate,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> RecurringTask:
    """Edit the whole series from today on. A change to its timing splits
    it, so the series returned may have a new id."""
    return _errors(lambda: service.modify(conn, id, update, current_user.user_id))


@router.delete("/{id}")
def delete(
    id: int,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> None:
    """End the series yesterday; past occurrences stay as history. A series
    that hasn't started is deleted outright."""
    _errors(lambda: service.delete(conn, id, current_user.user_id))


@router.put("/{id}/occurrences/{day}")
def move_occurrence(
    id: int,
    day: date,
    times: OccurrenceTimes,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> CalendarItem:
    """Move this occurrence only. Fixed series included: this is the user's
    own explicit change. 409 if the new time overlaps something else."""
    from service.calendar import find_overlap

    tz = resolve_timezone(current_user.timezone)
    start, end = request_to_utc(times.start_time, tz), request_to_utc(times.end_time, tz)

    def run():
        other = find_overlap(conn, current_user.user_id, start, end, exclude=(id, day))
        if other is not None:
            raise Overlap(msg=f'Overlaps "{other.name}"')
        service.move(conn, current_user.user_id, id, day, start, end)
        return _occurrence(conn, current_user.user_id, id, day)

    return _errors(run)


@router.delete("/{id}/occurrences/{day}")
def cancel_occurrence(
    id: int,
    day: date,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> None:
    """Cancel this occurrence only."""
    _errors(lambda: service.cancel(conn, current_user.user_id, id, day))


@router.post("/{id}/occurrences/{day}/restore")
def restore_occurrence(
    id: int,
    day: date,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> CalendarItem:
    """Undo any change to this occurrence: back to the series' times."""
    def run():
        service.restore(conn, current_user.user_id, id, day)
        return _occurrence(conn, current_user.user_id, id, day)

    return _errors(run)


@router.post("/{id}/occurrences/{day}/complete")
def complete_occurrence(
    id: int,
    day: date,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> CalendarItem:
    """Check this occurrence off."""
    def run():
        service.complete(conn, current_user.user_id, id, day, True)
        return _occurrence(conn, current_user.user_id, id, day)

    return _errors(run)


@router.delete("/{id}/occurrences/{day}/complete")
def uncomplete_occurrence(
    id: int,
    day: date,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> CalendarItem:
    """Undo checking this occurrence off."""
    def run():
        service.complete(conn, current_user.user_id, id, day, False)
        return _occurrence(conn, current_user.user_id, id, day)

    return _errors(run)


@router.post("/{id}/occurrences/{day}/detach", status_code=201)
def detach_occurrence(
    id: int,
    day: date,
    changes: TaskUpdate | None = None,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> Task:
    """Turn this occurrence into an ordinary one-off task, with ``changes``
    applied: for edits an occurrence can't hold (name, priority, project).
    Its date is cancelled in the series."""
    return _errors(lambda: service.detach(conn, current_user.user_id, id, day, changes, current_user.timezone))
