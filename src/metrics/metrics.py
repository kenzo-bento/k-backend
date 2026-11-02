"""Deterministic quality metrics for one week of a user's schedule.

Each metric is a score from 1 (poor) to 100 (good), or None when the week
gives it nothing to measure (for example, preference alignment without a
profile). ``overall`` is the plain mean of the metrics that could be
measured, on the same scale.

Internally every metric is first computed as a fraction from 0 to 1 (a
share of hours, of tasks or of checks that pass), and only mapped onto the
1-100 scale on output, linearly: ``1 + 99 * fraction``. A fraction of 0
is the worst case the metric can describe, not merely a bad week, so a 1
is reserved for schedules that fail a metric completely. Ratios in
``details`` (such as ``focus_window_share``) stay plain 0-1 shares.

    workload_distribution  no overloaded days and no excessive pile-up of
                           flexible work on one day; light days are fine
    scheduling_efficiency  time lost to awkward gaps, and needless splitting
                           of one task into extra sittings
    priority_alignment     important work gets enough time, and work with a
                           deadline finishes with adequate lead time
    behavioral_realism     whether the week could actually be followed
    preference_alignment   focus window and session length from the profile

The metrics judge placement, not intent. They deliberately do not reward
uniformity (front-loading the week is fine) or a priority-first order
(deadlines, not priority alone, decide what comes first).

Times are judged on the user's own clock: tasks are stored in UTC, but "a
long day" or "a morning" only means something where the user is. The
routine follows the rules the scheduling agents are given: breakfast an
hour after waking (30 minutes), lunch 12:00-13:00, dinner 18:00-19:00, and
15 minutes between tasks. Fixed tasks are commitments the scheduler could
not move, so they use up a day's time but are not blamed for placement.
"""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from itertools import combinations
from statistics import mean
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from helper.time import resolve_timezone
from model.profile import Profile
from model.task import Task


# Breaks shorter than this between two tasks are a buffer violation.
BUFFER = timedelta(minutes=15)
# Gaps at least this long are usable free time, not waste.
USABLE_GAP = timedelta(hours=1)
# A sitting shorter than this, split off a task that has other sittings,
# is a stub that should have been folded into another sitting.
MIN_SESSION = timedelta(minutes=30)
# Focused work beyond this many hours in a day is not realistic.
MAX_FOCUS_HOURS_PER_DAY = 6.0
# A work session may run this much longer than the user's focus length.
SESSION_TOLERANCE = 1.5
# Priority 4-5 on the 1-5 scale counts as high priority.
HIGH_PRIORITY = 4

# Workload: a day is overloaded once fixed plus flexible commitments exceed
# this share of its available time (waking hours minus meals).
MAX_DAY_SHARE = 0.7
# Workload: flexible work piling up on one day is only excessive above both
# this share of the week's flexible hours and this many hours.
CONCENTRATION_SHARE = 0.6
COMFORTABLE_FLEX_HOURS = 4.0

# Priority: how long before its deadline a task should be finished, by
# priority. Priorities not listed only need to finish by the deadline.
LEAD_TIME = {5: timedelta(hours=24), 4: timedelta(hours=12)}

# Routine used when there is no profile.
DEFAULT_WAKE = time(7, 0)
DEFAULT_SLEEP = time(23, 0)
DEFAULT_FOCUS_MINUTES = 90

# Weights inside preference alignment.
FOCUS_WINDOW_WEIGHT = 0.6
FOCUS_LENGTH_WEIGHT = 0.4

# Output scale.
SCORE_MIN = 1.0
SCORE_MAX = 100.0

# Sittings of one task share a name up to a trailing number, as in the
# scheduler's "<Subject> Study Session #<N>" or "Essay (part 2)".
_SITTING_SUFFIX = re.compile(r"\s*(#\s*\d+|\(\s*(part|session)\s*\d+\s*\)|(part|session)\s+\d+)\s*$",
                             re.IGNORECASE)


class ScheduleQuality(BaseModel):
    """Scores for one week, each 1-100; see the module docstring."""

    week_start: date | None
    workload_distribution: float | None
    scheduling_efficiency: float | None
    priority_alignment: float | None
    behavioral_realism: float | None
    preference_alignment: float | None
    overall: float | None
    # Raw figures behind the scores, for explaining them.
    details: dict[str, Any]


