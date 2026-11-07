"""service.prompt: applying an agent proposal. The agent pipeline is stubbed."""

import asyncio
from datetime import date, datetime, time, timedelta, timezone

import pytest

import data.exceptions as exceptions_data
import data.mapping as mapping
import data.recurring as recurring_data
import data.recurring_google as recurring_google
import data.task as task_data
import service.prompt as prompt_service
import service.recurring as recurring_service
from error import Missing
from model.prompt import Prompt
from model.task import (
    InternalRecurringTaskDelete,
    InternalRecurringTaskUpdate,
    InternalTaskDelete,
    InternalTaskUpdate,
    OccurrenceCancel,
    OccurrenceMove,
    RecurringTaskCreate,
    TaskCreate,
)
from schemas.schedule import ScheduleProposal

UTC = timezone.utc


@pytest.fixture
def propose(monkeypatch):
    """Make the agent pipeline return ``proposal``; records the call."""
    calls = []

    def set_proposal(proposal):
        async def fake_generate_schedule(**kwargs):
            calls.append(kwargs)
            return proposal

        monkeypatch.setattr(prompt_service, "generate_schedule", fake_generate_schedule)
        return calls

    return set_proposal


def run(conn, user, text="plan my week", timezone=None):
    return asyncio.run(prompt_service.create(conn, Prompt(input=text), user.user_id, timezone))


def new_task(now, name, hours, length=1):
    start = now + timedelta(hours=hours)
    return TaskCreate(name=name, start_time=start, end_time=start + timedelta(hours=length),
                      priority=3, fixed=False, category="work")


def test_creates_and_updates_tasks(conn, user, make_task, propose, now):
    existing = make_task(user.user_id, "Laundry", hours=10)
    calls = propose(ScheduleProposal(
        tasks=[new_task(now, "Study", 20)],
        updates=[InternalTaskUpdate(id=existing.id, start_time=now + timedelta(hours=12),
                                    end_time=now + timedelta(hours=13), fixed=False)],
    ))

    result = run(conn, user, "add study time", "Europe/London")

    assert [item.name for item in result.created] == ["Study"]
    assert [item.name for item in result.updated] == ["Laundry"]
    assert [(item.kind, item.name) for item in result.items] == [("task", "Study"), ("task", "Laundry")]
    assert result.series == [] and result.removed == []
    assert task_data.get_one(conn, existing.id, user.user_id).start_time == now + timedelta(hours=12)
    assert calls[0]["user_prompt"] == "add study time"
    assert calls[0]["timezone"] == "Europe/London"


def test_empty_proposal_changes_nothing(conn, user, propose):
    propose(ScheduleProposal())
    result = run(conn, user)
    assert (result.items, result.series, result.removed) == ([], [], [])
    assert task_data.get_all(conn, user.user_id) == []


def test_a_bad_update_rolls_back_the_whole_proposal(conn, user, propose, now):
    propose(ScheduleProposal(
        tasks=[new_task(now, "Study", 20)],
        updates=[InternalTaskUpdate(id=999, name="ghost", fixed=False)],
    ))

    with pytest.raises(Missing):
        run(conn, user)

    assert task_data.get_all(conn, user.user_id) == []


def test_pushes_created_and_updated_tasks_to_google(conn, user, make_task, propose, now,
                                                    fake_google, connect_google):
    connect_google(user.user_id)
    existing = make_task(user.user_id, "Laundry", hours=10)
    propose(ScheduleProposal(
        tasks=[new_task(now, "Study", 20)],
        updates=[InternalTaskUpdate(id=existing.id, name="Laundry (moved)", fixed=False)],
    ))

    created, _ = run(conn, user).items

    assert len(fake_google.called("insert")) == 2
    assert mapping.get_google_event_id(conn, user.user_id, created.id)
    assert mapping.get_google_event_id(conn, user.user_id, existing.id)


