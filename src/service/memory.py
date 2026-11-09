"""Behavioral memory: feedback in, memories out, memories back into plans.

1. ``submit_feedback`` stores the user's words as written, with a snapshot
   of the item they're about, and returns at once.
2. ``process_feedback`` runs after the response (and again from ``sweep``
   until it succeeds): it finds the user's related memories, asks the
   extraction agent (Haiku) what the feedback teaches, validates the
   proposal (``reconcile``) and commits it in one transaction with the
   history, then embeds the memories it touched. A failure leaves the
   feedback stored and due for a retry, with backoff.
3. ``planning_context`` is what the planner reads: the user's memories for
   a characterized request, chosen by structure first (``select``): general
   ones, temporary circumstances, and those for the request's activities and
   categories always; the rest only to fill spare room, ranked by vector
   similarity. Usually one query and no embedding call; never a model call.
   The scheduler can look further with the ``search_memories`` tool.

Every query filters by user_id; memories of one user are never read for
another.
"""

import asyncio
import contextvars
import logging
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

import data.memory as data
import service.embeddings as embeddings
from data import Connection, get_db
from error import Missing
from helper.json import to_json
from model.memory import (
    Feedback, FeedbackCreate, Memory, MemoryOperation, MemoryProposal, MemoryScope,
)

logger = logging.getLogger(__name__)

# Retries: attempts, the wait after each failure, and when a claim is stale.
MAX_ATTEMPTS = 6
STUCK_AFTER = timedelta(minutes=10)
SWEEP_BATCH = 50
EMBED_BATCH = 50

# Confidence rules the extraction agent's proposals are held to.
INFERRED_CAP = 0.6       # a pattern seen once isn't more than "likely"
EXPLICIT_FLOOR = 0.8     # the user's own rule is sure
CONFIDENCE_CAP = 0.97
REINFORCE_STEP = 0.25    # each new piece of evidence closes this much of the gap to 1
CONTRADICT_FACTOR = 0.5
TEMPORARY_DEFAULT_DAYS = 7
TEMPORARY_MAX_DAYS = 30

# Retrieval.
RELATED_LIMIT = 20       # shown to the extraction agent
PLANNING_LIMIT = 25      # shown to the schedulers and the reviewer
RECENCY_DAYS = 60
EMBED_TIMEOUT = 1.0      # seconds; past this, retrieval goes on without a vector

# The memories the current plan was given up front (planning_context), so
# search_memories doesn't hand them back. Set by the feedback loop; the
# scheduler tasks it starts inherit it.
SHOWN_MEMORIES: contextvars.ContextVar[frozenset[int]] = contextvars.ContextVar(
    "shown_memories", default=frozenset())


class ExtractionFailed(Exception):
    """The extraction agent didn't return a usable proposal."""


def backoff(attempts: int) -> timedelta:
    """Wait before retry ``attempts`` + 1: 2, 4, 8 ... minutes, at most 6 hours."""
    return timedelta(minutes=min(2 ** attempts, 360))


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- 1. feedback in ----------------------------------------------------------------------

