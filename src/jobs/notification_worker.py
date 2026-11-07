"""The notification worker: sends reminders when they're due.

Runs as its own process (a Render Background Worker), apart from the web
service, so deploys and restarts of either don't affect the other:

    cd backend/src && python -m jobs.notification_worker

Each loop:
1. Recover rows a crashed worker left in ``processing`` (STUCK_AFTER).
2. Claim due rows atomically (FOR UPDATE SKIP LOCKED): any number of
   workers can run, and no reminder is held by two at once.
3. For each, check the task again (it may have moved, finished or been
   deleted since it was queued), then send it to every active device of
   the user that hasn't received it yet, over APNs or Web Push.
4. Record the result: ``sent`` once a push service accepted it for at least
   one device; transient failures go back to ``pending`` with a backoff
   (bounded attempts, and not once the task is LATE_GRACE under way); dead device
   addresses are deactivated.

Every SWEEP_INTERVAL it also reconciles every user who has a device
(service.notifications.reconcile_user), which queues the next reminders of
recurring tasks as the 14-day window moves.

Delivery is at least once: a crash between a push service accepting a
reminder and the worker recording it can repeat it on that device. The
collapse id / topic make the repeat replace the first instead of stacking.
"""

import logging
import signal
import time
from datetime import datetime, timedelta, timezone

import data.notifications as queue
import service.notifications as notifications
from data import Connection, get_db
from service.push_providers import Outcome, PushMessage, default_providers

logger = logging.getLogger("notification_worker")

POLL_INTERVAL = 15            # seconds between loops when idle
BATCH_SIZE = 50
STUCK_AFTER = timedelta(minutes=5)
SWEEP_INTERVAL = timedelta(minutes=10)
MAX_ATTEMPTS = 5
BACKOFF_BASE = 30             # seconds; doubles per attempt
BACKOFF_CAP = 30 * 60


def backoff(attempt: int) -> timedelta:
    return timedelta(seconds=min(BACKOFF_BASE * 2 ** (attempt - 1), BACKOFF_CAP))


def _message(delivery: queue.Delivery, payload: dict) -> PushMessage:
    data = {key: payload.get(key) for key in ("url", "reminder_key", "task_id", "recurring_task_id", "occurrence_date", "all_day_task_id")}
    data["delivery_id"] = delivery.id
    return PushMessage(
        title=payload["title"],
        body=payload["body"],
        data=data,
        collapse_id=f"r{delivery.id}",
        expires_at=int((delivery.starts_at + notifications.LATE_GRACE).timestamp()),
    )


def deliver(conn: Connection, delivery: queue.Delivery, providers: dict, now: datetime) -> str:
    """Send one claimed reminder and record the outcome; returns its new status."""
    with conn:
        current = notifications.recheck(conn, delivery, now)
        devices = queue.active_devices(conn, delivery.user_id) if current else []

    if current is None:
        with conn:
            queue.finish(conn, delivery.id, "cancelled", delivery.delivered_device_ids,
                         "No longer applies: the task changed, finished, or already started")
        return "cancelled"

    pending = [d for d in devices if d.id not in delivery.delivered_device_ids]
    if not pending and not delivery.delivered_device_ids:
        with conn:
            queue.finish(conn, delivery.id, "failed", [], "No active device")
        return "failed"

    message = _message(delivery, current.payload)
    delivered = list(delivery.delivered_device_ids)
    transient, permanent = [], []

    for device in pending:
        provider = providers.get(device.platform)
        result = provider.send(device, message) if provider else None
        if result is None:
            permanent.append(f"device {device.id}: no provider for {device.platform}")
        elif result.outcome is Outcome.ACCEPTED:
            delivered.append(device.id)
            if result.environment:
                with conn:
                    queue.set_apns_environment(conn, device.id, result.environment)
        elif result.outcome is Outcome.INVALID:
            with conn:
                queue.deactivate_device(conn, device.id, result.detail)
            permanent.append(f"device {device.id}: {result.detail}")
        elif result.outcome is Outcome.TRANSIENT:
            transient.append(f"device {device.id}: {result.detail}")
        else:
            permanent.append(f"device {device.id}: {result.detail}")

    errors = "; ".join(transient + permanent) or None
    retry_at = now + backoff(delivery.attempt_count)
    if transient and delivery.attempt_count < MAX_ATTEMPTS and retry_at < delivery.starts_at + notifications.LATE_GRACE:
        status = "pending"
    else:
        status = "sent" if delivered else "failed"
        retry_at = None

    with conn:
        queue.finish(conn, delivery.id, status, delivered, errors, retry_at)
    return status


def run_once(conn: Connection, providers: dict, now: datetime | None = None, batch: int = BATCH_SIZE) -> dict:
    """One pass: recover, claim, deliver. Returns counts by outcome."""
    now = now or datetime.now(timezone.utc)
    with conn:
        recovered = queue.recover_stuck(conn, now - STUCK_AFTER)
    with conn:
        claimed = queue.claim_due(conn, now, batch)

    counts = {"recovered": recovered, "claimed": len(claimed)}
    for delivery in claimed:
        try:
            status = deliver(conn, delivery, providers, now)
        except Exception:
            # Leave it in ``processing``: recover_stuck retries it after STUCK_AFTER.
            logger.exception("Delivering reminder %s failed", delivery.id)
            conn.rollback()
            status = "error"
        counts[status] = counts.get(status, 0) + 1
    return counts


def sweep(conn: Connection, now: datetime | None = None) -> int:
    """Reconcile every user who has an active device; returns how many."""
    with conn:
        users = queue.users_with_active_devices(conn)
    for user_id in users:
        if now is None:
            notifications.sync_after_commit(conn, user_id)   # logs and carries on if one user fails
        else:
            notifications.reconcile_user(conn, user_id, now)
    return len(users)


class _Stop:
    requested = False


def main() -> None:
    from dotenv import load_dotenv
    from pathlib import Path

    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    stop = _Stop()

    def request_stop(signum, frame):
        # Render sends SIGTERM on deploys: finish the current pass, then exit.
        logger.info("Stopping after this pass (signal %s)", signum)
        stop.requested = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    providers = default_providers()
    logger.info("Notification worker started (APNs %s, Web Push %s)",
                "on" if providers["ios"].configured else "off",
                "on" if providers["web"].configured else "off")

    conn = get_db()
    last_sweep = datetime.min.replace(tzinfo=timezone.utc)
    try:
        while not stop.requested:
            try:
                now = datetime.now(timezone.utc)
                if now - last_sweep >= SWEEP_INTERVAL:
                    logger.info("Swept reminders for %s users", sweep(conn))
                    last_sweep = now
                counts = run_once(conn, providers)
                if counts["claimed"] or counts["recovered"]:
                    logger.info("Reminders: %s", counts)
                    if counts["claimed"] == BATCH_SIZE:
                        continue   # more may be due: don't wait
            except Exception:
                logger.exception("Worker pass failed; reconnecting")
                try:
                    conn.close()
                except Exception:
                    pass
                conn = get_db()
            for _ in range(POLL_INTERVAL):
                if stop.requested:
                    break
                time.sleep(1)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
