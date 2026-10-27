
import json
from zoneinfo import ZoneInfo
from anthropic import Anthropic
from model.routine import RoutineProfile

from llm.prompts.personalize import system_prompt

client = Anthropic()


def get_routines(existing_tasks: list, user_id: int, timezone: str) -> RoutineProfile:
    tz = ZoneInfo(timezone)

    task_data = [
        {
            **task.model_dump(mode="json"),
            "start_time": task.start_time.astimezone(tz).isoformat(),
            "end_time": task.end_time.astimezone(tz).isoformat(),
        }
        for task in existing_tasks
    ]

    response = client.messages.create(
        model="claude-opus-5-5",
        max_tokens=2048,
        system=system_prompt,
        messages=[
            {
                "role": "user",
                "content": f"""
Infer the user's likely routine preferences
from their existing scheduled tasks.

User timezone: {timezone}
All task times below are in that timezone.

Tasks:
{json.dumps(task_data, indent=2)}

Return the routine profile as JSON.
"""
            }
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

    start = text.find("{")
    end = text.rfind("}")

    if start == -1 or end < start:
        raise ValueError("LLM did not return a JSON object")

    profile_data = json.loads(text[start:end + 1])
    return RoutineProfile.model_validate({
        **profile_data,
        "user_id": user_id,
        "timezone": timezone,
    })
