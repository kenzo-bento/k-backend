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


class ScheduleProposal(TaskProposal, RecurringProposal):
    """The whole proposal the validator, the reviewer and the writer see:
    the task scheduler's part and the recurring scheduler's part together."""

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

    def is_empty(self) -> bool:
        """Whether the proposal changes nothing at all."""
        return not any(getattr(self, name) for name in type(self).model_fields)
