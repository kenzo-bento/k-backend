import logging

import data.profile as profile_data
from data import get_db
from error import Missing, PlanningFailed
from schemas.characterized_request import CharacterizedRequest
from schemas.review import ReviewResult
from schemas.schedule import ScheduleProposal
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


async def generate_schedule(
    *,
    user_id: int,
    user_prompt: str,
    timezone: str | None = None,
    validate_proposal,
    on_status=None,
) -> ScheduleProposal:
    """
    Run characterizer -> scheduler(s) -> reviewer.

    The characterizer's ``recurring`` field decides which schedulers run:
    the task scheduler, the recurring scheduler, or both in parallel.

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

    for attempt in range(1, MAX_ATTEMPTS + 1):
        # 1. Characterize the request. Feedback from a failed attempt is
        #    fed back here too, so a misreading is corrected rather than
        #    merely worked around.

        if on_status:
            await on_status("characterizing")

        characterized = await run_characterizer(tz_name = tz_name, feedback = feedback, user_id = user_id, user_prompt = user_prompt)
        if not isinstance(characterized, CharacterizedRequest):
            feedback = [
                *feedback,
                f"Attempt {attempt}: the characterizer did not return a valid "
                "CharacterizedRequest. Return structured output matching the "
                "schema.",
            ]
            continue

        if on_status:
            await on_status("scheduling")
        # 2. Ask the scheduler(s) to propose changes, using the stored
        #    profile. characterized.recurring picks the task scheduler, the
        #    recurring scheduler, or both in parallel; see
        #    workflows.scheduling_workflow.
        proposal = await run_scheduler(user_id, characterized, profile, feedback, tz_name,
                                       attempt=attempt, previous=previous)

        if not isinstance(proposal, ScheduleProposal):
            feedback = [
                *feedback,
                f"Attempt {attempt}: a scheduler did not return a valid "
                "proposal. Return structured output matching the schema: a "
                "TaskProposal from the task scheduler, a RecurringProposal "
                "from the recurring scheduler.",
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
            unmatched = [*proposal.unmatched_task_refs, *proposal.unmatched_series_refs]
            feedback = [
                *feedback,
                f"Attempt {attempt} changed nothing, but the request asks for changes:",
                *(named or [f"{len(characterized.new_tasks)} new task(s), "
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
                user_id, characterized, profile, feedback, tz_name, proposal, validation.displaced,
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
            review = await run_reviewer(user_prompt, profile, proposal, feedback, user_id, tz_name)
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
