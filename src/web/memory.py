"""Feedback on how things went, and what K. has learned from it.

POST /feedback stores the user's words at once and answers 202; what K.
learns from them is worked out afterwards (service.memory).
"""

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request

import service.memory as service
from auth import get_current_user
from data import Connection, db
from error import Missing
from limiter import limiter
from model.memory import Feedback, FeedbackCreate, Memory
from model.user import User

router = APIRouter(tags=["Memory"])


@router.post("/feedback", status_code=202)
@limiter.limit("20/minute")
def submit_feedback(
    request: Request,
    body: FeedbackCreate,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> Feedback:
    """Tell K. how a task went, in your own words. 404 if the task isn't
    yours. The feedback is kept as written; extraction runs after the
    response and is retried until it succeeds."""
    try:
        feedback = service.submit_feedback(conn, current_user.user_id, body)
    except Missing as exc:
        raise HTTPException(status_code=404, detail=exc.msg)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    background_tasks.add_task(service.process_feedback, feedback.id)
    return feedback


@router.get("/feedback")
def list_feedback(
    task_id: int | None = None,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> list[Feedback]:
    """Your feedback, newest first; only about ``task_id`` when given."""
    return service.list_feedback(conn, current_user.user_id, task_id)


@router.get("/memories")
def list_memories(
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> list[Memory]:
    """What K. has learned about you (active and disputed), most recent first."""
    return service.list_memories(conn, current_user.user_id)


@router.delete("/memories/{memory_id}", status_code=204)
def forget_memory(
    memory_id: int,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> None:
    """Make K. forget one thing it learned."""
    try:
        service.forget(conn, current_user.user_id, memory_id)
    except Missing as exc:
        raise HTTPException(status_code=404, detail=exc.msg)
