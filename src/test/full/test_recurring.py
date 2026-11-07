"""Recurring tasks end to end: the prompt workflow, /calendar and /recurring.

Only the agents are scripted; the feedback loop, the validator, expansion
and the writer are real.
"""

from datetime import date, datetime, time, timedelta, timezone

import pytest

import data.task as task_data
import service.recurring as recurring_service
import workflows.feedback_loop as loop
from model.task import InternalTaskUpdate, OccurrenceCancel, OccurrenceMove, RecurringTaskCreate, TaskCreate
from schemas.characterized_request import CharacterizedRequest
from schemas.review import ReviewResult
from schemas.schedule import ScheduleProposal

UTC = timezone.utc


def tomorrow() -> date:
    return datetime.now(UTC).date() + timedelta(days=1)


def at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour), tzinfo=UTC)


@pytest.fixture
def agents(monkeypatch):
    """Script the scheduler's proposals; the characterizer and reviewer approve."""
    state = {"proposals": [], "feedback": [], "repairs": [], "displaced": []}

    async def characterizer(**kwargs):
        return CharacterizedRequest(original_prompt=kwargs["user_prompt"], intent="schedule",
                                    schedulers=["task"], requires_clarification=False)

    async def scheduler(user_id, characterized, profile, feedback, tz, **kwargs):
        state["feedback"].append(list(feedback))
        return state["proposals"].pop(0)

    async def reviewer(*args):
        return ReviewResult(approved=True, overall_assessment="fine")

    monkeypatch.setattr(loop, "run_characterizer", characterizer)
    monkeypatch.setattr(loop, "run_scheduler", scheduler)
    monkeypatch.setattr(loop, "run_reviewer", reviewer)

    # Moving displaced flexible items: scripted like the scheduler; with no
    # script it moves nothing. Items are callables taking the proposal.
    async def repair(user_id, characterized, profile, feedback, tz, proposal, displaced, **kwargs):
        state["displaced"].append(displaced)
        return state["repairs"].pop(0)(proposal) if state["repairs"] else None

    monkeypatch.setattr(loop, "repair_displacements", repair)
    return state


@pytest.fixture
def account(client, register, conn):
    """A registered user with one weekly series starting tomorrow, 18:00-19:00 UTC."""
    def make(**fields):
        user, headers = register()
        values = dict(title="Gym", day_of_week=tomorrow().weekday(), start_time=time(18), end_time=time(19),
                      fixed=False, start_date=tomorrow(), category="personal", timezone="UTC")
        values.update(fields)
        with conn:
            [rule] = recurring_service.create(conn, user["user_id"], [RecurringTaskCreate(**values)])
        return rule, headers
    return make


def prompt(client, headers, text):
    return client.post("/prompt", json={"input": text}, headers=headers)


