"""agents.factory: which tools and limits each agent runs with."""

from agents.characterizer import characterizer_agent
from agents.reviewer import reviewer_agent
from agents.scheduler import scheduler_agent

FILESYSTEM = {"ls", "read_file", "write_file", "edit_file", "glob", "grep", "execute", "task"}


def tools(agent):
    node = agent.nodes.get("tools")
    return set(node.bound.tools_by_name) if node else set()


def test_the_characterizer_has_no_tools():
    assert tools(characterizer_agent) == set()


def test_the_reviewer_has_only_its_scoring_tools():
    assert tools(reviewer_agent) == {"score_schedule", "get_quality_of_schedule"}
    assert not tools(reviewer_agent) & FILESYSTEM


def test_deep_agents_have_a_tool_call_limit():
    assert any("ToolCallLimitMiddleware" in name for name in scheduler_agent.nodes)
    assert any("ToolCallLimitMiddleware" in name for name in reviewer_agent.nodes)
    assert any("ModelCallLimitMiddleware" in name for name in characterizer_agent.nodes)


from agents.scheduler import scheduler_agent_fast
from agents.recurring_scheduler import recurring_scheduler_agent


def test_the_schedulers_are_plain_agents_without_self_validation():
    assert tools(scheduler_agent) == {"get_next_week_tasks", "get_available_slots", "get_quality_of_schedule",
                                      "get_all_future_tasks", "get_recurring_tasks", "search_memories"}
    assert not tools(recurring_scheduler_agent) & FILESYSTEM
    assert any("ToolCallLimitMiddleware[get_quality_of_schedule]" in name for name in scheduler_agent.nodes)


def test_the_first_attempt_scheduler_runs_on_sonnet():
    import agents.scheduler as scheduler_module
    models = {}

    def fake_create(**kwargs):
        models[kwargs["model_name"]] = kwargs["agent"]
        return object()

    original = scheduler_module.create_agent
    scheduler_module.create_agent = fake_create
    try:
        scheduler_module._build("claude-sonnet-5")
        scheduler_module._build()
    finally:
        scheduler_module.create_agent = original
    assert models == {"claude-sonnet-5": "scheduler", None: "scheduler"}


def test_the_all_day_scheduler_is_a_plain_agent_with_its_own_tools():
    from agents.all_day_scheduler import all_day_scheduler_agent, all_day_scheduler_agent_fast
    from agents.factory import MODEL_CALL_LIMITS, PLAIN_AGENTS, TOOL_CALL_LIMITS

    assert tools(all_day_scheduler_agent) == tools(all_day_scheduler_agent_fast) == \
        {"get_all_day_tasks", "get_next_week_tasks"}
    assert "all_day_scheduler" in PLAIN_AGENTS
    assert "all_day_scheduler" in MODEL_CALL_LIMITS and "all_day_scheduler" in TOOL_CALL_LIMITS
    assert any("ToolCallLimitMiddleware" in name for name in all_day_scheduler_agent.nodes)


def test_the_memory_extractor_is_a_cheap_plain_agent_without_tools():
    from agents.factory import DEFAULT_MODELS, FALLBACK_MODEL, PLAIN_AGENTS
    from agents.memory_extractor import memory_extractor_agent

    assert tools(memory_extractor_agent) == set()
    assert "memory_extractor" in PLAIN_AGENTS
    assert DEFAULT_MODELS.get("memory_extractor", FALLBACK_MODEL) == FALLBACK_MODEL



def test_search_memories_is_limited_to_one_call_per_run():
    from agents.factory import PER_TOOL_LIMITS
    from agents.recurring_scheduler import recurring_scheduler_agent

    assert PER_TOOL_LIMITS["scheduler"]["search_memories"] == 1
    assert PER_TOOL_LIMITS["recurring_scheduler"]["search_memories"] == 1
    assert "search_memories" in tools(recurring_scheduler_agent)
    assert any("ToolCallLimitMiddleware[search_memories]" in name for name in scheduler_agent.nodes)
    assert any("ToolCallLimitMiddleware[search_memories]" in name for name in recurring_scheduler_agent.nodes)