def _item_context(conn: Connection, user_id: int, body: FeedbackCreate) -> tuple[int | None, dict]:
    """(task_id, a snapshot of the item the feedback is about). Raises
    Missing if it isn't the user's."""
    if body.task_id is not None:
        import data.task as task_data
        task = task_data.get_one(conn, body.task_id, user_id)
        minutes = round((task.end_time - task.start_time).total_seconds() / 60)
        return task.id, {
            "kind": "task", "name": task.name, "category": task.category, "priority": task.priority,
            "fixed": task.fixed, "completed": task.completed, "planned_minutes": minutes,
            "start_time": task.start_time.isoformat(), "end_time": task.end_time.isoformat(),
        }
    item = body.item
    if item is None:
        return None, {}
    if item.kind == "occurrence" and item.recurring_task_id and item.occurrence_date:
        import data.recurring as recurring_data
        import service.recurring as recurring
        rule = recurring_data.get_one(conn, item.recurring_task_id, user_id)
        occurrence = recurring.get_occurrence(conn, user_id, rule, item.occurrence_date)
        if occurrence is None:
            raise Missing(msg="That occurrence isn't on your calendar")
        minutes = round((occurrence.end_time - occurrence.start_time).total_seconds() / 60)
        return None, {
            "kind": "occurrence", "name": occurrence.name, "category": occurrence.category,
            "recurring_task_id": rule.id, "occurrence_date": item.occurrence_date.isoformat(),
            "completed": occurrence.completed, "planned_minutes": minutes,
            "start_time": occurrence.start_time.isoformat(), "end_time": occurrence.end_time.isoformat(),
        }
    if item.kind == "all_day" and item.all_day_task_id:
        import data.all_day as all_day_data
        task = all_day_data.get_one(conn, item.all_day_task_id, user_id)
        return None, {
            "kind": "all_day", "name": task.name, "category": task.category, "all_day_task_id": task.id,
            "start_date": task.start_date.isoformat(), "end_date": task.end_date.isoformat(),
            "completed": task.completed,
        }
    raise ValueError("Say which item the feedback is about")


def submit_feedback(conn: Connection, user_id: int, body: FeedbackCreate) -> Feedback:
    """Store the feedback as written. Processing happens afterwards
    (``process_feedback``); this never waits on a model."""
    task_id, context = _item_context(conn, user_id, body)
    with conn:
        return data.create_feedback(conn, user_id, body.raw_text.strip(), task_id, context)


# --- 2. feedback → memories ---------------------------------------------------------------

async def process_feedback(feedback_id: int) -> str:
    """Process one feedback on a connection of its own, if it is due.
    Returns "processed", "failed" (stored for a retry) or "skipped"."""
    conn = get_db()
    try:
        with conn:
            claimed = data.claim_feedback(conn, feedback_id, MAX_ATTEMPTS)
        if claimed is None:
            return "skipped"
        user_id, attempts, feedback = claimed
        try:
            await _process(conn, user_id, feedback)
        except Exception as exc:
            logger.exception("Memory extraction failed for feedback %s (attempt %s)", feedback_id, attempts)
            conn.rollback()
            with conn:
                data.mark_failed(conn, feedback_id, f"{type(exc).__name__}: {exc}", _now() + backoff(attempts))
            return "failed"
        return "processed"
    finally:
        conn.close()


async def _process(conn: Connection, user_id: int, feedback: Feedback) -> None:
    category = feedback.context.get("category")
    activity_hint = feedback.context.get("name")
    query = await _embed_query(query_text([activity_hint] if activity_hint else [], feedback.raw_text))
    related = select(data.candidates(conn, user_id, embeddings.to_sql(query)),
                     categories=[category] if category else [], limit=RELATED_LIMIT)

    proposal = await _extract(user_id, feedback, related)

    with conn:
        reconcile(conn, user_id, feedback, proposal)
        data.mark_processed(conn, feedback.id)

    # Best effort: what isn't embedded now, the sweep embeds later.
    await embed_pending(conn, user_id=user_id)


async def _extract(user_id: int, feedback: Feedback, related: list[Memory]) -> MemoryProposal:
    from agents.memory_extractor import memory_extractor_agent

    memories = "\n".join(
        f"- id {m.id} [{m.memory_type}, scope {to_json(m.scope.model_dump(exclude_none=True))}, "
        f"confidence {m.confidence:.2f}, seen {m.evidence_count}x]: {m.memory_text}"
        for m in related
    ) or "(none)"
    result = await memory_extractor_agent.ainvoke(
        {"messages": [{"role": "user", "content": f"""
    Today: {date.today().isoformat()}.

    The user's feedback:
    {feedback.raw_text}

    What it's about (as it was when they wrote it):
    {to_json(feedback.context) if feedback.context else "No particular task."}

    The user's existing memories that may be related:
    {memories}
    """}]},
        context={"user_id": str(user_id), "timezone": "UTC"},
    )
    proposal = result.get("structured_response")
    if not isinstance(proposal, MemoryProposal):
        raise ExtractionFailed(f"No valid MemoryProposal: {proposal!r}")
    return proposal


