"""Concurrency check for the per-request SQLite connection refactor.

Boots the real FastAPI app under uvicorn against a throwaway database,
then fires overlapping requests from many threads and asserts that no
request ever sees another user's rows and that a rolled-back request
cannot undo another request's writes.

    cd src && python3 test/concurrency_check.py
"""

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))

TMP_DIR = tempfile.mkdtemp(prefix="kb-concurrency-")
os.environ["SQLITE_DB"] = str(Path(TMP_DIR) / "k.db")
os.environ.setdefault("SECRET_KEY", "concurrency-check-secret")

import uvicorn  # noqa: E402

import main  # noqa: E402  (imports the app and runs init_db())
import data.task as data_task  # noqa: E402
from data import get_db  # noqa: E402
from model.task import TaskCreate  # noqa: E402

PASSWORD = "password123"
THREADS = 32
failures: list[str] = []


def check(condition: bool, message: str) -> None:
    if not condition:
        failures.append(message)


# --------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------

def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]

PORT = free_port()
BASE = f"http://127.0.0.1:{PORT}"
SERVER = uvicorn.Server(
    uvicorn.Config(
        main.app,
        host="127.0.0.1",
        port=PORT,
        log_level="warning",
        access_log=False,
        lifespan="off",
    )
)


def call(method, path, body=None, token=None, form=None):
    headers = {}
    data = None

    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"

    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(
        BASE + path, data=data, headers=headers, method=method
    )

    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            payload = raw.decode(errors="replace")
        return exc.code, payload


def register(name: str, email: str):
    return call(
        "POST",
        "/user/",
        {"name": name, "email": email, "password": PASSWORD, "timezone": "UTC"},
    )


def login(name: str) -> str:
    status, body = call(
        "POST", "/user/token", form={"username": name, "password": PASSWORD}
    )
    if status != 200:
        raise SystemExit(f"login failed for {name}: {status} {body}")
    return body["access_token"]


def user_id_of(name: str) -> int:
    conn = get_db()
    try:
        row = conn.execute(
            "select user_id from user where name = ?", (name,)
        ).fetchone()
        return row[0]
    finally:
        conn.close()


def seed_tasks(name: str, count: int) -> list[int]:
    uid = user_id_of(name)
    now = datetime.now(timezone.utc)
    tasks = [
        TaskCreate(
            name=f"{name}-task-{i}",
            details=None,
            start_time=now + timedelta(hours=1 + i),
            end_time=now + timedelta(hours=1 + i, minutes=30),
        )
        for i in range(count)
    ]

    conn = get_db()
    try:
        with conn:
            created = data_task.create(conn, tasks, uid)
    finally:
        conn.close()

    return [task.id for task in created]


# --------------------------------------------------------------------------
# Phase 1: duplicate registration race (write + rollback isolation)
# --------------------------------------------------------------------------

def phase_duplicate_registration() -> None:
    print("[1] 12 concurrent registrations with the same email")
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(lambda i: register(f"race{i}", "race@example.com"), range(12)))

    codes = [status for status, _ in results]
    check(codes.count(201) == 1, f"expected exactly one 201, got {sorted(codes)}")
    check(codes.count(409) == 11, f"expected eleven 409s, got {sorted(codes)}")
    check(
        not any(code >= 500 for code in codes),
        f"server error during registration race: {sorted(set(codes))}",
    )

    conn = get_db()
    try:
        rows = conn.execute(
            "select user_id from user where email = 'race@example.com'"
        ).fetchall()
        check(len(rows) == 1, f"expected 1 user row for race email, got {len(rows)}")
        profiles = conn.execute(
            "select count(*) from routine_profile where user_id = ?", (rows[0][0],)
        ).fetchone()[0]
        check(profiles == 1, f"expected 1 routine profile for race user, got {profiles}")
        orphans = conn.execute(
            "select count(*) from routine_profile where user_id not in (select user_id from user)"
        ).fetchone()[0]
        check(orphans == 0, f"found {orphans} orphan routine profiles")
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Phase 2: cross-user read/write storm
# --------------------------------------------------------------------------

