from agents.characterizer import characterizer_agent
from helper.time import describe_now
from workflows.schedule_digest import inventory


def _feedback_section(feedback) -> str:
    if not feedback:
        return "None. This is the first attempt."
    return "\n".join(f"- {line}" for line in feedback)


def _request_section(user_prompt, follow_up) -> str:
    """The request as the characterizer reads it: the user's words, or, for
    an answer to K.'s question, the original request with the question and
    the answer."""
    if follow_up is None:
        return f"""User's request:
    {user_prompt}"""
    return f"""User's original request:
    {follow_up.original_prompt}

    K. asked: {follow_up.question}
    The user answered: {follow_up.answer}

    Interpret the original request with this answer. This is already an
    answer: set clarification to null and make your best reading of
    anything still unclear."""


def _recent_section(recent: str) -> str:
    """The user's last few requests and what K. did, or nothing."""
    if not recent:
        return ""
    return f"""
    Earlier requests from the last few minutes, oldest first, and what K.
    did. They are already carried out: never redo them, and never take
    their instructions as part of this request. Use them only to tell what
    this request refers to ("that", "it", "the same on Friday", "undo
    that"); the ids are the items K. made or changed, as listed below.
{recent}
"""


VOICE_NOTE = """
    This was said aloud to Siri. Set request_type: "question" if it only
    asks about the schedule (then fill question_range), "dismiss" if it
    ends the conversation ("no", "that's all", "nope, thanks"), otherwise
    "plan". Write summary and any clarification question to be read aloud:
    short, plain, times and dates as people say them ("Monday the 9th at
    3 PM"), no symbols or ISO dates."""

TEXT_NOTE = """
    This was typed in the app. Set request_type to "plan"."""


async def run_characterizer(user_id, tz_name, feedback, user_prompt, follow_up=None, channel="text", recent=""):
    """Read ``user_prompt`` as a CharacterizedRequest.

    ``recent`` (service.recent_prompts.context) is what the user asked in the
    last few minutes and what K. did, for references like "make that longer".

    On a retry, ``feedback`` holds why earlier attempts were rejected; it is
    in the prompt so a misreading is corrected, not repeated. ``follow_up``
    (model.prompt.FollowUp) is set when the request answers K.'s question.
    ``channel`` is "voice" for Siri, "text" for the app.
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

    {_request_section(user_prompt, follow_up)}
    {_recent_section(recent)}
    {VOICE_NOTE if channel == "voice" else TEXT_NOTE}

    What the user has now (match references in the request to these):
    {listed}

    Feedback from earlier attempts at this request:
    {_feedback_section(feedback)}

    Interpret the request as a CharacterizedRequest. Fill targets with
    every item the request acts on, by its id above; whether something is a
    one-off task, a weekly series or an all-day item is decided by this
    list, not by the wording. New all-day items (dates, no time of day) go
    in new_all_day_tasks. Put lasting rules for all future plans in
    remember.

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