# --- validating and committing a proposal ---------------------------------------------------

def _normal(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", " ".join(text.lower().split()))


def _snapshot(memory: Memory) -> dict:
    return {"memory_text": memory.memory_text, "memory_type": memory.memory_type,
            "scope": memory.scope.model_dump(exclude_none=True), "confidence": round(memory.confidence, 3),
            "evidence_count": memory.evidence_count, "status": memory.status}


def _confidence(op: MemoryOperation) -> float:
    """The confidence a new statement gets, whatever the agent proposed:
    explicit preferences are sure, a single inference is at most likely."""
    if op.memory_type == "explicit_preference":
        return min(CONFIDENCE_CAP, max(op.confidence, EXPLICIT_FLOOR))
    if op.memory_type == "temporary_circumstance":
        return min(op.confidence, 0.9)
    return min(op.confidence, INFERRED_CAP)


def _expires(op: MemoryOperation) -> datetime | None:
    """Temporary circumstances end, within TEMPORARY_MAX_DAYS; nothing else does."""
    if op.memory_type != "temporary_circumstance":
        return None
    today = _now().date()
    last = op.expires_on or today + timedelta(days=TEMPORARY_DEFAULT_DAYS)
    last = min(max(last, today), today + timedelta(days=TEMPORARY_MAX_DAYS))
    return datetime.combine(last + timedelta(days=1), time(), tzinfo=timezone.utc)


def _scope(scope: MemoryScope, feedback: Feedback) -> MemoryScope:
    """A scope that names what it applies to, or general."""
    if scope.level == "task":
        task_id = scope.task_id or feedback.task_id
        if task_id is None:
            return MemoryScope()
        return MemoryScope(level="task", task_id=task_id, category=scope.category, activity=scope.activity)
    if scope.level == "category":
        return MemoryScope(level="category", category=scope.category) if scope.category else MemoryScope()
    if scope.level == "activity":
        activity = (scope.activity or "").strip().lower()
        return MemoryScope(level="activity", activity=activity, category=scope.category) if activity else MemoryScope()
    return MemoryScope()


@dataclass
class Reconciled:
    created: list[int]
    changed: list[int]
    skipped: list[str]


def reconcile(conn: Connection, user_id: int, feedback: Feedback, proposal: MemoryProposal) -> Reconciled:
    """Apply a validated proposal; the caller owns the transaction.

    Operations on memories the user doesn't have, on superseded ones, or a
    second operation on the same memory, are skipped. A "create" that
    repeats an active memory word for word reinforces it instead. Inferred
    evidence never supersedes or disputes an explicit preference: it is
    recorded in the history, and the preference stands.
    """
    now = _now()
    active_by_text = {_normal(m.memory_text): m for m in data.list_memories(conn, user_id, ("active",))}

    operations = []
    for op in proposal.operations:
        if op.operation == "create":
            duplicate = active_by_text.get(_normal(op.memory_text))
            if duplicate is not None:
                op = op.model_copy(update={"operation": "reinforce", "memory_id": duplicate.id})
        operations.append(op)

    targets = data.get_for_update(conn, user_id, [op.memory_id for op in operations if op.memory_id is not None])
    result = Reconciled(created=[], changed=[], skipped=[])
    history: list[dict] = []
    done: set[int] = set()

    def record(memory_id, operation, previous=None, new=None):
        history.append({"memory_id": memory_id, "feedback_id": feedback.id, "operation": operation,
                        "previous_value": previous, "new_value": new})

    def create(op: MemoryOperation) -> Memory:
        memory = data.insert_memory(conn, user_id, memory_text=op.memory_text.strip(), memory_type=op.memory_type,
                                    scope=_scope(op.scope, feedback), confidence=_confidence(op),
                                    expires_at=_expires(op))
        record(memory.id, "created", None, _snapshot(memory))
        result.created.append(memory.id)
        return memory

    for op in operations:
        if op.operation == "create":
            create(op)
            continue

        target = targets.get(op.memory_id)
        if target is None or target.status == "superseded" or op.memory_id in done:
            result.skipped.append(f"{op.operation} {op.memory_id}")
            continue
        done.add(target.id)
        before = _snapshot(target)
        explicit_target = target.memory_type == "explicit_preference"
        explicit_op = op.memory_type == "explicit_preference"

        if op.operation == "reinforce":
            changed = data.update_memory(
                conn, user_id, target.id, status="active", evidence_count=target.evidence_count + 1,
                confidence=min(CONFIDENCE_CAP, target.confidence + (1 - target.confidence) * REINFORCE_STEP),
                last_observed_at=now,
            )
            record(target.id, "reinforced", before, _snapshot(changed))

        elif op.operation == "update":
            # The user saying it outright makes it explicit; never the reverse.
            memory_type = "explicit_preference" if explicit_op or explicit_target else op.memory_type
            changed = data.update_memory(
                conn, user_id, target.id, memory_text=op.memory_text.strip(), memory_type=memory_type,
                scope=_scope(op.scope, feedback), evidence_count=target.evidence_count + 1,
                confidence=max(target.confidence, _confidence(op.model_copy(update={"memory_type": memory_type}))),
                last_observed_at=now, status="active",
            )
            record(target.id, "updated", before, _snapshot(changed))

        elif op.operation == "contradict" or (op.operation == "supersede" and explicit_target and not explicit_op):
            if explicit_target and not explicit_op:
                # The user's own rule stands against inferred evidence.
                record(target.id, "contradicted", before,
                       {"kept": True, "reason": op.reason or "inferred evidence against an explicit preference"})
            else:
                changed = data.update_memory(conn, user_id, target.id, status="disputed",
                                             confidence=target.confidence * CONTRADICT_FACTOR)
                record(target.id, "contradicted", before, _snapshot(changed))

        elif op.operation == "supersede":
            replacement = create(op)
            changed = data.update_memory(conn, user_id, target.id, status="superseded",
                                         superseded_by=replacement.id)
            record(target.id, "superseded", before, {**_snapshot(changed), "superseded_by": replacement.id})

        result.changed.append(target.id)

    data.add_history(conn, history)
    return result


# --- embeddings ------------------------------------------------------------------------
# Memories and queries are phrased alike before they're embedded ("When
# scheduling studying: ..."), so similarity compares like with like rather
# than a request with a statement about the user.

def _scope_phrase(scope: MemoryScope) -> str:
    if scope.level == "activity" and scope.activity:
        return scope.activity
    if scope.level == "category" and scope.category:
        return f"{scope.category} items"
    if scope.level == "task":
        return "this task"
    return "anything"


def document_text(memory_text: str, scope: MemoryScope) -> str:
    """How a memory is embedded."""
    return f"When scheduling {_scope_phrase(scope)}: {memory_text}"


def query_text(items: list[str], request: str = "") -> str:
    """How a request (or a feedback) is embedded."""
    about = ", ".join(i for i in items if i) or "anything"
    return f"When scheduling {about}: {request}".strip()


async def _embed_query(text: str) -> list[float] | None:
    """One query vector, or None when embeddings are unavailable or take
    longer than EMBED_TIMEOUT (retrieval then goes on by structure)."""
    try:
        [vector] = await asyncio.wait_for(embeddings.embed([text], task="query"), EMBED_TIMEOUT)
        return vector
    except (embeddings.EmbeddingUnavailable, asyncio.TimeoutError):
        return None


async def embed_pending(conn: Connection, user_id: int | None = None, limit: int = 200) -> int:
    """Embed memories that have no embedding yet, in batches. Returns how
    many were stored; 0 when embeddings are unavailable (retried later)."""
    pending = data.unembedded(conn, limit, user_id=user_id)
    stored = 0
    for start in range(0, len(pending), EMBED_BATCH):
        batch = pending[start:start + EMBED_BATCH]
        try:
            vectors = await embeddings.embed([document_text(text, scope) for _, text, scope in batch], task="document")
        except embeddings.EmbeddingUnavailable:
            return stored
        with conn:
            data.set_embeddings(conn, [(memory_id, text, embeddings.to_sql(vector))
                                       for (memory_id, text, _), vector in zip(batch, vectors)])
        stored += len(batch)
    return stored


# --- 3. memories → plans ---------------------------------------------------------------

def normalize_activity(activity: str | None) -> str:
    """'Essays' and 'essay' match; so do 'Problem sets' and 'problem set'."""
    text = " ".join((activity or "").lower().split())
    return text[:-1] if len(text) > 3 and text.endswith("s") and not text.endswith("ss") else text


def _matches(memory: Memory, activities: set[str], categories: set[str]) -> bool:
    """Whether a memory applies to the request by structure alone."""
    scope = memory.scope
    if scope.level == "general" or memory.memory_type == "temporary_circumstance":
        return True
    if scope.level == "activity":
        return normalize_activity(scope.activity) in activities
    if scope.level == "category":
        return scope.category in categories
    return False


def _strength(memory: Memory, now: datetime) -> float:
    days = max(0.0, (now - memory.last_observed_at).total_seconds() / 86400)
    return memory.confidence * (0.5 + 0.5 * math.exp(-days / RECENCY_DAYS))


def select(candidates: list[tuple[Memory, float | None]], *, activities=(), categories=(),
           limit: int = PLANNING_LIMIT, now: datetime | None = None) -> list[Memory]:
    """The memories for a request, best first.

    Structure decides first: memories that apply generally, temporary
    circumstances, and those for the request's activities or categories are
    always in, explicit preferences first, then by confidence and recency.
    Other memories (another activity, one task) only fill spare room, ranked
    by vector similarity to the request; with no vector they are left out.
    There is no similarity threshold: it only orders what's left over.
    """
    now = now or _now()
    activities = {normalize_activity(a) for a in activities if a}
    categories = {c for c in categories if c}

    matched, others = [], []
    for memory, distance in candidates:
        if _matches(memory, activities, categories):
            matched.append(memory)
        elif distance is not None:
            others.append((distance, memory))

    matched.sort(key=lambda m: (m.memory_type != "explicit_preference", -_strength(m, now), -m.id))
    chosen = matched[:limit]
    others.sort(key=lambda pair: (pair[0], -pair[1].id))
    chosen += [memory for _, memory in others[:limit - len(chosen)]]
    return chosen


def needs_vector(candidates: list[tuple[Memory, float | None]], activities=(), categories=(),
                 limit: int = PLANNING_LIMIT) -> bool:
    """Whether a vector could change the selection: some memories don't
    match by structure and there is room for them."""
    activities = {normalize_activity(a) for a in activities if a}
    categories = {c for c in categories if c}
    matched = sum(1 for m, _ in candidates if _matches(m, activities, categories))
    return matched < limit and matched < len(candidates)


def _certainty(memory: Memory) -> str:
    word = "sure" if memory.confidence >= 0.8 else "likely" if memory.confidence >= 0.5 else "tentative"
    return f"{word}, seen {memory.evidence_count} times" if memory.evidence_count > 1 else word


TYPE_LABELS = {
    "explicit_preference": "explicit preference",
    "inferred_preference": "inferred preference",
    "behavioral_observation": "observation",
    "duration_observation": "duration",
    "temporary_circumstance": "for now",
}


def format_for_planning(memories: list[Memory]) -> str:
    """The memories as a section of the profile the planner reads."""
    if not memories:
        return ""
    lines = []
    for m in memories:
        scope = m.scope.activity or m.scope.category or ("this task" if m.scope.level == "task" else "general")
        until = f", until {m.expires_at.date().isoformat()}" if m.expires_at else ""
        lines.append(f"- [{TYPE_LABELS[m.memory_type]} · {scope} · {_certainty(m)}{until}] {m.memory_text}")
    return """

    What K. has learned from this user's feedback, most relevant first:
    """ + "\n    ".join(lines) + """
    How to use them: explicit preferences are the user's own rules, so follow
    them unless the request or a fixed commitment says otherwise. Inferred
    preferences and observations are soft: let them settle close choices,
    never override the request, a fixed item or an explicit preference.
    Size similar work with the duration notes. "For now" items apply only
    until their date."""


def request_terms(characterized) -> tuple[list[str], list[str], list[str]]:
    """(activities, categories, item names) of a characterized request."""
    drafts = [*characterized.new_tasks, *characterized.new_all_day_tasks]
    activities = list(characterized.activities)
    categories = sorted({d.category for d in drafts})
    names = [d.name for d in drafts] + [t.quote for t in characterized.targets]
    return activities, categories, names


async def planning_context(user_id: int, characterized) -> tuple[str, frozenset[int]]:
    """The memory section for planning a characterized request, and the ids
    of the memories in it. Usually one query and no embedding: Gemini is
    asked only when some memories don't match by structure and there is
    room for them. Never raises: if anything fails, planning goes ahead
    without memories."""
    try:
        activities, categories, names = request_terms(characterized)
        conn = get_db()
        try:
            candidates = data.candidates(conn, user_id, None)
            if needs_vector(candidates, activities, categories):
                query = await _embed_query(query_text(activities + names, characterized.original_prompt))
                if query is not None:
                    candidates = data.candidates(conn, user_id, embeddings.to_sql(query))
        finally:
            conn.close()
        memories = select(candidates, activities=activities, categories=categories)
        return format_for_planning(memories), frozenset(m.id for m in memories)
    except Exception:
        logger.exception("Loading memories for planning failed for user %s", user_id)
        return "", frozenset()


def profiler_context(conn: Connection, user_id: int) -> str:
    """Every active memory, for the weekly profiler."""
    memories = data.list_memories(conn, user_id, ("active",))
    return format_for_planning(memories[:40]) if memories else ""


# --- the user's own view -------------------------------------------------------------------

def list_memories(conn: Connection, user_id: int) -> list[Memory]:
    return data.list_memories(conn, user_id, ("active", "disputed"))


def forget(conn: Connection, user_id: int, memory_id: int) -> None:
    """Delete a memory (and its history) at the user's request."""
    with conn:
        data.delete_memory(conn, user_id, memory_id)


def list_feedback(conn: Connection, user_id: int, task_id: int | None = None) -> list[Feedback]:
    return data.list_feedback(conn, user_id, task_id)


# --- retries -------------------------------------------------------------------------------

async def sweep_async() -> dict[str, int]:
    """Retry feedback that failed or was left mid-way, and embed memories
    that are still without an embedding."""
    counts = {"recovered": 0, "processed": 0, "failed": 0, "embedded": 0}
    conn = get_db()
    try:
        with conn:
            counts["recovered"] = data.recover_stuck(conn, _now() - STUCK_AFTER)
        ids = data.due_feedback_ids(conn, MAX_ATTEMPTS, SWEEP_BATCH)
    finally:
        conn.close()

    for feedback_id in ids:
        outcome = await process_feedback(feedback_id)
        if outcome in counts:
            counts[outcome] += 1

    conn = get_db()
    try:
        counts["embedded"] = await embed_pending(conn)
    finally:
        conn.close()
    return counts


def sweep() -> dict[str, int]:
    """``sweep_async`` for the scheduler's worker threads."""
    counts = asyncio.run(sweep_async())
    if any(counts.values()):
        logger.info("Memory sweep: %s", counts)
    return counts