def calendar(client, headers, start, end):
    response = client.get("/calendar", params={"start": start.isoformat(), "end": end.isoformat()}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def review_session(day):
    return TaskCreate(name="Exam review", start_time=at(day, 18), end_time=at(day, 19),
                      priority=5, fixed=True, category="work")


# --- the workflow ---------------------------------------------------------------

def test_a_flexible_occurrence_is_moved_to_resolve_a_conflict(client, agents, account, sse_events):
    gym, headers = account()
    agents["proposals"] = [
        # First attempt double-books the gym session...
        ScheduleProposal(tasks=[review_session(tomorrow())]),
        # ...so the second moves that one occurrence out of the way.
        ScheduleProposal(
            tasks=[review_session(tomorrow())],
            occurrence_moves=[OccurrenceMove(
                recurring_task_id=gym.id, occurrence_date=tomorrow(),
                new_start_time=at(tomorrow(), 7), new_end_time=at(tomorrow(), 8),
                reason="Clashes with the exam review",
            )],
        ),
    ]

    events = sse_events(prompt(client, headers, "Book an exam review tomorrow at 6pm"))

    assert events[-1][0] == "complete"
    assert any("overlaps occurrence of recurring task" in line for line in agents["feedback"][1])

    items = calendar(client, headers, at(tomorrow(), 0), at(tomorrow() + timedelta(days=8), 0))
    gym_items = [i for i in items if i["kind"] == "occurrence"]
    assert [(i["occurrence_date"], i["moved"], i["start_time"][11:16]) for i in gym_items] == [
        (tomorrow().isoformat(), True, "07:00"),
        ((tomorrow() + timedelta(days=7)).isoformat(), False, "18:00"),
    ]
    assert [i["name"] for i in items if i["kind"] == "task"] == ["Exam review"]


def test_agents_cannot_move_a_fixed_occurrence_on_their_own(client, agents, account, sse_events):
    lecture, headers = account(title="Lecture", fixed=True)
    move = OccurrenceMove(recurring_task_id=lecture.id, occurrence_date=tomorrow(),
                          new_start_time=at(tomorrow(), 7), new_end_time=at(tomorrow(), 8), reason="conflict")
    agents["proposals"] = [ScheduleProposal(occurrence_moves=[move])] * loop.MAX_ATTEMPTS

    sse_events(prompt(client, headers, "Book an exam review tomorrow at 6pm"))

    assert all(any("belongs to a fixed series" in line for line in feedback) for feedback in agents["feedback"][1:])


def test_a_user_can_cancel_a_fixed_occurrence_through_the_prompt(client, agents, account, sse_events):
    lecture, headers = account(title="Lecture", fixed=True)
    agents["proposals"] = [ScheduleProposal(occurrence_cancels=[OccurrenceCancel(
        recurring_task_id=lecture.id, occurrence_date=tomorrow(), reason="User is sick",
        user_requested=True, source_text="skip my lecture tomorrow",
    )])]

    events = sse_events(prompt(client, headers, "I'm sick, skip my lecture tomorrow"))

    assert events[-1][0] == "complete"
    assert agents["feedback"] == [[]]  # accepted on the first attempt
    items = calendar(client, headers, at(tomorrow(), 0), at(tomorrow(), 23))
    assert items == []


# --- /calendar ----------------------------------------------------------------------

def test_calendar_expands_any_month(client, account):
    gym, headers = account()
    far = tomorrow() + timedelta(weeks=30)
    items = calendar(client, headers, at(far, 0), at(far + timedelta(days=1), 0))
    assert [(i["kind"], i["recurring_task_id"], i["occurrence_date"], i["fixed"], i["is_exception"])
            for i in items] == [("occurrence", gym.id, far.isoformat(), False, False)]


def test_calendar_validates_the_range(client, account):
    _, headers = account()
    start = at(tomorrow(), 0)
    bad = client.get("/calendar", params={"start": start.isoformat(), "end": start.isoformat()}, headers=headers)
    assert bad.status_code == 422
    huge = client.get("/calendar", params={"start": start.isoformat(),
                                           "end": (start + timedelta(days=500)).isoformat()}, headers=headers)
    assert huge.status_code == 422
    assert client.get("/calendar", params={"start": start.isoformat(), "end": start.isoformat()}).status_code == 401


# --- /recurring ---------------------------------------------------------------------

def test_occurrence_endpoints(client, account):
    gym, headers = account()
    day = tomorrow().isoformat()
    base = f"/recurring/{gym.id}/occurrences/{day}"

    moved = client.put(base, json={"start_time": at(tomorrow(), 7).isoformat(),
                                   "end_time": at(tomorrow(), 8).isoformat()}, headers=headers)
    assert (moved.status_code, moved.json()["moved"]) == (200, True)

    done = client.post(f"{base}/complete", headers=headers).json()
    assert (done["completed"], done["start_time"][11:16]) == (True, "07:00")
    undone = client.delete(f"{base}/complete", headers=headers).json()
    assert (undone["completed"], undone["moved"]) == (False, True)

    restored = client.post(f"{base}/restore", headers=headers).json()
    assert (restored["moved"], restored["is_exception"]) == (False, False)

    assert client.delete(base, headers=headers).status_code == 200
    assert calendar(client, headers, at(tomorrow(), 0), at(tomorrow(), 23)) == []


def test_detach_turns_an_occurrence_into_a_task(client, account):
    gym, headers = account()
    response = client.post(f"/recurring/{gym.id}/occurrences/{tomorrow().isoformat()}/detach",
                           json={"name": "Gym with Sam", "fixed": False}, headers=headers)
    assert response.status_code == 201
    items = calendar(client, headers, at(tomorrow(), 0), at(tomorrow(), 23))
    assert [(i["kind"], i["name"]) for i in items] == [("task", "Gym with Sam")]


def test_series_endpoints(client, account):
    gym, headers = account()
    assert [r["id"] for r in client.get("/recurring", headers=headers).json()] == [gym.id]

    renamed = client.patch(f"/recurring/{gym.id}", json={"title": "Weights"}, headers=headers)
    assert (renamed.status_code, renamed.json()["title"]) == (200, "Weights")

    assert client.delete(f"/recurring/{gym.id}", headers=headers).status_code == 200
    assert calendar(client, headers, at(tomorrow(), 0), at(tomorrow() + timedelta(weeks=4), 0)) == []


def test_occurrence_errors(client, account, register):
    gym, headers = account()
    not_a_date = (tomorrow() + timedelta(days=1)).isoformat()
    assert client.delete(f"/recurring/{gym.id}/occurrences/{not_a_date}", headers=headers).status_code == 404
    _, other = register("bob")
    assert client.delete(f"/recurring/{gym.id}/occurrences/{tomorrow().isoformat()}", headers=other).status_code == 404
    bad_times = client.put(f"/recurring/{gym.id}/occurrences/{tomorrow().isoformat()}",
                           json={"start_time": at(tomorrow(), 8).isoformat(), "end_time": at(tomorrow(), 7).isoformat()},
                           headers=headers)
    assert bad_times.status_code == 422


def test_overlaps_with_occurrences_are_refused(client, account):
    gym, headers = account()
    clash = {"name": "Dentist", "start_time": at(tomorrow(), 18).isoformat(),
             "end_time": at(tomorrow(), 19).isoformat(), "priority": 3, "fixed": True, "category": "personal"}
    response = client.post("/task", json=clash, headers=headers)
    assert (response.status_code, response.json()["detail"]) == (409, 'Overlaps "Gym"')

    free = {**clash, "start_time": at(tomorrow(), 7).isoformat(), "end_time": at(tomorrow(), 8).isoformat()}
    assert client.post("/task", json=free, headers=headers).status_code == 201

    onto_dentist = client.put(f"/recurring/{gym.id}/occurrences/{tomorrow().isoformat()}",
                              json={"start_time": at(tomorrow(), 7).isoformat(),
                                    "end_time": at(tomorrow(), 8).isoformat()}, headers=headers)
    assert (onto_dentist.status_code, onto_dentist.json()["detail"]) == (409, 'Overlaps "Dentist"')

    # Moving within its own slot doesn't clash with itself.
    later = client.put(f"/recurring/{gym.id}/occurrences/{tomorrow().isoformat()}",
                       json={"start_time": at(tomorrow(), 18).isoformat(),
                             "end_time": at(tomorrow(), 20).isoformat()}, headers=headers)
    assert later.status_code == 200


def test_a_fixed_series_moves_a_flexible_task_out_of_its_way(client, agents, register, conn, sse_events):
    # The bug this guards against: the recurring scheduler can't move
    # tasks, so a fixed series over a flexible task used to change nothing.
    user, headers = register()
    with conn:
        [essay] = task_data.create(conn, [TaskCreate(
            name="Essay", start_time=at(tomorrow(), 19), end_time=at(tomorrow(), 20),
            priority=3, fixed=False, category="work")], user["user_id"], "UTC")

    lab = RecurringTaskCreate(title="Lab", day_of_week=tomorrow().weekday(), start_time=time(19),
                              end_time=time(21), fixed=True, start_date=tomorrow(),
                              category="work", timezone="UTC")
    agents["proposals"] = [ScheduleProposal(recurring_creates=[lab])]
    agents["repairs"] = [lambda proposal: proposal.model_copy(update={"updates": [InternalTaskUpdate(
        id=essay.id, start_time=at(tomorrow(), 9), end_time=at(tomorrow(), 10), fixed=False)]})]

    events = sse_events(prompt(client, headers, "I have lab every week at 7pm"))

    assert events[-1][0] == "complete", events
    [[displaced]] = agents["displaced"]
    assert (displaced.kind, displaced.task_id, displaced.blocked_by) == ("task", essay.id, "Lab")

    items = calendar(client, headers, at(tomorrow(), 0), at(tomorrow() + timedelta(days=1), 0))
    by_name = {i["name"]: i["start_time"][11:16] for i in items}
    assert by_name == {"Essay": "09:00", "Lab": "19:00"}


def test_an_unresolvable_clash_tells_the_user_instead_of_doing_nothing(client, agents, register, conn, sse_events):
    user, headers = register()
    with conn:
        task_data.create(conn, [TaskCreate(
            name="BIO 201", start_time=at(tomorrow(), 19), end_time=at(tomorrow(), 20),
            priority=3, fixed=True, category="work")], user["user_id"], "UTC")

    lab = RecurringTaskCreate(title="Lab", day_of_week=tomorrow().weekday(), start_time=time(19),
                              end_time=time(21), fixed=True, start_date=tomorrow(),
                              category="work", timezone="UTC")
    agents["proposals"] = [ScheduleProposal(recurring_creates=[lab])] * loop.MAX_ATTEMPTS

    name, data = sse_events(prompt(client, headers, "I have lab every week at 7pm"))[-1]

    assert name == "error"
    assert "Lab overlaps BIO 201 on " in data["message"]
    assert [i["name"] for i in calendar(client, headers, at(tomorrow(), 0),
                                        at(tomorrow() + timedelta(days=1), 0))] == ["BIO 201"]
