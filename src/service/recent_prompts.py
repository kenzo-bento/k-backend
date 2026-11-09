"""What the user asked in the last few minutes, for the characterizer.

After a prompt is planned and saved, ``record`` stores the user's words with
what K. did: its summary and every change, by the same ids the
characterizer's inventory uses ("task 42", "series 7", "all_day 3"). The
next request's characterizer reads ``context``: the prompts from the last
``WINDOW``, at most ``LIMIT``, so "make that 2 hours", "undo that" or "the
same on Friday" can be matched to what was just done.

Only the characterizer reads them. Its reading names the targets, so the
schedulers and the reviewer get the request resolved and never see earlier
instructions they could act on again. Neither function ever raises: a
failure only means the next request is read on its own.
"""

import logging
from datetime import timedelta

import data.recent_prompt as data
from data import Connection, get_db
from helper.time import resolve_timezone

logger = logging.getLogger(__name__)

WINDOW = timedelta(minutes=10)
LIMIT = 5
PROMPT_MAX = 1000   # characters of the user's words kept
OUTCOME_LINES = 15  # changes listed per prompt

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _item(item, tz) -> str:
    start = item.start_time.astimezone(tz)
    end = item.end_time.astimezone(tz)
    if item.kind == "task":
        ref = f"task {item.id}"
    else:
        ref = f"occurrence of recurring task {item.recurring_task_id} on {item.occurrence_date.isoformat()}"
    return f'{ref} "{item.name}" {start:%a %Y-%m-%d %H:%M}-{end:%H:%M}'


def _series(rule) -> str:
    return (f'series {rule.id} "{rule.title}" every {WEEKDAYS[rule.day_of_week]} '
            f"{rule.start_time:%H:%M}-{rule.end_time:%H:%M}")


def _all_day(task) -> str:
    dates = (f"{task.start_date:%a %Y-%m-%d}" if task.end_date == task.start_date
             else f"{task.start_date:%a %Y-%m-%d} to {task.end_date:%a %Y-%m-%d}")
    return f'all_day {task.id} "{task.name}" {dates}'


def _removed(gone, tz) -> str:
    if gone.kind == "series":
        return f'ended series "{gone.name}" (every {WEEKDAYS[gone.day_of_week]})'
    if gone.kind == "all_day":
        return f'deleted all-day item "{gone.name}" ({gone.start_date:%a %Y-%m-%d})'
    when = f"{gone.start_time.astimezone(tz):%a %Y-%m-%d %H:%M}" if gone.start_time else "?"
    if gone.kind == "occurrence":
        return f'cancelled one occurrence of "{gone.name}" ({when})'
    return f'deleted task "{gone.name}" (was {when})'


def outcome_text(summary: str | None, result, tz) -> str:
    """K.'s summary and the changes in ``result`` (a service.prompt.PromptResult)."""
    changes = [
        *(f"created {_item(i, tz)}" for i in result.created),
        *(f"changed {_item(i, tz)}" for i in result.updated),
        *(f"moved {_item(i, tz)}" for i in result.moved),
        *(f"created {_series(r)}" for r in result.new_series),
        *(f"changed {_series(r)}" for r in result.changed_series),
        *(f"created {_all_day(t)}" for t in result.all_day_created),
        *(f"changed {_all_day(t)}" for t in result.all_day_updated),
        *(_removed(gone, tz) for gone in result.removed),
        *(f'remembered "{rule}"' for rule in result.remembered),
    ]
    if len(changes) > OUTCOME_LINES:
        changes = [*changes[:OUTCOME_LINES], f"and {len(changes) - OUTCOME_LINES} more"]
    lines = [f"K. understood: {summary.strip()}"] if summary and summary.strip() else []
    lines += [f"- {change}" for change in changes] or ["- nothing changed"]
    return "\n".join(lines)


def record(conn: Connection, user_id: int, prompt: str, summary: str | None, result, tz_name: str | None) -> None:
    """Store a planned prompt and what K. did (its own transaction)."""
    try:
        outcome = outcome_text(summary, result, resolve_timezone(tz_name or "UTC"))
        with conn:
            data.add(conn, user_id, prompt.strip()[:PROMPT_MAX], outcome)
    except Exception:
        logger.exception("Recording the prompt failed for user %s", user_id)


def _ago(age: timedelta) -> str:
    minutes = int(age.total_seconds() // 60)
    return "just now" if minutes < 1 else f"{minutes} minute{'s' if minutes != 1 else ''} ago"


def context(user_id: int) -> str:
    """The user's recent prompts and their outcomes, oldest first, or ""."""
    try:
        conn = get_db()
        try:
            recent = data.since(conn, user_id, WINDOW, LIMIT)
        finally:
            conn.close()
    except Exception:
        logger.exception("Loading recent prompts failed for user %s", user_id)
        return ""
    blocks = []
    for entry in recent:
        outcome = "\n".join(f"      {line}" for line in entry.outcome.splitlines())
        blocks.append(f'    {_ago(entry.age)}, the user asked: "{entry.prompt}"\n{outcome}')
    return "\n".join(blocks)
