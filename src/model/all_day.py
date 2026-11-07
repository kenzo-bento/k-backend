"""All-day tasks: items for a whole day, or a run of days, with no time.

``start_date`` and ``end_date`` are calendar dates in the user's own
timezone, both inclusive; a one-day item has them equal. All-day tasks
never block time. See migrations/0007_all_day_tasks.sql.
"""

from datetime import date, datetime, time
from typing import Literal

from pydantic import BaseModel, Field, model_validator

REMINDER_DEFAULT_TIME = time(9, 0)

ALL_DAY_REMINDER_ENABLED_DESCRIPTION = (
    "Whether to send a reminder on the first day. Leave true unless the user "
    "asks not to be reminded about it."
)
ALL_DAY_REMINDER_TIME_DESCRIPTION = (
    "Local time of day the reminder goes out on start_date. Leave the default "
    "09:00 unless the user asks for another time."
)


def _check_dates(start: date | None, end: date | None) -> None:
    if start is not None and end is not None and end < start:
        raise ValueError("end_date must be on or after start_date")


class AllDayTaskCreate(BaseModel):
    name: str
    start_date: date
    end_date: date | None = Field(
        default=None, description="Last day, inclusive. Defaults to start_date (one day).",
    )
    priority: int = 3
    fixed: bool = False
    category: Literal["work", "personal"]
    project_id: int | None = None
    reminder_enabled: bool = Field(default=True, description=ALL_DAY_REMINDER_ENABLED_DESCRIPTION)
    reminder_time: time = Field(default=REMINDER_DEFAULT_TIME, description=ALL_DAY_REMINDER_TIME_DESCRIPTION)

    @model_validator(mode="after")
    def validate_dates(self):
        if self.end_date is None:
            self.end_date = self.start_date
        _check_dates(self.start_date, self.end_date)
        return self


class AllDayTask(BaseModel):
    kind: Literal["all_day"] = "all_day"
    id: int
    name: str
    start_date: date
    end_date: date
    completed: bool = False
    priority: int = 3
    fixed: bool = False
    category: Literal["work", "personal"]
    project_id: int | None = None
    # Google event ID the item was imported from; None if created in K.
    source: str | None = None
    reminder_enabled: bool = True
    reminder_time: time = REMINDER_DEFAULT_TIME
    updated_at: datetime

    def covers(self, day: date) -> bool:
        return self.start_date <= day <= self.end_date


class AllDayTaskUpdate(BaseModel):
    """Partial update: only the fields that are set change. An explicit
    ``project_id=None`` unlinks the project."""
    name: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    completed: bool | None = None
    priority: int | None = None
    fixed: bool | None = None
    category: Literal["work", "personal"] | None = None
    project_id: int | None = None
    reminder_enabled: bool | None = None
    reminder_time: time | None = None

    @model_validator(mode="after")
    def validate_dates(self):
        _check_dates(self.start_date, self.end_date)
        return self


class InternalAllDayTaskUpdate(BaseModel):
    """An agent's change to an existing all-day task, identified by ``id``.

    Every None field is left unchanged. A fixed item may only be changed
    when the user asked for it: set ``user_requested`` and quote the user's
    words in ``source_text``; the validator checks the quote.
    """
    id: int
    name: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    completed: bool | None = None
    priority: int | None = None
    fixed: bool | None = None
    category: Literal["work", "personal"] | None = None
    reminder_enabled: bool | None = Field(default=None, description=ALL_DAY_REMINDER_ENABLED_DESCRIPTION)
    reminder_time: time | None = Field(default=None, description=ALL_DAY_REMINDER_TIME_DESCRIPTION)
    user_requested: bool = False
    source_text: str | None = None

    @model_validator(mode="after")
    def validate_dates(self):
        _check_dates(self.start_date, self.end_date)
        return self

    def to_update(self) -> AllDayTaskUpdate:
        """The equivalent ``AllDayTaskUpdate`` for the data layer."""
        return AllDayTaskUpdate(**self.model_dump(
            exclude={"id", "user_requested", "source_text"}, exclude_none=True,
        ))


class InternalAllDayTaskDelete(BaseModel):
    """An agent's removal of an all-day task; same rule for fixed items as
    ``InternalAllDayTaskUpdate``."""
    all_day_task_id: int
    user_requested: bool = False
    source_text: str | None = None
