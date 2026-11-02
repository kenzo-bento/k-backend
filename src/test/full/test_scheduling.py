"""Prompt -> feedback loop -> validator -> database, end to end.

Only the four agents are scripted; the feedback loop, the deterministic
validator and the writer are real.
"""

from datetime import datetime, timedelta, timezone

import pytest

import workflows.feedback_loop as loop
from model.task import InternalTaskUpdate, TaskCreate
from schemas.characterized_request import CharacterizedRequest
from schemas.review import ReviewResult
from schemas.schedule import ScheduleProposal

UTC = timezone.utc


def at(hours: float) -> datetime:
    base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(days=1)
    return base + timedelta(hours=hours)


def new(name, start, end, fixed=False):
    return TaskCreate(name=name, start_time=at(start), end_time=at(end), priority=3, fixed=fixed, category="work")


@pytest.fixture
def agents(monkeypatch):
    """Script the scheduler's proposals; the other agents approve.

    ``proposals`` items may be ScheduleProposal objects or callables
    returning one (to reference tasks created earlier in the test).
    """
    state = {"proposals": [], "feedback": [], "reviews": 0, "profiles": []}

    async def characterizer(**kwargs):
        return CharacterizedRequest(original_prompt=kwargs["user_prompt"], intent="schedule",
                                    requires_clarification=False)

    async def scheduler(user_id, characterized, profile, feedback, tz):
        state["feedback"].append(list(feedback))
        state["profiles"].append(profile)
        item = state["proposals"].pop(0)
        return item() if callable(item) else item

    async def reviewer(*args):
        state["reviews"] += 1
        return ReviewResult(approved=True, overall_assessment="fine")

    monkeypatch.setattr(loop, "run_characterizer", characterizer)
    monkeypatch.setattr(loop, "run_scheduler", scheduler)
    monkeypatch.setattr(loop, "run_reviewer", reviewer)
    return state


def prompt(client, headers, text="plan my day"):
    return client.post("/prompt", json={"input": text}, headers=headers)


def test_prompt_creates_tasks_visible_through_the_api(client, register, agents):
    _, headers = register()
    agents["proposals"] = [ScheduleProposal(tasks=[new("Study", 9, 10), new("Gym", 18, 19)])]

    response = prompt(client, headers)

    assert response.status_code == 201
    assert sorted(t["name"] for t in response.json()) == ["Gym", "Study"]
    assert sorted(t["name"] for t in client.get("/task", headers=headers).json()) == ["Gym", "Study"]


def test_onboarding_profile_reaches_the_scheduler(client, register, agents):
    _, headers = register()
    agents["proposals"] = [ScheduleProposal()]
    prompt(client, headers)
    assert agents["profiles"] == ["No profile recorded."]

    client.post("/profile/onboarding", headers=headers, json={
        "wake_time": "06:00:00", "sleep_time": "22:30:00", "focus_time": "afternoons", "focus_length": 40,
    })
    agents["proposals"] = [ScheduleProposal()]
    prompt(client, headers)
    assert '"focus_time": "afternoons"' in agents["profiles"][-1]
    assert '"focus_length": 40' in agents["profiles"][-1]


def test_overlapping_proposal_is_rejected_and_retried_with_the_issue(client, register, agents):
    _, headers = register()
    agents["proposals"] = [ScheduleProposal(tasks=[new("Meeting", 9, 10, fixed=True)])]
    prompt(client, headers)

    agents["proposals"] = [
        ScheduleProposal(tasks=[new("Study", 9.5, 10.5)]),  # overlaps the meeting
        ScheduleProposal(tasks=[new("Study", 10.5, 11.5)]),
    ]
    response = prompt(client, headers)

    assert response.status_code == 201
    assert any("overlaps fixed commitment" in line for line in agents["feedback"][-1])
    tasks = client.get("/task", headers=headers).json()
    study = next(t for t in tasks if t["name"] == "Study")
    assert datetime.fromisoformat(study["start_time"]) == at(10.5)


