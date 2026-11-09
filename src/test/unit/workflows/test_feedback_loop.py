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


CHARACTERIZED = CharacterizedRequest(original_prompt="p", intent="add", schedulers=["task"],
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

TARGETED = CharacterizedRequest(original_prompt="p", intent="cancel", schedulers=["recurring"], requires_clarification=False,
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


# --- asking the user -----------------------------------------------------------------

from error import ClarificationNeeded
from model.prompt import FollowUp
from schemas.characterized_request import Clarification, ClarificationOption


def asking(kind="missing_time", **fields):
    question = Clarification(kind=kind, question="What time is your meeting on Thursday?",
                             options=[ClarificationOption(label=f"Option {i}", answer=f"Answer {i}") for i in range(3)])
    return CHARACTERIZED.model_copy(update={"clarification": question, "summary": "Adding a meeting.", **fields})


def ask(script, allow=True, follow_up=None, on_understood=None):
    return asyncio.run(loop.generate_schedule(
        user_id=1, user_prompt="I have a meeting on Thursday", timezone="UTC",
        validate_proposal=script["validate"], allow_clarification=allow, follow_up=follow_up,
        on_understood=on_understood,
    ))


def test_a_missing_time_is_asked_before_any_scheduler_runs(agents):
    script, seen = agents
    script["characterizer"] = [asking()]

    with pytest.raises(ClarificationNeeded) as raised:
        ask(script)

    assert seen["scheduler_calls"] == []
    question = raised.value.clarification
    assert raised.value.original_prompt == "I have a meeting on Thursday"
    # A missing time is typed in: the characterizer's options are dropped.
    assert question.options == []
    assert question.allow_free_text


def test_which_item_keeps_the_characterizers_options(agents):
    script, _ = agents
    script["characterizer"] = [asking("which_item")]
    with pytest.raises(ClarificationNeeded) as raised:
        ask(script)
    assert [o.label for o in raised.value.clarification.options] == ["Option 0", "Option 1", "Option 2"]


@pytest.mark.parametrize("case", ["not allowed", "answer", "other kind"])
def test_no_question_when_the_client_cant_show_one_for_an_answer_or_an_unasked_kind(agents, case):
    script, seen = agents
    script["characterizer"] = [asking("other" if case == "other kind" else "missing_time")] * loop.MAX_ATTEMPTS
    follow_up = FollowUp(original_prompt="meeting Thursday", question="What time?", answer="2pm") \
        if case == "answer" else None

    result = ask(script, allow=case != "not allowed", follow_up=follow_up)

    assert names(result) == ["attempt 1"]
    assert len(seen["scheduler_calls"]) == 1


def test_a_retry_never_asks(agents):
    script, _ = agents
    script["characterizer"] = [CHARACTERIZED, asking(), asking()]
    script["reviewer"] = [REJECTED, APPROVED, APPROVED]
    assert names(ask(script)) == ["attempt 2"]


def test_understood_is_reported_once_after_the_first_characterization(agents):
    script, _ = agents
    script["characterizer"] = [CHARACTERIZED.model_copy(update={"summary": "Adding study time."})] * 3
    script["reviewer"] = [REJECTED, APPROVED, APPROVED]
    told = []

    async def on_understood(summary):
        told.append(summary)

    ask(script, on_understood=on_understood)
    assert told == ["Adding study time."]


def test_the_characterizer_gets_the_follow_up(agents, monkeypatch):
    script, _ = agents
    calls = []

    async def characterizer(**kwargs):
        calls.append(kwargs)
        return CHARACTERIZED

    monkeypatch.setattr(loop, "run_characterizer", characterizer)
    follow_up = FollowUp(original_prompt="meeting Thursday", question="What time?", answer="2pm")
    ask(script, follow_up=follow_up)
    assert calls[0]["follow_up"] == follow_up


def test_the_characterizer_prompt_reads_an_answer_with_its_question():
    from workflows.characterizing_workflow import _request_section
    text = _request_section("2pm", FollowUp(original_prompt="I have a meeting on Thursday",
                                            question="What time is your meeting?", answer="2pm"))
    assert "I have a meeting on Thursday" in text and "K. asked: What time is your meeting?" in text
    assert "The user answered: 2pm" in text and "set clarification to null" in text
    assert _request_section("plan my week", None).strip().endswith("plan my week")


# --- spoken requests (Siri) -----------------------------------------------------------

from error import Answered


def speak(script, channel="voice"):
    return asyncio.run(loop.generate_schedule(
        user_id=1, user_prompt="am I free friday afternoon", timezone="UTC",
        validate_proposal=script["validate"], allow_clarification=True, channel=channel,
    ))


def test_a_spoken_question_is_answered_without_planning(agents, monkeypatch):
    script, seen = agents
    script["characterizer"] = [CHARACTERIZED.model_copy(update={"request_type": "question"})]
    asked = []

    async def answerer(user_id, tz, characterized, question):
        asked.append(question)
        return "You're free Friday afternoon."
    monkeypatch.setattr(loop, "run_answerer", answerer)

    with pytest.raises(Answered) as raised:
        speak(script)

    assert (raised.value.kind, raised.value.speech) == ("answer", "You're free Friday afternoon.")
    assert asked == ["am I free friday afternoon"]
    assert seen["scheduler_calls"] == []


def test_thats_all_ends_a_spoken_conversation(agents):
    script, seen = agents
    script["characterizer"] = [CHARACTERIZED.model_copy(update={"request_type": "dismiss"})]
    with pytest.raises(Answered) as raised:
        speak(script)
    assert raised.value.kind == "dismiss"
    assert seen["scheduler_calls"] == []


@pytest.mark.parametrize("request_type", ["question", "dismiss"])
def test_typed_requests_always_plan(agents, request_type):
    script, seen = agents
    script["characterizer"] = [CHARACTERIZED.model_copy(update={"request_type": request_type})] * 3
    assert names(speak(script, channel="text")) == ["attempt 1"]


def test_the_question_range_picks_the_days(conn):
    from datetime import date
    from schemas.characterized_request import QuestionRange
    from workflows.answering_workflow import MAX_QUESTION_DAYS, question_days

    today = date(2027, 1, 4)
    none = CHARACTERIZED
    assert question_days(none, today) == [today + timedelta(days=i) for i in range(7)]
    friday = CHARACTERIZED.model_copy(update={"question_range": QuestionRange(
        start_date=date(2027, 1, 8), end_date=date(2027, 1, 8))})
    assert question_days(friday, today) == [date(2027, 1, 8)]
    huge = CHARACTERIZED.model_copy(update={"question_range": QuestionRange(
        start_date=date(2027, 1, 1), end_date=date(2027, 12, 31))})
    assert len(question_days(huge, today)) == MAX_QUESTION_DAYS


# --- what K. has learned reaches the planner ---------------------------------------------

def test_learned_memories_reach_the_schedulers_and_the_reviewer(agents, conn, user):
    import data.memory as memory_data
    from model.memory import MemoryScope

    with conn:
        memory_data.insert_memory(conn, user.user_id, memory_text="Prefers studying in the morning.",
                                  memory_type="explicit_preference", scope=MemoryScope(), confidence=0.9,
                                  expires_at=None)
    script, seen = agents

    asyncio.run(loop.generate_schedule(user_id=user.user_id, user_prompt="study chemistry", timezone="UTC",
                                       validate_proposal=script["validate"]))

    assert "Prefers studying in the morning." in seen["scheduler_profiles"][0]
    assert "Prefers studying in the morning." in seen["reviewer_profiles"][0]


def test_planning_goes_ahead_without_memories(agents, monkeypatch):
    import service.memory as memory_service

    async def broken(*args):
        return "", frozenset()
    monkeypatch.setattr(memory_service, "planning_context", broken)
    script, seen = agents
    assert names(generate(script)) == ["attempt 1"]
    assert "What K. has learned" not in seen["scheduler_profiles"][0]
