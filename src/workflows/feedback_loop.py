from schemas.characterized_request import CharacterizedRequest
from schemas.review import ReviewResult
from schemas.schedule import ScheduleProposal
from workflows.profiling_workflow import run_profiler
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
) -> ScheduleProposal:
    """
    Run characterizer -> profiler -> scheduler -> reviewer.

    Every attempt re-runs the characterizer and the profiler with the
    accumulated feedback, so a rejected proposal is reinterpreted from
    scratch instead of being patched. A proposal is returned as soon as
    the reviewer approves it; if no attempt is approved, the most recent
    proposal is returned anyway.

    ``timezone`` is the user's zone. Every agent is told it and every
    agent call carries it in its context, so the tools plan in the user's
    own hours rather than in UTC.
    """

    tz_name = timezone or "UTC"
    feedback: list[str] = []
    latest: ScheduleProposal | None = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        # 1. Characterize the request. Feedback from a failed attempt is
        #    fed back here too, so a misreading is corrected rather than
        #    merely worked around.

        characterized = await run_characterizer(tz_name = tz_name, feedback = feedback, user_id = user_id, user_prompt = user_prompt)
        if not isinstance(characterized, CharacterizedRequest):
            feedback = [
                *feedback,
                f"Attempt {attempt}: the characterizer did not return a valid "
                "CharacterizedRequest. Return structured output matching the "
                "schema.",
            ]
            continue

        # 2. Profile the user on every attempt.
        profile_summary = await run_profiler(
            user_id=user_id,
            user_prompt=user_prompt,
            timezone=tz_name,
            feedback=feedback or None,
        )

        # 3. Ask the scheduler to propose changes.
        proposal = await run_scheduler(user_id, characterized, profile_summary, feedback, tz_name)

        if not isinstance(proposal, ScheduleProposal):
            feedback = [
                *feedback,
                f"Attempt {attempt}: the scheduler did not return a valid "
                "ScheduleProposal. Return structured output matching the "
                "schema: tasks as TaskCreate and updates as "
                "InternalTaskUpdate.",
            ]
            continue

        # Keep every proposal that parsed: it is the fallback if no
        # attempt is ever approved.
        latest = proposal

        # 4. Independently validate before requesting review.
        # This validator must be deterministic Python, not an LLM.
        validation = await validate_proposal(
            user_id=user_id,
            timezone=tz_name,
            proposal=proposal,
        )

        if not validation.valid:
            feedback = [
                *feedback,
                f"Attempt {attempt} failed hard-constraint validation:",
                *validation.issues,
            ]
            continue

        # 5. Ask the reviewer to assess the proposed changes.
        review = await run_reviewer(user_prompt, profile_summary, proposal, feedback, user_id, tz_name)
        
        if not isinstance(review, ReviewResult):
            feedback = [
                *feedback,
                f"Attempt {attempt}: the reviewer did not return a valid "
                "ReviewResult. Return structured output matching the schema.",
            ]
            continue

        # 6. Accept only when review and hard constraints pass.
        if (
            review.approved
            and not review.hard_constraint_violations
        ):
            return proposal

        # 7. Feed specific feedback to ALL agents on the next iteration,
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
