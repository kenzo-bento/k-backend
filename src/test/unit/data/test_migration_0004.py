"""Migration 0004: pre-generated occurrence rows become rules + exceptions.

Runs the real migrations into a scratch schema: up to 0003, then inserts
occurrence rows of every kind, then 0004, and checks nothing was lost.
"""

import shutil
from datetime import datetime, timezone

import pytest
from psycopg import sql

import data
from data.migrate import MIGRATIONS_DIR, migrate

SCHEMA = "k_test_migration_0004"
UTC = timezone.utc


@pytest.fixture
def scratch():
    conn = data.get_db()
    with conn:
        conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(SCHEMA)))
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(SCHEMA)))
    conn.execute("SELECT set_config('search_path', %s, false)", (SCHEMA,))
    conn.commit()
    try:
        yield conn
    finally:
        conn.rollback()
        with conn:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(SCHEMA)))
        conn.close()


def at(day: str, hour: int) -> datetime:
    return datetime.fromisoformat(day).replace(hour=hour, tzinfo=UTC)


def test_occurrence_rows_become_exceptions_without_losing_data(scratch, tmp_path):
    conn = scratch
    before = tmp_path / "before"
    before.mkdir()
    for name in ("0001_initial_schema.sql", "0002_recurring_task.sql", "0003_recurring_occurrences.sql"):
        shutil.copy(MIGRATIONS_DIR / name, before / name)
    migrate(conn, before)

    now = datetime.now(UTC)
    with conn:
        # Gym: Mondays 18:00-19:00 UTC from 2027-01-04.
        rule_id = conn.execute("""
            INSERT INTO recurring_task (user_id, title, day_of_week, start_time, end_time, fixed,
                                        start_date, category, timezone, created_at, updated_at, generated_through)
            VALUES (1, 'Gym', 0, '18:00', '19:00', false, '2027-01-04', 'personal', 'UTC', %s, %s, '2027-02-01')
            RETURNING id
        """, (now, now)).fetchone()[0]

        def occurrence(day, start, end, name="Gym", completed=False):
            return conn.execute("""
                INSERT INTO task (user_id, name, start_time, end_time, completed, priority, fixed, category,
                                  updated_at, recurring_task_id, occurrence_date)
                VALUES (1, %s, %s, %s, %s, 3, false, 'personal', %s, %s, %s) RETURNING id
            """, (name, start, end, completed, now, rule_id, day)).fetchone()[0]

        unchanged = occurrence("2027-01-04", at("2027-01-04", 18), at("2027-01-04", 19))
        completed = occurrence("2027-01-11", at("2027-01-11", 18), at("2027-01-11", 19), completed=True)
        moved = occurrence("2027-01-18", at("2027-01-18", 7), at("2027-01-18", 8))
        renamed = occurrence("2027-01-25", at("2027-01-25", 18), at("2027-01-25", 19), name="Gym with Sam")
        moved_done = occurrence("2027-02-01", at("2027-02-01", 6), at("2027-02-01", 7), completed=True)

        one_off = conn.execute("""
            INSERT INTO task (user_id, name, start_time, end_time, completed, priority, fixed, category, updated_at)
            VALUES (1, 'Dentist', %s, %s, false, 4, true, 'personal', %s) RETURNING id
        """, (at("2027-01-05", 9), at("2027-01-05", 10), now)).fetchone()[0]

        for task_id, event in [(unchanged, "evt-unchanged"), (moved, "evt-moved"), (renamed, "evt-renamed")]:
            conn.execute("INSERT INTO map (user_id, task_id, google_event_id) VALUES (1, %s, %s)", (task_id, event))
        conn.execute("""
            INSERT INTO google_integration (user_id, refresh_token, calendar_id, created_at, updated_at, sync_token)
            VALUES (1, 'x', 'primary', %s, %s, 'old-token')
        """, (now, now))

    only_0004 = tmp_path / "only_0004"
    only_0004.mkdir()
    shutil.copy(MIGRATIONS_DIR / "0004_recurring_exceptions.sql", only_0004)
    assert migrate(conn, only_0004) == ["0004_recurring_exceptions.sql"]

    exceptions = conn.execute("""
        SELECT occurrence_date::text, kind, new_start_time, new_end_time FROM recurring_exception
        WHERE recurring_task_id = %s ORDER BY occurrence_date
    """, (rule_id,)).fetchall()
    assert exceptions == [
        ("2027-01-11", "completed", None, None),
        ("2027-01-18", "moved", at("2027-01-18", 7), at("2027-01-18", 8)),
        ("2027-01-25", "cancelled", None, None),
        ("2027-02-01", "completed", at("2027-02-01", 6), at("2027-02-01", 7)),
    ]

    # Only the renamed occurrence and the one-off task are still tasks.
    tasks = conn.execute("SELECT id, name FROM task ORDER BY id").fetchall()
    assert tasks == [(renamed, "Gym with Sam"), (one_off, "Dentist")]
    assert conn.execute("SELECT task_id, google_event_id FROM map").fetchall() == [(renamed, "evt-renamed")]

    # The rest are archived with their Google events, which are queued for deletion.
    archived = conn.execute("SELECT id, google_event_id FROM xtasks ORDER BY id").fetchall()
    assert archived == [(unchanged, "evt-unchanged"), (completed, None), (moved, "evt-moved"), (moved_done, None)]
    assert conn.execute("SELECT google_event_id FROM recurring_google_cleanup ORDER BY 1").fetchall() == [
        ("evt-moved",), ("evt-unchanged",)]

    # Pre-generation is gone, and Google sync starts over.
    columns = {row[0] for row in conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name IN ('task', 'recurring_task')",
        (SCHEMA,))}
    assert not columns & {"recurring_task_id", "occurrence_date", "detached", "generated_through"}
    assert conn.execute("SELECT sync_token FROM google_integration").fetchone() == (None,)