def test_google_failure_does_not_undo_the_proposal(conn, user, propose, now, fake_google, connect_google):
    connect_google(user.user_id)
    fake_google.fail["insert"] = 500
    propose(ScheduleProposal(tasks=[new_task(now, "Study", 20)]))

    [created] = run(conn, user).items

    assert task_data.get_one(conn, created.id, user.user_id).name == "Study"


def test_applies_deletes(conn, user, make_task, propose, fake_google, connect_google):
    connect_google(user.user_id)
    doomed = make_task(user.user_id, "Cancelled class")
    from service import task as task_service
    from model.task import TaskUpdate
    task_service.modify(conn, doomed.id, TaskUpdate(fixed=False), user.user_id)
    event_id = mapping.get_google_event_id(conn, user.user_id, doomed.id)

    propose(ScheduleProposal(deletes=[InternalTaskDelete(task_id=doomed.id)]))
    result = run(conn, user)

    assert result.items == []
    [removed] = result.removed
    assert (removed.kind, removed.name, removed.start_time, removed.end_time) == (
        "task", "Cancelled class", doomed.start_time, doomed.end_time)
    with pytest.raises(Missing):
        task_data.get_one(conn, doomed.id, user.user_id)
    assert ("delete", event_id) in fake_google.calls


# --- recurring series and occurrences -------------------------------------------

def tomorrow() -> date:
    return datetime.now(UTC).date() + timedelta(days=1)


def choir_rule(**fields):
    values = dict(title="Choir", day_of_week=tomorrow().weekday(), start_time=time(19), end_time=time(21),
                  fixed=False, start_date=tomorrow(), category="personal", timezone="UTC")
    values.update(fields)
    return RecurringTaskCreate(**values)


@pytest.fixture
def choir(conn, user):
    """A weekly choir series starting tomorrow, 19:00-21:00 UTC."""
    def make(**fields):
        with conn:
            [rule] = recurring_service.create(conn, user.user_id, [choir_rule(**fields)])
        return rule
    return make


def at(day, hour):
    return datetime.combine(day, time(hour), tzinfo=UTC)


def test_recurring_creates_store_the_rule_and_push_one_google_series(conn, user, propose,
                                                                      fake_google, connect_google):
    connect_google(user.user_id)
    propose(ScheduleProposal(recurring_creates=[choir_rule()]))

    result = run(conn, user)

    [rule] = recurring_data.get_all(conn, user.user_id)
    assert [series.id for series in result.series] == [rule.id]
    assert result.items == []
    assert task_data.get_all(conn, user.user_id) == []  # no occurrence rows
    [(_, _, body)] = fake_google.called("insert")
    assert body["recurrence"][0].startswith("RRULE:FREQ=WEEKLY")


def test_an_occurrence_move_writes_a_moved_exception(conn, user, propose, choir):
    rule = choir()
    propose(ScheduleProposal(occurrence_moves=[OccurrenceMove(
        recurring_task_id=rule.id, occurrence_date=tomorrow(),
        new_start_time=at(tomorrow() + timedelta(days=1), 7), new_end_time=at(tomorrow() + timedelta(days=1), 9),
        reason="Clashes with the exam review",
    )]))

    result = run(conn, user)
    [item] = result.moved
    assert result.items == [item]

    assert (item.kind, item.recurring_task_id, item.occurrence_date, item.moved) == ("occurrence", rule.id, tomorrow(), True)
    [exception] = exceptions_data.get_for_rule(conn, user.user_id, rule.id)
    assert (exception.kind, exception.new_start_time) == ("moved", at(tomorrow() + timedelta(days=1), 7))


