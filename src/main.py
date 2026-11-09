from pathlib import Path

from dotenv import load_dotenv

# Imported modules read credentials at import time (service.user reads
# SECRET_KEY, agents build their models), so .env must be in the environment
# before anything below is imported.
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

import os
import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration

sentry_sdk.init(
    dsn=os.getenv("SENTRY_DSN"),
    environment=os.getenv("SENTRY_ENVIRONMENT", "development"),
    # To customize collected data (user info, request bodies, AI inputs/outputs),
    # see https://docs.sentry.io/platforms/python/data-management/data-collected/
    # data_collection={"user_info": False},
    # Set traces_sample_rate to 1.0 to capture 100%
    # of transactions for tracing.
    traces_sample_rate=0.5,
    # Set profile_session_sample_rate to 1.0 to profile 100%
    # of profile sessions.
    profile_session_sample_rate=1.0,
    # Set profile_lifecycle to "trace" to automatically
    # run the profiler on when there is an active transaction
    profile_lifecycle="trace",
    integrations=[
        LoggingIntegration(capture_sentry_logs=True),
    ],
    send_default_pii = False,
)


from contextlib import asynccontextmanager

from apscheduler import AsyncScheduler, ConflictPolicy
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import FastAPI
from web import prompt, task, user, profile, integration, calendar, recurring, auth, native_auth, notifications, all_day, memory
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from fastapi.middleware.cors import CORSMiddleware
from limiter import limiter
from data import init_db
import service.integration as google_service
import service.integration as integration_service
import service.recurring as recurring_service
import service.memory as memory_service
import service.auth_tokens as auth_tokens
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

        # Every 10 minutes, retry feedback whose memory extraction failed or
        # was cut off, and embed memories still without an embedding.
        await scheduler.add_schedule(
            memory_service.sweep,
            IntervalTrigger(minutes = 10),
            id = "memory_sweep",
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

        # Daily: delete refresh tokens that expired or were revoked more
        # than 30 days ago.
        await scheduler.add_schedule(
            auth_tokens.cleanup,
            CronTrigger(hour = 4, minute = 0, timezone = "UTC"),
            id = "cleanup_refresh_tokens",
            job_executor = "threadpool",
            conflict_policy = ConflictPolicy.replace,
        )

        # Once per start: delete per-occurrence Google events left from before
        # recurring occurrences were expanded on read, and push any
        # recurring task that has no Google event yet. Idempotent; blocking
        # Google calls, so a worker thread.
        await scheduler.add_job(
            recurring_service.migrate_google,
            job_executor = "threadpool",
        )

        # Once per start: export to Google everything of K.'s that has no
        # Google event yet (tasks, series, all-day items), for every
        # connected user. Idempotent: only unlinked items are pushed.
        await scheduler.add_job(
            integration_service.export_all_connected,
            job_executor = "threadpool",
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
    allow_origins=["http://localhost:5173", "https://k-frontend-gamma.vercel.app", "capacitor://localhost", "http://localhost",],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(integration.router)
app.include_router(prompt.router)
app.include_router(task.router)
app.include_router(auth.router)
app.include_router(native_auth.router)
app.include_router(notifications.router)
app.include_router(user.router)
app.include_router(profile.router)
app.include_router(calendar.router)
app.include_router(recurring.router)
app.include_router(all_day.router)
app.include_router(memory.router)

init_db()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", reload = True)