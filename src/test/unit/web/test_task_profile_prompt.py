"""HTTP behaviour of the task, profile and prompt routers."""

from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest

import service.profile as profile_service
import service.prompt as prompt_service
import service.task as task_service
import web.profile as web_profile
import web.prompt as web_prompt
import web.task as web_task
from error import Duplicate, Missing
from model.profile import Profile
from model.task import Task

START = datetime(2027, 1, 1, 9, tzinfo=timezone.utc)
TASK = Task(id=5, name="Essay", start_time=START, end_time=START + timedelta(hours=1), completed=False,
            priority=3, fixed=False, category="work", updated_at=START)
PROFILE = Profile(user_id=1, wake_time=time(7), sleep_time=time(23), focus_time="mornings", focus_length=50)


# --- /task ---------------------------------------------------------------------

def test_list_tasks(client_for, stub):
    stub(task_service, "get_all", [TASK])
    stub(task_service, "get_next_week", [])
    client = client_for(web_task.router)
    assert [t["id"] for t in client.get("/task").json()] == [5]
    assert client.get("/task/week").json() == []


def test_get_task(client_for, stub):
    stub(task_service, "get_one", TASK)
    assert client_for(web_task.router).get("/task/5").json()["name"] == "Essay"


def test_missing_task_is_404(client_for, stub):
    client = client_for(web_task.router)
    stub(task_service, "get_one", Missing(msg="Task 9 not found"))
    stub(task_service, "modify", Missing(msg="Task 9 not found"))
    stub(task_service, "delete", Missing(msg="Task 9 not found"))
    assert client.get("/task/9").status_code == 404
    assert client.patch("/task/9", json={"fixed": False}).status_code == 404
    assert client.delete("/task/9").status_code == 404


def test_modify_task_passes_the_users_timezone(client_for, stub):
    calls = stub(task_service, "modify", TASK)
    response = client_for(web_task.router).patch("/task/5", json={"name": "Essay", "fixed": False})
    assert response.status_code == 200
    args = calls[0][0]
    assert (args[1], args[3], args[4]) == (5, 1, "Europe/London")


def test_modify_task_requires_fixed(client_for):
    assert client_for(web_task.router).patch("/task/5", json={"name": "x"}).status_code == 422


def test_task_routes_require_auth(client_for):
    client = client_for(web_task.router, authed=False)
    assert client.get("/task").status_code == 401
    assert client.post("/task", json=NEW_TASK).status_code == 401


NEW_TASK = {"name": "Dentist", "start_time": "2027-01-01T09:00:00", "end_time": "2027-01-01T10:00:00",
            "priority": 3, "fixed": True, "category": "personal"}


def test_create_task(client_for, stub):
    calls = stub(task_service, "create", TASK)

    response = client_for(web_task.router).post("/task", json=NEW_TASK)

    assert response.status_code == 201
    assert response.json()["id"] == 5
    conn, user_id, task, timezone_name = calls[0][0]
    assert (user_id, task.name, timezone_name) == (1, "Dentist", "Europe/London")


def test_create_overlapping_task_is_409(client_for, stub):
    from error import Overlap
    stub(task_service, "create", Overlap(msg='Overlaps "Lab"'))
    response = client_for(web_task.router).post("/task", json=NEW_TASK)
    assert (response.status_code, response.json()["detail"]) == (409, 'Overlaps "Lab"')


def test_create_task_validates_input(client_for):
    client = client_for(web_task.router)
    ends_first = {**NEW_TASK, "end_time": "2027-01-01T08:00:00"}
    bad_category = {**NEW_TASK, "category": "hobby"}
    missing_name = {k: v for k, v in NEW_TASK.items() if k != "name"}
    for body in (ends_first, bad_category, missing_name):
        assert client.post("/task", json=body).status_code == 422


# --- /profile ------------------------------------------------------------------

PROFILE_BODY = {"wake_time": "07:00", "sleep_time": "23:00", "focus_time": "mornings", "focus_length": 50}


def test_onboarding(client_for, stub):
    stub(profile_service, "create", PROFILE)
    assert client_for(web_profile.router).post("/profile/onboarding", json=PROFILE_BODY).status_code == 200


def test_onboarding_twice(client_for, stub):
    stub(profile_service, "create", Duplicate(msg="Profile already exists"))
    assert client_for(web_profile.router).post("/profile/onboarding", json=PROFILE_BODY).status_code == 409


