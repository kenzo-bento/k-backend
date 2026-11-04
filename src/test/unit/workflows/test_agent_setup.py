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
                                      "get_all_future_tasks", "get_recurring_tasks"}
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
