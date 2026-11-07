from typing import Literal

from pydantic import BaseModel, Field, model_validator
from model.all_day import AllDayTaskCreate, InternalAllDayTaskDelete, InternalAllDayTaskUpdate
from model.task import (
    TaskCreate, InternalTaskUpdate, RecurringTaskCreate, InternalTaskDelete,
    InternalRecurringTaskUpdate, InternalRecurringTaskDelete,
    OccurrenceMove, OccurrenceCancel,
)


class UnmatchedRef(BaseModel):
    """Part of a request a scheduler couldn't match to anything it handles.

    ``likely`` says which scheduler the part probably belongs to; the
    application hands it there. A plain string is read as ``text`` with
    ``likely="unknown"``.
    """
    text: str = Field(description="The part of the request, in the user's words, and why it didn't match.")
    likely: Literal["task", "series", "all_day", "unknown"] = Field(
        default="unknown",
        description=(
            "Which scheduler it probably belongs to: 'task' (individual tasks or single "
            "occurrences), 'series' (weekly recurring series), 'all_day' (all-day items "
            "with no time of day), or 'unknown'."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _from_string(cls, value):
        return {"text": value} if isinstance(value, str) else value

    def __str__(self) -> str:
        return self.text


class TaskProposal(BaseModel):
    """What the task scheduler proposes: changes to individual tasks, and
    to single occurrences of a recurring task (never the whole series)."""

    tasks: list[TaskCreate] = Field(
        default_factory=list,
        description="New tasks to create.",
    )
    updates: list[InternalTaskUpdate] = Field(
        default_factory=list,
        description="Updates to existing tasks.",
    )
    deletes: list[InternalTaskDelete] = Field(
        default_factory = list,
        description = "Deleting existing tasks.",
    )
    occurrence_moves: list[OccurrenceMove] = Field(
        default_factory = list,
        description = (
            "Moves of single occurrences of a recurring task, by "
            "recurring_task_id and occurrence_date, with a short reason. The rest "
            "of the series stays as it is. An occurrence of a fixed series may "
            "only be moved when the user asked for it: set user_requested and "
            "quote the user's words in source_text."
        ),
    )
    occurrence_cancels: list[OccurrenceCancel] = Field(
        default_factory = list,
        description = (
            "Cancellations of single occurrences of a recurring task, by "
            "recurring_task_id and occurrence_date, with a short reason. Same "
            "rule for fixed series as occurrence_moves."
        ),
    )
    unmatched_task_refs: list[UnmatchedRef] = Field(
        default_factory = list,
        description = (
            "Parts of the request you could not match to an individual task or "
            "occurrence, in the user's words, with why (e.g. 'workout on "
            "Wednesday: no such task; it may be a weekly series'), and which "
            "scheduler they likely belong to. The application hands them there."
        ),
    )


class RecurringProposal(BaseModel):
    """What the recurring scheduler proposes: changes to recurring task
    rules, each applying to the whole series."""

    recurring_creates: list[RecurringTaskCreate] = Field(
        default_factory = list,
        description = "New weekly recurring tasks to create",
    )
    recurring_updates: list[InternalRecurringTaskUpdate] = Field(
        default_factory = list,
        description = (
            "Changes to existing recurring tasks, by recurring task id. Upcoming "
            "occurrences are regenerated to match; occurrences that are completed "
            "or were edited on their own are kept."
        ),
    )
    recurring_deletes: list[InternalRecurringTaskDelete] = Field(
        default_factory = list,
        description = (
            "Existing recurring tasks to end, by recurring task id. Their upcoming "
            "occurrences are removed; past, completed and individually edited "
            "occurrences are kept."
        ),
    )
    unmatched_series_refs: list[UnmatchedRef] = Field(
        default_factory = list,
        description = (
            "Parts of the request you could not match to a weekly series, in "
            "the user's words, with why (e.g. 'workout on Wednesday: no workout "
            "series; the workouts are one-off tasks'), and which scheduler they "
            "likely belong to. The application hands them there."
        ),
    )


class AllDayProposal(BaseModel):
    """What the all-day scheduler proposes: all-day items, which have dates
    but no time of day and never block time."""

    all_day_creates: list[AllDayTaskCreate] = Field(
        default_factory = list,
        description = "New all-day items. end_date is inclusive and defaults to start_date.",
    )
    all_day_updates: list[InternalAllDayTaskUpdate] = Field(
        default_factory = list,
        description = (
            "Changes to existing all-day items, by their real id. A fixed item's "
            "dates may only change when the user asked: set user_requested and "
            "quote the user's words in source_text."
        ),
    )
    all_day_deletes: list[InternalAllDayTaskDelete] = Field(
        default_factory = list,
        description = "All-day items to remove, by their real id. Same rule for fixed items.",
    )
    unmatched_all_day_refs: list[UnmatchedRef] = Field(
        default_factory = list,
        description = (
            "Parts of the request that are not all-day items (they have a time of "
            "day, or repeat weekly), in the user's words with why, and which "
            "scheduler they likely belong to. The application hands them there."
        ),
    )


# The fields of a proposal that change the schedule; the rest are notes.
TASK_CHANGES = ("tasks", "updates", "deletes", "occurrence_moves", "occurrence_cancels")
SERIES_CHANGES = ("recurring_creates", "recurring_updates", "recurring_deletes")
ALL_DAY_CHANGES = ("all_day_creates", "all_day_updates", "all_day_deletes")


def changes_nothing(part: BaseModel) -> bool:
    """Whether a TaskProposal, RecurringProposal, AllDayProposal or
    ScheduleProposal makes no schedule change (unmatched notes don't count)."""
    return not any(getattr(part, name, None) for name in (*TASK_CHANGES, *SERIES_CHANGES, *ALL_DAY_CHANGES))


class ScheduleProposal(TaskProposal, RecurringProposal, AllDayProposal):
    """The whole proposal the validator, the reviewer and the writer see:
    the task, recurring and all-day schedulers' parts together.

    ``remember`` carries the request's lasting rules (from the
    characterizer) to the writer, which adds them to the routine notes.
    """

    remember: list[str] = Field(
        default_factory = list,
        description = "Lasting rules to add to the user's routine notes.",
    )

    @classmethod
    def combine(
        cls,
        tasks: TaskProposal | None = None,
        recurring: RecurringProposal | None = None,
        all_day: AllDayProposal | None = None,
    ) -> "ScheduleProposal":
        """Merge the schedulers' parts; a part that wasn't run is empty.

        The parts' items are passed through as they are, not re-dumped, so
        each update keeps track of which fields the agent actually set.
        """
        tasks = tasks or TaskProposal()
        recurring = recurring or RecurringProposal()
        all_day = all_day or AllDayProposal()
        return cls(
            **{name: getattr(tasks, name) for name in TaskProposal.model_fields},
            **{name: getattr(recurring, name) for name in RecurringProposal.model_fields},
            **{name: getattr(all_day, name) for name in AllDayProposal.model_fields},
        )

    def changes_nothing(self) -> bool:
        """Whether the proposal makes no schedule change (it may still have
        rules to remember)."""
        return changes_nothing(self)

    def is_empty(self) -> bool:
        """Whether the proposal changes nothing at all: no schedule change
        and nothing to remember. Unmatched notes don't count."""
        return changes_nothing(self) and not self.remember
