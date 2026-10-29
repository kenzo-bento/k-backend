from pathlib import Path

from dotenv import load_dotenv

# Imported modules read credentials at import time (service.user reads
# SECRET_KEY, agents build their models), so .env must be in the environment
# before anything below is imported.
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from fastapi import FastAPI
from web import prompt, task, user
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from fastapi.middleware.cors import CORSMiddleware
from limiter import limiter
from data import init_db

app = FastAPI()
app.state.limiter = limiter
app.add_exception_handler(
    RateLimitExceeded,
    _rate_limit_exceeded_handler,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(prompt.router)
app.include_router(task.router)
app.include_router(user.router)

init_db()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", reload = True)