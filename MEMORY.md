# Behavioral memory

K. learns from what users tell it after tasks ("this took much longer than
expected", "I prefer studying in the morning") and uses it when it plans.

```
POST /feedback ──▶ user_feedback (raw text, kept for good) ──202──▶ app
                        │
                        ▼  after the response (BackgroundTasks), and every
                           10 minutes for anything that failed (memory_sweep)
            embed the feedback (Gemini, query)
            related memories (SQL, user_id filtered, ranked)
            memory extractor (Haiku) ──▶ MemoryProposal
            reconcile (validate) + history ──▶ one transaction
            embed new/changed memories (Gemini, document)

POST /prompt ──▶ characterizer (activities) ──▶ planning_context: one SQL
                 query, structure first; Gemini only to fill spare room
                 ──▶ appended to the profile the schedulers and reviewer read
                 (+ search_memories tool, at most one call per scheduler)
```

## Tables (migrations/0008_behavioral_memory.sql)

- **user_feedback**: every submission as written, with a snapshot of the item
  it's about (`context`). A trigger makes the text, task and context
  immutable; only the processing state (`status`, `attempts`,
  `next_attempt_at`, `last_error`) changes.
- **user_memories**: what was learned. `memory_type` is one of
  `explicit_preference`, `inferred_preference`, `behavioral_observation`,
  `duration_observation`, `temporary_circumstance`; `scope` says what it
  applies to (`general`, a `category`, an `activity` such as "studying", or one
  `task`); `status` is `active`, `superseded` or `disputed`; `embedding` is a
  768-dimension pgvector (NULL until made); temporary circumstances have
  `expires_at`.
- **user_memory_history**: every change (`created`, `reinforced`, `updated`,
  `contradicted`, `superseded`), with the feedback that caused it and the
  value before and after.

pgvector is installed in the shared `extensions` schema, and queries use
`extensions.vector` and `OPERATOR(extensions.<=>)`: the tests replace the
search_path with their own schema, which they drop afterwards. There is no
approximate vector index: retrieval reads one user's active memories (a few
hundred at most) and ranks them exactly, so the user filter can never drop
rows. RLS is enabled with no policies, like every table.

## Extraction and reconciliation (service/memory.py)

The extractor (`agents/memory_extractor.py`, Haiku, no tools) sees the
feedback, the item snapshot and the user's related memories, and proposes
operations. It never writes. `reconcile` holds the proposal to these rules
before committing it with its history in one transaction:

- Explicit preferences start at confidence ≥ 0.8; a single inference or
  observation at ≤ 0.6.
- Reinforcing adds evidence and closes a quarter of the gap to 1 (cap 0.97).
- Inferred evidence never disputes or supersedes an explicit preference: the
  contradiction is recorded in the history and the preference stands. Only an
  explicit statement supersedes one.
- Contradicting an inferred memory marks it `disputed` and halves its
  confidence.
- Temporary circumstances expire within 30 days (7 when no date is given) and
  are never kept as lasting preferences.
- A "create" that repeats an active memory reinforces it; operations on
  memories the user doesn't have, on superseded ones, or a second operation on
  the same memory, are skipped.

## Failures and retries

Feedback is committed before anything else happens, so it is never lost. If
extraction fails, the feedback is marked `failed` and retried with backoff
(2, 4, 8 … minutes, at most 6 hours, 6 attempts) by the `memory_sweep` job,
which also resets feedback left `processing` for over 10 minutes and embeds
memories still without an embedding. A failed embedding never blocks
extraction: the memory is saved and embedded later.

## Retrieval (service/memory.py: select, planning_context)

Structure first, vectors second. After the characterizer reads a request
(it now also returns `activities`, like "studying" or "essays"),
`planning_context` selects up to 25 memories:

1. Always: memories that apply generally, temporary circumstances, and those
   for the request's activities (plurals match) or categories. Explicit
   preferences first, then by confidence and recency.
2. Only if there is room left: the rest, ranked by vector similarity to the
   request. No absolute threshold; without a vector they're left out.

Gemini is called only when step 2 could change the result (some memories
don't match and there's room), under a 1-second timeout; usually planning
reads memories with one query and no embedding at all. Memories and queries
are embedded phrased alike ("When scheduling essays: ..."), so similarity
compares like with like.

Why not vectors alone: with real gemini-embedding-001 vectors on a labelled
set of 14 memories and 10 requests, relevant pairs scored 0.64-0.79 and
irrelevant ones up to 0.71, so no threshold separates them; similarity alone
found 60% of the relevant memories, nearly always the right activity-specific
one but rarely general rules ("no difficult work back to back"), which
structure always includes.

The memories given to a plan are recorded (`SHOWN_MEMORIES`) for the
`search_memories` tool.

## The search_memories tool (tools/memory_tools.py)

The task and recurring schedulers can look further when the memories in
their profile don't cover something: `search_memories(questions, activity?)`.
It is built to cost little and run rarely:

- one call per scheduler run (`PER_TOOL_LIMITS`), up to 3 questions in it,
  embedded in one batched request; the prompt asks for it to ride along with
  another tool call rather than take a turn of its own;
- no model call inside; a 1-second embedding timeout, then a keyword and
  activity search instead;
- leaves out what the plan was already given, so an empty answer means there
  is nothing more; at most 8 results, one line each;
- answers cached per user and question for 5 minutes, so schedulers running
  in parallel on one request don't repeat the work.

## Configuration

- `GEMINI_API_KEY` (or `GOOGLE_API_KEY`): Google AI Studio key for
  embeddings. Without it everything still works, without vector similarity.
- `EMBEDDING_MODEL` (optional): defaults to `gemini-embedding-001`, at 768
  dimensions.
- The extractor uses the existing `ANTHROPIC_API_KEY`.

## API

- `POST /feedback` `{raw_text, task_id?, item?}` → 202; `item` is
  `{kind: "occurrence", recurring_task_id, occurrence_date}` or
  `{kind: "all_day", all_day_task_id}`.
- `GET /feedback?task_id=`: the user's feedback, newest first.
- `GET /memories`: active and disputed memories.
- `DELETE /memories/{id}`: forget one (with its history).
