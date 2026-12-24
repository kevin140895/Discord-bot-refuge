"""Le temps vocal en cours doit être crédité quand le bot s'arrête."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import cogs.seasonal_leaderboards as seasonal
import cogs.xp as xp
from storage.season_store import SeasonStore
from storage.xp_store import XPStore


def _member(user_id, *, bot=False):
    guild = SimpleNamespace(id=1, get_channel=lambda _id: None)
    return SimpleNamespace(bot=bot, id=user_id, guild=guild)


def _bot(*channels, stages=()):
    guild = SimpleNamespace(
        id=1, voice_channels=list(channels), stage_channels=list(stages)
    )
    return SimpleNamespace(guilds=[guild])


@pytest.fixture
def state(monkeypatch, tmp_path):
    store = XPStore(str(tmp_path / "data.json"))
    seasons = SeasonStore(tmp_path / "season_stats.json")
    monkeypatch.setattr(xp, "xp_store", store)
    monkeypatch.setattr(xp, "season_store", seasons)
    monkeypatch.setattr(xp, "voice_times", {})
    monkeypatch.setattr(xp, "DAILY_STATS", {})
    monkeypatch.setattr(xp, "XP_BOOSTS", {})
    monkeypatch.setattr(xp, "XP_BOOST_STARTS", {})
    monkeypatch.setattr(xp, "XP_BOOST_HISTORY", {})
    monkeypatch.setattr(xp, "get_voice_bonus_windows", lambda *_a: [])
    monkeypatch.setattr(xp, "schedule_checkpoint", AsyncMock())
    saved = {}

    async def save_voice():
        saved["voice_times"] = dict(xp.voice_times)

    async def save_daily():
        saved["daily"] = json.loads(json.dumps(xp.DAILY_STATS))

    monkeypatch.setattr(xp, "save_voice_times_to_disk", save_voice)
    monkeypatch.setattr(xp, "save_daily_stats_to_disk", save_daily)
    monkeypatch.setattr(xp, "save_xp_boosts_to_disk", AsyncMock())
    return SimpleNamespace(store=store, seasons=seasons, saved=saved)


def _xp_cog(bot, *, live=True):
    cog = object.__new__(xp.XPCog)
    cog.bot = bot
    cog._voice_sessions_live = live
    return cog


@pytest.mark.asyncio
async def test_shutdown_credits_running_voice_sessions(state, tmp_path):
    channel = SimpleNamespace(id=5, members=[_member(42), _member(77, bot=True)])
    stage = SimpleNamespace(id=6, members=[_member(43)])
    now = datetime.now(timezone.utc)
    xp.voice_times.update(
        {
            "42": now - timedelta(minutes=10, seconds=5),
            "43": now - timedelta(minutes=2, seconds=5),
        }
    )

    await _xp_cog(_bot(channel, stages=[stage])).cog_unload()

    assert state.store.data["42"]["xp"] == 30
    assert state.store.data["43"]["xp"] == 6
    assert "77" not in state.store.data
    # Vidé avant la sauvegarde : rien ne peut être crédité deux fois.
    assert state.saved["voice_times"] == {}
    (day,) = state.saved["daily"].values()
    assert day["42"]["voice"] == pytest.approx(605, abs=5)
    # Le module saison est déjà déchargé : l'XP doit quand même être écrite.
    written = json.loads((tmp_path / "season_stats.json").read_text("utf-8"))
    (season,) = written["seasons"].values()
    assert season["users"]["42"]["xp_earned"] == 30


@pytest.mark.asyncio
async def test_shutdown_applies_the_event_multiplier(state, monkeypatch):
    monkeypatch.setattr(xp, "get_multiplier", lambda channel, _user: 2.0)
    record = []
    monkeypatch.setattr(xp, "record_participant", lambda *a: record.append(a))
    xp.voice_times["42"] = datetime.now(timezone.utc) - timedelta(minutes=10, seconds=5)

    await _xp_cog(_bot(SimpleNamespace(id=5, members=[_member(42)]))).cog_unload()

    assert state.store.data["42"]["xp"] == 60
    assert record == [(5, 42)]


@pytest.mark.asyncio
async def test_shutdown_before_ready_ignores_stale_sessions(state):
    """Une session relue sur disque date d'avant l'arrêt précédent."""
    xp.voice_times["42"] = datetime.now(timezone.utc) - timedelta(hours=5)

    await _xp_cog(
        _bot(SimpleNamespace(id=5, members=[_member(42)])), live=False
    ).cog_unload()

    assert "42" not in state.store.data


@pytest.mark.asyncio
async def test_one_failed_credit_does_not_skip_the_others(state, monkeypatch):
    real_award = xp.award_xp

    async def award(user_id, *args, **kwargs):
        if user_id == 42:
            raise RuntimeError("boom")
        return await real_award(user_id, *args, **kwargs)

    monkeypatch.setattr(xp, "award_xp", award)
    started = datetime.now(timezone.utc) - timedelta(minutes=10, seconds=5)
    xp.voice_times.update({"42": started, "43": started})
    channel = SimpleNamespace(id=5, members=[_member(42), _member(43)])

    await _xp_cog(_bot(channel)).cog_unload()

    assert state.store.data["43"]["xp"] == 30
    assert "daily" in state.saved


@pytest.mark.asyncio
async def test_shutdown_never_sends_the_two_hour_thanks(state):
    member = _member(42)
    member.guild.get_channel = lambda _id: pytest.fail("aucun message à l'arrêt")
    xp.voice_times["42"] = datetime.now(timezone.utc) - timedelta(hours=3)

    await _xp_cog(_bot(SimpleNamespace(id=5, members=[member]))).cog_unload()

    (day,) = state.saved["daily"].values()
    # Le membre sera remercié quand il quittera vraiment le vocal.
    assert day["42"]["voice"] >= 3 * 3600
    assert not day["42"].get("voice_thanked")


@pytest.mark.asyncio
async def test_shutdown_credits_season_voice_time(monkeypatch, tmp_path):
    store = SeasonStore(tmp_path / "season_stats.json")
    monkeypatch.setattr(seasonal, "season_store", store)
    cog = object.__new__(seasonal.SeasonalLeaderboardsCog)
    cog._voice_sessions = {
        42: datetime.now(timezone.utc) - timedelta(seconds=600),
    }

    await cog.cog_unload()

    written = json.loads((tmp_path / "season_stats.json").read_text("utf-8"))
    total = sum(
        season["users"]["42"]["voice_seconds"]
        for season in written["seasons"].values()
    )
    assert total == pytest.approx(600, abs=5)
    assert cog._voice_sessions == {}
