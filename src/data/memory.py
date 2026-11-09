"""Feedback, memories and memory history in the database.

The schema lives in backend/migrations/0008_behavioral_memory.sql. Every
query that reads or changes a user's rows filters by user_id. The caller
owns every transaction. The pgvector type and operator are always
schema-qualified (extensions.vector, OPERATOR(extensions.<=>)).
"""

from datetime import datetime

from psycopg.types.json import Jsonb

from data import Connection
from error import Missing
from model.memory import Feedback, Memory, MemoryScope

FEEDBACK_COLUMNS = "id, task_id, raw_text, context, created_at, status"
MEMORY_COLUMNS = (
    "id, memory_text, memory_type, scope, confidence, evidence_count, status,"
    " created_at, updated_at, last_observed_at, expires_at, superseded_by"
)


def _feedback(row) -> Feedback:
    return Feedback(id=row[0], task_id=row[1], raw_text=row[2], context=row[3] or {},
                    created_at=row[4], status=row[5])


def _memory(row) -> Memory:
    return Memory(
        id=row[0], memory_text=row[1], memory_type=row[2], scope=MemoryScope(**(row[3] or {})),
        confidence=row[4], evidence_count=row[5], status=row[6], created_at=row[7],
        updated_at=row[8], last_observed_at=row[9], expires_at=row[10], superseded_by=row[11],
    )


# --- feedback ------------------------------------------------------------------------

def create_feedback(conn: Connection, user_id: int, raw_text: str, task_id: int | None, context: dict) -> Feedback:
    row = conn.execute(
        f"""
        INSERT INTO user_feedback (user_id, task_id, raw_text, context)
        VALUES (%(user_id)s, %(task_id)s, %(raw_text)s, %(context)s)
        RETURNING {FEEDBACK_COLUMNS}
        """,
        {"user_id": user_id, "task_id": task_id, "raw_text": raw_text, "context": Jsonb(context)},
    ).fetchone()
    return _feedback(row)


def list_feedback(conn: Connection, user_id: int, task_id: int | None = None, limit: int = 50) -> list[Feedback]:
    rows = conn.execute(
        f"""
        SELECT {FEEDBACK_COLUMNS} FROM user_feedback
        WHERE user_id = %(user_id)s AND (%(task_id)s::bigint IS NULL OR task_id = %(task_id)s)
        ORDER BY created_at DESC, id DESC
        LIMIT %(limit)s
        """,
        {"user_id": user_id, "task_id": task_id, "limit": limit},
    ).fetchall()
    return [_feedback(row) for row in rows]


def claim_feedback(conn: Connection, feedback_id: int, max_attempts: int) -> tuple[int, int, Feedback] | None:
    """Mark one feedback as being processed, if it is due: (user_id,
    attempts so far, feedback), or None when it's done, being processed,
    not yet due for a retry, or out of attempts."""
    row = conn.execute(
        f"""
        UPDATE user_feedback
        SET status = 'processing', claimed_at = now(), attempts = attempts + 1
        WHERE id = %(id)s AND status IN ('pending', 'failed')
          AND next_attempt_at <= now() AND attempts < %(max)s
        RETURNING user_id, attempts, {FEEDBACK_COLUMNS}
        """,
        {"id": feedback_id, "max": max_attempts},
    ).fetchone()
    return (row[0], row[1], _feedback(row[2:])) if row else None


def mark_processed(conn: Connection, feedback_id: int) -> None:
    conn.execute(
        """UPDATE user_feedback SET status = 'processed', processed_at = now(), last_error = NULL
           WHERE id = %s""",
        (feedback_id,),
    )


def mark_failed(conn: Connection, feedback_id: int, error: str, next_attempt_at: datetime) -> None:
    conn.execute(
        """UPDATE user_feedback SET status = 'failed', last_error = %s, next_attempt_at = %s, claimed_at = NULL
           WHERE id = %s""",
        (error[:500], next_attempt_at, feedback_id),
    )


def recover_stuck(conn: Connection, older_than: datetime) -> int:
    """Feedback left 'processing' since before ``older_than`` (the process
    died mid-way) becomes due again."""
    return conn.execute(
        """UPDATE user_feedback SET status = 'pending', claimed_at = NULL, next_attempt_at = now()
           WHERE status = 'processing' AND claimed_at < %s""",
        (older_than,),
    ).rowcount


def due_feedback_ids(conn: Connection, max_attempts: int, limit: int) -> list[int]:
    rows = conn.execute(
        """SELECT id FROM user_feedback
           WHERE status IN ('pending', 'failed') AND next_attempt_at <= now() AND attempts < %s
           ORDER BY next_attempt_at, id LIMIT %s""",
        (max_attempts, limit),
    ).fetchall()
    return [row[0] for row in rows]


# --- memories ---------------------------------------------------------------------------

def list_memories(conn: Connection, user_id: int, statuses=("active", "disputed")) -> list[Memory]:
    rows = conn.execute(
        f"""
        SELECT {MEMORY_COLUMNS} FROM user_memories
        WHERE user_id = %(user_id)s AND status = ANY(%(statuses)s)
          AND (expires_at IS NULL OR expires_at > now())
        ORDER BY last_observed_at DESC, id DESC
        """,
        {"user_id": user_id, "statuses": list(statuses)},
    ).fetchall()
    return [_memory(row) for row in rows]


