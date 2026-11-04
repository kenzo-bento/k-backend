"""helper.time.describe_now: the current time as agents are told it."""

from datetime import datetime, timezone

from helper.time import describe_now


def test_local_date_time_and_zone():
    moment = datetime(2026, 11, 3, 20, 42, tzinfo=timezone.utc)
    assert describe_now("America/New_York", moment) == "Tuesday 2026-11-03 15:42 (America/New_York, UTC-05:00)"


def test_unknown_zone_falls_back_to_utc():
    moment = datetime(2026, 11, 3, 20, 42, tzinfo=timezone.utc)
    assert describe_now("Mars/Olympus", moment).startswith("Tuesday 2026-11-03 20:42 (UTC")
