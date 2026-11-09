"""Behavioral memory: feedback users give, and what K. learns from it.

See migrations/0008_behavioral_memory.sql and service/memory.py.
"""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

MemoryType = Literal[
    # Said as a rule or wish: "I prefer studying in the morning."
    "explicit_preference",
    # Not said as a rule, but implied: "Mornings worked much better."
    "inferred_preference",
    # How the user tends to work: "Gets distracted on long afternoon blocks."
    "behavioral_observation",
    # How long kinds of work take: "Essays take about twice the planned time."
    "duration_observation",
    # True for a while only: "Recovering from a cold this week." Expires.
    "temporary_circumstance",
]
MemoryStatus = Literal["active", "superseded", "disputed"]
Operation = Literal["create", "reinforce", "update", "contradict", "supersede"]


class MemoryScope(BaseModel):
    """What a memory applies to."""
    level: Literal["general", "category", "activity", "task"] = Field(
        default="general",
        description=(
            "'general': everything. 'category': all work or all personal items. "
            "'activity': one kind of work ('studying', 'essays', 'projects', 'gym'). "
            "'task': only this one task."
        ),
    )
    category: Literal["work", "personal"] | None = None
    activity: str | None = Field(default=None, max_length=60,
                                 description="For 'activity': short and lowercase, like 'studying'.")
    task_id: int | None = None


# --- feedback ------------------------------------------------------------------------

class FeedbackItem(BaseModel):
    """What the feedback is about when it isn't a one-off task."""
    kind: Literal["occurrence", "all_day"]
    recurring_task_id: int | None = None
    occurrence_date: date | None = None
    all_day_task_id: int | None = None


class FeedbackCreate(BaseModel):
    raw_text: str = Field(min_length=1, max_length=4000)
    task_id: int | None = None
    item: FeedbackItem | None = None


class Feedback(BaseModel):
    id: int
    task_id: int | None = None
    raw_text: str
    context: dict = Field(default_factory=dict)
    created_at: datetime
    status: Literal["pending", "processing", "processed", "failed"]


# --- memories ------------------------------------------------------------------------

class Memory(BaseModel):
    id: int
    memory_text: str
    memory_type: MemoryType
    scope: MemoryScope
    confidence: float
    evidence_count: int
    status: MemoryStatus
    created_at: datetime
    updated_at: datetime
    last_observed_at: datetime
    expires_at: datetime | None = None
    superseded_by: int | None = None


# --- what the extraction agent proposes -------------------------------------------------

class MemoryOperation(BaseModel):
    """One change the extraction agent proposes; service.memory validates
    it before anything is written."""
    operation: Operation = Field(description=(
        "'create': something new. 'reinforce': the feedback is more evidence for an existing "
        "memory (give memory_id). 'update': the same memory, said more precisely (memory_id and "
        "the new memory_text). 'contradict': the feedback goes against an existing memory but "
        "doesn't clearly replace it (memory_id). 'supersede': the user changed their mind; the "
        "existing memory is replaced by memory_text (memory_id)."
    ))
    memory_id: int | None = Field(default=None, description="The existing memory's id, for every operation but create.")
    memory_text: str | None = Field(
        default=None, max_length=500,
        description="For create, update and supersede: one short self-contained sentence about the user.",
    )
    memory_type: MemoryType
    scope: MemoryScope = Field(default_factory=MemoryScope)
    confidence: float = Field(ge=0, le=1, description="How sure, 0 to 1. One observation of a pattern is weak evidence.")
    expires_on: date | None = Field(default=None, description="For temporary_circumstance: the last day it applies.")
    reason: str = Field(default="", max_length=300, description="Why, briefly.")

    @model_validator(mode="after")
    def check_fields(self):
        if self.operation == "create" and not (self.memory_text or "").strip():
            raise ValueError("create needs memory_text")
        if self.operation in ("update", "supersede") and not (self.memory_text or "").strip():
            raise ValueError(f"{self.operation} needs memory_text")
        if self.operation != "create" and self.memory_id is None:
            raise ValueError(f"{self.operation} needs memory_id")
        return self


class MemoryProposal(BaseModel):
    """Everything one piece of feedback teaches, as operations."""
    operations: list[MemoryOperation] = Field(default_factory=list)
    not_remembered: list[str] = Field(
        default_factory=list,
        description="Parts of the feedback that aren't worth remembering, briefly, with why.",
    )
