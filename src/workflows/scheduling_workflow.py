"""Run the scheduler or schedulers a characterized request needs.

Individual timed tasks, weekly recurring series and all-day items have
separate agents. The request's targets pick them (``decide_route``), with
the characterizer's ``schedulers`` guess as the fallback when there are
none; the chosen ones run in parallel. Their parts are combined into one
ScheduleProposal, so the validator, the reviewer and the writer see a
single proposal either way. A part a scheduler couldn't match is handed
to the scheduler it likely belongs to (``_handoffs``).

Cost: attempt 1 runs the Sonnet schedulers and retries the Opus ones; both
get the next seven days of the schedule in their prompt instead of
fetching it; and a retry revises the previous proposal rather than
starting over.

When the proposal puts a fixed item over flexible ones (a new fixed
series over a flexible task, say), the validator lists them as displaced
and ``repair_displacements`` asks the schedulers to move just those out of
the way. Whichever scheduler made the proposal can't do it alone: the
recurring scheduler never touches individual tasks, and neither scheduler
sees the other's proposal.
"""

import asyncio
import logging
from datetime import datetime

from agents.all_day_scheduler import all_day_scheduler_agent, all_day_scheduler_agent_fast
from agents.recurring_scheduler import recurring_scheduler_agent, recurring_scheduler_agent_fast
from agents.scheduler import scheduler_agent, scheduler_agent_fast
from helper.json import to_json
from helper.time import describe_now, resolve_timezone
from schemas.characterized_request import CharacterizedRequest
from schemas.schedule import AllDayProposal, RecurringProposal, ScheduleProposal, TaskProposal, changes_nothing
from validation.schedule import Displaced
from workflows.schedule_digest import inventory, upcoming

# Days of schedule every scheduler prompt includes; tools cover the rest.
DIGEST_DAYS = 7

logger = logging.getLogger(__name__)


def _agents(attempt: int):
    """(task, recurring, all-day scheduler) for an attempt: Sonnet first,
    Opus once an attempt has failed."""
    if attempt <= 1:
        return scheduler_agent_fast, recurring_scheduler_agent_fast, all_day_scheduler_agent_fast
    return scheduler_agent, recurring_scheduler_agent, all_day_scheduler_agent


def _shared_context(characterized, profile_summary, feedback, digest=None, previous=None,
                    tz_name: str | None = None) -> str:
    context = f"""
    Now: {describe_now(tz_name)}. Nothing may be scheduled before this: no
    new task and no moved task or occurrence may start in the past, and
    today's free time begins now, not at the start of the day. The
    application rejects a proposal that breaks this.

    User's characterized request:
    {to_json(characterized)}

    Current behavioral profile:
    {profile_summary}

    Feedback from previous review attempts:
    {feedback or "None. This is the initial attempt."}
    """
    if digest:
        context += f"""
    The user's schedule for the next {DIGEST_DAYS} days, in local time, read
    from the database (authoritative; ids are real). Use it instead of
    fetching these days; call the task tools only for days beyond it:
    {digest}
    """
    if previous is not None:
        context += f"""
    Your previous proposal for this request, which was rejected for the
    reasons in the feedback above. Revise it: fix what the feedback names
    and keep everything else as it was, rather than starting over:
    {to_json(previous)}
    """
    return context


async def _invoke(agent, prompt: str, user_id, tz_name):
    result = await agent.ainvoke(
        {"messages": [{"role": "user", "content": prompt}]},
        context={"user_id": str(user_id), "timezone": tz_name},
    )
    return result.get("structured_response")


