from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from data import Connection
from model.evaluation import WeeklyEvaluation, WeeklyEvaluationCreate


METRICS = (
    "workload_distribution",
    "scheduling_efficiency",
    "priority_alignment",
    "behavioral_realism",
    "preference_alignment",
)

# The schema lives in backend/migrations. Each MetricScore is flattened into
# <metric>_score and <metric>_explanation. List fields are stored as jsonb.


def model_to_dict(evaluation: WeeklyEvaluationCreate) -> dict:
    """Flatten an evaluation into column values."""
    data = evaluation.model_dump(mode="json")
    params = {
        "overall_score": data["overall_score"],
        "confidence": data["confidence"],
        "insufficient_evidence": data["insufficient_evidence"],
    }

    for metric in METRICS:
        params[f"{metric}_score"] = data[metric]["score"]
        params[f"{metric}_explanation"] = data[metric]["explanation"]

    for field in ("strengths", "weaknesses", "findings", "recurring_patterns"):
        params[field] = Jsonb(data[field])

    return params


def create(conn: Connection, user_id: int, evaluation: WeeklyEvaluationCreate) -> int:
    """Insert the user's evaluation; the caller owns the transaction.

    Returns the new evaluation's id.
    """
    params = model_to_dict(evaluation)
    params["user_id"] = user_id
    params["created_at"] = datetime.now(timezone.utc).isoformat()

    columns = ", ".join(params)
    values = ", ".join(f"%({key})s" for key in params)

    curs = conn.execute(
        f"INSERT INTO weekly_evaluation ({columns}) VALUES ({values}) RETURNING id",
        params,
    )

    return curs.fetchone()[0]
