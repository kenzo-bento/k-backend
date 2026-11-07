"""All-day tasks end to end: /all-day, and the prompt workflow writing them.

Only the agents are scripted; the feedback loop, the validator and the
writer are real.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

import workflows.feedback_loop as loop
from model.all_day import AllDayTaskCreate, InternalAllDayTaskDelete, InternalAllDayTaskUpdate
from schemas.characterized_request import CharacterizedRequest
from schemas.review import ReviewResult
from schemas.schedule import ScheduleProposal


def in_days(n: int) -> date:
    return datetime.now(timezone.utc).date() + timedelta(days=n)


def test_crud_over_http(client, register):
    _, headers = register()

    created = client.post("/all-day", headers=headers, json={
        "name": "Boston", "start_date": in_days(3).isoformat(), "end_date": in_days(5).isoformat(),
        "category": "personal",
    })
    assert created.status_code == 201, created.text
    item = created.json()
    assert (item["kind"], item["reminder_time"], item["completed"]) == ("all_day", "09:00:00", False)

    listed = client.get("/all-day", headers=headers,
                        params={"start": in_days(5).isoformat(), "end": in_days(9).isoformat()})
    assert [i["id"] for i in listed.json()] == [item["id"]]

    moved = client.patch(f"/all-day/{item['id']}", headers=headers,
                         json={"start_date": in_days(6).isoformat(), "end_date": in_days(6).isoformat()})
    assert moved.json()["end_date"] == in_days(6).isoformat()

    reversed_dates = client.patch(f"/all-day/{item['id']}", headers=headers,
                                  json={"start_date": in_days(8).isoformat()})
    assert reversed_dates.status_code == 422

    assert client.post(f"/all-day/{item['id']}/complete", headers=headers).json()["completed"] is True
    assert client.delete(f"/all-day/{item['id']}/complete", headers=headers).json()["completed"] is False

    assert client.delete(f"/all-day/{item['id']}", headers=headers).status_code == 200
    assert client.get(f"/all-day/{item['id']}", headers=headers).status_code == 404


def test_another_users_item_is_404(client, register):
    _, alice = register("alice")
    _, bob = register("bob")
    item = client.post("/all-day", headers=alice, json={
        "name": "Trip", "start_date": in_days(2).isoformat(), "category": "personal"}).json()
    assert client.get(f"/all-day/{item['id']}", headers=bob).status_code == 404
    assert client.delete(f"/all-day/{item['id']}", headers=bob).status_code == 404


@pytest.fixture
def agents(monkeypatch):
    state = {"proposals": [], "feedback": []}

    async def characterizer(**kwargs):
        return CharacterizedRequest(original_prompt=kwargs["user_prompt"], intent="schedule",
                                    schedulers=["all_day"], requires_clarification=False)

    async def scheduler(user_id, characterized, profile, feedback, tz, **kwargs):
        state["feedback"].append(list(feedback))
        return state["proposals"].pop(0)

    async def reviewer(*args):
        return ReviewResult(approved=True, overall_assessment="fine")

    monkeypatch.setattr(loop, "run_characterizer", characterizer)
    monkeypatch.setattr(loop, "run_scheduler", scheduler)
    monkeypatch.setattr(loop, "run_reviewer", reviewer)
    return state


def test_the_prompt_creates_changes_and_removes_all_day_items(client, register, agents, sse_events):
    _, headers = register()
    keep = client.post("/all-day", headers=headers, json={
        "name": "Trip", "start_date": in_days(2).isoformat(), "category": "personal"}).json()
    drop = client.post("/all-day", headers=headers, json={
        "name": "Errands day", "start_date": in_days(4).isoformat(), "category": "personal"}).json()

    agents["proposals"] = [ScheduleProposal(
        all_day_creates=[AllDayTaskCreate(name="Mom's birthday", start_date=in_days(3),
                                          category="personal", fixed=True)],
        all_day_updates=[InternalAllDayTaskUpdate(id=keep["id"], end_date=in_days(3))],
        all_day_deletes=[InternalAllDayTaskDelete(all_day_task_id=drop["id"])],
    )]

    events = sse_events(client.post("/prompt", json={"input": "Mom's birthday is in 3 days"}, headers=headers))

    assert events[-1][0] == "complete", events
    done = events[-1][1]
    assert sorted((i["name"], i["change"]) for i in done["all_day"]) == [
        ("Mom's birthday", "created"), ("Trip", "updated")]
    assert all(i["kind"] == "all_day" for i in done["all_day"])
    assert [(r["kind"], r["name"], r["start_date"]) for r in done["removed"]] == [
        ("all_day", "Errands day", in_days(4).isoformat())]

    names = [i["name"] for i in client.get("/all-day", headers=headers, params={
        "start": in_days(0).isoformat(), "end": in_days(10).isoformat()}).json()]
    assert names == ["Trip", "Mom's birthday"]


def test_a_past_all_day_item_is_sent_back_to_the_scheduler(client, register, agents, sse_events):
    _, headers = register()
    agents["proposals"] = [
        ScheduleProposal(all_day_creates=[AllDayTaskCreate(name="Party", start_date=in_days(-3),
                                                           category="personal")]),
        ScheduleProposal(all_day_creates=[AllDayTaskCreate(name="Party", start_date=in_days(3),
                                                           category="personal")]),
    ]

    events = sse_events(client.post("/prompt", json={"input": "party"}, headers=headers))

    assert events[-1][0] == "complete"
    assert any("ends before today" in line for line in agents["feedback"][1])
    assert [i["start_date"] for i in events[-1][1]["all_day"]] == [in_days(3).isoformat()]