Interval = tuple[datetime, datetime]


@dataclass
class _Item:
    task: Task
    start: datetime  # local
    end: datetime  # local

    @property
    def day(self) -> date:
        return self.start.date()

    @property
    def duration(self) -> timedelta:
        return self.end - self.start

    @property
    def flexible(self) -> bool:
        return not self.task.fixed

    @property
    def is_work(self) -> bool:
        return self.task.category == "work"

    @property
    def identity(self) -> str:
        """The task this sitting belongs to: its name without a sitting number."""
        return _SITTING_SUFFIX.sub("", self.task.name).strip().casefold()


@dataclass
class _Routine:
    tz: ZoneInfo
    wake: time
    sleep: time
    focus_time: str | None
    focus_length: timedelta

    @classmethod
    def from_profile(cls, profile: Profile | None, tz: ZoneInfo) -> "_Routine":
        if profile is None:
            return cls(tz, DEFAULT_WAKE, DEFAULT_SLEEP, None, timedelta(minutes=DEFAULT_FOCUS_MINUTES))
        return cls(
            tz,
            _naive(profile.wake_time),
            _naive(profile.sleep_time),
            profile.focus_time,
            timedelta(minutes=profile.focus_length),
        )

    @property
    def max_sitting(self) -> timedelta:
        return self.focus_length * SESSION_TOLERANCE

    def at(self, day: date, clock: time) -> datetime:
        return datetime.combine(day, clock, tzinfo=self.tz)

    def awake(self, day: date) -> Interval:
        """Waking hours that start on ``day``; may run past midnight."""
        start, end = self.at(day, self.wake), self.at(day, self.sleep)
        if end <= start:
            end += timedelta(days=1)
        return start, end

    def meals(self, day: date) -> list[Interval]:
        breakfast = self.awake(day)[0] + timedelta(hours=1)
        return [
            (breakfast, breakfast + timedelta(minutes=30)),
            (self.at(day, time(12)), self.at(day, time(13))),
            (self.at(day, time(18)), self.at(day, time(19))),
        ]

    def available(self, day: date) -> timedelta:
        """Waking time on ``day`` not taken by meals."""
        awake_start, awake_end = self.awake(day)
        meals = sum((end - start for start, end in self.meals(day)), timedelta())
        return awake_end - awake_start - meals

    def focus_window(self, day: date) -> Interval | None:
        awake_start, awake_end = self.awake(day)
        return {
            "mornings": (awake_start, self.at(day, time(12))),
            "afternoons": (self.at(day, time(12)), self.at(day, time(17))),
            "evenings": (self.at(day, time(17)), awake_end),
        }.get(self.focus_time)

    def is_awake(self, item: _Item) -> bool:
        # A task after midnight may belong to the previous day's waking hours.
        return any(
            start <= item.start and item.end <= end
            for start, end in (self.awake(item.day), self.awake(item.day - timedelta(days=1)))
        )


# --- public API ----------------------------------------------------------------

def evaluate_schedule(
    tasks: list[Task],
    profile: Profile | None = None,
    timezone: str | None = None,
    week_start: date | None = None,
    deadlines: dict[int, datetime] | None = None,
) -> ScheduleQuality:
    """Score one week of ``tasks``.

    ``timezone`` is the user's IANA zone (UTC if omitted). ``week_start`` is
    the first local day of the week; by default, the Monday of the earliest
    task. Tasks starting outside those seven days are ignored. Without a
    ``profile`` a 07:00-23:00 day is assumed and preference alignment is
    not measured.

    ``deadlines`` maps task IDs to the instant each task is due (tasks carry
    no deadline field of their own). Without it, lead time before deadlines
    is not measured; a naive deadline is read in ``timezone``.
    """
    tz = resolve_timezone(timezone)
    routine = _Routine.from_profile(profile, tz)

    local = [_Item(t, t.start_time.astimezone(tz), t.end_time.astimezone(tz)) for t in tasks]

    if week_start is None and local:
        first = min(item.day for item in local)
        week_start = first - timedelta(days=first.weekday())

    days = [week_start + timedelta(days=i) for i in range(7)] if week_start else []
    items = sorted((item for item in local if item.day in days), key=lambda item: item.start)

    due = {
        task_id: (when if when.tzinfo else when.replace(tzinfo=tz)).astimezone(tz)
        for task_id, when in (deadlines or {}).items()
    }

    details: dict[str, Any] = {"tasks": len(items)}

    scores = {
        "workload_distribution": _workload_distribution(items, days, routine, details),
        "scheduling_efficiency": _scheduling_efficiency(items, routine, details),
        "priority_alignment": _priority_alignment(items, due, details),
        "behavioral_realism": _behavioral_realism(items, routine, details),
        "preference_alignment": _preference_alignment(items, profile, routine, details),
    }

    measured = [score for score in scores.values() if score is not None]

    # Averaged as fractions, then scaled once, so ``overall`` is exactly the
    # mean of the published per-metric scores (before rounding).
    return ScheduleQuality(
        week_start=week_start,
        **{name: _to_score(score) for name, score in scores.items()},
        overall=_to_score(mean(measured)) if measured else None,
        details=details,
    )