def get_for_update(conn: Connection, user_id: int, ids: list[int]) -> dict[int, Memory]:
    """The user's memories with these ids, locked for this transaction."""
    if not ids:
        return {}
    rows = conn.execute(
        f"SELECT {MEMORY_COLUMNS} FROM user_memories WHERE user_id = %s AND id = ANY(%s) FOR UPDATE",
        (user_id, list(ids)),
    ).fetchall()
    return {row[0]: _memory(row) for row in rows}


def candidates(conn: Connection, user_id: int, query: str | None, limit: int = 300) -> list[tuple[Memory, float | None]]:
    """The user's active, unexpired memories, most recently observed first,
    each with its cosine distance to ``query`` (pgvector text), or None when
    there is no query or the memory has no embedding yet."""
    rows = conn.execute(
        f"""
        SELECT {MEMORY_COLUMNS},
               CASE WHEN embedding IS NULL OR %(query)s::text IS NULL THEN NULL
                    ELSE embedding OPERATOR(extensions.<=>) %(query)s::extensions.vector END
        FROM user_memories
        WHERE user_id = %(user_id)s AND status = 'active'
          AND (expires_at IS NULL OR expires_at > now())
        ORDER BY last_observed_at DESC, id DESC
        LIMIT %(limit)s
        """,
        {"user_id": user_id, "query": query, "limit": limit},
    ).fetchall()
    return [(_memory(row[:12]), row[12]) for row in rows]


def insert_memory(conn: Connection, user_id: int, *, memory_text: str, memory_type: str, scope: MemoryScope,
                  confidence: float, expires_at: datetime | None) -> Memory:
    row = conn.execute(
        f"""
        INSERT INTO user_memories (user_id, memory_text, memory_type, scope, confidence, expires_at)
        VALUES (%(user_id)s, %(text)s, %(type)s, %(scope)s, %(confidence)s, %(expires_at)s)
        RETURNING {MEMORY_COLUMNS}
        """,
        {"user_id": user_id, "text": memory_text, "type": memory_type,
         "scope": Jsonb(scope.model_dump(exclude_none=True)), "confidence": confidence, "expires_at": expires_at},
    ).fetchone()
    return _memory(row)


def update_memory(conn: Connection, user_id: int, memory_id: int, **fields) -> Memory:
    """Set ``fields`` (column=value); a changed text clears the embedding so
    it is made again."""
    params = dict(fields)
    if "scope" in params:
        params["scope"] = Jsonb(params["scope"].model_dump(exclude_none=True))
    sets = [f"{key} = %({key})s" for key in params]
    if "memory_text" in params:
        sets.append("embedding = NULL")
    sets.append("updated_at = now()")
    row = conn.execute(
        f"""
        UPDATE user_memories SET {", ".join(sets)}
        WHERE id = %(id)s AND user_id = %(user_id)s
        RETURNING {MEMORY_COLUMNS}
        """,
        {**params, "id": memory_id, "user_id": user_id},
    ).fetchone()
    if row is None:
        raise Missing(msg=f"Memory {memory_id} not found")
    return _memory(row)


def delete_memory(conn: Connection, user_id: int, memory_id: int) -> None:
    curs = conn.execute("DELETE FROM user_memories WHERE id = %s AND user_id = %s", (memory_id, user_id))
    if curs.rowcount != 1:
        raise Missing(msg=f"Memory {memory_id} not found")


def add_history(conn: Connection, entries: list[dict]) -> None:
    """Record many changes in one round trip. Each entry: memory_id,
    feedback_id, operation, previous_value, new_value."""
    if not entries:
        return
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO user_memory_history (memory_id, feedback_id, operation, previous_value, new_value)
               VALUES (%(memory_id)s, %(feedback_id)s, %(operation)s, %(previous_value)s, %(new_value)s)""",
            [{**entry,
              "previous_value": Jsonb(entry["previous_value"]) if entry.get("previous_value") is not None else None,
              "new_value": Jsonb(entry["new_value"]) if entry.get("new_value") is not None else None}
             for entry in entries],
        )


def history(conn: Connection, user_id: int, memory_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT h.operation, h.feedback_id, h.previous_value, h.new_value, h.created_at
           FROM user_memory_history h JOIN user_memories m ON m.id = h.memory_id
           WHERE m.user_id = %s AND h.memory_id = %s ORDER BY h.created_at, h.id""",
        (user_id, memory_id),
    ).fetchall()
    return [{"operation": r[0], "feedback_id": r[1], "previous_value": r[2], "new_value": r[3], "created_at": r[4]}
            for r in rows]


def unembedded(conn: Connection, limit: int, user_id: int | None = None) -> list[tuple[int, str, MemoryScope]]:
    """(id, memory_text, scope) of memories still without an embedding."""
    rows = conn.execute(
        """SELECT id, memory_text, scope FROM user_memories
           WHERE embedding IS NULL AND status <> 'superseded' AND (%(user_id)s::bigint IS NULL OR user_id = %(user_id)s)
           ORDER BY id LIMIT %(limit)s""",
        {"user_id": user_id, "limit": limit},
    ).fetchall()
    return [(row[0], row[1], MemoryScope(**(row[2] or {}))) for row in rows]


def set_embeddings(conn: Connection, vectors: list[tuple[int, str, str]]) -> None:
    """Store (id, memory_text, pgvector text) in one round trip. A memory
    whose text changed since it was read keeps waiting for a new one."""
    if not vectors:
        return
    with conn.cursor() as cur:
        cur.executemany(
            """UPDATE user_memories SET embedding = %s::extensions.vector
               WHERE id = %s AND memory_text = %s""",
            [(vector, memory_id, text) for memory_id, text, vector in vectors],
        )