def phase_request_storm() -> None:
    print(f"[2] {THREADS} threads mixing reads, patches and deletes across two users")

    accounts = {}
    for name in ("alice", "bob"):
        status, body = register(name, f"{name}@example.com")
        check(status == 201, f"register {name} -> {status} {body}")

    for name in ("alice", "bob"):
        read_ids = seed_tasks(name, 40)
        patch_ids = seed_tasks(name, 20)
        delete_ids = seed_tasks(name, 20)
        accounts[name] = {
            "uid": user_id_of(name),
            "token": login(name),
            "read_ids": read_ids,
            "patch_ids": patch_ids,
            "delete_ids": delete_ids,
        }

    alice, bob = accounts["alice"], accounts["bob"]
    jobs = []

    for name, other in (("alice", bob), ("bob", alice)):
        me = accounts[name]
        own = set(me["read_ids"]) | set(me["patch_ids"]) | set(me["delete_ids"])

        for _ in range(60):
            jobs.append(("read_all", me, other, own))
        for _ in range(60):
            jobs.append(("read_week", me, other, own))
        for _ in range(20):
            jobs.append(("get_foreign", me, other, own))
        for _ in range(20):
            jobs.append(("get_missing", me, other, own))
        for task_id in me["read_ids"][:20]:
            jobs.append(("get_own", me, other, own, task_id))
        for index, task_id in enumerate(me["patch_ids"]):
            jobs.append(("patch", me, other, own, task_id, index))
        for task_id in me["delete_ids"]:
            jobs.append(("delete", me, other, own, task_id))

    patch_names: dict[tuple[str, int], str] = {}

    def run(job):
        try:
            run_job(job)
        except Exception as exc:  # noqa: BLE001 - report instead of aborting the storm
            failures.append(f"{job[0]} raised {type(exc).__name__}: {exc}")

    def run_job(job):
        kind, me, other, own = job[:4]
        token = me["token"]
        uid = me["uid"]

        if kind == "read_all":
            status, body = call("GET", "/task", token=token)
            check(status == 200, f"read_all -> {status}")
            if status == 200:
                ids = {t["id"] for t in body}
                foreign = ids - own
                check(not foreign, f"read_all leaked ids {sorted(foreign)[:5]} to {uid}")
                missing = set(me["read_ids"]) - ids
                check(not missing, f"read_all omitted {len(missing)} stable ids for {uid}")
        elif kind == "read_week":
            status, body = call("GET", "/task/week", token=token)
            check(status == 200, f"read_week -> {status}")
            if status == 200:
                ids = {t["id"] for t in body}
                foreign = ids - own
                check(not foreign, f"read_week leaked ids {sorted(foreign)[:5]} to {uid}")
                missing = set(me["read_ids"]) - ids
                check(not missing, f"read_week omitted {len(missing)} stable ids for {uid}")
        elif kind == "get_foreign":
            status, _ = call("GET", f"/task/{other['read_ids'][0]}", token=token)
            check(status == 404, f"foreign task read -> {status} (expected 404)")
        elif kind == "get_missing":
            status, _ = call("GET", "/task/99999999", token=token)
            check(status == 404, f"missing task read -> {status} (expected 404)")
        elif kind == "get_own":
            task_id = job[4]
            status, body = call("GET", f"/task/{task_id}", token=token)
            check(status == 200, f"get_own {task_id} -> {status}")
            if status == 200:
                check(body["id"] == task_id, f"get_own returned id {body['id']} for {task_id}")
        elif kind == "patch":
            task_id, index = job[4], job[5]
            new_name = f"patched-{index}-{threading.get_ident()}"
            patch_names[(uid, task_id)] = new_name
            status, body = call("PATCH", f"/task/{task_id}", {"name": new_name}, token=token)
            check(status == 200, f"patch {task_id} -> {status} {body}")
            if status == 200:
                check(body["id"] == task_id, f"patch returned id {body['id']} for {task_id}")
                check(body["name"] == new_name, f"patch returned {body['name']!r} for {new_name!r}")
        elif kind == "delete":
            task_id = job[4]
            status, body = call("DELETE", f"/task/{task_id}", token=token)
            check(status == 200, f"delete {task_id} -> {status} {body}")
            status, _ = call("GET", f"/task/{task_id}", token=token)
            check(status == 404, f"deleted task {task_id} still readable ({status})")

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=THREADS) as pool:
        list(pool.map(run, jobs))
    elapsed = time.perf_counter() - started
    print(f"    {len(jobs)} requests in {elapsed:.2f}s ({len(jobs) / elapsed:.0f}/s)")

    conn = get_db()
    try:
        for name, me in accounts.items():
            remaining = {
                row[0]
                for row in conn.execute(
                    "select id from task where user_id = ?", (me["uid"],)
                )
            }
            expected = set(me["read_ids"]) | set(me["patch_ids"])
            check(
                remaining == expected,
                f"{name}: expected {len(expected)} rows, found {len(remaining)} "
                f"(missing {len(expected - remaining)}, extra {len(remaining - expected)})",
            )

            stored = {
                row[0]: row[1]
                for row in conn.execute(
                    "select id, name from task where user_id = ?", (me["uid"],)
                )
            }
            for (uid, task_id), expected_name in patch_names.items():
                if uid != me["uid"]:
                    continue
                check(
                    stored.get(task_id) == expected_name,
                    f"{name}: task {task_id} stored {stored.get(task_id)!r}, "
                    f"expected {expected_name!r}",
                )

            owned_by_others = {
                row[0]
                for row in conn.execute(
                    "select id from task where user_id != ?", (me["uid"],)
                )
            }
            check(
                not (remaining & owned_by_others),
                f"{name}: rows from another user present in own set",
            )
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Phase 3: rollback isolation below the HTTP layer
# --------------------------------------------------------------------------

