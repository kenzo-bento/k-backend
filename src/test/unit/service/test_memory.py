"""service.memory: feedback ingestion, extraction reconciliation, retries,
embeddings, retrieval and the planner's view. Gemini and the extraction
agent are replaced: embeddings by a deterministic bag-of-words vector (so
texts that share words are close), the agent by scripted proposals."""

import asyncio
import hashlib
import math
from datetime import date, datetime, timedelta, timezone

import psycopg
import pytest

import data.memory as memory_data
import service.embeddings as embeddings
import service.memory as service
from error import Missing
from model.memory import FeedbackCreate, MemoryOperation, MemoryProposal, MemoryScope

UTC = timezone.utc


def fake_vector(text: str) -> list[float]:
    values = [0.0] * embeddings.DIMENSIONS
    for word in text.lower().replace(".", " ").replace(",", " ").split():
        stem = word[:5]
        values[int(hashlib.md5(stem.encode()).hexdigest(), 16) % embeddings.DIMENSIONS] += 1
    norm = math.sqrt(sum(v * v for v in values)) or 1
    return [v / norm for v in values]


@pytest.fixture
def embedder(monkeypatch):
    """Embeddings work; ``state["down"] = True`` makes them fail."""
    state = {"down": False, "calls": []}

    async def embed(texts, task="document"):
        state["calls"].append((task, list(texts)))
        if state["down"]:
            raise embeddings.EmbeddingUnavailable("down")
        return [fake_vector(t) for t in texts]

    monkeypatch.setattr(embeddings, "embed", embed)
    return state


@pytest.fixture
def extractor(monkeypatch):
    """Scripted extraction: each call pops the next proposal (or exception)
    and records what the agent was shown."""
    state = {"proposals": [], "seen": []}

    async def extract(user_id, feedback, related):
        state["seen"].append({"feedback": feedback, "related": [m.id for m in related]})
        result = state["proposals"].pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(service, "_extract", extract)
    return state


def op(operation="create", text=None, kind="explicit_preference", confidence=0.9, memory_id=None, **fields):
    return MemoryOperation(operation=operation, memory_text=text, memory_type=kind, confidence=confidence,
                           memory_id=memory_id, **fields)


def give(conn, user, text="It went fine", **fields):
    return service.submit_feedback(conn, user.user_id, FeedbackCreate(raw_text=text, **fields))


def process(feedback):
    return asyncio.run(service.process_feedback(feedback.id))


def learn(conn, user, extractor, *operations, text="feedback"):
    """Submit feedback and process it with ``operations`` as the proposal."""
    extractor["proposals"].append(MemoryProposal(operations=list(operations)))
    feedback = give(conn, user, text)
    assert process(feedback) == "processed"
    return feedback


def memories(conn, user, statuses=("active", "disputed", "superseded")):
    return {m.memory_text: m for m in memory_data.list_memories(conn, user.user_id, statuses)}


def history(conn, user, memory):
    return [h["operation"] for h in memory_data.history(conn, user.user_id, memory.id)]


# --- ingestion -----------------------------------------------------------------------------

def test_feedback_is_stored_as_written_with_a_snapshot_of_the_task(conn, user, make_task):
    task = make_task(user.user_id, "Essay", hours=-3, length=2)
    feedback = give(conn, user, "  This took much longer than expected.  ", task_id=task.id)

    assert feedback.raw_text == "This took much longer than expected."
    assert feedback.status == "pending"
    assert feedback.context["name"] == "Essay" and feedback.context["planned_minutes"] == 120
    assert memory_data.list_feedback(conn, user.user_id, task.id)[0].id == feedback.id


def test_feedback_about_someone_elses_task_is_refused(conn, make_user, make_task):
    alice, bob = make_user("alice"), make_user("bob")
    task = make_task(alice.user_id, "Essay")
    with pytest.raises(Missing):
        give(conn, bob, task_id=task.id)


def test_raw_feedback_cannot_be_rewritten(conn, user):
    feedback = give(conn, user, "original words")
    with pytest.raises(psycopg.errors.RaiseException):
        with conn:
            conn.execute("UPDATE user_feedback SET raw_text = 'changed' WHERE id = %s", (feedback.id,))
    with conn:  # processing state may change
        conn.execute("UPDATE user_feedback SET status = 'processed' WHERE id = %s", (feedback.id,))


# --- extraction and reconciliation ---------------------------------------------------------

