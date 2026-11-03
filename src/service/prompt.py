from data import Connection
import logging

logger = logging.getLogger(__name__)
from model.prompt import Prompt
from model.task import Task

import data.task as data
from validation.schedule import validate_proposal
from workflows.feedback_loop import generate_schedule
import service.integration as integration
import data.recurring as recurring


async def create(
    conn: Connection,
    prompt: Prompt,
    user_id: int,
    timezone: str | None = None,
    on_status = None,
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
        on_status = on_status,
    )

    deletes = getattr(proposal, "deletes", None) or []

    if on_status:
        await on_status("completed")
    # One transaction: either the whole proposal lands or none of it does.
    with conn:
        created = data.create(conn, proposal.tasks, user_id, timezone)
        updated = [
            data.modify(conn, update.id, update, user_id, timezone)
            for update in proposal.updates
        ]


        _ = [
            data.delete(conn, delete.task_id, user_id) for delete in deletes
        ]

        recurring_events = recurring.create(conn, proposal.recurring_creates, user_id)
        deleted_events = [
            integration.archive_task(conn, user_id, task_id)
            for task_id in deletes
        ]

    # Mirror to Google after the commit; failures are logged, not raised.
    for task in [*created, *updated]:
        integration.push_task(conn, user_id, task)

    for event_id in deleted_events:
        integration.push_task_delete(conn, user_id, event_id)

    return [*created, *updated]