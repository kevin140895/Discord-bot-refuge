"""Fonctions cassées du lot 4 : panneau /roles, temps vocal, légendes, commandes."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import bot as bot_module
from cogs.refuge_voice_activity import RefugeVoiceActivityCog
from models.refuge_world import RefugeBuildingState, RefugeWorldState
from services.refuge_secrets import RefugeSecretsService
from services.refuge_voice_activity import CommunityVoiceTracker
from storage.refuge_activity_store import RefugeActivityStore
from storage.refuge_world_store import RefugeWorldStore


@pytest.fixture
def offline_bot(monkeypatch):
    client = bot_module.RefugeBot(
        command_prefix="!", intents=discord.Intents.none()
    )
    for name in ("database", "xp_store", "rename_manager", "api_meter"):
        monkeypatch.setattr(getattr(bot_module, name), "start", AsyncMock())
    monkeypatch.setattr(bot_module.limiter, "start", MagicMock())
    monkeypatch.setattr(bot_module.level_feed, "setup", MagicMock())
    monkeypatch.setattr(client, "load_extension", AsyncMock())
    monkeypatch.setattr(client.tree, "sync", AsyncMock())
    return client


# ── H6 : le panneau /roles survit à un redéploiement ────────


@pytest.mark.asyncio
async def test_roles_panel_buttons_answer_after_a_restart(offline_bot):
    await offline_bot.setup_hook()

    registered = {
        item.custom_id
        for view in offline_bot.persistent_views
        for item in view.walk_children()
        if isinstance(item, discord.ui.Button)
    }
    assert {
        "role_platform_pc",
        "role_platform_console",
        "role_platform_mobile",
        "role_interest_notifications",
        "role_interest_community",
        "role_interest_paris",
        "role_reset_all",
    } <= registered


# ── H13 : les commandes globales sont toujours publiées ─────


@pytest.mark.asyncio
@pytest.mark.parametrize("guild_id", [0, 1234])
async def test_global_commands_are_always_synced(offline_bot, monkeypatch, guild_id):
    monkeypatch.setattr(bot_module, "GUILD_ID", guild_id)

    await offline_bot.setup_hook()

    targets = [
        getattr(call.kwargs.get("guild"), "id", None)
        for call in offline_bot.tree.sync.await_args_list
    ]
    assert targets.count(None) == 1
    assert (1234 in targets) is (guild_id == 1234)


# ── H7 : le temps vocal reprend après une coupure ───────────


@pytest.mark.asyncio
async def test_community_voice_resumes_with_the_discord_session(tmp_path):
    human = SimpleNamespace(bot=False)
    channel = SimpleNamespace(id=7, members=[human, human])
    guild = SimpleNamespace(afk_channel=None, voice_channels=[channel])
    client = SimpleNamespace(guilds=[guild])
    cog = RefugeVoiceActivityCog(client)
    cog.tracker = CommunityVoiceTracker(
        RefugeActivityStore(tmp_path / "activity.json")
    )
    listeners = dict(cog.get_listeners())

    await listeners["on_ready"]()
    assert cog.tracker.active_channel_ids == {7}
    await listeners["on_disconnect"]()
    assert not cog.tracker.active_channel_ids

    await listeners["on_resumed"]()

    assert cog.tracker.active_channel_ids == {7}


# ── H8 : seules les règles V2.2 débloquent les légendes ─────


class _Snapshot:
    def __init__(self, snapshot):
        self.snapshot = snapshot

    async def get_snapshot(self, **_kwargs):
        return self.snapshot


@pytest.mark.asyncio
async def test_ordinary_casino_play_unlocks_no_legend(tmp_path, monkeypatch):
    # Une mise gagnante à 23 h et un jackpot suffisaient avec les anciennes règles.
    activity = {
        "recent_buckets": {
            "2026-08-09T21:00:00+00:00": {
                "roulette_wagered_xp": 100,
                "roulette_payout_xp": 150,
                "machine_payout_xp": 500,
                "transactions": 1,
            }
        },
        "jackpots": [
            {
                "event_id": "j",
                "user_id": 1,
                "tier": tier,
                "occurred_at": "2026-08-09T05:00:00+00:00",
            }
            for tier in (500, 1000)
        ],
    }
    from storage.refuge_casino_activity_store import refuge_casino_activity_store

    monkeypatch.setattr(
        refuge_casino_activity_store, "get_snapshot", AsyncMock(return_value=activity)
    )
    world = RefugeWorldStore(tmp_path / "world.json")
    await world.save_state(
        RefugeWorldState(
            created_at="2026-08-01T00:00:00+00:00",
            buildings=(
                RefugeBuildingState(
                    "casino", level=1, state={"casino_events": ["break_in"]}
                ),
            ),
        )
    )
    service = RefugeSecretsService(
        world_store=world,
        activity_store=_Snapshot({}),
        achievement_store_=_Snapshot({}),
        timeline_service=SimpleNamespace(sync_under_world_lock=AsyncMock()),
    )
    await service.sync(at=datetime(2026, 8, 8, tzinfo=timezone.utc))

    result = await service.sync(at=datetime(2026, 8, 9, 21, 5, tzinfo=timezone.utc))

    assert result.discoveries == ()
    # Les légendes déjà acquises restent affichées.
    assert result.state.buildings[0].state == {"casino_events": ["break_in"]}
