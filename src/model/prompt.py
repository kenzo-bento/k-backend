from typing import Literal

from pydantic import BaseModel, Field


class FollowUp(BaseModel):
    """The user's answer to a question K. asked about an earlier request."""
    original_prompt: str = Field(max_length=4000)
    question: str = Field(max_length=1000)
    answer: str = Field(max_length=4000)


class Prompt(BaseModel):
    input: str
    # Whether the client can show K.'s question and send the answer back.
    # Clients that don't say so (Siri) never get a question: K. plans with
    # its best assumption, as before.
    allow_clarification: bool = False
    follow_up: FollowUp | None = None
    # "voice": spoken to Siri. K. then also answers questions about the
    # schedule and recognises "that's all", and writes what it says to be
    # read aloud. "text" (the web app) only plans.
    channel: Literal["text", "voice"] = "text"