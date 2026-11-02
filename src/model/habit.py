from pydantic import Field, BaseModel
from datetime import datetime
from typing import Annotated

Weekday = Annotated[int, Field(ge=0, le=6)]  # 0 = Monday, 6 = Sunday

class Habit(BaseModel):
    id: int | None = None
    name: str
    description: str | None = None
    target_duration: int | None = Field(default=None, gt=0)  # minutes
    target_days: list[Weekday] | None = None
    is_active: bool = True
    created_at: datetime | None = None
    updated_at: datetime | None = None

class HabitCreate(BaseModel):
    name: str
    description: str | None = None
    target_duration: int | None = Field(default=None, gt=0)  # minutes
    target_days: list[Weekday] | None = None
    is_active: bool = True

class HabitUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    target_duration: int | None = Field(default=None, gt=0)  # minutes
    target_days: list[Weekday] | None = None
    is_active: bool | None = None
