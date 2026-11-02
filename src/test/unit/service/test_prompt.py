"""service.prompt: applying an agent proposal. The agent pipeline is stubbed."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

import data.mapping as mapping
import data.task as task_data
import service.prompt as prompt_service
from error import Missing
from model.prompt import Prompt
from model.task import InternalTaskUpdate, TaskCreate
from schemas.schedule import ScheduleProposal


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

    assert [t.name for t in result] == ["Study", "Laundry"]
    assert task_data.get_one(conn, existing.id, user.user_id).start_time == now + timedelta(hours=12)
    assert calls[0]["user_prompt"] == "add study time"
    assert calls[0]["timezone"] == "Europe/London"


def test_empty_proposal_changes_nothing(conn, user, propose):
    propose(ScheduleProposal())
    assert run(conn, user) == []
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

    created, _ = run(conn, user)

    assert len(fake_google.called("insert")) == 2
    assert mapping.get_google_event_id(conn, user.user_id, created.id)
    assert mapping.get_google_event_id(conn, user.user_id, existing.id)


def test_google_failure_does_not_undo_the_proposal(conn, user, propose, now, fake_google, connect_google):
    connect_google(user.user_id)
    fake_google.fail["insert"] = 500
    propose(ScheduleProposal(tasks=[new_task(now, "Study", 20)]))

    [created] = run(conn, user)

    assert task_data.get_one(conn, created.id, user.user_id).name == "Study"


def test_applies_deletes_when_the_proposal_has_them(conn, user, make_task, propose,
                                                   fake_google, connect_google):
    # ScheduleProposal has no ``deletes`` field yet; service.prompt reads it
    # if present. This pins that behaviour for when the field is added.
    connect_google(user.user_id)
    doomed = make_task(user.user_id, "Cancelled class")
    from service import task as task_service
    from model.task import TaskUpdate
    task_service.modify(conn, doomed.id, TaskUpdate(fixed=False), user.user_id)
    event_id = mapping.get_google_event_id(conn, user.user_id, doomed.id)

    propose(SimpleNamespace(tasks=[], updates=[], deletes=[doomed.id]))
    run(conn, user)

    with pytest.raises(Missing):
        task_data.get_one(conn, doomed.id, user.user_id)
    assert ("delete", event_id) in fake_google.calls