def test_processing_creates_memories_with_history_and_embeddings(conn, user, extractor, embedder):
    feedback = learn(conn, user, extractor,
                     op(text="Prefers studying in the morning.", scope=MemoryScope(level="activity", activity="Studying")),
                     op(text="Projects late at night are fine.", kind="inferred_preference", confidence=0.5))

    mine = memories(conn, user)
    morning = mine["Prefers studying in the morning."]
    assert morning.scope == MemoryScope(level="activity", activity="studying")
    assert history(conn, user, morning) == ["created"]
    assert memory_data.list_feedback(conn, user.user_id)[0].status == "processed"
    assert memory_data.unembedded(conn, 10, user.user_id) == []
    assert feedback.id


def test_explicit_preferences_are_sure_and_single_inferences_are_capped(conn, user, extractor, embedder):
    learn(conn, user, extractor,
          op(text="Never schedule essays back to back.", kind="explicit_preference", confidence=0.5),
          op(text="Works better in the morning.", kind="inferred_preference", confidence=0.95),
          op(text="Gets distracted in long afternoon blocks.", kind="behavioral_observation", confidence=0.9))

    mine = memories(conn, user)
    assert mine["Never schedule essays back to back."].confidence >= service.EXPLICIT_FLOOR
    assert mine["Works better in the morning."].confidence <= service.INFERRED_CAP
    assert mine["Gets distracted in long afternoon blocks."].confidence <= service.INFERRED_CAP


def test_more_evidence_reinforces_and_a_repeat_is_not_a_duplicate(conn, user, extractor, embedder):
    learn(conn, user, extractor, op(text="Works better in the morning.", kind="inferred_preference", confidence=0.4))
    first = memories(conn, user)["Works better in the morning."]

    learn(conn, user, extractor, op("reinforce", memory_id=first.id, kind="inferred_preference", confidence=0.4))
    learn(conn, user, extractor, op(text="works better in the morning", kind="inferred_preference", confidence=0.4))

    mine = memories(conn, user)
    assert len(mine) == 1
    again = mine["Works better in the morning."]
    assert again.evidence_count == 3 and again.confidence > first.confidence
    assert history(conn, user, again) == ["created", "reinforced", "reinforced"]


def test_contradicting_an_inference_disputes_it(conn, user, extractor, embedder):
    learn(conn, user, extractor, op(text="Works better in the morning.", kind="inferred_preference", confidence=0.5))
    memory = memories(conn, user)["Works better in the morning."]

    learn(conn, user, extractor, op("contradict", memory_id=memory.id, kind="behavioral_observation", confidence=0.4))

    after = memories(conn, user)["Works better in the morning."]
    assert after.status == "disputed" and after.confidence == pytest.approx(memory.confidence / 2)
    assert history(conn, user, after) == ["created", "contradicted"]


def test_inferred_evidence_never_overrides_an_explicit_preference(conn, user, extractor, embedder):
    learn(conn, user, extractor, op(text="Prefers studying in the morning."))
    rule = memories(conn, user)["Prefers studying in the morning."]

    learn(conn, user, extractor,
          op("contradict", memory_id=rule.id, kind="behavioral_observation", confidence=0.6))
    learn(conn, user, extractor,
          op("supersede", memory_id=rule.id, text="Prefers studying at night.", kind="inferred_preference",
             confidence=0.5))

    mine = memories(conn, user)
    assert mine["Prefers studying in the morning."].status == "active"
    assert mine["Prefers studying in the morning."].confidence == rule.confidence
    assert "Prefers studying at night." not in mine
    assert history(conn, user, rule) == ["created", "contradicted", "contradicted"]


def test_the_user_changing_their_mind_supersedes_with_history(conn, user, extractor, embedder):
    learn(conn, user, extractor, op(text="Prefers studying in the morning."))
    old = memories(conn, user)["Prefers studying in the morning."]

    learn(conn, user, extractor, op("supersede", memory_id=old.id, text="Now prefers studying in the evening."))

    mine = memories(conn, user)
    new = mine["Now prefers studying in the evening."]
    assert mine["Prefers studying in the morning."].status == "superseded"
    assert mine["Prefers studying in the morning."].superseded_by == new.id
    assert history(conn, user, old) == ["created", "superseded"]
    assert history(conn, user, new) == ["created"]
    assert [m.memory_text for m in service.list_memories(conn, user.user_id)] == ["Now prefers studying in the evening."]


