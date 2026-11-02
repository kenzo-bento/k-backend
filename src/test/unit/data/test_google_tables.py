"""Data layers backing the Google Calendar integration: the integration row,
watch channels, task/event links (map) and the deleted-task archive."""

from datetime import timedelta

import pytest

import data.integration as integration_data
import data.mapping as mapping
import data.watch_channels as watch_channels
import data.xtasks as xtasks
from error import Missing


# --- google_integration ------------------------------------------------------

def test_integration_missing_is_none(conn, user):
    assert integration_data.get_integration(conn, user.user_id) is None


def test_upsert_inserts_then_replaces_keeping_created_at(conn, user):
    with conn:
        first = integration_data.upsert_integration(conn, user.user_id, "enc-1", "primary")
        second = integration_data.upsert_integration(conn, user.user_id, "enc-2", "primary")

    assert second["refresh_token"] == "enc-2"
    assert second["created_at"] == first["created_at"]
    assert second["updated_at"] >= first["updated_at"]
    assert second["sync_token"] is None


def test_sync_token_set_and_cleared(conn, user):
    with conn:
        integration_data.upsert_integration(conn, user.user_id, "enc", "primary")
        assert integration_data.set_sync_token(conn, user.user_id, "tok") is True
    assert integration_data.get_integration(conn, user.user_id)["sync_token"] == "tok"

    with conn:
        integration_data.set_sync_token(conn, user.user_id, None)
    assert integration_data.get_integration(conn, user.user_id)["sync_token"] is None


def test_sync_token_without_integration(conn, user):
    assert integration_data.set_sync_token(conn, user.user_id, "tok") is False


def test_upsert_does_not_reset_sync_token(conn, user):
    # Token rotation re-upserts the row; it must not force a full resync.
    with conn:
        integration_data.upsert_integration(conn, user.user_id, "enc-1", "primary")
        integration_data.set_sync_token(conn, user.user_id, "tok")
        integration_data.upsert_integration(conn, user.user_id, "enc-2", "primary")
    assert integration_data.get_integration(conn, user.user_id)["sync_token"] == "tok"


def test_delete_integration(conn, user):
    with conn:
        integration_data.upsert_integration(conn, user.user_id, "enc", "primary")
        assert integration_data.delete_integration(conn, user.user_id) is True
        assert integration_data.delete_integration(conn, user.user_id) is False


# --- google_watch_channels ---------------------------------------------------

def ms(when) -> int:
    return int(when.timestamp() * 1000)


def test_channel_create_and_lookup(conn, user, now):
    with conn:
        channel = watch_channels.create(conn, user.user_id, "ch-1", "res-1", "secret", ms(now))

    assert channel == {"user_id": user.user_id, "channel_id": "ch-1", "resource_id": "res-1",
                       "channel_token": "secret", "expiration": ms(now)}
    assert watch_channels.get_by_user_id(conn, user.user_id) == channel
    assert watch_channels.get_by_channel_id(conn, "nope") is None


def test_channel_create_replaces_the_users_previous_channel(conn, user, now):
    with conn:
        watch_channels.create(conn, user.user_id, "ch-old", "res", "t1", ms(now))
        watch_channels.create(conn, user.user_id, "ch-new", "res", "t2", ms(now))

    assert watch_channels.get_by_channel_id(conn, "ch-old") is None
    assert watch_channels.get_by_user_id(conn, user.user_id)["channel_id"] == "ch-new"


def test_get_expiring_returns_channels_before_cutoff_soonest_first(conn, make_user, now):
    users = [make_user() for _ in range(4)]
    with conn:
        watch_channels.create(conn, users[0].user_id, "in-20h", "r", "t", ms(now + timedelta(hours=20)))
        watch_channels.create(conn, users[1].user_id, "in-2h", "r", "t", ms(now + timedelta(hours=2)))
        watch_channels.create(conn, users[2].user_id, "expired", "r", "t", ms(now - timedelta(hours=1)))
        watch_channels.create(conn, users[3].user_id, "in-3d", "r", "t", ms(now + timedelta(days=3)))

    expiring = watch_channels.get_expiring(conn, now + timedelta(hours=24))
    assert [c["channel_id"] for c in expiring] == ["expired", "in-2h", "in-20h"]


