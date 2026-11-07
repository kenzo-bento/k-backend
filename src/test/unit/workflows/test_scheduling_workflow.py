"""workflows.scheduling_workflow.run_scheduler: routing a characterized
request to the task, recurring and all-day schedulers."""

import asyncio
from datetime import date, datetime, time, timedelta, timezone

import pytest

import workflows.scheduling_workflow as workflow
from model.task import InternalRecurringTaskDelete, InternalTaskUpdate, RecurringTaskCreate, TaskCreate
from schemas.characterized_request import CharacterizedRequest
from model.all_day import AllDayTaskCreate
from schemas.schedule import AllDayProposal, RecurringProposal, ScheduleProposal, TaskProposal, UnmatchedRef

START = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
TASKS = TaskProposal(tasks=[TaskCreate(name="Essay", start_time=START, end_time=START + timedelta(hours=1),
                                       priority=3, fixed=False, category="work")])
RECURRING = RecurringProposal(recurring_creates=[RecurringTaskCreate(
    title="Choir", day_of_week=1, start_time=time(19), end_time=time(21), fixed=True,
    start_date=date(2027, 1, 5), category="personal", timezone="UTC",
)])
ALL_DAY = AllDayProposal(all_day_creates=[AllDayTaskCreate(
    name="Mom's birthday", start_date=date(2027, 1, 9), fixed=True, category="personal",
)])

# The old yes/no/both routes, as scheduler lists.
ROUTES = {"no": ["task"], "yes": ["recurring"], "both": ["task", "recurring"], "all_day": ["all_day"],
          "all": ["task", "recurring", "all_day"]}


def characterized(route):
    return CharacterizedRequest(original_prompt="p", intent="i", schedulers=ROUTES[route],
                                requires_clarification=False)


@pytest.fixture
def agents(monkeypatch):
    """Stub both schedulers; ``results`` sets what each returns, ``calls`` records which ran."""
    state = {"results": {"tasks": TASKS, "recurring": RECURRING, "all_day": ALL_DAY}, "calls": [], "kwargs": {}}

    def stub(name):
        async def run(user_id, characterized, profile, feedback, tz, **kwargs):
            state["calls"].append(name)
            state["kwargs"][name] = {**kwargs, "feedback": list(feedback)}
            return state["results"][name]
        return run

    monkeypatch.setattr(workflow, "run_task_scheduler", stub("tasks"))
    monkeypatch.setattr(workflow, "run_recurring_scheduler", stub("recurring"))
    monkeypatch.setattr(workflow, "run_all_day_scheduler", stub("all_day"))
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
    assert proposal.all_day_creates == []


def test_all_day_runs_only_the_all_day_scheduler(agents):
    proposal = run("all_day")
    assert agents["calls"] == ["all_day"]
    assert proposal == ScheduleProposal.combine(all_day=ALL_DAY)


def test_all_three_run_and_combine(agents):
    proposal = run("all")
    assert sorted(agents["calls"]) == ["all_day", "recurring", "tasks"]
    assert (proposal.tasks, proposal.recurring_creates, proposal.all_day_creates) == \
        (TASKS.tasks, RECURRING.recurring_creates, ALL_DAY.all_day_creates)


def test_both_run_in_parallel(monkeypatch):
    started = []

    def stub(name, result):
        async def run(*args, **kwargs):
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


@pytest.mark.parametrize("route, broken", [("no", "tasks"), ("yes", "recurring"), ("all_day", "all_day"),
                                           ("both", "tasks"), ("both", "recurring"), ("all", "all_day")])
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
    for bad in ([], ["sometimes"]):
        with pytest.raises(ValidationError):
            CharacterizedRequest(original_prompt="p", intent="i", schedulers=bad, requires_clarification=False)


# --- repair_displacements: moving flexible items out of the way ---------------

from model.task import OccurrenceMove, InternalRecurringTaskUpdate
from validation.schedule import Displaced


def displaced_task(task_id, name="Lab report"):
    return Displaced(kind="task", task_id=task_id, name=name, blocked_by="Lab",
                     start=START, end=START + timedelta(hours=1))


def displaced_occurrence(rule_id, day, name="Gym"):
    start = datetime.combine(day, time(18), tzinfo=timezone.utc)
    return Displaced(kind="occurrence", recurring_task_id=rule_id, occurrence_date=day, name=name,
                     blocked_by="Lab", start=start, end=start + timedelta(hours=1))


