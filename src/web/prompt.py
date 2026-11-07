from data import Connection
import json

from fastapi import APIRouter, HTTPException, Depends
from model.task import Task
from model.prompt import Prompt
from model.user import User
from auth import get_current_user
from data import get_db
import service.prompt as service
from error import Answered, ClarificationNeeded, Duplicate
import asyncio
from fastapi.responses import StreamingResponse
import logging
logger = logging.getLogger(__name__)

def sse_event(event: str, data: dict) -> str:
    return (
        f"event: {event}\n"
        f"data: {json.dumps(data)}\n\n"
    )

def complete_event(result: service.PromptResult) -> dict:
    """The final event of a prompt: everything it changed, each item and
    series tagged with ``change`` ("created", "updated" or "moved"; series
    "created" or "changed"; all-day items "created" or "updated"), plus
    what it removed."""
    from dataclasses import asdict

    def tagged(models, change):
        return [{**model.model_dump(mode="json"), "change": change} for model in models]

    return {
        "tasks": [*tagged(result.created, "created"), *tagged(result.updated, "updated"),
                  *tagged(result.moved, "moved")],
        "series": [*tagged(result.new_series, "created"), *tagged(result.changed_series, "changed")],
        "all_day": [*tagged(result.all_day_created, "created"), *tagged(result.all_day_updated, "updated")],
        "removed": [
            {**asdict(item),
             "start_time": item.start_time.isoformat() if item.start_time else None,
             "end_time": item.end_time.isoformat() if item.end_time else None,
             "start_date": item.start_date.isoformat() if item.start_date else None,
             "end_date": item.end_date.isoformat() if item.end_date else None}
            for item in result.removed
        ],
        "remembered": result.remembered,
    }


def clarify_event(exc: ClarificationNeeded) -> dict:
    """K.'s question about a request; the stream ends with it and nothing
    was saved. The client sends the answer back as ``follow_up``."""
    question = exc.clarification
    return {
        "kind": question.kind,
        "question": question.question,
        "options": [option.model_dump() for option in question.options],
        "allow_free_text": question.allow_free_text,
        "original_prompt": exc.original_prompt,
    }


router = APIRouter(prefix = "/prompt")

_running: set[asyncio.Task] = set()

@router.post("", status_code = 201)
async def create(
    prompt: Prompt,
    current_user: User = Depends(get_current_user),
) -> list[Task]:

    async def event_stream():
        queue = asyncio.Queue()

        async def on_status(stage: str):
            await queue.put(("status", {"stage" : stage}))

        async def on_understood(summary: str):
            await queue.put(("understood", {"summary": summary}))

        async def run_pipeline():
            conn = get_db()
            try:
                result = await service.create(
                    conn, prompt, current_user.user_id, current_user.timezone,
                    on_status = on_status, on_understood = on_understood,
                )
                await queue.put(("complete", complete_event(result)))
            except ClarificationNeeded as exc:
                await queue.put(("clarify", clarify_event(exc)))
            except Answered as exc:
                await queue.put(("answer", {"kind": exc.kind, "speech": exc.speech}))
            except Duplicate as exc:
                await queue.put(("error", {"message": str(exc.msg)}))
            except RuntimeError as exc:
                await queue.put(("error", {"message": str(exc)}))
            except Exception:
                logger.exception("Prompt pipeline failed for user %s", current_user.user_id)
                await queue.put(("error", {"status": 500, "message": "Something went wrong while planning."}))
            finally:
                conn.close()
                await queue.put((None, None))

            

        task = asyncio.create_task(run_pipeline())
        _running.add(task)
        task.add_done_callback(_running.discard)

        while True:
            event, data = await queue.get()

            if event is None:
                break
            yield sse_event(event, data)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers = {
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )