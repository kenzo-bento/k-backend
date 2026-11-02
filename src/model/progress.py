from pydantic import BaseModel, Field
from datetime import datetime

class ProjectProgress(BaseModel):
    id: int
    project_id: int
    timestamp: datetime
    completed_work: str
    hours_spent: float | None = Field(default=None, ge=0)
    progress_notes: str | None = None
    estimated_remaining_hours: float | None = Field(default=None, ge=0)

class ProjectProgressCreate(BaseModel):
    project_id: int
    timestamp: datetime
    completed_work: str
    hours_spent: float | None = Field(default=None, ge=0)
    progress_notes: str | None = None
    estimated_remaining_hours: float | None = Field(default=None, ge=0)

class ProjectProgressUpdate(BaseModel):
    project_id: int | None = None
    timestamp: datetime | None = None
    completed_work: str | None = None
    hours_spent: float | None = Field(default=None, ge=0)
    progress_notes: str | None = None
    estimated_remaining_hours: float | None = Field(default=None, ge=0)
