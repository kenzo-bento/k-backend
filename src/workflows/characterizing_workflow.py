from agents.characterizer import characterizer_agent
async def run_characterizer(user_id, tz_name, feedback, user_prompt):
    characterizer_result = await characterizer_agent.ainvoke(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": f"""
    User's request:
    {user_prompt}

    Interpret the request as a CharacterizedRequest.

    If the feedback shows an earlier reading of the request was wrong,
    correct that reading. Do not invent tasks, deadlines, or constraints,
    and do not resolve material ambiguities silently.
    """,
                    }
                ]
            },
            context={"user_id": str(user_id), "timezone": tz_name, 'feed_back': feedback},
        )

    characterized = characterizer_result.get("structured_response")

    return characterized