async def run_task_scheduler(user_id, characterized, profile_summary, feedback, tz_name, *,
                             attempt=1, digest=None, previous=None):
    """Ask the task scheduler for its TaskProposal (or whatever it returned)."""
    prompt = _shared_context(characterized, profile_summary, feedback, digest, previous, tz_name) + """
    Propose the required changes to individual tasks.

    Return a TaskProposal containing:
    - tasks: new TaskCreate objects
    - updates: InternalTaskUpdate objects for existing tasks
    - deletes: InternalTaskDelete objects for tasks to remove
    - occurrence_moves: OccurrenceMove objects for single occurrences of a
      recurring series, each with a short reason
    - occurrence_cancels: OccurrenceCancel objects, each with a reason
    Every update and delete must use the target task's real id, and every
    occurrence change a real recurring_task_id and occurrence_date from the
    task tools; never invent them.

    Fixed occurrences are untouchable unless the user explicitly asked to
    change that one: then set user_requested and quote their exact words in
    source_text. A flexible occurrence that conflicts with work that has to
    happen then may be moved, one occurrence at a time.

    Recurring series are handled by a separate recurring scheduler: do not
    create tasks for series this request sets up, and do not schedule other
    work at the times it gives for them. All-day items (a birthday, a trip,
    a conference day: dates with no time of day) are handled by a separate
    all-day scheduler: do not create timed tasks for them. They don't block
    time.

    If part of the request refers to something that is not an individual
    task or occurrence (a whole weekly series or an all-day item, say),
    don't guess: put it in unmatched_task_refs, in the user's words with
    why and which scheduler it likely belongs to, and the application
    passes it there.

    A target with choose_existing ("put something there", "fit a task in")
    means one of the user's existing flexible tasks, not a new one: pick the
    best fit for that time (priority, deadline, length, not completed) and
    move it with an update. Never create a placeholder task for it.

    Use your tools only for what the request doesn't already give you. The
    application validates your proposal after you return it.

    Do not modify the database. Return only the proposal.
    """
    return await _invoke(_agents(attempt)[0], prompt, user_id, tz_name)


async def run_recurring_scheduler(user_id, characterized, profile_summary, feedback, tz_name, *,
                                  attempt=1, digest=None, previous=None):
    """Ask the recurring scheduler for its RecurringProposal (or whatever it returned)."""
    today = datetime.now(resolve_timezone(tz_name)).date()
    prompt = _shared_context(characterized, profile_summary, feedback, digest, previous, tz_name) + f"""
    Today is {today.strftime("%A")} {today.isoformat()} in the user's
    timezone, {tz_name}. A new series starts today at the earliest.

    Propose the required changes to recurring series.

    Return a RecurringProposal containing:
    - recurring_creates: new RecurringTaskCreate rules
    - recurring_updates: InternalRecurringTaskUpdate objects for existing
      series the user changes as a whole
    - recurring_deletes: InternalRecurringTaskDelete objects for series the
      user ends entirely
    Call get_recurring_tasks first; every update and delete must use a real
    recurring task id from it. Never invent ids.

    Individual tasks, including single occurrences of a series, are handled
    by a separate task scheduler, and all-day items by an all-day
    scheduler: do not propose them.

    If part of the request refers to something that is not a weekly series
    (one-off tasks that happen to fall on the same weekday, or an all-day
    item, say), don't guess: put it in unmatched_series_refs, in the user's
    words with why and which scheduler it likely belongs to, and the
    application passes it there.

    Do not modify the database. Return only the proposal.
    """
    return await _invoke(_agents(attempt)[1], prompt, user_id, tz_name)


async def run_all_day_scheduler(user_id, characterized, profile_summary, feedback, tz_name, *,
                                attempt=1, digest=None, previous=None):
    """Ask the all-day scheduler for its AllDayProposal (or whatever it returned)."""
    today = datetime.now(resolve_timezone(tz_name)).date()
    prompt = _shared_context(characterized, profile_summary, feedback, digest, previous, tz_name) + f"""
    Today is {today.strftime("%A")} {today.isoformat()} in the user's
    timezone, {tz_name}. All dates are local dates there; no all-day item
    may end before today.

    Propose the required changes to all-day items: things that belong to a
    whole day or a run of days, with no time of day. They never block time.

    Return an AllDayProposal containing:
    - all_day_creates: new AllDayTaskCreate items (end_date inclusive)
    - all_day_updates: InternalAllDayTaskUpdate objects for existing items
    - all_day_deletes: InternalAllDayTaskDelete objects for items to remove
    Every update and delete must use a real all-day id (all_day <id> in the
    schedule, or from get_all_day_tasks). Never invent ids. A fixed item's
    dates change, or it is removed, only when the user asked: set
    user_requested and quote their exact words in source_text.

    Timed tasks and weekly series are handled by separate schedulers: do
    not propose them. If part of the request is not an all-day item (it has
    a time of day, a duration to schedule, or repeats weekly), put it in
    unmatched_all_day_refs, in the user's words with why and which
    scheduler it likely belongs to, and the application passes it there.

    Do not modify the database. Return only the proposal.
    """
    return await _invoke(_agents(attempt)[2], prompt, user_id, tz_name)


# --- which scheduler handles what -----------------------------------------------

# The schedulers, in the order decide_route reports them.
SCHEDULERS = ("task", "recurring", "all_day")
PARTS = {"task": TaskProposal, "recurring": RecurringProposal, "all_day": AllDayProposal}
UNMATCHED = {"task": "unmatched_task_refs", "recurring": "unmatched_series_refs",
             "all_day": "unmatched_all_day_refs"}
