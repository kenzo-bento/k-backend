from helper.json import to_json
from agents.scheduler import scheduler_agent

async def run_scheduler(user_id, characterized, profile_summary, feedback, tz_name):
    scheduler_prompt = f"""
    User's characterized request:
    {to_json(characterized)}

    Current behavioral profile findings:
    {profile_summary}

    Feedback from previous review attempts:
    {feedback or "None. This is the initial attempt."}

    Propose the required schedule changes.

    Return a ScheduleProposal containing:
    - tasks: new TaskCreate objects
    - updates: InternalTaskUpdate objects for existing tasks.
    Every update must include the target task's `id`; never invent ids.

    Use your tools to inspect task history, availability,
    validate constraints, and score the proposal.

    Do not modify the database. Return only the proposal
    and do not invent task IDs.
    """

    scheduler_result = await scheduler_agent.ainvoke(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": scheduler_prompt,
                        }
                    ]
                },
                context={"user_id": str(user_id), "timezone": tz_name},
            )

    proposal = scheduler_result.get("structured_response")

    return proposal