def test_split_moves_a_series_clashing_in_several_weeks_as_a_whole():
    task = displaced_task(1)
    once = displaced_occurrence(7, date(2027, 1, 5))
    weekly = [displaced_occurrence(8, date(2027, 1, 6)), displaced_occurrence(8, date(2027, 1, 13))]

    singles, whole = workflow.split_displaced([task, once, *weekly])

    assert singles == [task, once]
    assert whole == {8: weekly}


@pytest.fixture
def repairs(monkeypatch):
    state = {"task": TaskProposal(), "recurring": RecurringProposal(), "calls": []}

    async def task_repair(user_id, characterized, profile, feedback, tz, proposal, singles, **kwargs):
        state["calls"].append(("task", singles))
        return state["task"]

    async def recurring_repair(user_id, characterized, profile, feedback, tz, proposal, whole, **kwargs):
        state["calls"].append(("recurring", whole))
        return state["recurring"]

    monkeypatch.setattr(workflow, "run_task_repair", task_repair)
    monkeypatch.setattr(workflow, "run_recurring_repair", recurring_repair)
    return state


def repair(proposal, displaced):
    return asyncio.run(workflow.repair_displacements(1, characterized("yes"), "profile", [], "UTC",
                                                     proposal, displaced))


def test_repair_adds_only_moves_of_the_displaced_items(repairs):
    original = ScheduleProposal.combine(recurring=RECURRING)
    moved = InternalTaskUpdate(id=42, start_time=START + timedelta(hours=3),
                               end_time=START + timedelta(hours=4), fixed=False)
    stray = InternalTaskUpdate(id=99, start_time=START, end_time=START + timedelta(hours=1), fixed=False)
    repairs["task"] = TaskProposal(updates=[moved, stray], tasks=TASKS.tasks)

    result = repair(original, [displaced_task(42)])

    assert [call[0] for call in repairs["calls"]] == ["task"]
    assert result.updates == [moved]
    assert result.tasks == [] and result.recurring_creates == RECURRING.recurring_creates


def test_repair_moves_single_occurrences_and_whole_series(repairs):
    original = ScheduleProposal.combine(recurring=RECURRING)
    day = date(2027, 1, 5)
    move = OccurrenceMove(recurring_task_id=7, occurrence_date=day, reason="clash",
                          new_start_time=START, new_end_time=START + timedelta(hours=1))
    series_move = InternalRecurringTaskUpdate(id=8, day_of_week=3)
    repairs["task"] = TaskProposal(occurrence_moves=[move])
    repairs["recurring"] = RecurringProposal(recurring_updates=[series_move,
                                                                InternalRecurringTaskUpdate(id=5, title="x")])

    result = repair(original, [displaced_occurrence(7, day), displaced_occurrence(8, date(2027, 1, 6)),
                               displaced_occurrence(8, date(2027, 1, 13))])

    assert sorted(call[0] for call in repairs["calls"]) == ["recurring", "task"]
    assert result.occurrence_moves == [move]
    assert result.recurring_updates == [series_move]


def test_repair_that_moves_nothing_or_fails_returns_none(repairs):
    original = ScheduleProposal.combine(recurring=RECURRING)
    assert repair(original, [displaced_task(42)]) is None  # empty TaskProposal
    repairs["task"] = None
    assert repair(original, [displaced_task(42)]) is None


# --- cost: model per attempt, schedule digest, revising the last proposal ----------

def test_first_attempt_uses_sonnet_and_retries_use_opus():
    assert workflow._agents(1) == (workflow.scheduler_agent_fast, workflow.recurring_scheduler_agent_fast,
                                   workflow.all_day_scheduler_agent_fast)
    assert workflow._agents(2) == (workflow.scheduler_agent, workflow.recurring_scheduler_agent,
                                   workflow.all_day_scheduler_agent)


def test_run_scheduler_passes_the_digest_attempt_and_each_part_of_the_previous_proposal(agents, monkeypatch):
    monkeypatch.setattr(workflow, "upcoming", lambda user_id, tz, days: f"{days} days of schedule")
    previous = ScheduleProposal.combine(TASKS, RECURRING)

    asyncio.run(workflow.run_scheduler(1, characterized("both"), "profile", ["fix it"], "UTC",
                                       attempt=2, previous=previous))

    tasks, recurring = agents["kwargs"]["tasks"], agents["kwargs"]["recurring"]
    assert tasks["digest"] == recurring["digest"] == "7 days of schedule"
    assert tasks["attempt"] == recurring["attempt"] == 2
    assert tasks["previous"] == TaskProposal(tasks=TASKS.tasks)
    assert recurring["previous"] == RECURRING