def quality_of_schedule(
    tasks: list[Task],
    profile: Profile | None = None,
    timezone: str | None = None,
    week_start: date | None = None,
    deadlines: dict[int, datetime] | None = None,
) -> float:
    """Overall quality of one week of ``tasks``, from 1 (poor) to 100 (good).

    See ``evaluate_schedule`` for the arguments and the per-metric scores.
    A week with nothing to measure scores 100: there is nothing to fault.
    """
    overall = evaluate_schedule(tasks, profile, timezone, week_start, deadlines).overall
    return SCORE_MAX if overall is None else overall


# --- workload distribution -----------------------------------------------------

def _workload_distribution(
    items: list[_Item], days: list[date], routine: _Routine, details: dict
) -> float | None:
    """Mean of two checks on flexible work. Light days are never penalised,
    and an uneven week is fine as long as no day is overloaded.

    Overload: a day may commit up to 70% of its available time (waking
    hours minus meals) to fixed plus flexible tasks. Past that, the excess
    is blamed on flexible work, never on fixed commitments. The score is
    the share of the week's flexible hours that are not excess.

    Concentration: the heaviest days may hold up to 60% of the week's
    flexible hours, or 4 hours, whichever is more. Hours beyond that are
    excessive pile-up; the score is the share of flexible hours that are
    not. A single short task never counts as a pile-up.
    """
    flexible_by_day = {
        day: sum((i.duration for i in items if i.day == day and i.flexible), timedelta())
        for day in days
    }
    fixed_by_day = {
        day: sum((i.duration for i in items if i.day == day and not i.flexible), timedelta())
        for day in days
    }

    details["flexible_hours_per_day"] = {d.isoformat(): _hours(h) for d, h in flexible_by_day.items()}
    details["fixed_hours_per_day"] = {d.isoformat(): _hours(h) for d, h in fixed_by_day.items()}

    week = sum(flexible_by_day.values(), timedelta())
    if not week:
        return None

    excess = timedelta()
    overloaded = []
    for day in days:
        flexible, fixed = flexible_by_day[day], fixed_by_day[day]
        over = flexible + fixed - routine.available(day) * MAX_DAY_SHARE
        if over > timedelta() and flexible:
            excess += min(over, flexible)
            overloaded.append(day.isoformat())
    details["overloaded_days"] = overloaded

    allowed = max(week * CONCENTRATION_SHARE, timedelta(hours=COMFORTABLE_FLEX_HOURS))
    piled_up = sum((max(load - allowed, timedelta()) for load in flexible_by_day.values()), timedelta())
    details["heaviest_day_share"] = _round(max(flexible_by_day.values()) / week)

    return mean([1 - excess / week, 1 - piled_up / week])


# --- scheduling efficiency -----------------------------------------------------

