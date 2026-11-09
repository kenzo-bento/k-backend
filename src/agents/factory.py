import os
from pathlib import Path
from typing import TypedDict

from deepagents import create_deep_agent
from langchain.agents import create_agent as create_plain_agent
from langchain.agents.middleware import ModelCallLimitMiddleware, ToolCallLimitMiddleware
from deepagents.backends import (
    CompositeBackend,
    StateBackend,
    StoreBackend,
)
from dotenv import load_dotenv
from langchain_anthropic import ChatAnthropic
from langchain_anthropic.middleware import AnthropicPromptCachingMiddleware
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

# Agents that run as plain tool-calling loops: just their own prompt and
# tools. A deep agent also gets filesystem tools, a shell, a subagent
# spawner, skills and a memory file, and a system prompt about 6-7K tokens
# longer. None of these agents uses them: they get the schedule and the
# profile in their prompts. On Haiku the reviewer spent almost all of its
# tokens grepping and re-reading evicted tool results.
PLAIN_AGENTS = {"characterizer", "reviewer", "scheduler", "recurring_scheduler", "all_day_scheduler", "answerer", "memory_extractor"}

# Per-run caps. The model limit ends a runaway loop; the tool limit makes
# the agent answer with what it has. The deep-agent cap is a safety net
# (one Haiku scheduler run once called a single tool 348 times).
MODEL_CALL_LIMITS = {"characterizer": 3, "reviewer": 10, "scheduler": 10, "recurring_scheduler": 8, "all_day_scheduler": 6, "answerer": 2, "memory_extractor": 2}
TOOL_CALL_LIMITS = {"reviewer": 6, "scheduler": 9, "recurring_scheduler": 7, "all_day_scheduler": 4}
# Caps on single tools: scoring passes the whole proposal as arguments, so
# each call costs output tokens and a turn. The application validates the
# result deterministically afterwards anyway.
PER_TOOL_LIMITS = {
    "scheduler": {"get_quality_of_schedule": 1, "search_memories": 1},
    "recurring_scheduler": {"search_memories": 1},
}
DEEP_AGENT_TOOL_CALL_LIMIT = 40

DEFAULT_MODELS = {
    "profiler": "claude-sonnet-5",
    "scheduler": "claude-opus-5-5",
    "recurring_scheduler": "claude-opus-5-5",
    "judge": "claude-opus-5",
}
FALLBACK_MODEL = "claude-haiku-5-5"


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
    model_name: str | None = None,
):
    """Build an agent. ``model_name`` overrides the agent's default model,
    e.g. a cheaper first-attempt scheduler. ``memory`` and ``skills`` only
    apply to deep agents (not in ``PLAIN_AGENTS``)."""
    api_key = os.getenv("ANTHROPIC_API_KEY")

    if not api_key:
        raise RuntimeError(
            "ANTHROPIC_API_KEY is not set. Add it to "
            f"{PROJECT_ROOT / '.env'} or export it in the environment."
        )

    model_name = model_name or DEFAULT_MODELS.get(agent, FALLBACK_MODEL)
    model = ChatAnthropic(model=model_name, api_key=api_key)

    if agent in PLAIN_AGENTS:
        middleware = [AnthropicPromptCachingMiddleware()]
        if agent in MODEL_CALL_LIMITS:
            middleware.append(ModelCallLimitMiddleware(run_limit=MODEL_CALL_LIMITS[agent], exit_behavior="end"))
        if agent in TOOL_CALL_LIMITS:
            middleware.append(ToolCallLimitMiddleware(run_limit=TOOL_CALL_LIMITS[agent], exit_behavior="continue"))
        for tool_name, limit in PER_TOOL_LIMITS.get(agent, {}).items():
            middleware.append(ToolCallLimitMiddleware(tool_name=tool_name, run_limit=limit, exit_behavior="continue"))
        return create_plain_agent(
            model=model,
            tools=tools,
            system_prompt=system_prompt,
            middleware=middleware,
            response_format=response_format,
            context_schema=AgentContext,
            name=agent,
        )

    return create_deep_agent(
        model=model,
        system_prompt=system_prompt,
        tools=tools,
        memory=memory or [],
        skills=skills or [],
        backend=create_backend(),
        store=store,
        context_schema=AgentContext,
        response_format=response_format,
        middleware=[ToolCallLimitMiddleware(run_limit=DEEP_AGENT_TOOL_CALL_LIMIT, exit_behavior="continue")],
    )
