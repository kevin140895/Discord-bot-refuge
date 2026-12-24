"""Régressions du lot 2 de l'audit du 23/12/2026 : pertes de données."""

import json
import os
import signal
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

import bot as bot_module
import cogs.refuge_voice_activity as refuge_voice
import cogs.seasonal_leaderboards as seasonal
import cogs.xp as xp
import storage.xp_store as xp_store_module
from storage.radio_store import RadioStore
from storage.roulette_store import RouletteStore
from storage.xp_store import XPStore
from utils.persistence import read_json_safe

ROOT = Path(__file__).resolve().parents[1]


# ── H5 : arrêt du conteneur ─────────────────────────────────


@pytest.mark.skipif(os.name == "nt", reason="SIGTERM POSIX uniquement")
def test_sigterm_closes_the_bot_before_exit(tmp_path):
    """``python main.py`` doit exécuter close() sur SIGTERM."""
    script = """
import asyncio, runpy, signal
from bot import RefugeBot

# Un processus parent peut transmettre SIGINT ignoré.
signal.signal(signal.SIGINT, signal.SIG_IGN)

async def start(self, token, *, reconnect=True):
    print("READY", flush=True)
    await asyncio.sleep(60)

async def close(self):
    await asyncio.sleep(0.2)
    print("SAVED", flush=True)

async def ignore(self):
    return None

RefugeBot.start = start
RefugeBot.close = close
RefugeBot._async_setup_hook = ignore
runpy.run_path("main.py", run_name="__main__")
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env={**os.environ, "DISCORD_TOKEN": "dummy", "DATA_DIR": str(tmp_path)},
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        for line in process.stdout:
            if line.strip() == "READY":
                break
        process.send_signal(signal.SIGTERM)
        # Un second signal ne doit pas interrompre la sauvegarde.
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=20)
    finally:
        process.kill()

    assert "SAVED" in output
    assert process.returncode == 0


@pytest.mark.asyncio
async def test_close_unloads_cogs_before_stores_and_survives_a_failure(monkeypatch):
    test_bot = bot_module.RefugeBot(
        command_prefix="!", intents=discord.Intents.none()
    )
    calls: list[str] = []

    def record(name, error=None):
        async def run(*_args, **_kwargs):
            calls.append(name)
            if error is not None:
                raise error

        return run

    monkeypatch.setattr(
        bot_module.RefugeBot, "extensions", {"cogs.xp": object()}, raising=False
    )
    monkeypatch.setattr(test_bot, "unload_extension", record("cogs"))
    for name in ("background_tasks", "limiter", "api_meter", "rename_manager"):
        monkeypatch.setattr(getattr(bot_module, name), "aclose", record(name))
    monkeypatch.setattr(
        bot_module.xp_store,
        "aclose",
        record("xp_store", sqlite3.OperationalError("database is locked")),
    )
    monkeypatch.setattr(bot_module.database, "aclose", record("database"))
    monkeypatch.setattr(discord.ext.commands.Bot, "close", record("discord"))

    await test_bot.close()

    assert calls[0] == "cogs"
    assert calls[-3:] == ["xp_store", "database", "discord"]


@pytest.mark.asyncio
async def test_unloading_xp_cog_saves_pending_activity(monkeypatch):
    saves = {
        name: AsyncMock()
        for name in (
            "save_voice_times_to_disk",
            "save_daily_stats_to_disk",
            "save_xp_boosts_to_disk",
        )
    }
    for name, mock in saves.items():
        monkeypatch.setattr(xp, name, mock)
    cog = object.__new__(xp.XPCog)

    await discord.utils.maybe_coroutine(cog.cog_unload)

    for mock in saves.values():
        mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_unloading_seasonal_cog_waits_for_the_flush(monkeypatch):
    flush = AsyncMock()
    monkeypatch.setattr(seasonal.season_store, "flush", flush)
    cog = object.__new__(seasonal.SeasonalLeaderboardsCog)
    cog._voice_sessions = {}

    await discord.utils.maybe_coroutine(cog.cog_unload)

    flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_unloading_refuge_voice_cog_waits_for_the_checkpoint():
    cog = object.__new__(refuge_voice.RefugeVoiceActivityCog)
    cog.tracker = SimpleNamespace(checkpoint=AsyncMock())

    await discord.utils.maybe_coroutine(cog.cog_unload)

    cog.tracker.checkpoint.assert_awaited_once()


@pytest.mark.asyncio
async def test_closing_a_store_that_never_started_keeps_the_legacy_file(tmp_path):
    legacy = tmp_path / "data.json"
    legacy.write_text('{"42": {"xp": 900, "level": 3}}', encoding="utf-8")

    await XPStore(str(legacy)).aclose()

    assert json.loads(legacy.read_text(encoding="utf-8"))["42"]["xp"] == 900


# ── Double XP : une seule copie de cogs.xp ──────────────────


def test_cogs_share_one_copy_of_the_xp_module(tmp_path):
    """L'achat d'un Double XP doit être visible du module qui attribue l'XP."""
    script = """
import asyncio, sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
import discord
import bot as b

async def offline(self, *args, **kwargs):
    raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "x")

async def run():
    discord.http.HTTPClient.request = offline
    client = b.RefugeBot(command_prefix="!", intents=discord.Intents.none())
    client.tree.sync = AsyncMock()
    await client._async_setup_hook()
    await client.setup_hook()
    import cogs.economy_ui as shop
    shop._activate_personal_double_xp(42, 60)
    print("SHARED", "42" in sys.modules["cogs.xp"].XP_BOOSTS, flush=True)
    await client.close()

asyncio.run(run())
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env={**os.environ, "DISCORD_TOKEN": "dummy", "DATA_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert "SHARED True" in result.stdout, result.stderr[-2000:]


# ── M3 : nouveau READY sans redémarrage ─────────────────────


@pytest.mark.asyncio
async def test_second_ready_keeps_running_voice_sessions(monkeypatch):
    monkeypatch.setattr(xp, "schedule_checkpoint", AsyncMock())
    monkeypatch.setattr(xp, "voice_times", {})
    member = SimpleNamespace(bot=False, id=42)
    newcomer = SimpleNamespace(bot=False, id=43)
    channel = SimpleNamespace(members=[member])
    cog = object.__new__(xp.XPCog)
    cog.bot = SimpleNamespace(guilds=[SimpleNamespace(voice_channels=[channel])])

    await cog.on_ready()
    started = datetime.now(timezone.utc) - timedelta(hours=3)
    xp.voice_times["42"] = started
    channel.members.append(newcomer)
    await cog.on_ready()

    assert xp.voice_times["42"] == started
    assert xp.voice_times["43"] > started


# ── M11 : fichier principal absent ou abîmé ─────────────────


@pytest.mark.parametrize("damaged", [None, b"", b'{"tickets": {"4', b"\xff\xfe\x00"])
def test_stores_recover_from_backup(tmp_path, damaged):
    (tmp_path / "roulette.json.bak").write_text(
        '{"tickets": {"42": 2}}', encoding="utf-8"
    )
    (tmp_path / "radio.json.bak").write_text(
        '{"message": {"channel_id": "1", "message_id": "2"}}', encoding="utf-8"
    )
    if damaged is not None:
        (tmp_path / "roulette.json").write_bytes(damaged)
        (tmp_path / "radio.json").write_bytes(damaged)

    assert RouletteStore(str(tmp_path)).has_ticket("42")
    assert RadioStore(str(tmp_path)).get_radio_message() == {
        "channel_id": "1",
        "message_id": "2",
    }


def test_read_json_safe_ignores_an_undecodable_backup(tmp_path):
    (tmp_path / "x.json").write_bytes(b"\xff")
    (tmp_path / "x.json.bak").write_bytes(b"\xff")

    assert read_json_safe(tmp_path / "x.json", {"ok": True}) == {"ok": True}


# ── M12 : une erreur ne doit pas arrêter les sauvegardes ────


@pytest.mark.asyncio
async def test_xp_maintenance_survives_a_sqlite_error(monkeypatch, tmp_path):
    store = XPStore(str(tmp_path / "data.json"))
    store.stats["total_updates"] = 1
    attempts = 0

    async def flush():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sqlite3.OperationalError("database is locked")
        raise xp_store_module.asyncio.CancelledError

    monkeypatch.setattr(store, "flush", flush)
    monkeypatch.setattr(xp_store_module.asyncio, "sleep", AsyncMock())

    await store._periodic_maintenance()

    assert attempts == 2


@pytest.mark.asyncio
async def test_ten_minute_backup_survives_an_xp_flush_error(monkeypatch):
    monkeypatch.setattr(
        xp,
        "xp_flush_cache_to_disk",
        AsyncMock(side_effect=sqlite3.OperationalError("database is locked")),
    )
    others = [AsyncMock(), AsyncMock(), AsyncMock()]
    for name, mock in zip(
        ("save_voice_times_to_disk", "save_daily_stats_to_disk", "save_xp_boosts_to_disk"),
        others,
        strict=True,
    ):
        monkeypatch.setattr(xp, name, mock)

    await xp.XPCog.auto_backup_xp.coro(object.__new__(xp.XPCog))

    for mock in others:
        mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_season_flush_loop_survives_a_disk_error(monkeypatch):
    monkeypatch.setattr(
        seasonal.season_store, "flush", AsyncMock(side_effect=OSError("disk full"))
    )
    cog = object.__new__(seasonal.SeasonalLeaderboardsCog)
    cog._sync_casino = AsyncMock()

    await seasonal.SeasonalLeaderboardsCog.flush_season_stats.coro(cog)

    seasonal.season_store.flush.assert_awaited_once()