def _scheduling_efficiency(items: list[_Item], routine: _Routine, details: dict) -> float | None:
    """Share of the scheduled stretch not lost to awkward gaps, times the
    share of sittings that are not needless splits.

    Gaps: between two tasks on the same day, the first 15 minutes are a
    buffer and meals are breaks, not waste. A remaining gap shorter than an
    hour is too short to use, so everything in it past the buffer counts as
    waste; gaps of an hour or more are free time. This measures waste
    relative to the time occupied, not how much work is scheduled: two
    gap-free days of 2 and 8 hours are equally efficient.

    Splits: a short task is not fragmentation; splitting one task into more
    sittings than it needs is. Sittings of the same task (same name up to a
    trailing "#N" or "part N") are needless when, on one day, they would
    fit together in a single sitting of at most 1.5x the focus length, or
    when one is a stub under 30 minutes. Spreading a task over several days
    is never penalised.
    """
    if not items:
        return None

    scheduled = sum((item.duration for item in items), timedelta())
    waste = timedelta()

    for day, on_day in _by_day(items).items():
        meals = routine.meals(day)
        for gap_start, gap_end in _gaps(on_day):
            in_meals = sum((_overlap((gap_start, gap_end), meal) for meal in meals), timedelta())
            effective = gap_end - gap_start - in_meals
            if effective < USABLE_GAP:
                waste += max(effective - BUFFER, timedelta())

    needless = _needless_splits(items, routine)

    details["wasted_minutes"] = int(waste.total_seconds() // 60)
    details["needless_splits"] = len(needless)

    used = scheduled / (scheduled + waste)
    return used * (1 - len(needless) / len(items))


def _needless_splits(items: list[_Item], routine: _Routine) -> list[_Item]:
    """Sittings that should have been part of another sitting of the same task."""
    sittings: dict[str, list[_Item]] = {}
    for item in items:
        if item.flexible:
            sittings.setdefault(item.identity, []).append(item)

    needless: list[_Item] = []
    for group in sittings.values():
        if len(group) < 2:
            continue

        # Stubs: too short to be worth a sitting of their own.
        stubs = [item for item in group if item.duration < MIN_SESSION]
        needless += stubs[: len(group) - 1]  # at least one sitting remains

        # Same-day sittings that would fit in one: all but one are extra.
        for on_day in _by_day([item for item in group if item not in needless]).values():
            if len(on_day) > 1 and sum((i.duration for i in on_day), timedelta()) <= routine.max_sitting:
                needless += on_day[1:]

    return needless


# --- priority alignment --------------------------------------------------------

def _priority_alignment(items: list[_Item], due: dict[int, datetime], details: dict) -> float | None:
    """Mean of two checks on flexible tasks. Order within a day is not
    judged: priority alone cannot say what should come first.

    Time: the share of flexible hours going to high-priority (4-5) tasks
    relative to their share of the tasks, capped at 1. Below 1 means
    important tasks get less time than the rest.

    Lead time (only for tasks with a deadline): a task finished at least
    its lead time before the deadline (24 hours for priority 5, 12 for
    priority 4, none otherwise) scores 1, one finished after the deadline
    scores 0, and in between scales linearly. Tasks are weighted by
    priority, so a late priority-5 task costs five times a priority-1 one.
    """
    flexible = [item for item in items if item.flexible]
    checks = []

    high = [item for item in flexible if item.task.priority >= HIGH_PRIORITY]
    if high and len(high) < len(flexible):
        total = sum((item.duration for item in flexible), timedelta())
        hour_share = sum((item.duration for item in high), timedelta()) / total
        count_share = len(high) / len(flexible)
        checks.append(min(1.0, hour_share / count_share))

    with_deadline = [item for item in flexible if item.task.id in due]
    if with_deadline:
        weighted = weights = 0.0
        late = []
        for item in with_deadline:
            slack = due[item.task.id] - item.end
            needed = LEAD_TIME.get(item.task.priority, timedelta())
            if slack < timedelta():
                fit = 0.0
                late.append(item.task.id)
            elif slack >= needed:
                fit = 1.0
            else:
                fit = slack / needed
            weighted += item.task.priority * fit
            weights += item.task.priority
        details["finished_after_deadline"] = late
        checks.append(weighted / weights)

    return mean(checks) if checks else None


# --- behavioral realism --------------------------------------------------------

def _behavioral_realism(items: list[_Item], routine: _Routine, details: dict) -> float | None:
    """Mean of five checks, each the share of cases that are followable.

    * overlaps: tasks not double-booked against another task
    * buffers: consecutive tasks with at least 15 minutes (or a meal)
      between them; two fixed tasks back to back are exempt
    * routine: flexible tasks inside waking hours and clear of meals
    * sessions: flexible work no longer than 1.5x the focus length
    * daily focus: per day, up to 6 hours of work scores 1, more scales down
    """
    if not items:
        return None

    checks = []

    clashing = {
        id(item)
        for first, second in combinations(items, 2)
        if _overlap((first.start, first.end), (second.start, second.end))
        for item in (first, second)
    }
    details["overlapping_tasks"] = len(clashing)
    checks.append(1 - len(clashing) / len(items))

    pairs = buffered = 0
    for day, on_day in _by_day(items).items():
        meals = routine.meals(day)
        for first, second in zip(on_day, on_day[1:]):
            if second.start < first.end or not (first.flexible or second.flexible):
                continue  # overlaps are counted above; fixed pairs are exempt
            pairs += 1
            meal_between = any(first.end <= start and end <= second.start for start, end in meals)
            buffered += meal_between or second.start - first.end >= BUFFER
    details["buffer_violations"] = pairs - buffered
    if pairs:
        checks.append(buffered / pairs)

    flexible = [item for item in items if item.flexible]
    if flexible:
        in_routine = [
            item for item in flexible
            if routine.is_awake(item)
            and not any(_overlap((item.start, item.end), meal) for meal in routine.meals(item.day))
        ]
        details["outside_routine"] = len(flexible) - len(in_routine)
        checks.append(len(in_routine) / len(flexible))

    work = [item for item in flexible if item.is_work]
    if work:
        checks.append(sum(item.duration <= routine.max_sitting for item in work) / len(work))

    work_hours = {
        day: _hours(sum((i.duration for i in on_day if i.is_work), timedelta()))
        for day, on_day in _by_day(items).items()
    }
    busy_days = [hours for hours in work_hours.values() if hours > 0]
    details["work_hours_per_day"] = {d.isoformat(): h for d, h in work_hours.items()}
    if busy_days:
        checks.append(mean(min(1.0, MAX_FOCUS_HOURS_PER_DAY / hours) for hours in busy_days))

    return mean(checks)


# --- preference alignment ------------------------------------------------------

def _preference_alignment(
    items: list[_Item], profile: Profile | None, routine: _Routine, details: dict
) -> float | None:
    """How well flexible work matches the profile.

    Window (60%): share of flexible work time inside the focus window
    (mornings: waking to 12:00, afternoons: 12:00-17:00, evenings: 17:00 to
    sleep). Length (40%): mean of min/max between each session's length and
    the preferred focus length.
    """
    if profile is None:
        return None

    work = [item for item in items if item.flexible and item.is_work]
    if not work:
        return None

    total = sum((item.duration for item in work), timedelta())
    inside = timedelta()
    for item in work:
        window = routine.focus_window(item.day)
        if window:
            inside += _overlap((item.start, item.end), window)

    preferred = routine.focus_length
    length_fit = mean(
        min(item.duration, preferred) / max(item.duration, preferred) for item in work
    )

    details["focus_window_share"] = _round(inside / total)
    return FOCUS_WINDOW_WEIGHT * (inside / total) + FOCUS_LENGTH_WEIGHT * length_fit


# --- helpers -------------------------------------------------------------------

def _by_day(items: list[_Item]) -> dict[date, list[_Item]]:
    """Items grouped by local start day, keeping start order."""
    days: dict[date, list[_Item]] = {}
    for item in items:
        days.setdefault(item.day, []).append(item)
    return days


def _gaps(on_day: list[_Item]) -> list[Interval]:
    """Free intervals between consecutive tasks of one day."""
    gaps = []
    busy_until = on_day[0].end
    for item in on_day[1:]:
        if item.start > busy_until:
            gaps.append((busy_until, item.start))
        busy_until = max(busy_until, item.end)
    return gaps


def _overlap(a: Interval, b: Interval) -> timedelta:
    return max(min(a[1], b[1]) - max(a[0], b[0]), timedelta())


def _naive(clock: time) -> time:
    return clock.replace(tzinfo=None)


def _hours(value: timedelta) -> float:
    return round(value.total_seconds() / 3600, 2)


def _clamp(value: float) -> float:
    return min(1.0, max(0.0, value))


def _to_score(fraction: float | None) -> float | None:
    """Map a 0-1 fraction linearly onto 1-100, to one decimal place."""
    if fraction is None:
        return None
    return round(SCORE_MIN + (SCORE_MAX - SCORE_MIN) * _clamp(fraction), 1)


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 3)