def test_an_occurrence_cancel_writes_a_cancelled_exception(conn, user, propose, choir, fake_google, connect_google):
    connect_google(user.user_id)
    rule = choir()
    from service import integration
    integration.push_series(conn, user.user_id, rule.id)
    event_id = recurring_google.get_event_id(conn, user.user_id, rule.id)
    propose(ScheduleProposal(occurrence_cancels=[OccurrenceCancel(
        recurring_task_id=rule.id, occurrence_date=tomorrow(), reason="User is travelling")]))

    result = run(conn, user)

    assert result.items == []
    [removed] = result.removed
    assert (removed.kind, removed.name, removed.start_time) == ("occurrence", "Choir", at(tomorrow(), 19))

    [exception] = exceptions_data.get_for_rule(conn, user.user_id, rule.id)
    assert exception.kind == "cancelled"
    assert fake_google.instances[f"{event_id}_{tomorrow().strftime('%Y%m%d')}T190000Z"]["status"] == "cancelled"


def test_recurring_updates_change_the_series_from_today(conn, user, propose, choir):
    rule = choir()
    propose(ScheduleProposal(recurring_updates=[
        InternalRecurringTaskUpdate(id=rule.id, start_time=time(18), end_time=time(20)),
    ]))

    result = run(conn, user)

    # Not started yet, so changed in place.
    assert [series.id for series in result.changed_series] == [rule.id]
    assert result.new_series == [] and result.removed == []
    assert recurring_data.get_one(conn, rule.id, user.user_id).start_time == time(18)


def test_recurring_deletes_end_the_series(conn, user, propose, choir, fake_google, connect_google):
    connect_google(user.user_id)
    rule = choir()
    from service import integration
    integration.push_series(conn, user.user_id, rule.id)
    propose(ScheduleProposal(recurring_deletes=[InternalRecurringTaskDelete(recurring_task_id=rule.id)]))

    result = run(conn, user)

    assert result.series == []
    [removed] = result.removed
    assert (removed.kind, removed.name, removed.day_of_week) == ("series", "Choir", rule.day_of_week)
    assert recurring_data.get_all(conn, user.user_id) == []
    assert fake_google.store == {}


def test_an_occurrence_change_survives_a_series_split_in_the_same_proposal(conn, user, propose, choir):
    rule = choir(start_date=tomorrow() - timedelta(days=14))
    propose(ScheduleProposal(
        occurrence_cancels=[OccurrenceCancel(recurring_task_id=rule.id, occurrence_date=tomorrow(),
                                             reason="Concert week")],
        recurring_updates=[InternalRecurringTaskUpdate(id=rule.id, start_time=time(18), end_time=time(20))],
    ))

    [successor] = run(conn, user).series

    assert successor.id != rule.id
    [exception] = exceptions_data.get_for_rule(conn, user.user_id, successor.id)
    assert (exception.occurrence_date, exception.kind) == (tomorrow(), "cancelled")


def test_a_bad_recurring_change_rolls_back_the_whole_proposal(conn, user, propose, choir, now):
    rule = choir()
    propose(ScheduleProposal(
        tasks=[new_task(now, "Study", 20)],
        occurrence_cancels=[OccurrenceCancel(recurring_task_id=rule.id, occurrence_date=tomorrow(), reason="x")],
        recurring_updates=[InternalRecurringTaskUpdate(id=999, title="ghost")],
    ))

    with pytest.raises(Missing):
        run(conn, user)

    assert task_data.get_all(conn, user.user_id) == []
    assert exceptions_data.get_for_rule(conn, user.user_id, rule.id) == []


def test_agent_updates_ignore_nulls_but_can_clear_the_end_date():
    assert InternalRecurringTaskUpdate(id=1, title=None, end_date=None).to_update().model_fields_set == set()

    cleared = InternalRecurringTaskUpdate(id=1, clear_end_date=True).to_update()
    assert cleared.model_fields_set == {"end_date"} and cleared.end_date is None

    moved = InternalRecurringTaskUpdate(id=1, day_of_week=2).to_update()
    assert moved.model_dump(exclude_unset=True) == {"day_of_week": 2}


# --- lasting rules go to the routine notes ---------------------------------------

