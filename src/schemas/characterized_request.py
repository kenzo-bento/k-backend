from datetime import date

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


class RequestTarget(BaseModel):
    """One thing the request acts on, matched against the user's schedule.

    The application picks the scheduler from these (see
    workflows.scheduling_workflow.decide_route), so a reference to a one-off
    task can't end up with the recurring scheduler or the other way round.
    """

    kind: Literal["task", "occurrence", "series", "new_task", "new_series"] = Field(
        description=(
            "'task': an existing one-off task (give its id). 'occurrence': one "
            "date of an existing weekly series (give recurring_task_id as id, "
            "and occurrence_date). 'series': a whole existing weekly series "
            "(give its id). 'new_task': a one-off task to create. "
            "'new_series': a weekly series to create."
        )
    )
    id: int | None = Field(
        default=None,
        description=(
            "The task id, or the recurring task id for 'occurrence' and "
            "'series', exactly as listed in the user's schedule. None when "
            "nothing listed matches or several things could."
        ),
    )
    occurrence_date: date | None = Field(
        default=None, description="For 'occurrence': the date of that occurrence."
    )
    choose_existing: bool = Field(
        default=False,
        description=(
            "For 'task' with no id: the user means one of their existing "
            "flexible tasks without naming it ('put something there', 'fit a "
            "task in'). The task scheduler picks the best fit and moves it."
        ),
    )
    quote: str = Field(description="The words of the request that refer to it.")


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
            "'both': the request needs both kinds of change. Only used when "
            "targets is empty; targets decide otherwise."
        )
    )

    targets: list[RequestTarget] = Field(
        default_factory=list,
        description=(
            "Everything the request acts on, matched against the user's "
            "schedule: existing tasks, occurrences and series by id, and new "
            "tasks or series to create."
        ),
    )

    remember: list[str] = Field(
        default_factory=list,
        description=(
            "Lasting rules the user states for all future plans, such as "
            "'No workouts on Wednesdays', in their words. They are saved to the "
            "user's routine notes. Not one-off wishes for this plan; those go "
            "in preferences."
        ),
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
