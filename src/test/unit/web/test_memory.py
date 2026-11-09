from datetime import datetime, timezone

import pytest

import service.memory as memory_service
import web.memory as web
from error import Missing
from model.memory import Feedback, Memory, MemoryScope

NOW = datetime(2027, 1, 4, tzinfo=timezone.utc)
FEEDBACK = Feedback(id=5, task_id=3, raw_text="It took ages", created_at=NOW, status="pending")
MEMORY = Memory(id=9, memory_text="Prefers mornings.", memory_type="explicit_preference", scope=MemoryScope(),
                confidence=0.9, evidence_count=1, status="active", created_at=NOW, updated_at=NOW,
                last_observed_at=NOW)


@pytest.fixture
def client(client_for):
    return client_for(web.router)


def test_feedback_is_accepted_and_processed_after_the_response(client, stub):
    calls = stub(memory_service, "submit_feedback", FEEDBACK)
    processed = stub(memory_service, "process_feedback")

    response = client.post("/feedback", json={"raw_text": "It took ages", "task_id": 3})

    assert response.status_code == 202 and response.json()["status"] == "pending"
    assert calls[0][0][2].raw_text == "It took ages"
    assert processed == [((5,), {})]


@pytest.mark.parametrize("body", [{"raw_text": ""}, {"raw_text": "x" * 4001}, {}])
def test_bad_feedback_is_422(client, stub, body):
    stub(memory_service, "submit_feedback", FEEDBACK)
    assert client.post("/feedback", json=body).status_code == 422


def test_feedback_about_a_missing_task_is_404(client, stub):
    stub(memory_service, "submit_feedback", Missing(msg="Task 3 not found"))
    processed = stub(memory_service, "process_feedback")
    assert client.post("/feedback", json={"raw_text": "x", "task_id": 3}).status_code == 404
    assert processed == []


def test_memories_are_listed_and_forgotten(client, stub):
    stub(memory_service, "list_memories", [MEMORY])
    assert client.get("/memories").json()[0]["memory_text"] == "Prefers mornings."

    calls = stub(memory_service, "forget")
    assert client.delete("/memories/9").status_code == 204
    assert calls[0][0][1:] == (1, 9)
    stub(memory_service, "forget", Missing(msg="Memory 9 not found"))
    assert client.delete("/memories/9").status_code == 404


def test_requires_auth(client_for):
    client = client_for(web.router, authed=False)
    assert client.get("/memories").status_code == 401
    assert client.post("/feedback", json={"raw_text": "x"}).status_code == 401