def test_a_part_the_previous_proposal_left_empty_is_not_passed(agents, monkeypatch):
    monkeypatch.setattr(workflow, "upcoming", lambda *args: "")
    asyncio.run(workflow.run_scheduler(1, characterized("both"), "p", [], "UTC",
                                       previous=ScheduleProposal.combine(TASKS)))
    assert agents["kwargs"]["recurring"]["previous"] is None


def test_the_prompt_carries_the_digest_and_the_proposal_to_revise():
    context = workflow._shared_context(characterized("no"), "profile", ["too late"], "Mon 2027-01-04\n  (nothing)",
                                       TaskProposal(tasks=TASKS.tasks))
    assert "Mon 2027-01-04" in context
    assert "Revise it" in context and '"Essay"' in context
    assert "Revise it" not in workflow._shared_context(characterized("no"), "profile", [], "digest")


def test_scheduler_prompts_say_what_time_it_is_and_forbid_the_past():
    context = workflow._shared_context(characterized("no"), "profile", [], tz_name="America/New_York")
    assert "Now: " in context and "America/New_York" in context
    assert "Nothing may be scheduled before this" in context


# --- routing from targets, and re-routing a miss ---------------------------------

from schemas.characterized_request import RequestTarget


def with_targets(*targets, recurring="yes", **fields):
    return CharacterizedRequest(original_prompt="p", intent="i", schedulers=ROUTES[recurring],
                                requires_clarification=False, targets=list(targets), **fields)


KNOWN = {"task": {41}, "series": {7}, "all_day": {9}}


def test_a_weekly_sounding_request_about_one_off_tasks_goes_to_the_task_scheduler():
    # "I don't want to work out on Wednesday": the characterizer's guess says
    # recurring, but the target is one-off task 41.
    request = with_targets(RequestTarget(kind="task", id=41, quote="work out on Wednesday"))
    assert workflow.decide_route(request, KNOWN) == (True, False, False)


def test_route_follows_each_kind_of_target():
    series = RequestTarget(kind="series", id=7, quote="gym on Wednesdays")
    occurrence = RequestTarget(kind="occurrence", id=7, occurrence_date=date(2027, 1, 6), quote="this Wednesday")
    assert workflow.decide_route(with_targets(series, recurring="no"), KNOWN) == (False, True, False)
    assert workflow.decide_route(with_targets(occurrence), KNOWN) == (True, False, False)
    assert workflow.decide_route(with_targets(RequestTarget(kind="new_series", quote="choir weekly")), KNOWN) == (False, True, False)
    assert workflow.decide_route(with_targets(RequestTarget(kind="new_task", quote="essay"), series), KNOWN) == (True, True, False)
    assert workflow.decide_route(with_targets(RequestTarget(kind="all_day", id=9, quote="my trip")), KNOWN) == (False, False, True)
    assert workflow.decide_route(with_targets(RequestTarget(kind="new_all_day", quote="birthday")), KNOWN) == (False, False, True)


def test_an_unmatched_or_unknown_target_lets_every_scheduler_look():
    assert workflow.decide_route(with_targets(RequestTarget(kind="task", quote="my workout")), KNOWN) == (True, True, True)
    assert workflow.decide_route(with_targets(RequestTarget(kind="series", id=999, quote="x")), KNOWN) == (True, True, True)
    assert workflow.decide_route(with_targets(RequestTarget(kind="all_day", id=41, quote="x")), KNOWN) == (True, True, True)


def test_no_targets_falls_back_to_the_schedulers_guess():
    assert workflow.decide_route(with_targets(recurring="both"), KNOWN) == (True, True, False)
    assert workflow.decide_route(with_targets(recurring="all_day"), KNOWN) == (False, False, True)


def test_a_drafted_all_day_item_always_runs_the_all_day_scheduler():
    from schemas.characterized_request import CharacterizedAllDayDraft
    draft = CharacterizedAllDayDraft(name="Trip", start_date=date(2027, 1, 7), fixed=True, category="personal")
    assert workflow.decide_route(with_targets(recurring="no", new_all_day_tasks=[draft]), KNOWN) == (True, False, True)


@pytest.fixture
def routed(agents, monkeypatch):
    monkeypatch.setattr(workflow, "inventory", lambda user_id, tz: ("", KNOWN))
    monkeypatch.setattr(workflow, "upcoming", lambda *args: "")
    return agents


def test_a_recurring_miss_is_handed_to_the_task_scheduler(routed):
    routed["results"]["recurring"] = RecurringProposal(unmatched_series_refs=[UnmatchedRef(
        text="work out on Wednesday: no workout series; workouts are one-off tasks", likely="task")])
    request = with_targets(RequestTarget(kind="series", id=7, quote="work out on Wednesday"))

    proposal = run_with(request)

    assert routed["calls"] == ["recurring", "tasks"]
    assert any("no workout series" in line for line in routed["kwargs"]["tasks"]["feedback"])
    assert proposal.tasks == TASKS.tasks


