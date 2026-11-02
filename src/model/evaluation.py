from pydantic import BaseModel, Field
from typing import Literal
from datetime import datetime


class MetricScore(BaseModel):
    score: float = Field(
        ge=0,
        le=100,
        description="Metric score from 0 to 100."
    )
    explanation: str = Field(
        description="Evidence-based explanation for this score."
    )


class EvaluationFinding(BaseModel):
    category: Literal[
        "scheduling",
        "workload",
        "prioritization",
        "behavior",
        "preferences",
        "external"
    ]

    issue: str = Field(
        description="Specific problem or positive observation."
    )
    evidence: str = Field(
        description="Specific evidence from the week's schedule or outcomes."
    )
    severity: Literal["low", "medium", "high"]
    recommendation: str = Field(
        description="Actionable recommendation for future schedules."
    )


class WeeklyEvaluationCreate(BaseModel):
    overall_score: float = Field(
        ge=0,
        le=100,
        description="Overall schedule effectiveness score."
    )

    workload_distribution: MetricScore
    scheduling_efficiency: MetricScore
    priority_alignment: MetricScore
    behavioral_realism: MetricScore
    preference_alignment: MetricScore

    strengths: list[str] = Field(
        description="Things the scheduler did well."
    )

    weaknesses: list[str] = Field(
        description="Things that could be improved."
    )

    findings: list[EvaluationFinding] = Field(
        description="Evidence-backed findings and recommendations."
    )

    recurring_patterns: list[str] = Field(
        description="Patterns observed across multiple weeks, if supported by historical data."
    )

    confidence: float = Field(
        ge=0,
        le=1,
        description="Confidence in the overall evaluation."
    )

    insufficient_evidence: bool = Field(
        description="Whether insufficient data prevents a reliable evaluation."
    )

class WeeklyEvaluation(BaseModel):
    id: int
    user_id : int
    created_at : datetime
    overall_score: float = Field(
        ge=0,
        le=100,
        description="Overall schedule effectiveness score."
    )

    workload_distribution: MetricScore
    scheduling_efficiency: MetricScore
    priority_alignment: MetricScore
    behavioral_realism: MetricScore
    preference_alignment: MetricScore

    strengths: list[str] = Field(
        description="Things the scheduler did well."
    )

    weaknesses: list[str] = Field(
        description="Things that could be improved."
    )

    findings: list[EvaluationFinding] = Field(
        description="Evidence-backed findings and recommendations."
    )

    recurring_patterns: list[str] = Field(
        description="Patterns observed across multiple weeks, if supported by historical data."
    )

    confidence: float = Field(
        ge=0,
        le=1,
        description="Confidence in the overall evaluation."
    )

    insufficient_evidence: bool = Field(
        description="Whether insufficient data prevents a reliable evaluation."
    )