def test_onboarding_rejects_bad_focus_time(client_for):
    body = {**PROFILE_BODY, "focus_time": "midnight"}
    assert client_for(web_profile.router).post("/profile/onboarding", json=body).status_code == 422


def test_profile_missing(client_for, stub):
    client = client_for(web_profile.router)
    stub(profile_service, "get", Missing(msg="Profile not found"))
    stub(profile_service, "modify", Missing(msg="Profile not found"))
    assert client.get("/profile/me").status_code == 404
    assert client.patch("/profile/me", json={"focus_length": 30}).status_code == 404


def test_delete_profile(client_for, stub):
    calls = stub(profile_service, "delete")
    response = client_for(web_profile.router).delete("/profile/me")
    assert response.status_code == 200
    assert calls[0][0][1] == 1


# --- /prompt -------------------------------------------------------------------

class FakeConn:
    """Stands in for the connection /prompt opens for its own pipeline."""

    closed = False

    def close(self):
        self.closed = True


@pytest.fixture
def prompt_result(monkeypatch):
    """Stub service.prompt.create; the stub reports ``stages`` then returns or raises ``result``.

    Returns a recorder holding the call's arguments and the connection the
    route opened.
    """

    def set_result(result, stages=()):
        recorder = SimpleNamespace(call=None, conn=None)

        def get_db():
            recorder.conn = FakeConn()
            return recorder.conn

        async def create(conn, prompt, user_id, timezone, on_status=None):
            recorder.call = (prompt.input, user_id, timezone)
            for stage in stages:
                await on_status(stage)
            if isinstance(result, BaseException):
                raise result
            return result

        monkeypatch.setattr(web_prompt, "get_db", get_db)
        monkeypatch.setattr(prompt_service, "create", create)
        return recorder

    return set_result


def post_prompt(client, text="plan my week"):
    return client.post("/prompt", json={"input": text})


def test_prompt_streams_status_then_the_tasks(client_for, prompt_result, sse_events):
    from model.task import CalendarItem
    from service.prompt import PromptResult, Removed
    gone = Removed(kind="task", name="Dentist", category="personal",
                   start_time=START, end_time=START + timedelta(hours=1))
    recorder = prompt_result(PromptResult(updated=[CalendarItem.from_task(TASK)], removed=[gone]),
                             stages=["characterizing", "scheduling", "reviewing"])

    response = post_prompt(client_for(web_prompt.router))

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = sse_events(response)
    assert [name for name, _ in events] == ["status", "status", "status", "complete"]
    assert [data["stage"] for _, data in events[:3]] == ["characterizing", "scheduling", "reviewing"]
    assert [(t["id"], t["change"]) for t in events[-1][1]["tasks"]] == [(5, "updated")]
    assert events[-1][1]["series"] == []
    assert events[-1][1]["removed"] == [{
        "kind": "task", "name": "Dentist", "category": "personal", "day_of_week": None,
        "start_time": START.isoformat(), "end_time": (START + timedelta(hours=1)).isoformat(),
    }]
    assert recorder.call == ("plan my week", 1, "Europe/London")
    assert recorder.conn.closed


def test_prompt_when_agents_give_up_streams_an_error(client_for, prompt_result, sse_events):
    recorder = prompt_result(RuntimeError("No agent produced a usable proposal"), stages=["characterizing"])

    events = sse_events(post_prompt(client_for(web_prompt.router), "x"))

    assert events == [
        ("status", {"stage": "characterizing"}),
        ("error", {"message": "No agent produced a usable proposal"}),
    ]
    assert recorder.conn.closed


def test_prompt_duplicate_streams_an_error(client_for, prompt_result, sse_events):
    prompt_result(Duplicate(msg="dup"))
    events = sse_events(post_prompt(client_for(web_prompt.router), "x"))
    assert events == [("error", {"message": "dup"})]


def test_prompt_unexpected_failure_streams_a_generic_error(client_for, prompt_result, sse_events, caplog):
    recorder = prompt_result(ValueError("connection string with a password in it"))

    events = sse_events(post_prompt(client_for(web_prompt.router), "x"))

    assert events == [("error", {"status": 500, "message": "Something went wrong while planning."})]
    assert "password" not in str(events)
    assert "Prompt pipeline failed for user 1" in caplog.text
    assert recorder.conn.closed


def test_prompt_requires_auth(client_for):
    client = client_for(web_prompt.router, authed=False)
    assert client.post("/prompt", json={"input": "x"}).status_code == 401


def test_prompt_validates_input_before_streaming(client_for):
    assert client_for(web_prompt.router).post("/prompt", json={}).status_code == 422
