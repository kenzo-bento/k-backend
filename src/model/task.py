from pydantic import BaseModel, model_validator
from typing import Literal
from datetime import datetime

class TaskCreate(BaseModel):
    name: str
    start_time: datetime
    end_time: datetime
    priority: int
    fixed: bool
    category: Literal["work", "personal"]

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
    priority: int
    fixed: bool
    category: Literal["work", "personal"]


class InternalTaskUpdate(BaseModel):
    id: int
    name: str | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    completed: bool | None = None
    priority: int
    fixed: bool
    category: Literal["work", "personal"]


class Task(BaseModel):
    id: int
    name: str
    start_time: datetime
    end_time: datetime
    completed: bool
    priority: int
    fixed: bool
    category: Literal["work", "personal"]

    @model_validator(mode="after")
    def validate_time_range(self):
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        return self