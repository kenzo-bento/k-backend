import logging
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)


def resolve_timezone(timezone: str | None) -> ZoneInfo:
    """Return the ZoneInfo for a stored timezone name, defaulting to UTC.

    An unknown or missing name would otherwise raise from inside a
    conversion; a valid name is what the API accepts, so this fallback only
    covers legacy or hand-edited rows.
    """
    try:
        return ZoneInfo(timezone) if timezone else ZoneInfo("UTC")
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Unknown timezone %r; falling back to UTC", timezone)
        return ZoneInfo("UTC")


def utc_offset_label(tz: ZoneInfo) -> str:
    """Render the zone's current offset, for example ``UTC-04:00``."""
    offset = datetime.now(tz).utcoffset() or timedelta(0)
    total_minutes = int(offset.total_seconds()) // 60
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"

def describe_now(timezone: str | None, now: datetime | None = None) -> str:
    """The user's current local date and time, for agent prompts:
    ``Tuesday 2026-11-03 15:42 (America/New_York, UTC-05:00)``.

    Agents don't know the time on their own; without it they resolve
    "tomorrow" by guessing and can plan this morning at 3 pm.
    """
    tz = resolve_timezone(timezone)
    local = (now or datetime.now(tz)).astimezone(tz)
    return f"{local:%A %Y-%m-%d %H:%M} ({tz.key}, {utc_offset_label(tz)})"
