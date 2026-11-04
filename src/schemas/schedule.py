from pydantic import BaseModel, Field
from model.task import (
    TaskCreate, InternalTaskUpdate, RecurringTaskCreate, InternalTaskDelete,
    InternalRecurringTaskUpdate, InternalRecurringTaskDelete,
    OccurrenceMove, OccurrenceCancel,
)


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
    unmatched_task_refs: list[str] = Field(
        default_factory = list,
        description = (
            "Parts of the request you could not match to an individual task or "
            "occurrence, in the user's words, with why (e.g. 'workout on "
            "Wednesday: no such task; it may be a weekly series'). The "
            "application hands these to the recurring scheduler."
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
    unmatched_series_refs: list[str] = Field(
        default_factory = list,
        description = (
            "Parts of the request you could not match to a weekly series, in "
            "the user's words, with why (e.g. 'workout on Wednesday: no workout "
            "series; the workouts are one-off tasks'). The application hands "
            "these to the task scheduler."
        ),
    )


# The fields of a proposal that change the schedule; the rest are notes.
TASK_CHANGES = ("tasks", "updates", "deletes", "occurrence_moves", "occurrence_cancels")
SERIES_CHANGES = ("recurring_creates", "recurring_updates", "recurring_deletes")


def changes_nothing(part: BaseModel) -> bool:
    """Whether a TaskProposal, RecurringProposal or ScheduleProposal makes
    no schedule change (unmatched notes don't count)."""
    return not any(getattr(part, name, None) for name in (*TASK_CHANGES, *SERIES_CHANGES))


class ScheduleProposal(TaskProposal, RecurringProposal):
    """The whole proposal the validator, the reviewer and the writer see:
    the task scheduler's part and the recurring scheduler's part together.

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
    ) -> "ScheduleProposal":
        """Merge the two schedulers' parts; a part that wasn't run is empty.

        The parts' items are passed through as they are, not re-dumped, so
        each update keeps track of which fields the agent actually set.
        """
        tasks = tasks or TaskProposal()
        recurring = recurring or RecurringProposal()
        return cls(
            **{name: getattr(tasks, name) for name in TaskProposal.model_fields},
            **{name: getattr(recurring, name) for name in RecurringProposal.model_fields},
        )

    def changes_nothing(self) -> bool:
        """Whether the proposal makes no schedule change (it may still have
        rules to remember)."""
        return changes_nothing(self)

    def is_empty(self) -> bool:
        """Whether the proposal changes nothing at all: no schedule change
        and nothing to remember. Unmatched notes don't count."""
        return changes_nothing(self) and not self.remember
