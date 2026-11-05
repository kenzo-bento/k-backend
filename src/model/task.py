from pydantic import BaseModel, model_validator, Field
from datetime import date, time
from typing import Literal
from datetime import datetime

# Reminders: by default 15 minutes before a task starts; 0 means "when it
# starts", and at most a week ahead (the database checks the same range).
REMINDER_DEFAULT_MINUTES = 15
REMINDER_MAX_MINUTES = 10080
REMINDER_MINUTES_DESCRIPTION = (
    "How many minutes before the start to send a reminder (0 = when it starts, "
    "at most 10080 = one week). Leave the default 15 unless the user asks for "
    "a different time, e.g. 'remind me an hour before' = 60."
)
REMINDER_ENABLED_DESCRIPTION = (
    "Whether to send a reminder before this starts. Leave true unless the user "
    "asks not to be reminded or notified about it."
)

class TaskCreate(BaseModel):
    name: str
    start_time: datetime
    end_time: datetime
    priority: int
    fixed: bool
    category: Literal["work", "personal"]
    project_id: int | None = None
    reminder_enabled: bool = Field(default=True, description=REMINDER_ENABLED_DESCRIPTION)
    reminder_minutes_before: int = Field(
        default=REMINDER_DEFAULT_MINUTES, ge=0, le=REMINDER_MAX_MINUTES,
        description=REMINDER_MINUTES_DESCRIPTION,
    )

    @model_validator(mode="after")
    def validate_time_range(self):
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        return self

class CharacterizedDraft(BaseModel):
    name: str
    priority: int
    fixed: bool
    category: Literal["work", "personal"]


class TaskUpdate(BaseModel):
    name: str | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    completed: bool | None = None
    priority: int | None = None
    fixed: bool
    category: Literal["work", "personal"] | None = None
    project_id: int | None = None
    reminder_enabled: bool | None = None
    reminder_minutes_before: int | None = Field(default=None, ge=0, le=REMINDER_MAX_MINUTES)


class InternalTaskUpdate(BaseModel):
    id: int
    name: str | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    completed: bool | None = None
    priority: int | None = None
    fixed: bool
    category: Literal["work", "personal"] | None = None
    project_id : int | None = None
    reminder_enabled: bool | None = Field(default=None, description=REMINDER_ENABLED_DESCRIPTION)
    reminder_minutes_before: int | None = Field(
        default=None, ge=0, le=REMINDER_MAX_MINUTES, description=REMINDER_MINUTES_DESCRIPTION,
    )


class Task(BaseModel):
    id: int
    name: str
    start_time: datetime
    end_time: datetime
    completed: bool
    priority: int
    fixed: bool
    category: Literal["work", "personal"]
    updated_at: datetime
    # Google event ID the task was imported from; None if created in K.
    source: str | None = None
    project_id : int | None = None
    reminder_enabled: bool = True
    reminder_minutes_before: int = REMINDER_DEFAULT_MINUTES

    @model_validator(mode="after")
    def validate_time_range(self):
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        return self

class RecurringTaskCreate(BaseModel):
    title: str
    day_of_week: int = Field(ge=0, le=6)
    start_time: time
    end_time: time
    fixed: bool

    start_date: date
    end_date: date | None = None

    category: Literal["work", "personal"]
    timezone: str
    reminder_enabled: bool = Field(default=True, description=REMINDER_ENABLED_DESCRIPTION)
    reminder_minutes_before: int = Field(
        default=REMINDER_DEFAULT_MINUTES, ge=0, le=REMINDER_MAX_MINUTES,
        description=REMINDER_MINUTES_DESCRIPTION,
    )

class RecurringTask(BaseModel):
    id: int
    title: str
    day_of_week: int = Field(ge=0, le=6)
    start_time: time
    end_time: time
    fixed: bool

    start_date: date
    end_date: date | None = None

    category: Literal["work", "personal"]
    timezone: str
    reminder_enabled: bool = True
    reminder_minutes_before: int = REMINDER_DEFAULT_MINUTES

class RecurringTaskUpdate(BaseModel):
    """Partial update: only the fields that are set change.

    An explicit ``end_date=None`` clears the end date (the task repeats
    indefinitely); a None for any other field is ignored.
    """
    title: str | None = None
    day_of_week: int | None = Field(default=None, ge=0, le=6)
    start_time: time | None = None
    end_time: time | None = None
    fixed: bool | None = None

    start_date: date | None = None
    end_date: date | None = None

    category: Literal["work", "personal"] | None = None
    timezone: str | None = None
    reminder_enabled: bool | None = None
    reminder_minutes_before: int | None = Field(default=None, ge=0, le=REMINDER_MAX_MINUTES)

class InternalTaskDelete(BaseModel):
    task_id: int

