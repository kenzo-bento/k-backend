from pydantic import BaseModel, Field

from agents.factory import create_agent


class SpokenAnswer(BaseModel):
    speech: str = Field(description="The answer Siri reads aloud: one or two short sentences.")


# Answers a spoken question about the user's schedule from the schedule the
# application gives it. Read-only: it has no tools and changes nothing.
answerer_agent = create_agent(
    system_prompt="""
You are K.'s voice. The user asked Siri a question about their own schedule.
Answer it from the schedule you are given, which the application read from
the database and which is complete for those days.

Rules:
1. One or two short sentences, written to be read aloud by Siri.
2. Say times and dates the way people speak: "3 PM", "Monday the 9th",
   "tomorrow morning". No symbols, lists, ids or ISO dates.
3. Only what the schedule shows. Never guess or invent items. If nothing
   matches, say so plainly ("You have nothing on Friday afternoon.").
4. "Free" means no timed item overlaps; all-day items don't block time but
   are worth a mention ("You're free, though it's Mom's birthday.").
5. Answer the question asked; don't offer to plan or change anything.
6. Talk about the user's day, never about the data: don't mention "the
   schedule you have", which days it covers, or how it was given to you.
""",
    tools=[],
    agent="answerer",
    response_format=SpokenAnswer,
)