def test_a_temporary_circumstance_expires(conn, user, extractor, embedder):
    learn(conn, user, extractor,
          op(text="Recovering from a cold.", kind="temporary_circumstance", confidence=0.8,
             expires_on=date.today() + timedelta(days=90)))
    memory = memories(conn, user)["Recovering from a cold."]
    assert memory.expires_at <= datetime.now(UTC) + timedelta(days=service.TEMPORARY_MAX_DAYS + 1)

    with conn:
        conn.execute("UPDATE user_memories SET expires_at = now() - interval '1 day' WHERE id = %s", (memory.id,))
    assert memories(conn, user) == {}
    assert memory_data.candidates(conn, user.user_id, None) == []


def test_operations_on_other_users_memories_are_skipped(conn, make_user, extractor, embedder):
    alice, bob = make_user("alice"), make_user("bob")
    learn(conn, alice, extractor, op(text="Alice studies at dawn."))
    alices = memories(conn, alice)["Alice studies at dawn."]

    learn(conn, bob, extractor, op("supersede", memory_id=alices.id, text="Bob's take."),
          op("reinforce", memory_id=alices.id))

    assert memories(conn, alice)["Alice studies at dawn."].status == "active"
    assert memories(conn, alice)["Alice studies at dawn."].evidence_count == 1
    assert memories(conn, bob) == {}


# --- failures and retries ------------------------------------------------------------------

def test_a_failed_extraction_keeps_the_feedback_for_a_retry(conn, user, extractor, embedder):
    extractor["proposals"] = [service.ExtractionFailed("bad output"),
                              MemoryProposal(operations=[op(text="Prefers mornings.")])]
    feedback = give(conn, user, "I prefer mornings")

    assert process(feedback) == "failed"
    [stored] = memory_data.list_feedback(conn, user.user_id)
    assert (stored.status, stored.raw_text) == ("failed", "I prefer mornings")
    assert memories(conn, user) == {}
    # Not due yet: the backoff holds it.
    assert process(feedback) == "skipped"

    with conn:
        conn.execute("UPDATE user_feedback SET next_attempt_at = now() WHERE id = %s", (feedback.id,))
    counts = asyncio.run(service.sweep_async())
    assert counts["processed"] == 1
    assert "Prefers mornings." in memories(conn, user)


def test_feedback_cut_off_mid_way_is_recovered(conn, user, extractor, embedder):
    extractor["proposals"] = [MemoryProposal(operations=[op(text="Prefers mornings.")])]
    feedback = give(conn, user)
    with conn:
        conn.execute("""UPDATE user_feedback SET status = 'processing', attempts = 1,
                        claimed_at = now() - interval '1 hour' WHERE id = %s""", (feedback.id,))

    counts = asyncio.run(service.sweep_async())

    assert counts["recovered"] == 1 and counts["processed"] == 1


def test_giving_up_after_the_last_attempt_keeps_the_feedback(conn, user, extractor, embedder):
    feedback = give(conn, user)
    with conn:
        conn.execute("UPDATE user_feedback SET status = 'failed', attempts = %s WHERE id = %s",
                     (service.MAX_ATTEMPTS, feedback.id))
    assert process(feedback) == "skipped"
    assert memory_data.list_feedback(conn, user.user_id)[0].raw_text == "It went fine"


def test_without_embeddings_memories_wait_and_are_embedded_later(conn, user, extractor, embedder):
    embedder["down"] = True
    learn(conn, user, extractor, op(text="Prefers mornings."))
    assert len(memory_data.unembedded(conn, 10, user.user_id)) == 1

    embedder["down"] = False
    assert asyncio.run(service.sweep_async())["embedded"] == 1
    assert memory_data.unembedded(conn, 10, user.user_id) == []


def test_changing_a_memorys_text_makes_its_embedding_again(conn, user, extractor, embedder):
    learn(conn, user, extractor, op(text="Prefers mornings.", kind="inferred_preference", confidence=0.4))
    memory = memories(conn, user)["Prefers mornings."]
    embedder["down"] = True
    learn(conn, user, extractor, op("update", memory_id=memory.id, text="Prefers studying before noon.",
                                    kind="inferred_preference", confidence=0.4))
    [(memory_id, text, _)] = memory_data.unembedded(conn, 10, user.user_id)
    assert (memory_id, text) == (memory.id, "Prefers studying before noon.")