class InternalRecurringTaskUpdate(BaseModel):
    """An agent's change to an existing recurring task, identified by ``id``.

    Every None field is left unchanged. Structured output often sends every
    field, so a null ``end_date`` can't mean "clear it"; set
    ``clear_end_date`` to make the task repeat indefinitely instead.
    """
    id: int
    title: str | None = None
    day_of_week: int | None = Field(default=None, ge=0, le=6)
    start_time: time | None = None
    end_time: time | None = None
    fixed: bool | None = None

    start_date: date | None = None
    end_date: date | None = None
    clear_end_date: bool = False

    category: Literal["work", "personal"] | None = None
    timezone: str | None = None
    reminder_enabled: bool | None = Field(default=None, description=REMINDER_ENABLED_DESCRIPTION)
    reminder_minutes_before: int | None = Field(
        default=None, ge=0, le=REMINDER_MAX_MINUTES, description=REMINDER_MINUTES_DESCRIPTION,
    )

    def to_update(self) -> RecurringTaskUpdate:
        """The equivalent ``RecurringTaskUpdate`` for the data layer."""
        fields = self.model_dump(exclude={"id", "clear_end_date"}, exclude_none=True)
        if self.clear_end_date:
            fields["end_date"] = None
        return RecurringTaskUpdate(**fields)

class InternalRecurringTaskDelete(BaseModel):
    recurring_task_id: int


# --- occurrences of recurring tasks -------------------------------------------
#
# Occurrences are not stored. service.recurring.expand derives them from a
# recurring task and its exceptions; (recurring_task_id, occurrence_date)
# identifies one.

ExceptionKind = Literal["moved", "cancelled", "completed"]


class RecurringException(BaseModel):
    """How one occurrence differs from its rule.

    ``moved``: at ``new_start_time``-``new_end_time`` instead. ``cancelled``:
    it doesn't happen. ``completed``: checked off, at the new times if set.
    """
    recurring_task_id: int
    occurrence_date: date
    kind: ExceptionKind
    new_start_time: datetime | None = None
    new_end_time: datetime | None = None


class Occurrence(BaseModel):
    """One occurrence of a recurring task, with any exception applied."""
    recurring_task_id: int
    occurrence_date: date
    name: str
    start_time: datetime
    end_time: datetime
    completed: bool = False
    fixed: bool
    category: Literal["work", "personal"]
    # Rules carry no priority; every occurrence gets the default.
    priority: int = 3
    # An exception applies to this occurrence (moved or completed).
    is_exception: bool = False
    # At a different time than the rule gives.
    moved: bool = False
    # The series' reminder preference.
    reminder_enabled: bool = True
    reminder_minutes_before: int = REMINDER_DEFAULT_MINUTES


class CalendarItem(BaseModel):
    """A task or an occurrence, as the calendar and the agents see them.

    One-off tasks have ``kind="task"`` and their ``id``. Occurrences have
    ``kind="occurrence"``, no ``id``, and are identified by
    ``recurring_task_id`` and ``occurrence_date``.
    """
    kind: Literal["task", "occurrence"]
    id: int | None = None
    name: str
    start_time: datetime
    end_time: datetime
    completed: bool
    priority: int
    fixed: bool
    category: Literal["work", "personal"]
    source: str | None = None
    project_id: int | None = None
    recurring_task_id: int | None = None
    occurrence_date: date | None = None
    is_exception: bool = False
    moved: bool = False
    reminder_enabled: bool = True
    reminder_minutes_before: int = REMINDER_DEFAULT_MINUTES

    @classmethod
    def from_task(cls, task: Task) -> "CalendarItem":
        return cls(kind="task", **task.model_dump(exclude={"updated_at"}))

    @classmethod
    def from_occurrence(cls, occurrence: Occurrence) -> "CalendarItem":
        return cls(kind="occurrence", **occurrence.model_dump())


class OccurrenceMove(BaseModel):
    """An agent's move of one occurrence to new times.

    ``reason`` says why, for the reviewer. On a fixed series a move is only
    allowed when the user asked for it: set ``user_requested`` and quote the
    user's words in ``source_text``; the validator checks the quote.
    """
    recurring_task_id: int
    occurrence_date: date
    new_start_time: datetime
    new_end_time: datetime
    reason: str
    user_requested: bool = False
    source_text: str | None = None

    @model_validator(mode="after")
    def validate_time_range(self):
        if self.new_end_time <= self.new_start_time:
            raise ValueError("new_end_time must be after new_start_time")
        return self


class OccurrenceCancel(BaseModel):
    """An agent's cancellation of one occurrence; see ``OccurrenceMove``."""
    recurring_task_id: int
    occurrence_date: date
    reason: str
    user_requested: bool = False
    source_text: str | None = None
