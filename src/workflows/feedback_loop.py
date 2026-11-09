import logging

import data.profile as profile_data
from data import get_db
from error import Answered, ClarificationNeeded, Missing, PlanningFailed
from schemas.characterized_request import Clarification, ClarificationOption, CharacterizedRequest
from schemas.review import ReviewResult
from schemas.schedule import ScheduleProposal
from workflows.answering_workflow import run_answerer
from workflows.characterizing_workflow import run_characterizer
from workflows.reviewing_workflow import run_reviewer
from workflows.scheduling_workflow import asks_for_changes, repair_displacements, run_scheduler
from helper.json import to_json


logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3

# How many overlaps to name when telling the user why planning failed.
SHOWN_CONFLICTS = 3


def _failure_message(conflicts: list[str]) -> str:
    """Why no plan could be made, in the user's words."""
    if conflicts:
        shown = "; ".join(conflicts[:SHOWN_CONFLICTS])
        more = len(conflicts) - SHOWN_CONFLICTS
        tail = f" (and {more} more)" if more > 0 else ""
        return (f"K. couldn't fit that into your schedule: {shown}{tail}. "
                "Try another time, or tell K. which one should move.")
    return "K. couldn't make a plan that fits your schedule. Try rephrasing or giving a time."


# --- asking the user, rarely -------------------------------------------------------

# The kinds of question K. actually asks; anything else is planned with the
# characterizer's best assumption.
ASKED_KINDS = {"missing_time", "which_item", "series_or_once"}



def should_ask(characterized: CharacterizedRequest, *, attempt: int, allow: bool, is_answer: bool) -> Clarification | None:
    """The question to ask the user, or None to plan without asking.

    Only on the first attempt, only when the client can show a question
    (``allow``), never about an answer to an earlier question, and only for
    the kinds in ``ASKED_KINDS``: the prompt asks the characterizer to be
    sparing, and this keeps an eager one from asking about everything. A
    missing time is answered by typing it ("2pm", "all day"): no options.
    """
    question = characterized.clarification
    if question is None or not question.question.strip():
        return None
    if attempt != 1 or not allow or is_answer:
        logger.info("Clarification suppressed (attempt %s, allowed %s, answer %s): %s",
                    attempt, allow, is_answer, question.question)
        return None
    if question.kind not in ASKED_KINDS:
        logger.info("Clarification of kind %r not asked: %s", question.kind, question.question)
        return None
    if question.kind == "missing_time":
        question = question.model_copy(update={"options": [], "allow_free_text": True})
    else:
        question = question.model_copy(update={"options": question.options[:3]})
    return question