def phase_rollback_isolation() -> None:
    print("[3] rollback on one connection must not undo another connection")

    uid = user_id_of("alice")
    now = datetime.now(timezone.utc)

    def make_batch(prefix: str) -> list[TaskCreate]:
        return [
            TaskCreate(
                name=f"{prefix}-{i}",
                details=None,
                start_time=now + timedelta(hours=30 + i),
                end_time=now + timedelta(hours=30 + i, minutes=15),
            )
            for i in range(3)
        ]

    conn_a = get_db()
    conn_b = get_db()
    wrote = threading.Event()
    released = threading.Event()

    def writer():
        # A's batch is still uncommitted when B rolls back its own connection.
        with conn_a:
            data_task.create(conn_a, make_batch("survivor"), uid)
            wrote.set()
            released.wait(10)

    def failing_request():
        wrote.wait(10)
        # Before the fix this rolled back A's uncommitted rows as well.
        conn_b.rollback()
        released.set()
        try:
            with conn_b:
                data_task.create(conn_b, make_batch("doomed"), uid)
                raise RuntimeError("simulated handler failure")
        except RuntimeError:
            pass

    thread_a = threading.Thread(target=writer)
    thread_b = threading.Thread(target=failing_request)
    thread_a.start()
    thread_b.start()
    thread_a.join(15)
    thread_b.join(15)

    conn_a.close()
    conn_b.close()

    conn = get_db()
    try:
        survivors = conn.execute(
            "select count(*) from task where user_id = ? and name like 'survivor-%'",
            (uid,),
        ).fetchone()[0]
        doomed = conn.execute(
            "select count(*) from task where user_id = ? and name like 'doomed-%'",
            (uid,),
        ).fetchone()[0]
    finally:
        conn.close()

    check(survivors == 3, f"expected 3 surviving rows, found {survivors}")
    check(doomed == 0, f"expected 0 rows from the failed request, found {doomed}")


# --------------------------------------------------------------------------
# Phase 4: profile update and delete (archive + delete atomicity)
# --------------------------------------------------------------------------

def phase_user_endpoints() -> None:
    print("[4] profile update, duplicate-name conflict and account deletion")

    status, body = register("carol", "carol@example.com")
    check(status == 201, f"register carol -> {status} {body}")
    token = login("carol")

    status, body = call("GET", "/user/me", token=token)
    check(status == 200 and body["name"] == "carol", f"GET /user/me -> {status} {body}")

    status, body = call("PATCH", "/user/me?new_name=carol2", token=token)
    check(status == 200 and body["name"] == "carol2", f"PATCH /user/me -> {status} {body}")

    status, body = call("PATCH", "/user/me?new_name=alice", token=token)
    check(status == 409, f"PATCH /user/me to taken name -> {status} {body}")

    status, body = call("GET", "/user/me", token=token)
    check(
        status == 200 and body["name"] == "carol2",
        f"name changed despite 409: {status} {body}",
    )

    status, body = call("DELETE", "/user/me", token=token)
    check(status == 200, f"DELETE /user/me -> {status} {body}")

    status, _ = call("GET", "/user/me", token=token)
    check(status == 401, f"deleted user still authenticates -> {status}")

    conn = get_db()
    try:
        active = conn.execute(
            "select count(*) from user where email = 'carol@example.com'"
        ).fetchone()[0]
        archived = conn.execute(
            "select count(*) from xuser where email = 'carol@example.com'"
        ).fetchone()[0]
    finally:
        conn.close()

    check(active == 0, f"deleted user still in user table ({active} rows)")
    check(archived == 1, f"deleted user missing from xuser archive ({archived} rows)")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def run_checks() -> int:
    threading.Thread(target=SERVER.run, daemon=True).start()

    deadline = time.time() + 20
    while not SERVER.started:
        if time.time() > deadline:
            print("server did not start")
            return 1
        time.sleep(0.02)

    try:
        phase_duplicate_registration()
        phase_request_storm()
        phase_rollback_isolation()
        phase_user_endpoints()
    finally:
        SERVER.should_exit = True
        time.sleep(0.2)

    if failures:
        print(f"\nFAILED ({len(failures)} problems)")
        for failure in failures[:20]:
            print(f"  - {failure}")
        if len(failures) > 20:
            print(f"  ... and {len(failures) - 20} more")
        return 1

    print("\nPASSED: no 5xx, no cross-user rows, no lost or orphaned writes")
    return 0


if __name__ == "__main__":
    try:
        exit_code = run_checks()
    finally:
        shutil.rmtree(TMP_DIR, ignore_errors=True)
    sys.exit(exit_code)
