from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import cogs.radio as radio_module


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "voice", [None, SimpleNamespace(is_connected=lambda: False)]
)
async def test_failed_delayed_reconnect_schedules_next_attempt(monkeypatch, voice):
    cog = radio_module.RadioCog.__new__(radio_module.RadioCog)
    cog.bot = SimpleNamespace()
    cog.vc_id = 1
    cog.voice = None
    cog.stream_url = "https://radio.invalid/hiphop"
    cog._reconnect_task = SimpleNamespace(done=lambda: False)
    next_attempt = SimpleNamespace(done=lambda: False)
    play_stream = Mock()

    def fake_create_task(coro):
        coro.close()
        return next_attempt

    monkeypatch.setattr(radio_module.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(radio_module.asyncio, "create_task", fake_create_task)
    monkeypatch.setattr(radio_module, "ensure_voice", AsyncMock(return_value=voice))
    monkeypatch.setattr(radio_module, "play_stream", play_stream)

    await cog._delayed_reconnect()

    play_stream.assert_not_called()
    assert cog._reconnect_task is next_attempt