def test_memories_are_embedded_phrased_like_queries(conn, user, extractor, embedder):
    learn(conn, user, extractor, op(text="Prefers studying in the morning.",
                                    scope=MemoryScope(level="activity", activity="studying")))
    documents = [texts for task, texts in embedder["calls"] if task == "document"]
    assert documents[-1] == ["When scheduling studying: Prefers studying in the morning."]
    assert service.query_text(["studying"], "chemistry tomorrow") == "When scheduling studying: chemistry tomorrow"


# --- retrieval -------------------------------------------------------------------------------

from schemas.characterized_request import CharacterizedRequest


@pytest.fixture
def library(conn, user, extractor, embedder):
    learn(conn, user, extractor,
          op(text="Prefers studying chemistry in the morning.", scope=MemoryScope(level="activity", activity="studying")),
          op(text="Gym sessions work best right after work.", kind="inferred_preference", confidence=0.5,
             scope=MemoryScope(level="activity", activity="gym")),
          op(text="Essays take about twice the planned time.", kind="duration_observation", confidence=0.5,
             scope=MemoryScope(level="activity", activity="essays")),
          op(text="Gets distracted in long afternoon blocks.", kind="behavioral_observation", confidence=0.3),
          op(text="Never schedule anything before 8 AM.", kind="explicit_preference"))
    return memories(conn, user)


def chosen(conn, user, activities=(), categories=(), query=None, limit=service.PLANNING_LIMIT):
    vector = embeddings.to_sql(fake_vector(query)) if query else None
    return [m.memory_text for m in service.select(memory_data.candidates(conn, user.user_id, vector),
                                                  activities=activities, categories=categories, limit=limit)]


def test_structure_decides_what_applies(conn, user, library):
    found = chosen(conn, user, activities=["Essay"])  # singular matches "essays"

    assert "Essays take about twice the planned time." in found
    # General memories always apply, explicit preferences first.
    assert found[0] == "Never schedule anything before 8 AM."
    assert "Gets distracted in long afternoon blocks." in found
    # Other activities need a vector to earn a place; without one they're left out.
    assert "Gym sessions work best right after work." not in found
    assert "Prefers studying chemistry in the morning." not in found


def test_similarity_only_fills_spare_room_and_has_no_threshold(conn, user, library):
    found = chosen(conn, user, activities=["essays"], query="chemistry studying in the morning")
    # Nearest leftover first, and every leftover fits: no cut-off.
    assert found.index("Prefers studying chemistry in the morning.") < found.index("Gym sessions work best right after work.")

    tight = chosen(conn, user, activities=["essays"], query="chemistry studying in the morning", limit=3)
    assert len(tight) == 3 and "Gym sessions work best right after work." not in tight


def test_an_embedding_is_asked_for_only_when_it_could_change_the_choice(conn, user, library):
    candidates = memory_data.candidates(conn, user.user_id, None)
    assert service.needs_vector(candidates, activities=["essays"])  # studying and gym are left over
    assert not service.needs_vector(candidates, activities=["essays", "studying", "gym"])
    assert not service.needs_vector(candidates, activities=["essays"], limit=3)  # no room left


def characterized(activities=(), prompt="study chemistry tomorrow"):
    return CharacterizedRequest(original_prompt=prompt, intent="add", schedulers=["task"],
                                activities=list(activities))


def test_planning_context_reads_the_users_memories_as_text(conn, user, library, embedder):
    embedder["calls"].clear()
    text, shown = asyncio.run(service.planning_context(user.user_id, characterized(["studying", "gym", "essays"])))

    assert "What K. has learned" in text
    assert "[explicit preference · studying · sure] Prefers studying chemistry in the morning." in text
    assert "explicit preferences are the user's own rules" in text
    assert len(shown) == len(library)
    assert embedder["calls"] == []  # everything matched by structure: no embedding call


def test_planning_context_embeds_once_when_some_dont_match(conn, user, library, embedder):
    embedder["calls"].clear()
    text, _ = asyncio.run(service.planning_context(user.user_id, characterized(["essays"])))
    assert [task for task, _ in embedder["calls"]] == ["query"]
    assert "Gym sessions work best right after work." in text  # room to spare, so leftovers fill it


def test_planning_context_without_embeddings_still_applies_structure(conn, user, library, embedder):
    embedder["down"] = True
    text, _ = asyncio.run(service.planning_context(user.user_id, characterized(["essays"])))
    assert "Essays take about twice the planned time." in text
    assert "Gym sessions work best right after work." not in text


