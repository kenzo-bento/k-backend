"""search_memories: the scheduler's way to look further into what K. has
learned about the user, beyond the memories its profile already lists.

Built so it costs little and runs rarely:
- No model call inside: one batched embedding (at most EMBED_TIMEOUT, then
  a keyword and activity search instead) and one query per question.
- Up to 3 questions in one call, so one turn covers everything.
- One call per scheduler run (PER_TOOL_LIMITS in agents.factory).
- Memories the plan was already given (service.memory.SHOWN_MEMORIES) are
  left out, so an empty answer means there is nothing more.
- Answers are cached for a few minutes per user and question, so the
  schedulers running in parallel on one request don't repeat the work.
"""

import asyncio
import time

from langchain.tools import ToolRuntime, tool

import data.memory as memory_data
import service.embeddings as embeddings
import service.memory as memory_service
from agents.factory import AgentContext
from data import get_db

MAX_QUERIES = 3
MAX_RESULTS = 8
CACHE_SECONDS = 300
_CACHE_SIZE = 256

# (user_id, questions, activity) -> (time, memory ids in order)
_cache: dict[tuple, tuple[float, list[int]]] = {}


def _cached(key) -> list[int] | None:
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    _cache.pop(key, None)
    return None


def _remember(key, ids: list[int]) -> None:
    if len(_cache) >= _CACHE_SIZE:
        _cache.pop(next(iter(_cache)))
    _cache[key] = (time.monotonic(), ids)


def _keyword_hits(memories, words: set[str], activity: str) -> list[int]:
    """Without vectors: memories for that activity, then ones that share a
    word with the questions, strongest first."""
    hits = []
    for memory in memories:
        text = memory.memory_text.lower()
        same_activity = activity and memory_service.normalize_activity(memory.scope.activity) == activity
        if same_activity or any(word in text for word in words):
            hits.append((not same_activity, -memory.confidence, memory.id))
    return [memory_id for *_, memory_id in sorted(hits)]


async def _search(user_id: int, questions: list[str], activity: str) -> list[int]:
    vectors = None
    texts = [memory_service.query_text([activity] if activity else [], q) for q in questions]
    try:
        vectors = await asyncio.wait_for(embeddings.embed(texts, task="query"), memory_service.EMBED_TIMEOUT)
    except (embeddings.EmbeddingUnavailable, asyncio.TimeoutError):
        vectors = None

    conn = get_db()
    try:
        if vectors is None:
            words = {w for q in questions for w in q.lower().split() if len(w) > 3}
            memories = [m for m, _ in memory_data.candidates(conn, user_id, None)]
            return _keyword_hits(memories, words, activity)
        best: dict[int, float] = {}
        for vector in vectors:
            for memory, distance in memory_data.candidates(conn, user_id, embeddings.to_sql(vector)):
                if distance is not None:
                    best[memory.id] = min(distance, best.get(memory.id, 2.0))
        return [memory_id for memory_id, _ in sorted(best.items(), key=lambda pair: pair[1])]
    finally:
        conn.close()


@tool
async def search_memories(
    runtime: ToolRuntime[AgentContext],
    questions: list[str],
    activity: str | None = None,
) -> list[dict] | str:
    """Look further into what K. has learned about this user from their
    feedback, when the memories already in your profile don't cover
    something you need, such as how long a kind of work takes them or when
    it suits them.

    Call it at most once per plan, with all your questions together (up to
    3 short ones, like "how long essays take"), ideally in the same turn as
    another tool call. ``activity`` narrows it to one kind of work, like
    "essays". Returns up to 8 memories you weren't already given; an empty
    list means there is nothing more to know.
    """
    user_id = int(runtime.context["user_id"])
    questions = [" ".join(q.split()) for q in questions if q and q.strip()][:MAX_QUERIES]
    if not questions:
        return "Give at least one question."
    activity = memory_service.normalize_activity(activity)

    key = (user_id, tuple(q.lower() for q in questions), activity)
    ids = _cached(key)
    if ids is None:
        ids = await _search(user_id, questions, activity)
        _remember(key, ids)

    shown = memory_service.SHOWN_MEMORIES.get()
    wanted = [memory_id for memory_id in ids if memory_id not in shown][:MAX_RESULTS]
    if not wanted:
        return []

    conn = get_db()
    try:
        by_id = {m.id: m for m, _ in memory_data.candidates(conn, user_id, None)}
    finally:
        conn.close()
    return [
        {
            "memory": by_id[i].memory_text,
            "kind": memory_service.TYPE_LABELS[by_id[i].memory_type],
            "applies_to": by_id[i].scope.activity or by_id[i].scope.category or by_id[i].scope.level,
            "certainty": memory_service._certainty(by_id[i]),
        }
        for i in wanted if i in by_id
    ]
