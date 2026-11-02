from pydantic import BaseModel, Field
from datetime import time
from typing import Literal

# ``routine`` is the user's own free-text preferences, written at signup
# and in settings. ``model_notes`` is written only by the weekly profiler;
# users never set it, so it is absent from ProfileCreate and ProfileUpdate.
ROUTINE_MAX = 2000
MODEL_NOTES_MAX = 4000

class ProfileCreate(BaseModel):
    wake_time: time
    sleep_time: time
    focus_time: Literal["mornings", "afternoons", "evenings"]
    focus_length: int
    routine: str | None = Field(default=None, max_length=ROUTINE_MAX)

class Profile(BaseModel):
    user_id: int
    wake_time: time
    sleep_time: time
    focus_time: Literal["mornings", "afternoons", "evenings"]
    focus_length: int
    routine: str | None = None
    model_notes: str | None = None

class _ScheduleUpdate(BaseModel):
    wake_time: time | None = None
    sleep_time: time | None = None
    focus_time: Literal["mornings", "afternoons", "evenings"] | None = None
    focus_length: int | None = None

class ProfileUpdate(_ScheduleUpdate):
    """What the user may change."""
    routine: str | None = Field(default=None, max_length=ROUTINE_MAX)

class ProfilerUpdate(_ScheduleUpdate):
    """What the weekly profiler may change: never the user's own routine."""
    model_notes: str | None = Field(default=None, max_length=MODEL_NOTES_MAX)
