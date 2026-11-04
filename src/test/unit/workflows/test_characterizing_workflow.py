"""workflows.characterizing_workflow: retries see the feedback."""

import asyncio
from types import SimpleNamespace

import workflows.characterizing_workflow as characterizing


def run(monkeypatch, feedback):
    seen = {}

    async def ainvoke(request, context):
        seen["prompt"] = request["messages"][0]["content"]
        seen["context"] = context
        return {"structured_response": "characterized"}

    monkeypatch.setattr(characterizing, "characterizer_agent", SimpleNamespace(ainvoke=ainvoke))
    result = asyncio.run(characterizing.run_characterizer(user_id=1, tz_name="UTC", feedback=feedback,
                                                          user_prompt="gym on fridays"))
    return result, seen


def test_feedback_from_earlier_attempts_is_in_the_prompt(monkeypatch):
    result, seen = run(monkeypatch, ["Attempt 1 was rejected.", "Gym is a series, not one task."])
    assert result == "characterized"
    assert "- Gym is a series, not one task." in seen["prompt"]
    assert seen["context"] == {"user_id": "1", "timezone": "UTC"}


def test_first_attempt_says_there_is_no_feedback(monkeypatch):
    _, seen = run(monkeypatch, [])
    assert "None. This is the first attempt." in seen["prompt"]


def test_the_prompt_says_what_time_it_is(monkeypatch):
    _, seen = run(monkeypatch, [])
    assert "Now: " in seen["prompt"] and "(UTC" in seen["prompt"]