@pytest.mark.xfail(strict=True, reason=(
    "Known bug: when every attempt fails validation, the feedback loop "
    "returns the last (overlapping) proposal and it is written."
))
def test_overlapping_proposal_is_never_written(client, register, agents):
    _, headers = register()
    agents["proposals"] = [ScheduleProposal(tasks=[new("Meeting", 9, 10, fixed=True)])]
    prompt(client, headers)

    agents["proposals"] = [ScheduleProposal(tasks=[new("Study", 9.5, 10.5)])] * loop.MAX_ATTEMPTS
    prompt(client, headers)

    assert [t["name"] for t in client.get("/task", headers=headers).json()] == ["Meeting"]


def test_prompt_can_move_an_existing_task(client, register, agents):
    _, headers = register()
    agents["proposals"] = [ScheduleProposal(tasks=[new("Laundry", 9, 10)])]
    [laundry] = prompt(client, headers).json()

    agents["proposals"] = [lambda: ScheduleProposal(
        tasks=[new("Dentist", 9, 10, fixed=True)],
        updates=[InternalTaskUpdate(id=laundry["id"], start_time=at(14), end_time=at(15), fixed=False)],
    )]
    assert prompt(client, headers).status_code == 201

    moved = client.get(f"/task/{laundry['id']}", headers=headers).json()
    assert datetime.fromisoformat(moved["start_time"]) == at(14)


def test_agents_giving_up_is_503(client, register, agents):
    _, headers = register()
    agents["proposals"] = [None] * loop.MAX_ATTEMPTS
    assert prompt(client, headers).status_code == 503


def test_manual_edit_and_delete(client, register, agents, conn):
    _, headers = register()
    agents["proposals"] = [ScheduleProposal(tasks=[new("Essay", 9, 11)])]
    [essay] = prompt(client, headers).json()

    patched = client.patch(f"/task/{essay['id']}", json={"name": "Essay draft", "fixed": False}, headers=headers)
    assert patched.json()["name"] == "Essay draft"

    assert client.delete(f"/task/{essay['id']}", headers=headers).status_code == 200
    assert client.get(f"/task/{essay['id']}", headers=headers).status_code == 404
    archived = conn.execute("select name from xtasks where id = %s", (essay["id"],)).fetchone()
    assert archived == ("Essay draft",)


def test_users_cannot_touch_each_others_tasks(client, register, agents):
    _, alice = register("alice")
    _, bob = register("bob")
    agents["proposals"] = [ScheduleProposal(tasks=[new("Private", 9, 10)])]
    [task] = prompt(client, alice).json()

    assert client.get("/task", headers=bob).json() == []
    assert client.get(f"/task/{task['id']}", headers=bob).status_code == 404
    assert client.patch(f"/task/{task['id']}", json={"name": "hijacked", "fixed": False}, headers=bob).status_code == 404
    assert client.delete(f"/task/{task['id']}", headers=bob).status_code == 404
    assert client.get(f"/task/{task['id']}", headers=alice).json()["name"] == "Private"


def test_create_a_task_directly_without_the_planner(client, register, agents):
    _, headers = register(timezone="America/New_York")
    body = {"name": "Dentist", "start_time": at(3).replace(tzinfo=None).isoformat(),
            "end_time": at(4).replace(tzinfo=None).isoformat(),
            "priority": 4, "fixed": True, "category": "personal"}

    response = client.post("/task", json=body, headers=headers)

    assert response.status_code == 201
    assert agents["profiles"] == []  # the agents never ran
    [task] = client.get("/task", headers=headers).json()
    assert (task["name"], task["priority"], task["category"]) == ("Dentist", 4, "personal")
    # Offset-less times are the user's wall clock, stored as UTC.
    from zoneinfo import ZoneInfo
    expected = at(3).replace(tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
    assert datetime.fromisoformat(task["start_time"]) == expected

    clash = {**body, "name": "Clash", "start_time": at(3.5).replace(tzinfo=None).isoformat(),
             "end_time": at(4.5).replace(tzinfo=None).isoformat()}
    response = client.post("/task", json=clash, headers=headers)
    assert (response.status_code, response.json()["detail"]) == (409, 'Overlaps "Dentist"')
    assert len(client.get("/task", headers=headers).json()) == 1


def test_week_view(client, register, agents):
    _, headers = register()
    agents["proposals"] = [ScheduleProposal(tasks=[new("Soon", 1, 2), new("Next month", 24 * 30, 24 * 30 + 1)])]
    prompt(client, headers)
    assert [t["name"] for t in client.get("/task/week", headers=headers).json()] == ["Soon"]
