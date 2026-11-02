import json
from datetime import datetime, timezone
from sqlite3 import Connection

from model.evaluation import WeeklyEvaluation, WeeklyEvaluationCreate


METRICS = (
    "workload_distribution",
    "scheduling_efficiency",
    "priority_alignment",
    "behavioral_realism",
    "preference_alignment",
)


def create_tables(conn: Connection) -> None:
    # Each MetricScore is flattened into <metric>_score and
    # <metric>_explanation. List fields are stored as JSON text.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS weekly_evaluation (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            overall_score REAL NOT NULL,
            workload_distribution_score REAL NOT NULL,
            workload_distribution_explanation TEXT NOT NULL,
            scheduling_efficiency_score REAL NOT NULL,
            scheduling_efficiency_explanation TEXT NOT NULL,
            priority_alignment_score REAL NOT NULL,
            priority_alignment_explanation TEXT NOT NULL,
            behavioral_realism_score REAL NOT NULL,
            behavioral_realism_explanation TEXT NOT NULL,
            preference_alignment_score REAL NOT NULL,
            preference_alignment_explanation TEXT NOT NULL,
            strengths TEXT NOT NULL,
            weaknesses TEXT NOT NULL,
            findings TEXT NOT NULL,
            recurring_patterns TEXT NOT NULL,
            confidence REAL NOT NULL,
            insufficient_evidence INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS weekly_evaluation_user
        ON weekly_evaluation (user_id, created_at)
    """)


def model_to_dict(evaluation: WeeklyEvaluationCreate) -> dict:
    """Flatten an evaluation into column values."""
    data = evaluation.model_dump(mode="json")
    params = {
        "overall_score": data["overall_score"],
        "confidence": data["confidence"],
        "insufficient_evidence": int(data["insufficient_evidence"]),
    }

    for metric in METRICS:
        params[f"{metric}_score"] = data[metric]["score"]
        params[f"{metric}_explanation"] = data[metric]["explanation"]

    for field in ("strengths", "weaknesses", "findings", "recurring_patterns"):
        params[field] = json.dumps(data[field])

    return params


def create(conn: Connection, user_id: int, evaluation: WeeklyEvaluationCreate) -> int:
    """Insert the user's evaluation; the caller owns the transaction.

    Returns the new evaluation's id.
    """
    params = model_to_dict(evaluation)
    params["user_id"] = user_id
    params["created_at"] = datetime.now(timezone.utc).isoformat()

    columns = ", ".join(params)
    values = ", ".join(f":{key}" for key in params)

    curs = conn.execute(
        f"INSERT INTO weekly_evaluation ({columns}) VALUES ({values})",
        params,
    )

    return curs.lastrowid
