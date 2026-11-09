"""Recent prompts in the database (migrations/0009_recent_prompts.sql).

Every query filters by user_id. The caller owns every transaction.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from data import Connection

KEEP = timedelta(days=1)


@dataclass
class RecentPrompt:
    prompt: str
    outcome: str
    created_at: datetime
    age: timedelta  # by the database's clock, like created_at


def add(conn: Connection, user_id: int, prompt: str, outcome: str) -> None:
    """Record a prompt, and delete the user's rows older than ``KEEP``."""
    conn.execute(
        "DELETE FROM recent_prompt WHERE user_id = %s AND created_at < now() - %s",
        (user_id, KEEP),
    )
    conn.execute(
        "INSERT INTO recent_prompt (user_id, prompt, outcome) VALUES (%s, %s, %s)",
        (user_id, prompt, outcome),
    )


def since(conn: Connection, user_id: int, window: timedelta, limit: int) -> list[RecentPrompt]:
    """The user's prompts from the last ``window``, at most ``limit``, oldest first."""
    rows = conn.execute(
        """
        SELECT prompt, outcome, created_at, now() - created_at FROM (
            SELECT prompt, outcome, created_at, id FROM recent_prompt
            WHERE user_id = %s AND created_at > now() - %s
            ORDER BY created_at DESC, id DESC
            LIMIT %s
        ) latest
        ORDER BY created_at, id
        """,
        (user_id, window, limit),
    ).fetchall()
    return [RecentPrompt(*row) for row in rows]
