"""jobs.weekly_review.evaluate_previous_week with the judge and profiler
agents stubbed, so no test reaches a model."""

import asyncio
import json
from datetime import time

import pytest

import data.profile as profile_data
import jobs.weekly_review as weekly_review
from error import Missing
from model.evaluation import WeeklyEvaluationCreate
from model.profile import ProfileCreate, ProfilerUpdate


@pytest.fixture(autouse=True)
def profiler(monkeypatch):
    """Stub the profiler; returns ``update`` and records each call."""

    class Profiler:
        update = ProfilerUpdate(focus_length=40)
        calls = []

    async def run_profiler(user_id, weekly_evaluations, profile=None):
        Profiler.calls.append({"user_id": user_id, "weekly_evaluations": weekly_evaluations,
                               "profile": profile})
        return Profiler.update

    monkeypatch.setattr(weekly_review, "run_profiler", run_profiler)
    return Profiler


def evaluation(overall=70.0) -> WeeklyEvaluationCreate:
    metric = {"score": 70, "explanation": "ok"}
    return WeeklyEvaluationCreate(
        overall_score=overall, workload_distribution=metric, scheduling_efficiency=metric,
        priority_alignment=metric, behavioral_realism=metric, preference_alignment=metric,
        strengths=["kept buffers"], weaknesses=[], findings=[], recurring_patterns=[],
        confidence=0.7, insufficient_evidence=False,
    )


@pytest.fixture
def judge(monkeypatch):
    """Stub the judge; records each call's prompt and context."""
    calls = []

    class Judge:
        response = evaluation()

        async def ainvoke(self, payload, context):
            calls.append({"prompt": payload["messages"][0]["content"], "context": context})
            return {"structured_response": self.response}

    stub = Judge()
    stub.calls = calls
    monkeypatch.setattr(weekly_review, "judge_agent", stub)
    return stub


def run(user_id):
    return asyncio.run(weekly_review.evaluate_previous_week(user_id))


def stored(conn):
    return conn.execute("select user_id, overall_score, strengths from weekly_evaluation").fetchall()


def give_profile(conn, user_id, focus_length=50, routine=None):
    with conn:
        return profile_data.create(ProfileCreate(wake_time=time(6), sleep_time=time(22), focus_time="mornings",
                                                 focus_length=focus_length, routine=routine), conn, user_id)


def test_evaluates_and_stores_the_previous_week(conn, make_user, judge):
    user = make_user(tz="Europe/Berlin")
    give_profile(conn, user.user_id)

    evaluation_id = run(user.user_id)

    assert stored(conn) == [(user.user_id, 70.0, json.dumps(["kept buffers"]))]
    assert evaluation_id == conn.execute("select id from weekly_evaluation").fetchone()[0]
    assert judge.calls[0]["context"] == {"user_id": str(user.user_id), "timezone": "Europe/Berlin"}


def test_profiler_gets_the_evaluation_and_its_update_is_saved(conn, user, judge, profiler):
    stored_profile = give_profile(conn, user.user_id, focus_length=50)

    run(user.user_id)

    assert profiler.calls == [{"user_id": user.user_id, "weekly_evaluations": judge.response,
                               "profile": stored_profile}]
    assert profile_data.get(conn, user.user_id).focus_length == 40


def test_profiler_writes_model_notes_and_keeps_the_users_routine(conn, user, judge, profiler):
    give_profile(conn, user.user_id, routine="Gym at 6pm")
    profiler.update = ProfilerUpdate(model_notes="- Skips Monday gym sessions (tentative)")

    run(user.user_id)

    stored = profile_data.get(conn, user.user_id)
    assert stored.model_notes == "- Skips Monday gym sessions (tentative)"
    assert stored.routine == "Gym at 6pm"
    assert stored.focus_length == 50


def test_profiler_sees_its_previous_notes(conn, user, judge, profiler):
    give_profile(conn, user.user_id)
    with conn:
        profile_data.modify(conn, ProfilerUpdate(model_notes="old notes"), user.user_id)

    run(user.user_id)

    assert profiler.calls[0]["profile"].model_notes == "old notes"


def test_profiler_nulls_keep_the_stored_values(conn, user, judge, profiler):
    give_profile(conn, user.user_id)
    with conn:
        profile_data.modify(conn, ProfilerUpdate(model_notes="keep me"), user.user_id)
    # Structured output often sends every field, unchanged ones as null.
    profiler.update = ProfilerUpdate(wake_time=None, sleep_time=None, focus_time=None,
                                     focus_length=45, model_notes=None)

    run(user.user_id)

    stored = profile_data.get(conn, user.user_id)
    assert (stored.focus_length, stored.wake_time, stored.model_notes) == (45, time(6), "keep me")


def test_profiler_with_nothing_to_change_still_saves_the_evaluation(conn, user, judge, profiler):
    give_profile(conn, user.user_id)
    profiler.update = ProfilerUpdate()

    run(user.user_id)

    assert len(stored(conn)) == 1
    assert profile_data.get(conn, user.user_id).focus_length == 50


def test_profile_update_happens_before_the_evaluation_is_saved(conn, user, judge, profiler, monkeypatch):
    give_profile(conn, user.user_id)

    def fail(*args, **kwargs):
        raise RuntimeError("profile write failed")

    monkeypatch.setattr(weekly_review.profile_data, "modify", fail)

    with pytest.raises(RuntimeError):
        run(user.user_id)
    assert stored(conn) == []


def test_judge_sees_only_the_past_weeks_tasks(conn, user, make_task, judge):
    give_profile(conn, user.user_id)
    make_task(user.user_id, "Two days ago", hours=-48)
    make_task(user.user_id, "Ten days ago", hours=-240)
    make_task(user.user_id, "Tomorrow", hours=24)

    run(user.user_id)

    prompt = judge.calls[0]["prompt"]
    assert '"name": "Two days ago"' in prompt
    assert "Ten days ago" not in prompt
    assert "Tomorrow" not in prompt


def test_judge_gets_the_deterministic_metrics(conn, user, make_task, judge):
    give_profile(conn, user.user_id)
    make_task(user.user_id, hours=-48)
    run(user.user_id)
    prompt = judge.calls[0]["prompt"]
    for metric in ("workload_distribution", "scheduling_efficiency", "behavioral_realism", "details"):
        assert f'"{metric}"' in prompt


def test_judge_gets_the_profile_when_there_is_one(conn, user, judge):
    give_profile(conn, user.user_id)
    run(user.user_id)
    assert '"focus_length": 50' in judge.calls[0]["prompt"]


@pytest.mark.xfail(strict=True, raises=Missing, reason=(
    "Known bug: step 5 calls profile_data.modify, which raises Missing when "
    "the user has no profile, so the job stops before the evaluation is saved."
))
def test_a_user_without_a_profile_is_still_evaluated(conn, user, judge):
    run(user.user_id)
    assert "No profile recorded." in judge.calls[0]["prompt"]
    assert len(stored(conn)) == 1


def test_invalid_judge_output_stores_nothing(conn, user, judge):
    judge.response = None
    with pytest.raises(RuntimeError):
        run(user.user_id)
    assert stored(conn) == []


def test_unknown_user(judge):
    with pytest.raises(Missing):
        run(999)
    assert judge.calls == []
