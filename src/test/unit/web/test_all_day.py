from datetime import date, datetime, timezone

import pytest

import web.all_day as web
from error import Missing
from model.all_day import AllDayTask

ITEM = AllDayTask(id=7, name="Trip", start_date=date(2027, 5, 3), end_date=date(2027, 5, 5),
                  category="personal", updated_at=datetime(2027, 1, 1, tzinfo=timezone.utc))


@pytest.fixture
def client(client_for):
    return client_for(web.router)


def test_range_passes_dates_through(client, stub):
    calls = stub(web.service, "get_range", [ITEM])
    response = client.get("/all-day", params={"start": "2027-05-01", "end": "2027-05-07"})
    assert response.status_code == 200
    [body] = response.json()
    assert (body["kind"], body["start_date"], body["end_date"], body["reminder_time"]) == \
        ("all_day", "2027-05-03", "2027-05-05", "09:00:00")
    assert calls[0][0][2:] == (date(2027, 5, 1), date(2027, 5, 7))


@pytest.mark.parametrize("params", [
    {"start": "2027-05-07", "end": "2027-05-01"},
    {"start": "2027-01-01", "end": "2028-03-01"},
    {"start": "not-a-date", "end": "2027-05-01"},
])
def test_bad_ranges_are_422(client, stub, params):
    stub(web.service, "get_range", [])
    assert client.get("/all-day", params=params).status_code == 422


def test_create_defaults_end_date(client, stub):
    calls = stub(web.service, "create", ITEM)
    response = client.post("/all-day", json={"name": "Trip", "start_date": "2027-05-03", "category": "personal"})
    assert response.status_code == 201
    sent = calls[0][0][2]
    assert sent.end_date == date(2027, 5, 3)


def test_create_with_end_before_start_is_422(client, stub):
    stub(web.service, "create", ITEM)
    response = client.post("/all-day", json={"name": "Trip", "start_date": "2027-05-03",
                                              "end_date": "2027-05-01", "category": "personal"})
    assert response.status_code == 422


def test_missing_is_404(client, stub):
    stub(web.service, "get_one", Missing(msg="All-day task 7 not found"))
    stub(web.service, "modify", Missing(msg="All-day task 7 not found"))
    stub(web.service, "delete", Missing(msg="All-day task 7 not found"))
    assert client.get("/all-day/7").status_code == 404
    assert client.patch("/all-day/7", json={"name": "x"}).status_code == 404
    assert client.delete("/all-day/7").status_code == 404


def test_patch_value_error_is_422(client, stub):
    stub(web.service, "modify", ValueError("end_date must be on or after start_date"))
    assert client.patch("/all-day/7", json={"start_date": "2027-06-01"}).status_code == 422


def test_complete_and_uncomplete(client, stub):
    calls = stub(web.service, "complete", ITEM)
    assert client.post("/all-day/7/complete").status_code == 200
    assert client.delete("/all-day/7/complete").status_code == 200
    assert [c[0][3] for c in calls] == [True, False]


def test_requires_auth(client_for):
    assert client_for(web.router, authed=False).get("/all-day/7").status_code == 401
