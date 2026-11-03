import data.profile as profile_data
from data import get_db
from error import Missing
from schemas.characterized_request import CharacterizedRequest
from schemas.review import ReviewResult
from schemas.schedule import ScheduleProposal
from workflows.characterizing_workflow import run_characterizer
from workflows.reviewing_workflow import run_reviewer
from workflows.scheduling_workflow import run_scheduler
from helper.json import to_json


MAX_ATTEMPTS = 3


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
    soon as the reviewer approves it; if no attempt is approved, the most
    recent proposal is returned anyway.

    ``timezone`` is the user's zone. Every agent is told it and every
    agent call carries it in its context, so the tools plan in the user's
    own hours rather than in UTC.
    """

    tz_name = timezone or "UTC"
    feedback: list[str] = []
    latest: ScheduleProposal | None = None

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
        proposal = await run_scheduler(user_id, characterized, profile, feedback, tz_name)

        if not isinstance(proposal, ScheduleProposal):
            feedback = [
                *feedback,
                f"Attempt {attempt}: a scheduler did not return a valid "
                "proposal. Return structured output matching the schema: a "
                "TaskProposal from the task scheduler, a RecurringProposal "
                "from the recurring scheduler.",
            ]
            continue

        # Keep every proposal that parsed: it is the fallback if no
        # attempt is ever approved.
        latest = proposal

        # 3. Independently validate before requesting review.
        # This validator must be deterministic Python, not an LLM.
        validation = await validate_proposal(
            user_id=user_id,
            timezone=tz_name,
            proposal=proposal,
            # Lets the validator check that a change to a fixed occurrence
            # quotes what the user actually asked.
            user_prompt=user_prompt,
        )

        if not validation.valid:
            feedback = [
                *feedback,
                f"Attempt {attempt} failed hard-constraint validation:",
                *validation.issues,
            ]
            continue

        if on_status:
            await on_status("reviewing")
        # 4. Ask the reviewer to assess the proposed changes.
        review = await run_reviewer(user_prompt, profile, proposal, feedback, user_id, tz_name)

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

    # No attempt satisfied every check. Return the most recent proposal
    # rather than discarding the work.
    if latest is not None:
        return latest

    raise RuntimeError(
        f"No agent produced a usable proposal after "
        f"{MAX_ATTEMPTS} attempts."
    )
