from pydantic import BaseModel, Field
from model.task import TaskCreate, InternalTaskUpdate, RecurringTaskCreate, InternalTaskDelete


class ScheduleProposal(BaseModel):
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
    recurring_creates: list[RecurringTaskCreate] = Field(
        default_factory = list,
        description = "New weekly recurring tasks to create",
    )