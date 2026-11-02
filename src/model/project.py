from pydantic import BaseModel, Field
from datetime import datetime


class Project(BaseModel):
    id: int | None = None
    name: str
    description: str | None = None
    deadline: datetime | None = None
    priority: int = Field(default=3, ge=1, le=5)
    estimated_total_hours: float | None = Field(default=None, ge=0)
    is_active: bool = True
    created_at: datetime | None = None
    updated_at: datetime | None = None

class ProjectCreate(BaseModel):
    name: str
    description: str | None = None
    deadline: datetime | None = None
    priority: int = Field(default=3, ge=1, le=5)
    estimated_total_hours: float | None = Field(default=None, ge=0)
    is_active: bool = True

class ProjectUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    deadline: datetime | None = None
    priority: int | None = Field(default=None, ge=1, le=5)
    estimated_total_hours: float | None = Field(default=None, ge=0)
    is_active: bool | None = None
