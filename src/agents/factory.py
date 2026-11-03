import os
from pathlib import Path
from typing import TypedDict

from deepagents import create_deep_agent
from deepagents.backends import (
    CompositeBackend,
    StateBackend,
    StoreBackend,
)
from dotenv import load_dotenv
from langchain_anthropic import ChatAnthropic
from langgraph.store.memory import InMemoryStore


# Resolve paths relative to this file's project structure.
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Every agent module builds its model at import time, so credentials must
# already be in the environment by then. All agent imports pass through
# this module first, so loading the project .env here is early enough for
# any entry point -- the API process, a worker, or a one-off script -- and
# does not depend on the order in which callers import things. An
# ANTHROPIC_API_KEY already in the environment wins over the file.
load_dotenv(PROJECT_ROOT / ".env")


SKILLS_DIR = PROJECT_ROOT / "skills"


class AgentContext(TypedDict):
    user_id: str
    # IANA name of the zone the user reasons in. The scheduler tools plan
    # their day windows in it and read offset-less proposal times in it.
    timezone: str


store = InMemoryStore() # Use PostGre in production


def create_backend():
    return CompositeBackend(
        default=StateBackend(),
        routes={
            # Each user's profile is isolated.
            "/memories/": StoreBackend(
                namespace=lambda rt: (
                    "k-user",
                    str(rt.context['user_id']),
                ),
            ),
            # Shared skills are stored separately from user memories.
            "/skills/": StoreBackend(
                namespace=lambda rt: ("k-shared-skills",),
            ),
        },
    )


def create_agent(
    *,
    agent: str,
    system_prompt: str,
    tools: list,
    memory: list[str] | None = None,
    skills: list[str] | None = None,
    response_format=None,
):
    api_key = os.getenv("ANTHROPIC_API_KEY")

    if not api_key:
        raise RuntimeError(
            "ANTHROPIC_API_KEY is not set. Add it to "
            f"{PROJECT_ROOT / '.env'} or export it in the environment."
        )

    if agent == "profiler":
        model_name = "claude-sonnet-5"
    elif agent in ("scheduler", "recurring_scheduler", "judge"):
        model_name = "claude-opus-5"
    else:
        model_name = "claude-haiku-5-5"

    model = ChatAnthropic(model=model_name, api_key=api_key)
    is_reviewer = agent == "reviewer"
    return create_deep_agent(
        model=model,
        system_prompt=system_prompt,
        tools=tools,
        memory=[] if is_reviewer else (memory or []),
        skills=skills or [],
        backend=StateBackend() if is_reviewer else create_backend(),
        store=None if is_reviewer else store,
        context_schema=AgentContext,
        response_format=response_format
    )
