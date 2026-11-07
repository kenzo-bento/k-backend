"""Answer a spoken question about the schedule (Siri), without planning."""

from datetime import date, datetime, timedelta

from agents.answerer import SpokenAnswer, answerer_agent
from data import get_db
from helper.time import describe_now, resolve_timezone
from schemas.characterized_request import CharacterizedRequest
from workflows.schedule_digest import render

# A question covers at most this many days of schedule.
MAX_QUESTION_DAYS = 31

FALLBACK = "I couldn't check your schedule just now. Try again in a minute."


def question_days(characterized: CharacterizedRequest, today: date) -> list[date]:
    """The local days to show the answerer: the characterizer's range, or
    the next week when it gave none, capped at ``MAX_QUESTION_DAYS``."""
    span = characterized.question_range
    first, last = (span.start_date, span.end_date) if span else (today, today + timedelta(days=6))
    if last < first:
        first, last = last, first
    last = min(last, first + timedelta(days=MAX_QUESTION_DAYS - 1))
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


async def run_answerer(user_id: int, tz_name: str, characterized: CharacterizedRequest, question: str) -> str:
    """What Siri says in answer to ``question``."""
    tz = resolve_timezone(tz_name)
    days = question_days(characterized, datetime.now(tz).date())
    conn = get_db()
    try:
        schedule = render(conn, user_id, tz, days)
    finally:
        conn.close()

    result = await answerer_agent.ainvoke(
        {"messages": [{"role": "user", "content": f"""
    Now: {describe_now(tz_name)}.

    The user asked: {question}

    Their schedule, in local time:
    {schedule}
    """}]},
        context={"user_id": str(user_id), "timezone": tz_name},
    )
    answer = result.get("structured_response")
    if isinstance(answer, SpokenAnswer) and answer.speech.strip():
        return answer.speech.strip()
    return FALLBACK
