from helper.json import to_json
from agents.reviewer import reviewer_agent


async def run_reviewer(prompt, profile_summary, proposal, feedback, user_id, tz_name):
    reviewer_prompt = f"""
    Review this scheduling proposal independently.

    User's original request:
    {prompt}

    Behavioral profile findings:
    {profile_summary}

    Proposed TaskCreate and InternalTaskUpdate objects:
    {to_json(proposal)}

    Feedback from previous attempts:
    {feedback or "None."}

    Evaluate hard constraints and practical schedule quality.
    Do not modify the proposal.

    Return a ReviewResult with:
    - approved
    - hard_constraint_violations
    - quality_issues
    - recommendations
    - overall_assessment
    """

    reviewer_result = await reviewer_agent.ainvoke(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": reviewer_prompt,
                        }
                    ]
                },
                context={"user_id": str(user_id), "timezone": tz_name},
            )

    review = reviewer_result.get("structured_response")

    return review