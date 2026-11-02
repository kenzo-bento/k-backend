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