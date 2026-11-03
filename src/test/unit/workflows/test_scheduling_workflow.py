"""workflows.scheduling_workflow.run_scheduler: routing a characterized
request to the task scheduler, the recurring scheduler, or both."""

import asyncio
from datetime import date, datetime, time, timedelta, timezone

import pytest

import workflows.scheduling_workflow as workflow
from model.task import InternalRecurringTaskDelete, InternalTaskUpdate, RecurringTaskCreate, TaskCreate
from schemas.characterized_request import CharacterizedRequest
from schemas.schedule import RecurringProposal, ScheduleProposal, TaskProposal

START = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
TASKS = TaskProposal(tasks=[TaskCreate(name="Essay", start_time=START, end_time=START + timedelta(hours=1),
                                       priority=3, fixed=False, category="work")])
RECURRING = RecurringProposal(recurring_creates=[RecurringTaskCreate(
    title="Choir", day_of_week=1, start_time=time(19), end_time=time(21), fixed=True,
    start_date=date(2027, 1, 5), category="personal", timezone="UTC",
)])


def characterized(recurring):
    return CharacterizedRequest(original_prompt="p", intent="i", recurring=recurring,
                                requires_clarification=False)


@pytest.fixture
def agents(monkeypatch):
    """Stub both schedulers; ``results`` sets what each returns, ``calls`` records which ran."""
    state = {"results": {"tasks": TASKS, "recurring": RECURRING}, "calls": []}

    def stub(name):
        async def run(user_id, characterized, profile, feedback, tz):
            state["calls"].append(name)
            return state["results"][name]
        return run

    monkeypatch.setattr(workflow, "run_task_scheduler", stub("tasks"))
    monkeypatch.setattr(workflow, "run_recurring_scheduler", stub("recurring"))
    return state


def run(route):
    return asyncio.run(workflow.run_scheduler(1, characterized(route), "profile", [], "UTC"))


def test_no_runs_only_the_task_scheduler(agents):
    proposal = run("no")
    assert agents["calls"] == ["tasks"]
    assert proposal == ScheduleProposal.combine(TASKS)
    assert proposal.recurring_creates == []


def test_yes_runs_only_the_recurring_scheduler(agents):
    proposal = run("yes")
    assert agents["calls"] == ["recurring"]
    assert proposal == ScheduleProposal.combine(recurring=RECURRING)
    assert proposal.tasks == []


def test_both_runs_both_and_combines_their_parts(agents):
    proposal = run("both")
    assert sorted(agents["calls"]) == ["recurring", "tasks"]
    assert (proposal.tasks, proposal.recurring_creates) == (TASKS.tasks, RECURRING.recurring_creates)


def test_both_run_in_parallel(monkeypatch):
    started = []

    def stub(name, result):
        async def run(*args):
            started.append(name)
            # Each waits until the other has started; run one after the
            # other, this would never finish.
            for _ in range(100):
                if len(started) == 2:
                    return result
                await asyncio.sleep(0.001)
            raise AssertionError(f"{name} ran alone")
        return run

    monkeypatch.setattr(workflow, "run_task_scheduler", stub("tasks", TASKS))
    monkeypatch.setattr(workflow, "run_recurring_scheduler", stub("recurring", RECURRING))

    assert run("both").tasks == TASKS.tasks


@pytest.mark.parametrize("route, broken", [("no", "tasks"), ("yes", "recurring"),
                                           ("both", "tasks"), ("both", "recurring")])
def test_an_invalid_part_fails_the_attempt(agents, route, broken):
    agents["results"][broken] = None
    assert run(route) is None


def test_a_scheduler_that_did_not_run_cannot_fail_the_attempt(agents):
    agents["results"]["recurring"] = None
    assert isinstance(run("no"), ScheduleProposal)


def test_combine_keeps_which_fields_each_update_set():
    # data.task.modify treats an explicitly set project_id=None as "unlink",
    # so combining must not mark unset fields as set.
    update = InternalTaskUpdate(id=5, name="Essay v2", fixed=False)
    combined = ScheduleProposal.combine(TaskProposal(updates=[update]),
                                        RecurringProposal(recurring_deletes=[
                                            InternalRecurringTaskDelete(recurring_task_id=2)]))
    assert combined.updates[0].model_fields_set == {"id", "name", "fixed"}
    assert combined.recurring_deletes[0].recurring_task_id == 2


def test_the_recurring_scheduler_is_told_today_and_the_timezone(monkeypatch):
    seen = {}

    async def invoke(agent, prompt, user_id, tz_name):
        seen["prompt"] = prompt
        return RECURRING

    monkeypatch.setattr(workflow, "_invoke", invoke)
    asyncio.run(workflow.run_recurring_scheduler(1, characterized("yes"), "profile", [], "Asia/Tokyo"))

    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    assert f"{today.strftime('%A')} {today.isoformat()}" in seen["prompt"]
    assert "Asia/Tokyo" in seen["prompt"]


def test_characterized_request_requires_a_route():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        CharacterizedRequest(original_prompt="p", intent="i", requires_clarification=False)
    with pytest.raises(ValidationError):
        characterized("sometimes")
