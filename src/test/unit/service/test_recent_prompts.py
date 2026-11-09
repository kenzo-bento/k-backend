"""service.recent_prompts: what the user just asked, for the characterizer."""

import asyncio
from datetime import date, datetime, time, timedelta, timezone

import pytest

import data.recent_prompt as data
import service.prompt as prompt_service
import service.recent_prompts as recent
from model.prompt import FollowUp, Prompt
from model.task import TaskCreate
from schemas.schedule import ScheduleProposal
from service.prompt import PromptResult, Removed

UTC = timezone.utc


@pytest.fixture
def plan(monkeypatch):
    """Run service.prompt.create with the agents stubbed: K. understands
    ``summary`` and proposes ``proposal``."""

    def run(conn, user, text, proposal, summary="Adding it.", **prompt):
        async def fake_generate_schedule(**kwargs):
            await kwargs["on_understood"](summary)
            return proposal

        monkeypatch.setattr(prompt_service, "generate_schedule", fake_generate_schedule)
        return asyncio.run(prompt_service.create(conn, Prompt(input=text, **prompt), user.user_id, "UTC"))

    return run


def age(conn, minutes):
    """Make every recorded prompt ``minutes`` older."""
    with conn:
        conn.execute("UPDATE recent_prompt SET created_at = created_at - %s", (timedelta(minutes=minutes),))


def test_a_planned_prompt_is_recorded_with_what_k_did(conn, user, plan, now):
    start = now + timedelta(hours=3)
    plan(conn, user, "essay tomorrow", ScheduleProposal(tasks=[TaskCreate(
        name="Essay", start_time=start, end_time=start + timedelta(hours=1),
        priority=3, fixed=False, category="work")]), summary="Adding an essay block.")

    text = recent.context(user.user_id)
    assert 'just now, the user asked: "essay tomorrow"' in text
    assert "K. understood: Adding an essay block." in text
    assert f'- created task 1 "Essay" {start:%a %Y-%m-%d %H:%M}-' in text


def test_the_on_understood_callback_still_hears_the_summary(conn, user, monkeypatch):
    told = []

    async def fake_generate_schedule(**kwargs):
        await kwargs["on_understood"]("Clearing Friday.")
        return ScheduleProposal()

    async def on_understood(summary):
        told.append(summary)

    monkeypatch.setattr(prompt_service, "generate_schedule", fake_generate_schedule)
    asyncio.run(prompt_service.create(conn, Prompt(input="clear friday"), user.user_id, "UTC",
                                      on_understood=on_understood))
    assert told == ["Clearing Friday."]
    assert "- nothing changed" in recent.context(user.user_id)


def test_an_answer_is_recorded_with_its_original_request(conn, user, plan):
    plan(conn, user, "2pm", ScheduleProposal(),
         follow_up=FollowUp(original_prompt="meeting thursday", question="What time?", answer="2pm"))
    assert '"meeting thursday\n2pm"' in recent.context(user.user_id)


def test_only_the_last_ten_minutes_count(conn, user):
    with conn:
        data.add(conn, user.user_id, "old", "- nothing changed")
    age(conn, 11)
    with conn:
        data.add(conn, user.user_id, "new", "- nothing changed")
    text = recent.context(user.user_id)
    assert '"new"' in text and '"old"' not in text


def test_at_most_five_oldest_first(conn, user):
    for n in range(7):
        with conn:
            data.add(conn, user.user_id, f"prompt {n}", "- nothing changed")
        age(conn, 1)
    text = recent.context(user.user_id)
    assert '"prompt 0"' not in text and '"prompt 1"' not in text
    shown = [f'"prompt {n}"' for n in range(2, 7)]
    assert [text.index(p) for p in shown] == sorted(text.index(p) for p in shown)
    assert '1 minute ago, the user asked: "prompt 6"' in text and '5 minutes ago, the user asked: "prompt 2"' in text


def test_another_users_prompts_are_never_shown(conn, user, make_user):
    other = make_user("bob")
    with conn:
        data.add(conn, other.user_id, "bob's request", "- nothing changed")
    assert recent.context(user.user_id) == ""


def test_rows_older_than_a_day_are_deleted_on_the_next_prompt(conn, user):
    with conn:
        data.add(conn, user.user_id, "yesterday", "- nothing changed")
    age(conn, 25 * 60)
    with conn:
        data.add(conn, user.user_id, "today", "- nothing changed")
    rows = conn.execute("SELECT prompt FROM recent_prompt").fetchall()
    assert rows == [("today",)]


def test_a_failure_to_record_never_fails_the_prompt(conn, user, plan, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(data, "add", broken)
    result = plan(conn, user, "anything", ScheduleProposal())
    assert isinstance(result, PromptResult)


def test_the_outcome_names_every_kind_of_change():
    from model.all_day import AllDayTask
    from model.task import CalendarItem, RecurringTask

    tz = UTC
    start = datetime(2026, 11, 9, 14, tzinfo=UTC)
    task = CalendarItem(kind="task", id=4, name="Essay", start_time=start, end_time=start + timedelta(hours=2),
                        completed=False, priority=3, fixed=False, category="work")
    rule = RecurringTask(id=7, title="Gym", day_of_week=0, start_time=time(7), end_time=time(8), fixed=False,
                         start_date=date(2026, 11, 9), category="personal", timezone="UTC")
    trip = AllDayTask(id=3, name="Trip", start_date=date(2026, 11, 13), end_date=date(2026, 11, 15),
                      priority=3, fixed=True, category="personal", updated_at=start)
    result = PromptResult(
        updated=[task], new_series=[rule], all_day_created=[trip], remembered=["No work after 9pm"],
        removed=[Removed(kind="task", name="Laundry", category="personal", start_time=start, end_time=start)],
    )
    text = recent.outcome_text("Moving the essay.", result, tz)
    assert text.splitlines() == [
        "K. understood: Moving the essay.",
        '- changed task 4 "Essay" Mon 2026-11-09 14:00-16:00',
        '- created series 7 "Gym" every Monday 07:00-08:00',
        '- created all_day 3 "Trip" Fri 2026-11-13 to Sun 2026-11-15',
        '- deleted task "Laundry" (was Mon 2026-11-09 14:00)',
        '- remembered "No work after 9pm"',
    ]


def test_the_characterizer_reads_recent_prompts_as_already_done(monkeypatch):
    from types import SimpleNamespace

    import workflows.characterizing_workflow as characterizing

    seen = {}

    async def ainvoke(request, context):
        seen["prompt"] = request["messages"][0]["content"]
        return {"structured_response": "characterized"}

    monkeypatch.setattr(characterizing, "characterizer_agent", SimpleNamespace(ainvoke=ainvoke))
    history = '    2 minutes ago, the user asked: "essay tomorrow"\n      - created task 4 "Essay"'
    asyncio.run(characterizing.run_characterizer(user_id=1, tz_name="UTC", feedback=[],
                                                 user_prompt="make that 2 hours", recent=history))
    assert history in seen["prompt"] and "never redo them" in seen["prompt"]

    asyncio.run(characterizing.run_characterizer(user_id=1, tz_name="UTC", feedback=[],
                                                 user_prompt="make that 2 hours"))
    assert "Earlier requests" not in seen["prompt"]
