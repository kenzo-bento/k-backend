from pydantic import BaseModel, Field
from model.task import TaskCreate, InternalTaskUpdate


class ScheduleProposal(BaseModel):
    tasks: list[TaskCreate] = Field(
        default_factory=list,
        description="New tasks to create.",
    )
    updates: list[InternalTaskUpdate] = Field(
        default_factory=list,
        description="Updates to existing tasks.",
    )