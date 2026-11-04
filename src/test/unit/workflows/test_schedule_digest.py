"""workflows.schedule_digest: the schedule as prompt lines."""

from datetime import datetime, timezone

from workflows.schedule_digest import upcoming


def test_upcoming_lists_seven_days_with_their_items(user, make_task):
    task = make_task(user.user_id, name="Essay", hours=26)
    make_task(user.user_id, name="Next month", hours=24 * 30)

    digest = upcoming(user.user_id, "UTC", 7)

    day_lines = [line for line in digest.splitlines() if not line.startswith(" ")]
    assert len(day_lines) == 7
    assert day_lines[0] == f"{datetime.now(timezone.utc):%a %Y-%m-%d}"
    assert f'task {task.id} "Essay" (flexible, work, priority 3)' in digest
    assert "Next month" not in digest
