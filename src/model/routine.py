from pydantic import BaseModel
from typing import Optional

class TimeWindow(BaseModel):
    start: str
    end: str


class FocusPeriod(BaseModel):
    day: str
    start: str
    end: str


class RoutineProfile(BaseModel):
    timezone: str
    user_id: int
    likely_wakeup_time: Optional[TimeWindow] = None
    breakfast_window: Optional[TimeWindow] = None
    lunch_window: Optional[TimeWindow] = None
    dinner_window: Optional[TimeWindow] = None
    potential_focus_hours: list[FocusPeriod] = []

def default_routine_profile(user_id: int, timezone: str) -> RoutineProfile:
    return RoutineProfile(
        timezone = timezone,
        user_id=user_id,
        likely_wakeup_time=TimeWindow(
            start="07:00",
            end="08:00",
        ),
        breakfast_window=TimeWindow(
            start="07:30",
            end="09:00",
        ),
        lunch_window=TimeWindow(
            start="12:00",
            end="13:00",
        ),
        dinner_window=TimeWindow(
            start="18:00",
            end="19:30",
        ),
        potential_focus_hours=[
            FocusPeriod(
                day=day,
                start="09:00",
                end="12:00",
            )
            for day in [
                "Monday", "Tuesday", "Wednesday",
                "Thursday", "Friday",
            ]
        ] + [
            FocusPeriod(
                day=day,
                start="13:00",
                end="16:00",
            )
            for day in [
                "Monday", "Tuesday", "Wednesday",
                "Thursday", "Friday",
            ]
        ],
    )
