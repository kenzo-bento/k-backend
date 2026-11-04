"""workflows.feedback_loop.generate_schedule with every agent stubbed."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import workflows.feedback_loop as loop
from model.task import TaskCreate
from schemas.characterized_request import CharacterizedRequest
from schemas.review import ReviewResult
from schemas.schedule import ScheduleProposal
from error import PlanningFailed
from validation.schedule import Displaced, ValidationResult


def proposal(name: str) -> ScheduleProposal:
    start = datetime.now(timezone.utc) + timedelta(days=1)
    return ScheduleProposal(tasks=[TaskCreate(
        name=name, start_time=start, end_time=start + timedelta(hours=1),
        priority=3, fixed=False, category="work",
    )])


CHARACTERIZED = CharacterizedRequest(original_prompt="p", intent="add", recurring="no",
                                     requires_clarification=False)
APPROVED = ReviewResult(approved=True, overall_assessment="ok")
REJECTED = ReviewResult(approved=False, quality_issues=["too packed"],
                        recommendations=["spread it out"], overall_assessment="no")


@pytest.fixture
def agents(monkeypatch):
    """Scripted agents. Each list is consumed one item per attempt."""
    script = {
        "characterizer": [CHARACTERIZED] * loop.MAX_ATTEMPTS,
        "scheduler": [proposal(f"attempt {i}") for i in range(1, loop.MAX_ATTEMPTS + 1)],
        "reviewer": [APPROVED] * loop.MAX_ATTEMPTS,
        "validation": [ValidationResult(valid=True)] * loop.MAX_ATTEMPTS,
    }
    seen = {"scheduler_feedback": [], "characterizer_calls": 0, "reviewer_calls": 0,
            "scheduler_profiles": [], "reviewer_profiles": [], "scheduler_calls": []}

    async def characterizer(**kwargs):
        seen["characterizer_calls"] += 1
        return script["characterizer"].pop(0)

    async def scheduler(user_id, characterized, profile, feedback, tz, **kwargs):
        seen["scheduler_calls"].append(kwargs)
        seen["scheduler_feedback"].append(list(feedback))
        seen["scheduler_profiles"].append(profile)
        return script["scheduler"].pop(0)

    async def reviewer(prompt, profile, proposal, feedback, user_id, tz):
        seen["reviewer_calls"] += 1
        seen["reviewer_profiles"].append(profile)
        return script["reviewer"].pop(0)

    async def validate(**kwargs):
        return script["validation"].pop(0)

    monkeypatch.setattr(loop, "run_characterizer", characterizer)
    monkeypatch.setattr(loop, "run_scheduler", scheduler)
    monkeypatch.setattr(loop, "run_reviewer", reviewer)
    script["validate"] = validate
    return script, seen


def generate(script, on_status=None):
    return asyncio.run(loop.generate_schedule(
        user_id=1, user_prompt="plan", timezone="UTC", validate_proposal=script["validate"],
        on_status=on_status,
    ))


def recorder():
    stages = []

    async def on_status(stage):
        stages.append(stage)

    return stages, on_status


def test_reports_each_stage_as_it_starts(agents):
    script, _ = agents
    stages, on_status = recorder()
    generate(script, on_status)
    assert stages == ["characterizing", "scheduling", "reviewing"]


def test_a_rejected_attempt_reports_its_stages_again(agents):
    script, _ = agents
    script["reviewer"] = [REJECTED, APPROVED, APPROVED]
    stages, on_status = recorder()
    generate(script, on_status)
    assert stages == ["characterizing", "scheduling", "reviewing"] * 2


def names(result):
    return [t.name for t in result.tasks]


def test_returns_the_first_approved_proposal(agents):
    script, seen = agents
    assert names(generate(script)) == ["attempt 1"]
    assert seen["reviewer_calls"] == 1


def test_stored_profile_reaches_the_scheduler_and_reviewer_on_every_attempt(agents, conn):
    import json
    from datetime import time

    import data.profile as profile_data
    from model.profile import ProfileCreate

    with conn:
        profile_data.create(ProfileCreate(wake_time=time(6, 30), sleep_time=time(22), focus_time="evenings",
                                          focus_length=45), conn, 1)
    script, seen = agents
    script["reviewer"] = [REJECTED, APPROVED, APPROVED]

    generate(script)

    assert len(seen["scheduler_profiles"]) == 2
    for profile in seen["scheduler_profiles"] + seen["reviewer_profiles"]:
        stored = json.loads(profile)
        assert (stored["focus_time"], stored["focus_length"], stored["wake_time"]) == ("evenings", 45, "06:30:00")


def test_missing_profile_is_reported_not_raised(agents):
    script, seen = agents
    generate(script)
    assert seen["scheduler_profiles"] == ["No profile recorded."]
    assert seen["reviewer_profiles"] == ["No profile recorded."]


def test_reviewer_rejection_retries_with_its_feedback(agents):
    script, seen = agents
    script["reviewer"] = [REJECTED, APPROVED, APPROVED]

    assert names(generate(script)) == ["attempt 2"]
    assert "too packed" in seen["scheduler_feedback"][1]
    assert "spread it out" in seen["scheduler_feedback"][1]


def test_approval_with_hard_violations_is_not_accepted(agents):
    script, _ = agents
    script["reviewer"] = [
        ReviewResult(approved=True, hard_constraint_violations=["overlap"], overall_assessment="?"),
        APPROVED, APPROVED,
    ]
    assert names(generate(script)) == ["attempt 2"]


def test_validation_failure_skips_review_and_feeds_back_issues(agents):
    script, seen = agents
    script["validation"] = [ValidationResult(valid=False, issues=["new task[0] overlaps task 3"]),
                            ValidationResult(valid=True), ValidationResult(valid=True)]

    assert names(generate(script)) == ["attempt 2"]
    assert seen["reviewer_calls"] == 1
    assert "new task[0] overlaps task 3" in seen["scheduler_feedback"][1]


def test_unparseable_characterization_is_retried(agents):
    script, seen = agents
    script["characterizer"] = [None, CHARACTERIZED, CHARACTERIZED]
    assert names(generate(script)) == ["attempt 1"]
    assert seen["characterizer_calls"] == 2


def test_no_usable_proposal_raises(agents):
    script, _ = agents
    script["scheduler"] = [None] * loop.MAX_ATTEMPTS
    with pytest.raises(RuntimeError):
        generate(script)


def test_falls_back_to_the_latest_proposal_when_none_is_approved(agents):
    script, _ = agents
    script["reviewer"] = [REJECTED] * loop.MAX_ATTEMPTS
    assert names(generate(script)) == ["attempt 3"]


def test_never_returns_a_proposal_that_failed_validation(agents):
    script, _ = agents
    script["validation"] = [ValidationResult(valid=False, issues=["overlap"])] * loop.MAX_ATTEMPTS
    with pytest.raises(PlanningFailed):
        generate(script)


def test_prefers_an_earlier_valid_proposal_over_a_later_invalid_one(agents):
    script, _ = agents
    script["reviewer"] = [REJECTED] * loop.MAX_ATTEMPTS
    script["validation"] = [ValidationResult(valid=True),
                            ValidationResult(valid=False, issues=["overlap"]),
                            ValidationResult(valid=False, issues=["overlap"])]
    assert names(generate(script)) == ["attempt 1"]


def test_failure_names_the_conflicts_in_the_users_words(agents):
    script, _ = agents
    conflicts = ["Lab overlaps BIO 201 on Tue Nov 10", "Lab overlaps BIO 201 on Tue Nov 17",
                 "Lab overlaps BIO 201 on Tue Nov 24", "Lab overlaps BIO 201 on Tue Dec 1"]
    script["validation"] = [ValidationResult(valid=False, issues=["x"], conflicts=conflicts)] * loop.MAX_ATTEMPTS

    with pytest.raises(PlanningFailed) as failure:
        generate(script)

    message = str(failure.value)
    assert "Lab overlaps BIO 201 on Tue Nov 10" in message
    assert "Tue Dec 1" not in message and "(and 1 more)" in message


def test_an_unapproved_empty_proposal_is_not_a_silent_success(agents):
    # A scheduler that gives up returns an empty proposal; it passes
    # validation but must not be written as if nothing needed doing.
    script, _ = agents
    script["scheduler"] = [ScheduleProposal()] * loop.MAX_ATTEMPTS
    script["reviewer"] = [REJECTED] * loop.MAX_ATTEMPTS
    with pytest.raises(PlanningFailed):
        generate(script)


def test_an_approved_empty_proposal_is_returned(agents):
    script, _ = agents
    script["scheduler"] = [ScheduleProposal()] * loop.MAX_ATTEMPTS
    assert generate(script).is_empty()


DISPLACED = Displaced(kind="task", task_id=42, name="Lab report", blocked_by="Lab",
                      start=datetime(2027, 1, 5, 14, tzinfo=timezone.utc),
                      end=datetime(2027, 1, 5, 15, tzinfo=timezone.utc))


def test_displaced_items_are_moved_and_the_repaired_proposal_rechecked(agents, monkeypatch):
    script, seen = agents
    repaired = proposal("repaired")
    calls = []

    async def repair(user_id, characterized, profile, feedback, tz, original, displaced, **kwargs):
        calls.append((names(original), displaced))
        return repaired

    monkeypatch.setattr(loop, "repair_displacements", repair)
    script["validation"] = [ValidationResult(valid=False, issues=["x"], displaced=[DISPLACED]),
                            ValidationResult(valid=True)]

    assert names(generate(script)) == ["repaired"]
    assert calls == [(["attempt 1"], [DISPLACED])]
    assert seen["reviewer_calls"] == 1


def test_a_failed_repair_counts_as_a_failed_attempt(agents, monkeypatch):
    script, seen = agents

    async def repair(*args, **kwargs):
        return None

    monkeypatch.setattr(loop, "repair_displacements", repair)
    script["validation"] = [ValidationResult(valid=False, issues=["task 42 in the way"], displaced=[DISPLACED]),
                            ValidationResult(valid=True), ValidationResult(valid=True)]

    assert names(generate(script)) == ["attempt 2"]
    assert "task 42 in the way" in seen["scheduler_feedback"][1]


def test_no_repair_without_displaced_items(agents, monkeypatch):
    script, _ = agents

    async def repair(*args, **kwargs):
        raise AssertionError("repair should not run")

    monkeypatch.setattr(loop, "repair_displacements", repair)
    script["validation"] = [ValidationResult(valid=False, issues=["fixed overlaps fixed"]),
                            ValidationResult(valid=True), ValidationResult(valid=True)]
    assert names(generate(script)) == ["attempt 2"]


def test_an_identical_proposal_is_not_reviewed_twice(agents):
    script, seen = agents
    same = proposal("same")
    script["scheduler"] = [same, same.model_copy(deep=True), proposal("different")]
    script["reviewer"] = [REJECTED, APPROVED]

    assert names(generate(script)) == ["different"]
    assert seen["reviewer_calls"] == 2


def test_attempts_are_numbered_and_a_retry_revises_the_previous_proposal(agents):
    script, seen = agents
    script["reviewer"] = [REJECTED, APPROVED]

    generate(script)

    first, second = seen["scheduler_calls"]
    assert (first["attempt"], first["previous"]) == (1, None)
    assert second["attempt"] == 2
    assert [t.name for t in second["previous"].tasks] == ["attempt 1"]


# --- a request that names changes but gets none ---------------------------------

from schemas.characterized_request import RequestTarget

TARGETED = CharacterizedRequest(original_prompt="p", intent="cancel", recurring="yes", requires_clarification=False,
                                targets=[RequestTarget(kind="task", id=41, quote="work out on Wednesday")])


def test_changing_nothing_when_changes_were_asked_for_is_retried(agents):
    script, seen = agents
    script["characterizer"] = [TARGETED] * loop.MAX_ATTEMPTS
    script["scheduler"] = [ScheduleProposal(), proposal("cancelled it")]

    assert names(generate(script)) == ["cancelled it"]
    assert any("changed nothing" in line for line in seen["scheduler_feedback"][1])
    assert any('task 41: "work out on Wednesday"' in line for line in seen["scheduler_feedback"][1])


def test_never_changing_anything_tells_the_user_what_it_could_not_find(agents):
    script, _ = agents
    script["characterizer"] = [TARGETED] * loop.MAX_ATTEMPTS
    script["scheduler"] = [ScheduleProposal()] * loop.MAX_ATTEMPTS

    with pytest.raises(PlanningFailed) as failure:
        generate(script)
    assert "couldn't find what to change for “work out on Wednesday”" in str(failure.value)


def test_lasting_rules_ride_along_to_the_writer(agents):
    script, _ = agents
    remembering = CHARACTERIZED.model_copy(update={"remember": ["No workouts on Wednesdays."]})
    script["characterizer"] = [remembering] * loop.MAX_ATTEMPTS
    script["scheduler"] = [ScheduleProposal()] * loop.MAX_ATTEMPTS

    result = generate(script)
    assert result.remember == ["No workouts on Wednesdays."] and result.changes_nothing()