async def generate_schedule(
    *,
    user_id: int,
    user_prompt: str,
    timezone: str | None = None,
    validate_proposal,
    on_status=None,
    on_understood=None,
    allow_clarification: bool = False,
    follow_up=None,
    channel: str = "text",
) -> ScheduleProposal:
    """
    Run characterizer -> scheduler(s) -> reviewer.

    The request's targets (or, without targets, the characterizer's
    ``schedulers`` guess) decide which schedulers run: any of the task,
    recurring and all-day schedulers, in parallel.

    Every attempt re-runs the characterizer with the accumulated feedback,
    so a rejected proposal is reinterpreted from scratch instead of being
    patched. The user's stored profile is read once and given to the
    scheduler and the reviewer on every attempt. A proposal is returned as
    soon as the reviewer approves it.

    When a proposal puts a fixed item over flexible ones, the validator
    lists them as displaced, and they are moved out of the way
    (``repair_displacements``) before the attempt is judged.

    If no attempt is approved, the most recent proposal that passed
    validation and changes something is returned. A proposal that failed
    validation is never returned: it would double-book the user or move
    something fixed. With no such proposal, ``PlanningFailed`` says why, in
    the user's words.

    ``timezone`` is the user's zone. Every agent is told it and every
    agent call carries it in its context, so the tools plan in the user's
    own hours rather than in UTC.

    After the first characterization, ``on_understood(summary)`` is told
    what K. understood. If the request can't be planned faithfully without
    the user's answer (``should_ask``), ``ClarificationNeeded`` is raised
    before any scheduler runs, and nothing is saved. ``follow_up`` is the
    user's answer to such a question; K. never asks about an answer.

    For a spoken request (``channel="voice"``), a question about the
    schedule is answered and the end of a conversation acknowledged, by
    raising ``Answered``: nothing is planned. Typed requests always plan.
    """

    tz_name = timezone or "UTC"
    feedback: list[str] = []
    # The latest proposal that passed validation and changes something:
    # the fallback if no attempt is approved.
    fallback: ScheduleProposal | None = None
    # The overlaps that sank the latest attempt, for the failure message.
    conflicts: list[str] = []
    parsed_any = False
    # What the request referred to, when the latest attempt changed nothing.
    unchanged: list[str] = []
    # The last proposal an attempt produced: a retry revises it.
    previous: ScheduleProposal | None = None
    # Verdicts by proposal: an attempt that comes back with exactly the
    # same proposal gets the same review without asking again.
    reviews: dict[str, ReviewResult] = {}

    # The stored profile does not change between attempts, so it is read
    # once, on a short-lived connection that is closed before any agent runs.
    conn = get_db()
    try:
        profile = to_json(profile_data.get(conn, user_id))
    except Missing:
        profile = "No profile recorded."
    finally:
        conn.close()

    import service.memory as memory_service
    import service.recent_prompts as recent_prompts

    # What the user asked in the last few minutes, for the characterizer
    # only: read once, since it doesn't change between attempts.
    recent = recent_prompts.context(user_id)

    for attempt in range(1, MAX_ATTEMPTS + 1):
        # 1. Characterize the request. Feedback from a failed attempt is
        #    fed back here too, so a misreading is corrected rather than
        #    merely worked around.

        if on_status:
            await on_status("characterizing")

        characterized = await run_characterizer(tz_name = tz_name, feedback = feedback, user_id = user_id,
                                                user_prompt = user_prompt, follow_up = follow_up,
                                                channel = channel, recent = recent)
        if not isinstance(characterized, CharacterizedRequest):
            feedback = [
                *feedback,
                f"Attempt {attempt}: the characterizer did not return a valid "
                "CharacterizedRequest. Return structured output matching the "
                "schema.",
            ]
            continue

        # 1a. Spoken: a question is answered, "that's all" ends it.
        if channel == "voice" and attempt == 1 and characterized.request_type == "dismiss":
            raise Answered("Okay. Talk soon.", kind="dismiss")
        if channel == "voice" and attempt == 1 and characterized.request_type == "question":
            if on_status:
                await on_status("answering")
            raise Answered(await run_answerer(user_id, tz_name, characterized, user_prompt))

        # 1b. Ask the user, if the request can't be planned without them.
        question = should_ask(characterized, attempt=attempt, allow=allow_clarification,
                              is_answer=follow_up is not None)
        if question is not None:
            logger.info("Asking user %s: %s (%s)", user_id, question.question, question.kind)
            raise ClarificationNeeded(question, follow_up.original_prompt if follow_up else user_prompt)

        if attempt == 1 and on_understood and characterized.summary.strip():
            await on_understood(characterized.summary.strip())

        if on_status:
            await on_status("scheduling")

        # 1c. What K. has learned from the user's feedback that applies to
        #     this request (service.memory.planning_context): chosen by the
        #     request's activities and categories, usually with one query and
        #     no embedding call. Added to the profile the schedulers and the
        #     reviewer read; search_memories leaves these out. Never fails
        #     planning.
        memories, shown = await memory_service.planning_context(user_id, characterized)
        memory_service.SHOWN_MEMORIES.set(shown)
        attempt_profile = profile + memories

        # 2. Ask the scheduler(s) to propose changes, using the stored
        #    profile. The request's targets pick the task, recurring and
        #    all-day schedulers that run, in parallel; see
        #    workflows.scheduling_workflow.
        proposal = await run_scheduler(user_id, characterized, attempt_profile, feedback, tz_name,
                                       attempt=attempt, previous=previous)

        if not isinstance(proposal, ScheduleProposal):
            feedback = [
                *feedback,
                f"Attempt {attempt}: a scheduler did not return a valid "
                "proposal. Return structured output matching the schema: a "
                "TaskProposal from the task scheduler, a RecurringProposal "
                "from the recurring scheduler, an AllDayProposal from the "
                "all-day scheduler.",
            ]
            continue

        parsed_any = True
        # The request's lasting rules go to the writer with the proposal.
        if characterized.remember:
            proposal = proposal.model_copy(update={"remember": list(characterized.remember)})
        previous = proposal

        # 2a. A request that names things to change, answered with no
        #     change at all, was misread or misrouted: say so and retry
        #     rather than let "nothing needed to change" through.
        if asks_for_changes(characterized) and proposal.changes_nothing():
            named = [f'{t.kind} {t.id if t.id is not None else "(unmatched)"}: "{t.quote}"'
                     for t in characterized.targets]
            unmatched = [str(ref) for ref in (*proposal.unmatched_task_refs, *proposal.unmatched_series_refs,
                                              *proposal.unmatched_all_day_refs)]
            feedback = [
                *feedback,
                f"Attempt {attempt} changed nothing, but the request asks for changes:",
                *(named or [f"{len(characterized.new_tasks)} new task(s), "
                            f"{len(characterized.new_all_day_tasks)} new all-day item(s), "
                            f"{len(characterized.task_updates)} update(s)"]),
                *(["Schedulers could not match: " + "; ".join(unmatched)] if unmatched else []),
                "Match each part of the request to the right item in the user's schedule and change it.",
            ]
            conflicts = []
            unchanged = [t.quote for t in characterized.targets] or [user_prompt]
            continue

        unchanged = []

        # 3. Independently validate before requesting review.
        # This validator must be deterministic Python, not an LLM.
        async def validate(candidate: ScheduleProposal):
            return await validate_proposal(
                user_id=user_id,
                timezone=tz_name,
                proposal=candidate,
                # Lets the validator check that a change to a fixed
                # occurrence quotes what the user actually asked.
                user_prompt=user_prompt,
            )

        validation = await validate(proposal)

        # 3a. A fixed item over flexible ones: move those out of the way,
        #     then judge the proposal with the moves included.
        if not validation.valid and validation.displaced:
            repaired = await repair_displacements(
                user_id, characterized, attempt_profile, feedback, tz_name, proposal, validation.displaced,
                attempt=attempt,
            )
            if isinstance(repaired, ScheduleProposal):
                proposal = repaired
                previous = proposal
                validation = await validate(proposal)

        if not validation.valid:
            conflicts = validation.conflicts
            feedback = [
                *feedback,
                f"Attempt {attempt} failed hard-constraint validation:",
                *validation.issues,
            ]
            continue

        conflicts = []
        if not proposal.is_empty():
            fallback = proposal

        if on_status:
            await on_status("reviewing")
        # 4. Ask the reviewer to assess the proposed changes, unless this
        #    exact proposal was already reviewed.
        key = proposal.model_dump_json()
        review = reviews.get(key)
        if review is None:
            review = await run_reviewer(user_prompt, attempt_profile, proposal, feedback, user_id, tz_name)
            if isinstance(review, ReviewResult):
                reviews[key] = review

        if not isinstance(review, ReviewResult):
            feedback = [
                *feedback,
                f"Attempt {attempt}: the reviewer did not return a valid "
                "ReviewResult. Return structured output matching the schema.",
            ]
            continue

        # 5. Accept only when review and hard constraints pass.
        if (
            review.approved
            and not review.hard_constraint_violations
        ):
            return proposal

        # 6. Feed specific feedback to ALL agents on the next iteration,
        #    characterization included.
        feedback = [
            *feedback,
            f"Attempt {attempt} was rejected.",
            *review.hard_constraint_violations,
            *review.quality_issues,
            *review.recommendations,
        ]

    # No attempt was approved. Fall back to the latest proposal that is
    # safe to write; never one that failed validation, and never an empty
    # one the reviewer didn't approve, which would quietly do nothing.
    if fallback is not None:
        return fallback

    if not parsed_any:
        logger.warning("No agent produced a usable proposal after %s attempts", MAX_ATTEMPTS)
        raise PlanningFailed("K. couldn't work out a plan for that. Try rephrasing it.")
    if unchanged:
        quoted = "; ".join(f"“{quote}”" for quote in unchanged[:SHOWN_CONFLICTS])
        raise PlanningFailed(
            f"K. couldn't find what to change for {quoted}. "
            "Try naming the task and the day, like “move Wednesday's gym session”."
        )
    raise PlanningFailed(_failure_message(conflicts))
