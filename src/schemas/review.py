from pydantic import BaseModel, Field


class ReviewResult(BaseModel):
    approved: bool

    hard_constraint_violations: list[str] = Field(
        default_factory=list
    )

    quality_issues: list[str] = Field(
        default_factory=list
    )

    recommendations: list[str] = Field(
        default_factory=list
    )

    overall_assessment: str