# UnmatchedRef.likely -> scheduler.
LIKELY = {"task": "task", "series": "recurring", "all_day": "all_day"}
LABELS = {"task": "task", "recurring": "recurring", "all_day": "all-day"}


def _runner(name: str):
    """The function that runs scheduler ``name``, looked up when called."""
    return {"task": run_task_scheduler, "recurring": run_recurring_scheduler,
            "all_day": run_all_day_scheduler}[name]


def asks_for_changes(characterized: CharacterizedRequest) -> bool:
    """Whether the request names anything to create or change."""
    return bool(characterized.targets or characterized.new_tasks or characterized.task_updates
                or characterized.new_all_day_tasks)


def decide_route(characterized: CharacterizedRequest, known: dict[str, set[int]]) -> tuple[bool, bool, bool]:
    """(run the task scheduler, run the recurring scheduler, run the all-day scheduler).

    Decided from the request's targets, checked against the ids the user
    actually has (``known``, from schedule_digest.inventory), rather than
    from how the request sounds: "no workouts on Wednesday" about one-off
    tasks goes to the task scheduler even though it sounds weekly. A target
    whose id is missing or not the user's could be any kind, so all run.
    With no targets, the characterizer's ``schedulers`` guess decides. Any
    new all-day item the characterizer drafted runs the all-day scheduler.
    """
    all_day = bool(characterized.new_all_day_tasks)
    if not characterized.targets:
        chosen = set(characterized.schedulers)
        return "task" in chosen, "recurring" in chosen, all_day or "all_day" in chosen

    tasks = recurring = False
    for target in characterized.targets:
        if target.kind in ("new_task", "new_series", "new_all_day"):
            tasks |= target.kind == "new_task"
            recurring |= target.kind == "new_series"
            all_day |= target.kind == "new_all_day"
            continue
        if target.kind == "task" and target.id is None and target.choose_existing:
            # "Put something there": the task scheduler picks which task.
            tasks = True
            continue
        if target.kind in ("series", "occurrence"):
            listed = known.get("series", set())
        elif target.kind == "all_day":
            listed = known.get("all_day", set())
        else:
            listed = known.get("task", set())
        if target.id is None or target.id not in listed:
            # Unresolved: let every scheduler look.
            tasks = recurring = all_day = True
        elif target.kind == "series":
            recurring = True
        elif target.kind == "all_day":
            all_day = True
        else:
            tasks = True
    return tasks, recurring, all_day


def _handoffs(results: dict, wants_changes: bool) -> dict[str, tuple[list[str], list[str]]]:
    """Schedulers that didn't run but should see part of the request:
    ``{name: (refs, senders)}``.

    A part a scheduler couldn't match goes to the scheduler its ``likely``
    names, if that one hasn't run; a part of unknown kind goes to every
    scheduler that hasn't. When the request asks for changes, nothing that
    ran changed anything, and no part was handed on, every scheduler that
    hasn't run gets the request.
    """
    not_run = [name for name in SCHEDULERS if name not in results]
    out: dict[str, tuple[list[str], list[str]]] = {}

    def add(target: str, sender: str, ref: str | None = None):
        refs, senders = out.setdefault(target, ([], []))
        if ref is not None:
            refs.append(ref)
        if sender not in senders:
            senders.append(sender)

    for sender, part in results.items():
        for ref in getattr(part, UNMATCHED[sender]):
            target = LIKELY.get(ref.likely)
            targets = not_run if target is None else [target] if target in not_run else []
            for name in targets:
                add(name, sender, str(ref))

    if wants_changes and not out and all(changes_nothing(part) for part in results.values()):
        for name in not_run:
            for sender in results:
                add(name, sender)
    return out


def _rerouted(feedback, refs: list[str], senders: list[str]) -> list[str]:
    """Feedback for the scheduler a request is handed to."""
    who = " and ".join(f"the {LABELS[name]} scheduler" for name in senders)
    note = (f"{who[0].upper()}{who[1:]} could not match these parts of the request "
            f"and passed them to you: " + "; ".join(refs or ["(it found nothing to change)"]))
    return [*feedback, note]


def _part(proposal: ScheduleProposal | None, model):
    """``model``'s part of ``proposal`` (TaskProposal, RecurringProposal or
    AllDayProposal), or None when there is none or it is empty."""
    if proposal is None:
        return None
    part = model(**{name: getattr(proposal, name) for name in model.model_fields})
    return part if any(getattr(part, name) for name in model.model_fields) else None


