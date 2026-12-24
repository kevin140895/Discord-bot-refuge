from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from models.refuge_world import RefugeBuildingState, RefugeWorldState
from services.refuge_secrets import REFUGE_SECRETS_STATE_KEY, RefugeSecretsService
from storage.refuge_world_store import RefugeWorldStore
from utils.achievements import ACHIEVEMENT_BY_ID


class _SnapshotStore:
    def __init__(self, snapshot):
        self.snapshot = snapshot

    async def get_snapshot(self, **_kwargs):
        return self.snapshot


class _Timeline:
    async def sync_under_world_lock(self, *, at=None):
        return None


async def _service(tmp_path):
    world_store = RefugeWorldStore(tmp_path / "world.json")
    await world_store.save_state(
        RefugeWorldState(
            created_at="2026-08-01T00:00:00+00:00",
            buildings=(
                RefugeBuildingState("casino", level=1),
                RefugeBuildingState("fire", level=1),
                RefugeBuildingState("hall", level=1),
            ),
        )
    )
    voice = _SnapshotStore({"recent_voice_buckets": {}})
    achievements = _SnapshotStore({"users": {}})
    service = RefugeSecretsService(
        world_store=world_store,
        activity_store=voice,
        achievement_store_=achievements,
        timeline_service=_Timeline(),
    )
    return service, world_store, voice, achievements


def _event_ids(state):
    return {event.event_id for event in state.events}


def _building(state, building_id):
    return next(item for item in state.buildings if item.building_id == building_id)


@pytest.mark.asyncio
async def test_first_sync_is_prospective_and_never_backfills_old_evidence(tmp_path):
    service, world_store, voice, achievements = await _service(tmp_path)
    old = "2026-08-09T10:00:00+00:00"
    voice.snapshot = {"recent_voice_buckets": {old: 60}}
    achievements.snapshot = {"users": {"42": {next(iter(ACHIEVEMENT_BY_ID)): old}}}
    activated_at = datetime(2026, 8, 9, 16, 50, tzinfo=timezone.utc)
    first = await service.sync(at=activated_at)
    second = await service.sync(
        at=datetime(2026, 8, 9, 16, 51, tzinfo=timezone.utc)
    )

    assert first.discoveries == ()
    assert second.discoveries == ()
    state = await world_store.get_state()
    assert state.events == ()
    assert state.state[REFUGE_SECRETS_STATE_KEY]["enabled_at"] == activated_at.isoformat()


@pytest.mark.asyncio
async def test_fire_discovers_only_from_real_post_activation_dayparts(tmp_path):
    service, world_store, voice, _achievements = await _service(tmp_path)
    await service.sync(at=datetime(2026, 8, 8, 0, 0, tzinfo=timezone.utc))

    # Europe/Paris in August is UTC+2: 07:00, 12:00, 20:00 and 23:00 local.
    voice.snapshot = {
        "recent_voice_buckets": {
            "2026-08-09T05:00:00+00:00": 60,
            "2026-08-09T10:00:00+00:00": 60,
            "2026-08-09T18:00:00+00:00": 60,
            "2026-08-09T21:00:00+00:00": 60,
        }
    }
    result = await service.sync(
        at=datetime(2026, 8, 9, 21, 1, tzinfo=timezone.utc)
    )

    assert {item.marker_id for item in result.discoveries} >= {
        "first_visitor",
        "night_of_stars",
        "full_circle",
    }
    state = await world_store.get_state()
    assert {
        "fire:secret:first_visitor",
        "fire:secret:night_of_stars",
        "fire:secret:full_circle",
    }.issubset(_event_ids(state))
    assert set(_building(state, "fire").state["secret_events"]) == {
        "first_visitor",
        "night_of_stars",
        "full_circle",
    }

    again = await service.sync(
        at=datetime(2026, 8, 9, 21, 2, tzinfo=timezone.utc)
    )
    assert again.discoveries == ()


@pytest.mark.asyncio
async def test_hall_secrets_use_post_activation_achievement_history(tmp_path):
    service, world_store, _voice, achievements = await _service(tmp_path)
    await service.sync(at=datetime(2026, 8, 8, 0, 0, tzinfo=timezone.utc))

    by_category = {}
    for achievement_id, definition in ACHIEVEMENT_BY_ID.items():
        by_category.setdefault(definition.category, achievement_id)
    assert by_category

    users = {"42": {}, "99": {}}
    base_time = datetime(2026, 8, 9, 10, 0, tzinfo=timezone.utc)
    for index, achievement_id in enumerate(by_category.values()):
        user = "42" if index % 2 == 0 else "99"
        users[user][achievement_id] = (base_time + timedelta(minutes=index)).isoformat()
    if not users["99"]:
        used = set(users["42"])
        extra_id = next(
            (item for item in ACHIEVEMENT_BY_ID if item not in used),
            next(iter(ACHIEVEMENT_BY_ID)),
        )
        users["99"][extra_id] = (base_time + timedelta(hours=1)).isoformat()
    achievements.snapshot = {"users": users}

    result = await service.sync(
        at=datetime(2026, 8, 10, 0, 0, tzinfo=timezone.utc)
    )

    assert {item.marker_id for item in result.discoveries} >= {
        "memory_flame",
        "endless_book",
        "forgotten_crown",
    }
    state = await world_store.get_state()
    assert {
        "hall:secret:memory_flame",
        "hall:secret:endless_book",
        "hall:secret:forgotten_crown",
    }.issubset(_event_ids(state))
