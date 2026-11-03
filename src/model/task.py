from pydantic import BaseModel, model_validator, Field
from datetime import date, time
from typing import Literal
from datetime import datetime

class TaskCreate(BaseModel):
    name: str
    start_time: datetime
    end_time: datetime
    priority: int
    fixed: bool
    category: Literal["work", "personal"]
    project_id: int | None = None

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

class InternalTaskDelete(BaseModel):
    task_id: int