from data import Connection
import json

from fastapi import APIRouter, HTTPException, Depends
from model.task import Task
from model.prompt import Prompt
from model.user import User
from auth import get_current_user
from data import get_db
import service.prompt as service
from error import Duplicate
import asyncio
from fastapi.responses import StreamingResponse
import logging
logger = logging.getLogger(__name__)

def sse_event(event: str, data: dict) -> str:
    return (
        f"event: {event}\n"
        f"data: {json.dumps(data)}\n\n"
    )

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

        async def run_pipeline():
            conn = get_db()
            try:
                result = await service.create(
                    conn, prompt, current_user.user_id, current_user.timezone, on_status = on_status
                )
                await queue.put(("complete", {
                    "tasks": [item.model_dump(mode="json") for item in result.items],
                    "series": [rule.model_dump(mode="json") for rule in result.series],
                    "remembered": result.remembered,
                }))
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