def _invalid(results: dict) -> bool:
    for name, part in results.items():
        if not isinstance(part, PARTS[name]):
            logger.warning("The %s scheduler returned no valid %s: %r", LABELS[name], PARTS[name].__name__, part)
            return True
    return False


async def run_scheduler(
    user_id,
    characterized: CharacterizedRequest,
    profile_summary,
    feedback,
    tz_name,
    *,
    attempt: int = 1,
    previous: ScheduleProposal | None = None,
) -> ScheduleProposal | None:
    """Run the scheduler(s) the request's targets call for
    (``decide_route``) and combine their parts.

    Parts of the request a scheduler couldn't match are handed to the
    scheduler they likely belong to, and a request that asks for changes
    but got none goes to the schedulers that didn't run (``_handoffs``);
    each scheduler runs at most once more, before the attempt is judged.

    ``attempt`` picks the model (Sonnet first, Opus on retries).
    ``previous`` is the last attempt's proposal: each scheduler revises its
    own part of it instead of planning from scratch.

    Returns None if any scheduler that ran didn't return a valid proposal,
    so the feedback loop retries the attempt.
    """
    _, known = inventory(user_id, tz_name)
    route = decide_route(characterized, known)
    chosen = [name for name, runs in zip(SCHEDULERS, route) if runs]

    digest = upcoming(user_id, tz_name, DIGEST_DAYS)
    shared = dict(attempt=attempt, digest=digest)

    def call(name, notes):
        return _runner(name)(user_id, characterized, profile_summary, notes, tz_name,
                             previous=_part(previous, PARTS[name]), **shared)

    # All at once; none sees another's proposal.
    results = dict(zip(chosen, await asyncio.gather(*(call(name, feedback) for name in chosen))))
    if _invalid(results):
        return None

    handoffs = _handoffs(results, asks_for_changes(characterized))
    if handoffs:
        logger.info("Handing over to %s: %s", ", ".join(handoffs), handoffs)
        names = list(handoffs)
        extra = await asyncio.gather(*(
            call(name, _rerouted(feedback, *handoffs[name])) for name in names
        ))
        extra = dict(zip(names, extra))
        if _invalid(extra):
            return None
        results.update(extra)

    return ScheduleProposal.combine(results.get("task"), results.get("recurring"), results.get("all_day"))


# --- moving flexible items out of the way of fixed ones ----------------------

def split_displaced(displaced: list[Displaced]) -> tuple[list[Displaced], dict[int, list[Displaced]]]:
    """Split displaced items into ones to move individually and flexible
    series to move as a whole.

    A series displaced on two or more dates clashes week after week, so the
    series itself moves (by recurring_task_id). One-off tasks, and a series
    displaced on a single date, move one item at a time.
    """
    by_series: dict[int, list[Displaced]] = {}
    for item in displaced:
        if item.kind == "occurrence":
            by_series.setdefault(item.recurring_task_id, []).append(item)

    whole = {rule_id: items for rule_id, items in by_series.items()
             if len({item.occurrence_date for item in items}) >= 2}
    singles = [item for item in displaced
               if item.kind == "task" or item.recurring_task_id not in whole]
    return singles, whole


def _local(moment: datetime, tz_name: str) -> str:
    local = moment.astimezone(resolve_timezone(tz_name))
    return f"{local:%a %Y-%m-%d %H:%M}"


def _describe_single(item: Displaced, tz_name: str) -> str:
    when = f"{_local(item.start, tz_name)} to {_local(item.end, tz_name)}"
    if item.kind == "task":
        return f"- task id {item.task_id} \"{item.name}\", now {when}, displaced by \"{item.blocked_by}\""
    return (f"- occurrence of recurring_task_id {item.recurring_task_id} \"{item.name}\" on "
            f"{item.occurrence_date.isoformat()}, now {when}, displaced by \"{item.blocked_by}\"")


