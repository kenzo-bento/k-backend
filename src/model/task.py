from pydantic import BaseModel, model_validator
from datetime import datetime

class TaskCreate(BaseModel):
    name: str
    details: str | None = None
    start_time: datetime
    end_time: datetime

    @model_validator(mode="after")
    def validate_time_range(self):
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        return self

class TaskUpdate(BaseModel):
    name: str | None = None
    details: str | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    completed: bool | None = None

class Task(BaseModel):
    id: int
    name: str
    details: str | None = None
    start_time: datetime
    end_time: datetime

    @model_validator(mode="after")
    def validate_time_range(self):
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        return self