def make_profile(conn, user, routine=None):
    from datetime import time
    import data.profile as profile_data
    from model.profile import ProfileCreate
    with conn:
        profile_data.create(ProfileCreate(wake_time=time(7), sleep_time=time(23), focus_time="mornings",
                                          focus_length=45, routine=routine), conn, user.user_id)


def routine(conn, user):
    import data.profile as profile_data
    return profile_data.get(conn, user.user_id).routine


def test_rules_to_remember_are_added_to_the_routine(conn, user, propose):
    make_profile(conn, user, routine="Gym at 6pm.")
    propose(ScheduleProposal(remember=["No workouts on Wednesdays.", "Gym at 6pm."]))

    result = run(conn, user)

    assert result.remembered == ["No workouts on Wednesdays."]
    assert routine(conn, user) == "Gym at 6pm.\nNo workouts on Wednesdays."


def test_a_rule_that_does_not_fit_is_skipped(conn, user, propose):
    from model.profile import ROUTINE_MAX
    make_profile(conn, user, routine="x" * (ROUTINE_MAX - 5))
    propose(ScheduleProposal(remember=["No workouts on Wednesdays."]))
    assert run(conn, user).remembered == []
    assert len(routine(conn, user)) == ROUTINE_MAX - 5


def test_remembering_without_a_profile_does_nothing(conn, user, propose):
    propose(ScheduleProposal(remember=["No workouts on Wednesdays."]))
    assert run(conn, user).remembered == []


# --- all-day items ------------------------------------------------------------

import data.all_day as all_day_data
from model.all_day import AllDayTaskCreate, InternalAllDayTaskDelete, InternalAllDayTaskUpdate


def test_applies_all_day_creates_updates_and_deletes(conn, user, propose):
    day = date(2027, 3, 6)
    with conn:
        keep, drop = all_day_data.create(conn, [
            AllDayTaskCreate(name="Trip", start_date=day, category="personal"),
            AllDayTaskCreate(name="Party", start_date=day, category="personal"),
        ], user.user_id)
    propose(ScheduleProposal(
        all_day_creates=[AllDayTaskCreate(name="Birthday", start_date=day, category="personal", fixed=True)],
        all_day_updates=[InternalAllDayTaskUpdate(id=keep.id, end_date=day + timedelta(days=2),
                                                  user_requested=True, source_text="ignored by the writer")],
        all_day_deletes=[InternalAllDayTaskDelete(all_day_task_id=drop.id)],
    ))

    result = run(conn, user)

    assert [t.name for t in result.all_day_created] == ["Birthday"]
    assert [(t.id, t.end_date) for t in result.all_day_updated] == [(keep.id, day + timedelta(days=2))]
    assert [(r.kind, r.name, r.start_date, r.end_date) for r in result.removed] == [("all_day", "Party", day, day)]
    assert sorted(t.name for t in all_day_data.get_all(conn, user.user_id)) == ["Birthday", "Trip"]


def test_a_failing_all_day_change_rolls_back_the_whole_proposal(conn, user, propose, now):
    propose(ScheduleProposal(
        tasks=[new_task(now, "Study", 20)],
        all_day_updates=[InternalAllDayTaskUpdate(id=999_999, name="x")],
    ))
    with pytest.raises(Missing):
        run(conn, user)
    assert task_data.get_all(conn, user.user_id) == []


def test_an_answer_is_checked_against_the_original_words_and_the_answer(conn, user, propose):
    from model.prompt import FollowUp
    calls = propose(ScheduleProposal())
    prompt = Prompt(input="2pm", allow_clarification=True, follow_up=FollowUp(
        original_prompt="I have a meeting on Thursday", question="What time?", answer="2pm"))

    asyncio.run(prompt_service.create(conn, prompt, user.user_id, "UTC"))

    [call] = calls
    assert call["user_prompt"] == "I have a meeting on Thursday\n2pm"
    assert call["allow_clarification"] is True and call["follow_up"] == prompt.follow_up