def test_planning_context_never_fails_planning(conn, user, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("database down")
    monkeypatch.setattr(memory_data, "candidates", broken)
    assert asyncio.run(service.planning_context(user.user_id, characterized())) == ("", frozenset())


def test_retrieval_never_crosses_users(conn, make_user, user, library, extractor):
    bob = make_user("bob")
    learn(conn, bob, extractor, op(text="Bob prefers studying chemistry at night."))

    assert "Bob prefers studying chemistry at night." not in chosen(conn, user, query="chemistry studying at night")
    assert chosen(conn, bob, query="chemistry studying") == ["Bob prefers studying chemistry at night."]


def test_the_extraction_agent_is_shown_related_memories(conn, user, library, extractor):
    learn(conn, user, extractor, op(text="Likes chemistry flashcards.", kind="inferred_preference", confidence=0.4),
          text="studying chemistry in the morning went really well")
    related = extractor["seen"][-1]["related"]
    assert library["Prefers studying chemistry in the morning."].id in related


# --- the search_memories tool ----------------------------------------------------------------

from types import SimpleNamespace

import tools.memory_tools as memory_tools


@pytest.fixture
def search(user):
    memory_tools._cache.clear()

    def run(questions, activity=None, shown=frozenset()):
        token = service.SHOWN_MEMORIES.set(shown)
        try:
            return asyncio.run(memory_tools.search_memories.coroutine(
                SimpleNamespace(context={"user_id": str(user.user_id), "timezone": "UTC"}), questions, activity))
        finally:
            service.SHOWN_MEMORIES.reset(token)
    return run


def test_search_finds_memories_by_meaning_in_one_batched_call(library, search, embedder):
    embedder["calls"].clear()
    found = search(["how long essays take", "when to go to the gym"])
    texts = [r["memory"] for r in found]
    assert "Essays take about twice the planned time." in texts
    assert "Gym sessions work best right after work." in texts
    assert [task for task, _ in embedder["calls"]] == ["query"]  # both questions, one request
    assert {"memory", "kind", "applies_to", "certainty"} <= set(found[0])


def test_search_leaves_out_what_the_plan_was_already_given(library, search):
    essays = library["Essays take about twice the planned time."].id
    texts = [r["memory"] for r in search(["how long essays take"], shown=frozenset({essays}))]
    assert "Essays take about twice the planned time." not in texts
    assert search(["anything"], shown=frozenset(m.id for m in library.values())) == []


def test_search_answers_repeats_from_its_cache(library, search, embedder):
    search(["how long essays take"])
    embedder["calls"].clear()
    search(["How long  essays take"])
    assert embedder["calls"] == []


def test_search_falls_back_to_keywords_and_activity_without_embeddings(library, search, embedder):
    embedder["down"] = True
    texts = [r["memory"] for r in search(["essays duration"], activity="essay")]
    assert texts[0] == "Essays take about twice the planned time."


def test_search_gives_up_on_a_slow_embedding(library, search, monkeypatch):
    async def slow(texts, task="document"):
        await asyncio.sleep(5)
    monkeypatch.setattr(embeddings, "embed", slow)
    monkeypatch.setattr(service, "EMBED_TIMEOUT", 0.05)
    texts = [r["memory"] for r in search(["gym"], activity="gym")]
    assert texts == ["Gym sessions work best right after work."]


def test_search_is_capped_and_needs_a_question(library, search):
    assert search(["   "]) == "Give at least one question."
    assert len(search(["a", "b", "c", "d", "e"])) <= memory_tools.MAX_RESULTS


def test_forgetting_deletes_the_memory_and_its_history(conn, user, library):
    memory = library["Gym sessions work best right after work."]
    service.forget(conn, user.user_id, memory.id)
    assert "Gym sessions work best right after work." not in memories(conn, user)
    assert memory_data.history(conn, user.user_id, memory.id) == []
    with pytest.raises(Missing):
        service.forget(conn, user.user_id, memory.id)


def test_embeddings_without_a_key_are_unavailable_not_an_error():
    assert not embeddings.configured()
    with pytest.raises(embeddings.EmbeddingUnavailable):
        asyncio.run(embeddings.embed(["anything"]))
    assert asyncio.run(embeddings.embed([])) == []


def test_vectors_are_written_in_pgvectors_text_format():
    assert embeddings.to_sql([0.5, -0.25]) == "[0.5000000,-0.2500000]"
    assert embeddings.to_sql(None) is None
    assert embeddings._normalize([3, 4]) == [0.6, 0.8]