def test_get_expiring_treats_naive_cutoff_as_utc(conn, user, now):
    with conn:
        watch_channels.create(conn, user.user_id, "ch", "r", "t", ms(now + timedelta(hours=1)))
    cutoff = (now + timedelta(hours=2)).replace(tzinfo=None)
    assert len(watch_channels.get_expiring(conn, cutoff)) == 1


def test_channel_delete(conn, user, now):
    with conn:
        watch_channels.create(conn, user.user_id, "ch", "r", "t", ms(now))
        assert watch_channels.delete(conn, user.user_id) is True
        assert watch_channels.delete(conn, user.user_id) is False


# --- map ---------------------------------------------------------------------

def test_mapping_round_trip(conn, user):
    with conn:
        mapping.create(conn, user.user_id, 7, "evt-7")
    assert mapping.get_task_id(conn, user.user_id, "evt-7") == 7
    assert mapping.get_google_event_id(conn, user.user_id, 7) == "evt-7"


def test_mapping_create_is_idempotent(conn, user):
    with conn:
        mapping.create(conn, user.user_id, 7, "evt-7")
        mapping.create(conn, user.user_id, 7, "evt-7")
    assert conn.execute("select count(*) from map").fetchone()[0] == 1


def test_mapping_missing(conn, user):
    with pytest.raises(Missing):
        mapping.get_task_id(conn, user.user_id, "nope")
    with pytest.raises(Missing):
        mapping.get_google_event_id(conn, user.user_id, 1)


def test_mapping_is_scoped_to_the_user(conn, make_user):
    alice, bob = make_user(), make_user()
    with conn:
        mapping.create(conn, alice.user_id, 1, "evt-1")
    with pytest.raises(Missing):
        mapping.get_task_id(conn, bob.user_id, "evt-1")


def test_mapping_deletes(conn, make_user):
    alice, bob = make_user(), make_user()
    with conn:
        mapping.create(conn, alice.user_id, 1, "evt-1")
        mapping.create(conn, alice.user_id, 2, "evt-2")
        mapping.create(conn, alice.user_id, 3, "evt-3")
        mapping.create(conn, bob.user_id, 4, "evt-4")

        assert mapping.delete_by_event(conn, alice.user_id, "evt-1") is True
        assert mapping.delete_by_task(conn, alice.user_id, 2) is True
        assert mapping.delete_all(conn, alice.user_id) == 1

    assert mapping.get_task_id(conn, bob.user_id, "evt-4") == 4


# --- xtasks ------------------------------------------------------------------

def test_xtasks_archives_task_with_its_event(conn, user, make_task):
    task = make_task(user.user_id, "Gone")
    with conn:
        xtasks.create(conn, user.user_id, task, "evt-1")

    row = conn.execute("select id, name, google_event_id, deleted_at from xtasks").fetchone()
    assert row[:3] == (task.id, "Gone", "evt-1")
    assert row[3] is not None
    assert xtasks.is_deleted_event(conn, user.user_id, "evt-1") is True
    assert xtasks.is_deleted_event(conn, user.user_id, "evt-2") is False


def test_xtasks_is_scoped_to_the_user(conn, make_user, make_task):
    alice, bob = make_user(), make_user()
    task = make_task(alice.user_id)
    with conn:
        xtasks.create(conn, alice.user_id, task, "evt-1")
    assert xtasks.is_deleted_event(conn, bob.user_id, "evt-1") is False


def test_xtasks_without_event(conn, user, make_task):
    task = make_task(user.user_id)
    with conn:
        xtasks.create(conn, user.user_id, task, None)
    assert conn.execute("select google_event_id from xtasks").fetchone() == (None,)
