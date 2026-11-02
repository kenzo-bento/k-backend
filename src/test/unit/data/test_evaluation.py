import json
from datetime import datetime, timezone

import pytest

import data.evaluation as evaluation_data
from model.evaluation import WeeklyEvaluationCreate


def metric(score: float) -> dict:
    return {"score": score, "explanation": f"scored {score}"}


@pytest.fixture
def evaluation() -> WeeklyEvaluationCreate:
    return WeeklyEvaluationCreate(
        overall_score=72.5,
        workload_distribution=metric(80),
        scheduling_efficiency=metric(70),
        priority_alignment=metric(65),
        behavioral_realism=metric(75),
        preference_alignment=metric(60),
        strengths=["Kept meals free"],
        weaknesses=["Friday overloaded"],
        findings=[{"category": "workload", "issue": "Friday 9h", "evidence": "5 tasks",
                   "severity": "high", "recommendation": "Move 2h to Thursday"}],
        recurring_patterns=[],
        confidence=0.8,
        insufficient_evidence=False,
    )


def test_model_to_dict_flattens_metrics_and_serialises_lists(evaluation):
    params = evaluation_data.model_to_dict(evaluation)

    assert params["overall_score"] == 72.5
    assert params["workload_distribution_score"] == 80
    assert params["preference_alignment_explanation"] == "scored 60"
    assert params["insufficient_evidence"] == 0
    assert json.loads(params["strengths"]) == ["Kept meals free"]
    assert json.loads(params["findings"])[0]["severity"] == "high"
    assert json.loads(params["recurring_patterns"]) == []


def test_every_metric_has_a_score_and_explanation(evaluation):
    params = evaluation_data.model_to_dict(evaluation)
    for metric_name in evaluation_data.METRICS:
        assert f"{metric_name}_score" in params
        assert f"{metric_name}_explanation" in params


def test_create_stores_every_field(conn, user, evaluation):
    before = datetime.now(timezone.utc)
    with conn:
        evaluation_id = evaluation_data.create(conn, user.user_id, evaluation)

    cursor = conn.execute("select * from weekly_evaluation where id = ?", (evaluation_id,))
    row = dict(zip([c[0] for c in cursor.description], cursor.fetchone()))

    assert row["user_id"] == user.user_id
    assert datetime.fromisoformat(row["created_at"]) >= before
    assert row["overall_score"] == 72.5
    assert row["behavioral_realism_score"] == 75
    assert row["confidence"] == 0.8
    assert json.loads(row["weaknesses"]) == ["Friday overloaded"]
    assert json.loads(row["findings"]) == evaluation.model_dump(mode="json")["findings"]


def test_create_returns_increasing_ids(conn, user, evaluation):
    with conn:
        first = evaluation_data.create(conn, user.user_id, evaluation)
        second = evaluation_data.create(conn, user.user_id, evaluation)
    assert second > first


def test_insufficient_evidence_is_stored_as_1(conn, user, evaluation):
    flagged = evaluation.model_copy(update={"insufficient_evidence": True})
    with conn:
        evaluation_id = evaluation_data.create(conn, user.user_id, flagged)
    stored = conn.execute("select insufficient_evidence from weekly_evaluation where id = ?",
                          (evaluation_id,)).fetchone()
    assert stored == (1,)
