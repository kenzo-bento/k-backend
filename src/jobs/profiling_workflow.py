from agents.profiler import profiler_agent
from helper.json import to_json
from model.profile import Profile, ProfilerUpdate

async def run_profiler(user_id: int, weekly_evaluations, profile: Profile | None = None) -> ProfilerUpdate:

    result = await profiler_agent.ainvoke(
        {
            "messages": [
                {
                    "role": "user",
                    "content": f"""
                    Update the user's scheduling profile based on the
                    following information.

                    ## Current Profile
                    {to_json(profile) if profile else "No profile recorded."}

                    ## Recent Weekly Evaluations
                    {weekly_evaluations}
                    """
                }
            ]
        },
        context={"user_id": str(user_id)}
    )

    updated_profile = result.get("structured_response")

    if not isinstance(updated_profile, ProfilerUpdate):
        raise ValueError("Profiler did not return a structured response")

    return updated_profile