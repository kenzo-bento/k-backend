
from typing import Literal

from pydantic import BaseModel, Field
from model.task import TaskUpdate, CharacterizedDraft


class RequestConstraint(BaseModel):
    description: str = Field(
        description="A constraint explicitly stated or strongly implied by the user."
    )
    constraint_type: str = Field(
        description=(
            "One of: hard, soft, deadline, availability, workload, "
            "task_requirement, other."
        )
    )
    source_text: str = Field(
        description="The exact or closely quoted text supporting this constraint."
    )
    is_explicit: bool = Field(
        description="True if directly stated; False if inferred."
    )


class RequestAmbiguity(BaseModel):
    issue: str = Field(
        description="What is ambiguous, missing, or potentially contradictory."
    )
    source_text: str = Field(
        description="The relevant part of the user's prompt."
    )
    impact: str = Field(
        description="How this ambiguity could affect task creation or scheduling."
    )
    requires_clarification: bool = Field(
        description=(
            "True if clarification is needed before safely proceeding; "
            "False if a reasonable assumption is sufficient."
        )
    )


class CharacterizedRequest(BaseModel):
    original_prompt: str = Field(
        description="The exact user input string."
    )

    intent: str = Field(
        description=(
            "The user's primary goal, such as adding tasks, rescheduling, "
            "modifying existing tasks, or requesting a schedule adjustment."
        )
    )

    recurring: Literal["yes", "no", "both"] = Field(
        description=(
            "Which scheduler handles the request. 'yes': only recurring series "
            "(creating, changing or ending a weekly recurring task). 'no': only "
            "individual tasks, including one occurrence of a recurring task. "
            "'both': the request needs both kinds of change."
        )
    )

    new_tasks: list[CharacterizedDraft] = Field(
        default_factory=list,
        description="Tasks the user wants to create."
    )

    task_updates: list[TaskUpdate] = Field(
        default_factory=list,
        description=(
            "Requested changes to existing tasks. Only include updates "
            "when the target task can be identified reliably."
        )
    )

    constraints: list[RequestConstraint] = Field(
        default_factory=list,
        description="Deadlines, unavailable periods, and other scheduling requirements."
    )

    preferences: list[str] = Field(
        default_factory=list,
        description=(
            "Soft preferences expressed in this prompt, distinct from "
            "long-term preferences inferred by the profiler."
        )
    )

    ambiguities: list[RequestAmbiguity] = Field(
        default_factory=list,
        description="Missing information, uncertain references, or contradictions."
    )

    assumptions: list[str] = Field(
        default_factory=list,
        description="Assumptions made when interpreting the prompt."
    )

    requires_clarification: bool = Field(
        description=(
            "True if an ambiguity prevents safe or faithful execution "
            "of the request."
        )
    )
