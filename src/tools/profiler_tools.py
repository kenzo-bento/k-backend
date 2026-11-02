from langchain.tools import tool, ToolRuntime
from agents.factory import AgentContext
from data.profile import get
from data import get_db
from model.profile import Profile

@tool
def get_profile(runtime: ToolRuntime[AgentContext]) -> Profile:
    """Retrieve the current user's profile and scheduling preferences.

    Returns the user's routine settings, including wake and sleep times,
    preferred focus hours, focus session length, and other available profile
    fields. Use this tool to understand the user's scheduling constraints
    and preferences before generating or modifying a schedule.

    Never assume profile values exist if they are absent from the returned
    record. Respect the user's configured timezone when interpreting times.
    """
    user_id = int(runtime.context['user_id'])
    conn = get_db()
    try:
        return get(conn, user_id)
    finally:
        conn.close()
