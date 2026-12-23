"""L'arrêt du bot ne doit pas attendre un vocal que Discord ne confirmera plus."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

import bot as bot_module
import cogs.radio as radio_module


@pytest.mark.asyncio
async def test_close_does_not_wait_for_a_lost_voice_confirmation(monkeypatch):
    test_bot = bot_module.RefugeBot(
        command_prefix="!", intents=discord.Intents.none()
    )
    test_bot.loop = asyncio.get_running_loop()
    for name in (
        "background_tasks",
        "limiter",
        "api_meter",
        "rename_manager",
        "xp_store",
        "database",
    ):
        monkeypatch.setattr(getattr(bot_module, name), "aclose", AsyncMock())
    # Vrai VoiceClient : aucune passerelle ne lui confirmera la déconnexion.
    guild = SimpleNamespace(id=2, change_voice_state=AsyncMock())
    channel = SimpleNamespace(
        id=1, guild=guild, _get_voice_client_key=lambda: (2, "guild_id")
    )
    voice = discord.VoiceClient(test_bot, channel)
    test_bot._connection._add_voice_client(2, voice)

    closing = asyncio.create_task(test_bot.close())
    done, _ = await asyncio.wait({closing}, timeout=8)

    assert closing in done
    await closing
    guild.change_voice_state.assert_awaited_with(channel=None)
    assert test_bot.voice_clients == []


@pytest.mark.asyncio
async def test_unloaded_radio_ignores_the_end_of_its_stream(monkeypatch):
    cog = radio_module.RadioCog.__new__(radio_module.RadioCog)
    cog.bot = SimpleNamespace(loop=asyncio.get_running_loop())
    cog.voice = None
    cog.stream_url = "https://radio.invalid/hiphop"
    cog._reconnect_task = None
    schedule = Mock(side_effect=lambda coro, _loop: coro.close())
    monkeypatch.setattr(
        radio_module.asyncio, "run_coroutine_threadsafe", schedule
    )

    await discord.utils.maybe_coroutine(cog.cog_unload)
    cog._after_play(None)

    schedule.assert_not_called()
