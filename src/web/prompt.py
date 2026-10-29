from sqlite3 import Connection

from fastapi import APIRouter, HTTPException, Depends
from model.task import Task
from model.prompt import Prompt
from model.user import User
from auth import get_current_user
from data import db
import service.prompt as service
from error import Duplicate

router = APIRouter(prefix = "/prompt")

@router.post("", status_code = 201)
async def create(
    prompt: Prompt,
    current_user: User = Depends(get_current_user),
    conn: Connection = Depends(db),
) -> list[Task]:
    try:
        return await service.create(
            conn, prompt, current_user.user_id, current_user.timezone
        )
    except Duplicate as exc:
        raise HTTPException(status_code=409, detail = exc.msg)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail = str(exc))