async def run_task_repair(user_id, characterized, profile_summary, feedback, tz_name,
                          proposal: ScheduleProposal, singles: list[Displaced], *, attempt=1):
    """Ask the task scheduler to move only ``singles`` out of the way."""
    items = "\n".join(_describe_single(item, tz_name) for item in singles)
    prompt = _shared_context(characterized, profile_summary, feedback, tz_name=tz_name) + f"""
    K. is adding fixed commitments that take the time of some of the user's
    flexible items. Move exactly these flexible items out of the way:

    {items}

    The changes this request makes, which the task tools don't show yet
    (their times are taken, so don't move anything into them):
    {to_json(proposal)}

    Return a TaskProposal with only:
    - updates: one InternalTaskUpdate per task id above, with a new
      start_time and end_time of the same duration, and fixed set to false
    - occurrence_moves: one OccurrenceMove per occurrence above, with a short
      reason (user_requested stays false: these series are flexible)
    Leave tasks, deletes and occurrence_cancels empty, and don't change
    anything that isn't listed.

    Pick free slots with your tools that suit the item and the user's
    routine: the same day when a good slot exists, otherwise a nearby day.

    Do not modify the database. Return only the proposal.
    """
    return await _invoke(_agents(attempt)[0], prompt, user_id, tz_name)


async def run_recurring_repair(user_id, characterized, profile_summary, feedback, tz_name,
                               proposal: ScheduleProposal, whole: dict[int, list[Displaced]], *, attempt=1):
    """Ask the recurring scheduler to move the flexible series in ``whole``."""
    lines = []
    for rule_id, items in whole.items():
        first = min(items, key=lambda item: item.start)
        lines.append(
            f"- recurring_task_id {rule_id} \"{first.name}\", e.g. {_local(first.start, tz_name)} to "
            f"{_local(first.end, tz_name)}, now clashes every week with \"{first.blocked_by}\""
        )
    items = "\n".join(lines)
    prompt = _shared_context(characterized, profile_summary, feedback, tz_name=tz_name) + f"""
    K. is adding fixed commitments that clash every week with some of the
    user's flexible weekly series. This repair comes from K. on the user's
    behalf: move these series as a whole even though the user didn't
    mention them.

    {items}

    The changes this request makes, which the task tools don't show yet
    (their times are taken, so don't move a series into them):
    {to_json(proposal)}

    Call get_recurring_tasks first. Return a RecurringProposal with only
    recurring_updates: one per series above, changing only day_of_week,
    start_time and end_time, to a weekly slot that is usually free and keeps
    the same duration. Leave recurring_creates and recurring_deletes empty.

    Do not modify the database. Return only the proposal.
    """
    return await _invoke(_agents(attempt)[1], prompt, user_id, tz_name)


async def repair_displacements(
    user_id,
    characterized: CharacterizedRequest,
    profile_summary,
    feedback,
    tz_name,
    proposal: ScheduleProposal,
    displaced: list[Displaced],
    *,
    attempt: int = 1,
) -> ScheduleProposal | None:
    """``proposal`` plus moves that clear ``displaced`` out of the way.

    Individual items go to the task scheduler and whole series to the
    recurring scheduler, in parallel. Only changes to the displaced items
    are kept; anything else a repair returns is dropped. Returns None if a
    repair that ran didn't return a valid proposal or moved nothing.
    """
    singles, whole = split_displaced(displaced)
    if not singles and not whole:
        return None

    calls = []
    if singles:
        calls.append(run_task_repair(user_id, characterized, profile_summary, feedback,
                                     tz_name, proposal, singles, attempt=attempt))
    if whole:
        calls.append(run_recurring_repair(user_id, characterized, profile_summary, feedback,
                                          tz_name, proposal, whole, attempt=attempt))
    results = await asyncio.gather(*calls)

    task_part = results.pop(0) if singles else TaskProposal()
    recurring_part = results.pop(0) if whole else RecurringProposal()

    if not isinstance(task_part, TaskProposal):
        logger.warning("Task repair returned no valid TaskProposal: %r", task_part)
        return None
    if not isinstance(recurring_part, RecurringProposal):
        logger.warning("Recurring repair returned no valid RecurringProposal: %r", recurring_part)
        return None

    task_ids = {item.task_id for item in singles if item.kind == "task"}
    occurrence_keys = {(item.recurring_task_id, item.occurrence_date)
                       for item in singles if item.kind == "occurrence"}

    updates = [update for update in task_part.updates if update.id in task_ids]
    moves = [move for move in task_part.occurrence_moves
             if (move.recurring_task_id, move.occurrence_date) in occurrence_keys]
    series_updates = [update for update in recurring_part.recurring_updates if update.id in whole]

    if not (updates or moves or series_updates):
        return None

    return proposal.model_copy(update={
        "updates": [*proposal.updates, *updates],
        "occurrence_moves": [*proposal.occurrence_moves, *moves],
        "recurring_updates": [*proposal.recurring_updates, *series_updates],
    })
