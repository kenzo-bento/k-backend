from agents.characterizer import characterizer_agent
from helper.time import describe_now
from workflows.schedule_digest import inventory


def _feedback_section(feedback) -> str:
    if not feedback:
        return "None. This is the first attempt."
    return "\n".join(f"- {line}" for line in feedback)


async def run_characterizer(user_id, tz_name, feedback, user_prompt):
    """Read ``user_prompt`` as a CharacterizedRequest.

    On a retry, ``feedback`` holds why earlier attempts were rejected; it is
    in the prompt so a misreading is corrected, not repeated.
    """
    listed, _ = inventory(user_id, tz_name)
    characterizer_result = await characterizer_agent.ainvoke(
        {
            "messages": [
                {
                    "role": "user",
                    "content": f"""
    Now: {describe_now(tz_name)}. Resolve relative dates ("tomorrow",
    "Friday", "next week") against this.

    User's request:
    {user_prompt}

    What the user has now (match references in the request to these):
    {listed}

    Feedback from earlier attempts at this request:
    {_feedback_section(feedback)}

    Interpret the request as a CharacterizedRequest. Fill targets with
    every item the request acts on, by its id above; whether something is a
    one-off task or a weekly series is decided by this list, not by the
    wording. Put lasting rules for all future plans in remember.

    If the feedback shows an earlier reading of the request was wrong,
    correct that reading. Do not invent tasks, deadlines, or constraints,
    and do not resolve material ambiguities silently.
    """,
                }
            ]
        },
        context={"user_id": str(user_id), "timezone": tz_name},
    )

    return characterizer_result.get("structured_response")
