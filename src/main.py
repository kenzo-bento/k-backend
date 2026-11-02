from pathlib import Path

from dotenv import load_dotenv

# Imported modules read credentials at import time (service.user reads
# SECRET_KEY, agents build their models), so .env must be in the environment
# before anything below is imported.
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from contextlib import asynccontextmanager

from apscheduler import AsyncScheduler, ConflictPolicy
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import FastAPI
from web import prompt, task, user, profile, integration
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from fastapi.middleware.cors import CORSMiddleware
from limiter import limiter
from data import init_db
import service.integration as google_service
from jobs.weekly_review import review_all_users


@asynccontextmanager
async def lifespan(app: FastAPI):
    # APScheduler 4 runs on this app's event loop. Each task runs at most one
    # job at a time (the v4 default), and schedules live in memory, so they
    # are recreated on every start.
    async with AsyncScheduler() as scheduler:
        # Google watch channels last about a week. Every 12 hours, renew the
        # ones expiring within 24 hours; the first run happens at startup.
        # It makes blocking Google calls, so it runs in a worker thread
        # instead of on the event loop (v4's default executor).
        await scheduler.add_schedule(
            google_service.renew_expiring_channels,
            IntervalTrigger(hours = 12),
            id = "renew_google_channels",
            job_executor = "threadpool",
            conflict_policy = ConflictPolicy.replace,
        )

        # Once a week, Monday 06:00 UTC, evaluate every user's past seven
        # days. A cron trigger rather than an interval, so restarting the
        # app (or a reload in development) does not re-run it.
        await scheduler.add_schedule(
            review_all_users,
            CronTrigger(day_of_week = "mon", hour = 6, minute = 0, timezone = "UTC"),
            id = "weekly_review",
            conflict_policy = ConflictPolicy.replace,
        )

        await scheduler.start_in_background()
        yield


app = FastAPI(lifespan = lifespan)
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

app.include_router(integration.router)
app.include_router(prompt.router)
app.include_router(task.router)
app.include_router(user.router)
app.include_router(profile.router)

init_db()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", reload = True)