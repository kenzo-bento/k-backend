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


ClarificationKind = Literal["missing_time", "which_item", "series_or_once", "other"]


class ClarificationOption(BaseModel):
    label: str = Field(description="A short button label, at most a few words.")
    answer: str = Field(
        description=(
            "What choosing it tells K., in the user's voice, self-contained: "
            "'It's an all-day event', 'The Team sync on Thu Nov 12 (task 41)'."
        )
    )


class Clarification(BaseModel):
    """One question for the user, when the request can't be planned
    faithfully without their answer. The application decides whether it is
    actually asked (workflows.feedback_loop.should_ask)."""
    kind: ClarificationKind = Field(
        description=(
            "'missing_time': a fixed commitment with others (meeting, appointment, "
            "call, interview) or a test or exam, on a date with no time. 'which_item': a reference that "
            "matches two or more listed items equally well. 'series_or_once': it "
            "can't be told whether a weekly series or one date of it is meant. "
            "'other': anything else (rarely asked)."
        )
    )
    question: str = Field(description="One short question, for a phone screen: 'What time is your meeting on Thursday?'")
    options: list[ClarificationOption] = Field(
        default_factory=list, max_length=3,
        description="Up to 3 likely answers. For which_item, one per candidate item, naming its id in the answer.",
    )
    allow_free_text: bool = Field(default=True, description="Whether the user may type their own answer.")
    reason: str = Field(default="", description="Why the answer changes the plan.")


class CharacterizedAllDayDraft(BaseModel):
    """An all-day item the user wants: dates, no time of day."""
    name: str
    start_date: date
    end_date: date | None = Field(default=None, description="Last day, inclusive; None for one day.")
    fixed: bool
    category: Literal["work", "personal"]


SchedulerName = Literal["task", "recurring", "all_day"]


class QuestionRange(BaseModel):
    """The days a question about the schedule is about, both inclusive."""
    start_date: date
    end_date: date


class RequestTarget(BaseModel):
    """One thing the request acts on, matched against the user's schedule.

    The application picks the scheduler from these (see
    workflows.scheduling_workflow.decide_route), so a reference to a one-off
    task can't end up with the recurring or all-day scheduler, or the other
    way round.
    """

    kind: Literal["task", "occurrence", "series", "all_day", "new_task", "new_series", "new_all_day"] = Field(
        description=(
            "'task': an existing one-off timed task (give its id). 'occurrence': "
            "one date of an existing weekly series (give recurring_task_id as id, "
            "and occurrence_date). 'series': a whole existing weekly series "
            "(give its id). 'all_day': an existing all-day item (give its id). "
            "'new_task': a one-off timed task to create. 'new_series': a weekly "
            "series to create. 'new_all_day': an all-day item to create (a whole "
            "day or run of days with no time of day)."
        )
    )
    id: int | None = Field(
        default=None,
        description=(
            "The task id, the recurring task id for 'occurrence' and 'series', "
            "or the all-day id for 'all_day', exactly as listed in the user's "
            "schedule. None when nothing listed matches or several things could."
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

    schedulers: list[SchedulerName] = Field(
        min_length=1,
        description=(
            "Which schedulers the request needs, one or more of: 'task' "
            "(individual timed tasks, including one occurrence of a weekly "
            "series), 'recurring' (creating, changing or ending a whole weekly "
            "series), 'all_day' (all-day items: dates with no time of day). Only "
            "used when targets is empty; targets decide otherwise."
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
        description="Timed tasks and weekly series the user wants to create."
    )

    new_all_day_tasks: list[CharacterizedAllDayDraft] = Field(
        default_factory=list,
        description="All-day items the user wants to create (dates, no time of day)."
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

    request_type: Literal["plan", "question", "dismiss"] = Field(
        default="plan",
        description=(
            "'plan': create, change or remove something (almost every request). "
            "'question': only asks about the schedule and changes nothing ('am I "
            "free Friday afternoon?', 'when's my bio midterm?'). 'dismiss': ends the "
            "conversation ('no', 'that's all', 'never mind')."
        ),
    )

    question_range: QuestionRange | None = Field(
        default=None,
        description="For a question: the local days it is about. 'Next week' is Monday through Sunday.",
    )

    activities: list[str] = Field(
        default_factory=list,
        description=(
            "The kinds of work the request involves, short and lowercase, like "
            "'studying', 'essays', 'problem sets', 'gym', 'meetings', 'errands'. "
            "K. uses them to recall what it learned about how the user does them."
        ),
    )

    summary: str = Field(
        default="",
        description=(
            "One short sentence, shown to the user right away, of what K. will "
            "do: 'Adding a meeting on Thursday.', 'Moving gym to the evening.'"
        ),
    )

    clarification: Clarification | None = Field(
        default=None,
        description=(
            "A question for the user, only when the request can't be planned "
            "faithfully without the answer (see the prompt's rules). Usually null."
        ),
    )
