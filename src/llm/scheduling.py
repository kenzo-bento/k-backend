
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from anthropic import Anthropic

from model.task import TaskCreate
from llm.prompts.scheduling import system_prompt

client = Anthropic()


def to_utc(value: datetime) -> datetime:
    """Convert an LLM timestamp to UTC, rejecting naive values."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("LLM returned a timestamp without a timezone offset")
    return value.astimezone(timezone.utc)


def schedule_tasks(
    user_prompt: str,
    existing_tasks: list,
    routine_preferences: dict,
    planning_start: datetime,
    planning_end: datetime,
    timezone: str,
) -> list[TaskCreate]:

    tz = ZoneInfo(timezone)

    user_message = f"""
Current date and time: {datetime.now(tz).isoformat()}
User timezone: {timezone}
Planning period start: {planning_start.astimezone(tz).isoformat()}
Planning period end: {planning_end.astimezone(tz).isoformat()}

User prompt:
{user_prompt}

Routine preferences:
{json.dumps(routine_preferences, indent=2)}

Existing scheduled tasks:
{json.dumps(
    [
        {
            **task.model_dump(mode="json"),
            "start_time": task.start_time.astimezone(tz).isoformat(),
            "end_time": task.end_time.astimezone(tz).isoformat(),
        }
        for task in existing_tasks
    ],
    indent=2
)}
"""

    response = client.messages.create(
        model="claude-sonnet-5-5",
        max_tokens=2048,
        system=system_prompt,
        messages=[
            {"role": "user", "content": user_message}
        ],
    )

    text = next(
        (
            block.text.strip()
            for block in response.content
            if block.type == "text"
        ),
        None,
    )

    if not text:
        raise ValueError("LLM returned no text response")

    # Extract the JSON array if Markdown fences are present.
    start = text.find("[")
    end = text.rfind("]")

    if start == -1 or end < start:
        raise ValueError("LLM did not return a JSON array")

    task_data = json.loads(text[start:end + 1])

    if not isinstance(task_data, list):
        raise ValueError("Expected a JSON array")

    if not 1 <= len(task_data) <= 3:
        raise ValueError("Expected between 1 and 3 tasks")

    tasks = [
        TaskCreate.model_validate(task)
        for task in task_data
    ]

    for task in tasks:
        task.start_time = to_utc(task.start_time)
        task.end_time = to_utc(task.end_time)

    return tasks