def test_a_task_scheduler_that_changes_nothing_hands_over_to_the_recurring_one(routed):
    routed["results"]["tasks"] = TaskProposal()
    request = with_targets(RequestTarget(kind="task", id=41, quote="gym"), recurring="no")
    proposal = run_with(request)
    assert routed["calls"] == ["tasks", "recurring", "all_day"]
    assert proposal.recurring_creates == RECURRING.recurring_creates
    assert proposal.all_day_creates == ALL_DAY.all_day_creates


def test_a_miss_of_unknown_kind_goes_to_every_scheduler_that_did_not_run(routed):
    # A plain string is an UnmatchedRef of unknown kind.
    routed["results"]["tasks"] = TaskProposal(tasks=TASKS.tasks, unmatched_task_refs=["the Boston thing"])
    run_with(with_targets(RequestTarget(kind="task", id=41, quote="gym"), recurring="no"))
    assert routed["calls"] == ["tasks", "recurring", "all_day"]
    assert any("the Boston thing" in line for line in routed["kwargs"]["all_day"]["feedback"])


def test_an_all_day_miss_goes_to_the_all_day_scheduler_only(routed):
    routed["results"]["tasks"] = TaskProposal(tasks=TASKS.tasks, unmatched_task_refs=[
        UnmatchedRef(text="trip Thursday to Sunday: no time of day", likely="all_day")])
    run_with(with_targets(RequestTarget(kind="task", id=41, quote="gym"), recurring="no"))
    assert routed["calls"] == ["tasks", "all_day"]


def test_a_miss_for_a_scheduler_that_already_ran_is_not_repeated(routed):
    routed["results"]["tasks"] = TaskProposal(tasks=TASKS.tasks, unmatched_task_refs=[
        UnmatchedRef(text="choir", likely="series")])
    run_with(with_targets(RequestTarget(kind="task", id=41, quote="gym"), RequestTarget(kind="series", id=7, quote="choir")))
    assert sorted(routed["calls"]) == ["recurring", "tasks"]


def test_an_invalid_hand_over_fails_the_attempt(routed):
    routed["results"]["tasks"] = TaskProposal()
    routed["results"]["all_day"] = None
    assert run_with(with_targets(RequestTarget(kind="task", id=41, quote="gym"), recurring="no")) is None


def test_no_hand_over_when_the_scheduler_did_its_part(routed):
    run_with(with_targets(RequestTarget(kind="task", id=41, quote="gym"), recurring="no"))
    assert routed["calls"] == ["tasks"]


def run_with(request):
    return asyncio.run(workflow.run_scheduler(1, request, "profile", [], "UTC"))


def test_put_something_there_goes_to_the_task_scheduler_only():
    request = with_targets(RequestTarget(kind="task", id=None, choose_existing=True, quote="put something there"))
    assert workflow.decide_route(request, KNOWN) == (True, False, False)


def test_the_task_prompt_says_to_move_an_existing_task_for_choose_existing(monkeypatch):
    seen = {}

    async def invoke(agent, prompt, user_id, tz):
        seen["prompt"] = prompt
        return TaskProposal()

    monkeypatch.setattr(workflow, "_invoke", invoke)
    asyncio.run(workflow.run_task_scheduler(1, characterized("no"), "profile", [], "UTC"))
    assert "choose_existing" in seen["prompt"] and "Never create a placeholder task" in seen["prompt"]


def test_the_all_day_scheduler_is_told_today_and_the_timezone(monkeypatch):
    seen = {}

    async def invoke(agent, prompt, user_id, tz_name):
        seen["agent"], seen["prompt"] = agent, prompt
        return ALL_DAY

    monkeypatch.setattr(workflow, "_invoke", invoke)
    asyncio.run(workflow.run_all_day_scheduler(1, characterized("all_day"), "profile", [], "Asia/Tokyo"))

    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    assert seen["agent"] is workflow.all_day_scheduler_agent_fast
    assert f"{today.strftime('%A')} {today.isoformat()}" in seen["prompt"]
    assert "unmatched_all_day_refs" in seen["prompt"]


def test_unmatched_refs_accept_plain_strings():
    proposal = TaskProposal(unmatched_task_refs=["gym on Wednesday"])
    assert proposal.unmatched_task_refs == [UnmatchedRef(text="gym on Wednesday", likely="unknown")]
    assert str(proposal.unmatched_task_refs[0]) == "gym on Wednesday"
