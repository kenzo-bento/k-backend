from agents.profiler import profiler_agent


async def run_profiler(
    *,
    user_id: int,
    user_prompt: str,
    timezone: str | None = None,
    feedback: list[str] | None = None,
) -> str:
    """
    Run the profiler for the current scheduling request.

    On revisions, incorporate reviewer feedback while preserving
    evidence-based preferences and historical observations.
    """

    tz_name = timezone or "UTC"

    content = f"""
User ID: {user_id}

Current user request:
{user_prompt}

User timezone: {timezone}

Reviewer feedback from the previous scheduling attempt:
{feedback or "No previous review. This is the initial profiling pass."}

Update or reassess the user's behavioral preference profile
using available task history and evidence.

If feedback identifies a potentially incorrect preference,
reassess it against the evidence. Do not blindly accept feedback
or alter historical facts to force a schedule to pass.

Return a concise summary of:
- Observed behavioral patterns
- Relevant preferences and confidence
- How the findings should affect this schedule
- Any insufficient evidence or unresolved concerns
"""

    result = await profiler_agent.ainvoke(
        {
            "messages": [
                {"role": "user", "content": content}
            ]
        },
        context={"user_id": str(user_id)},
    )

    # Standard LangChain agent results include a messages list.
    if result.get("structured_response") is not None:
        return str(result["structured_response"])

    messages = result.get("messages", [])
    if not messages:
        raise RuntimeError("Profiler returned no output.")

    return str(messages[-1].content)