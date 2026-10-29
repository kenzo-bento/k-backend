from sqlite3 import Connection

from model.prompt import Prompt
from model.task import Task

import data.task as data
from validation.schedule import validate_proposal
from workflows.feedback_loop import generate_schedule


async def create(
    conn: Connection,
    prompt: Prompt,
    user_id: int,
    timezone: str | None = None,
) -> list[Task]:
    """Turn a free-text request into persisted schedule changes.

    The agents decide what to do and never touch the database; this
    function is the only writer. Every agent call happens before the
    write transaction, so the connection holds no write lock while the
    models run.

    ``timezone`` is the user's own zone: the agents reason in it, and any
    timestamp that arrives without an offset is read as local time there.
    """
    proposal = await generate_schedule(
        user_id=user_id,
        user_prompt=prompt.input,
        timezone=timezone,
        validate_proposal=validate_proposal,
    )

    # One transaction: either the whole proposal lands or none of it does.
    with conn:
        created = data.create(conn, proposal.tasks, user_id, timezone)
        updated = [
            data.modify(conn, update.id, update, user_id, timezone)
            for update in proposal.updates
        ]

    return [*created]
