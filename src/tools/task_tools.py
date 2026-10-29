from langchain.tools import tool, ToolRuntime
from agents.factory import AgentContext
from data.task import get_all
from data import get_db
from model.task import Task

@tool
def get_task_history(runtime: ToolRuntime[AgentContext]) -> list[Task]:
    """Retrieve all existing tasks belonging to the current user.

    This is the authoritative source for existing task records.
    Returns task IDs, names, scheduled start/end times, categories,
    fixed status, completion status, and other available task fields.
    All datetimes are stored in UTC and must be converted to the
    user's timezone before interpreting local dates or times.

    Call this tool before proposing schedule changes. Use the returned
    records to avoid duplicate tasks and identify existing tasks that
    may need updates. Never invent task IDs or assume tasks exist when
    they are absent from the returned records.
    """
    user_id = int(runtime.context['user_id'])
    conn = get_db()
    try:
        return get_all(conn, user_id)
    finally:
        conn.close()
