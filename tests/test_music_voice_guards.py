"""Régressions du lot 3 de l'audit du 23/12/2026 : musique et salons vocaux."""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import cogs.music2 as music2
import cogs.temp_vc as temp_vc
import cogs.temp_vc_controls as controls
import utils.temp_vc_cleanup as cleanup_module
import utils.voice as voice_utils
from storage.temp_vc_store import build_temp_vc_record
from utils.audio import FFMPEG_VOD_BEFORE


class FakeVoice:
    def __init__(self, *, connected=True, playing=False, paused=False):
        self.connected = connected
        self.playing = playing
        self.paused = paused
        self.calls: list[str] = []

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return self.playing

    def is_paused(self):
        return self.paused

    def stop(self):
        self.calls.append("stop")
        self.playing = self.paused = False

    def play(self, _source, after=None):
        self.calls.append("play")
        self.playing = True


def make_track(name: str) -> music2.MusicTrack:
    return music2.MusicTrack(
        title=name, webpage_url=f"https://youtu.be/{name}", requester_id=1
    )


@pytest.fixture
def music(monkeypatch):
    """Vrai Music2Cog branché sur une radio et un lecteur simulés."""
    voice = FakeVoice()
    radio = SimpleNamespace(
        voice=voice,
        stream_url="https://radio.invalid/live",
        _connect_and_play=AsyncMock(),
        _rename_for_stream=AsyncMock(),
    )
    bot = SimpleNamespace(
        loop=None, get_cog=lambda _name: radio, get_channel=lambda _cid: None
    )
    cog = music2.Music2Cog(bot)
    cog.refresh_panel = AsyncMock()
    cog.require_radio_listener = AsyncMock(return_value=True)
    played: list[str] = []

    def play(target, url, **_kwargs):
        if not target.is_connected():
            raise RuntimeError("Not connected to voice.")
        played.append(url)
        target.playing = True

    monkeypatch.setattr(music2, "ensure_voice", AsyncMock(return_value=voice))
    monkeypatch.setattr(music2, "play_stream", play)
    return SimpleNamespace(cog=cog, radio=radio, voice=voice, played=played)


# ── H9 : « Suivant » pendant la recherche d'un titre ────────


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_skipping_a_loading_track_never_plays_it(music, fails):
    resolving = asyncio.Event()
    release = asyncio.Event()

    async def resolve(track):
        resolving.set()
        await release.wait()
        if fails:
            raise RuntimeError("vidéo indisponible")
        return track.title, None

    music.cog._resolve_stream = resolve
    music.cog.queue.append(make_track("passe"))
    first = asyncio.create_task(music.cog._play_next())
    await resolving.wait()

    interaction = SimpleNamespace(
        response=SimpleNamespace(send_message=AsyncMock())
    )
    skipping = asyncio.create_task(music.cog.skip(interaction))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, skipping)

    assert music.played == []
    assert music.cog.current is None
    music.radio._connect_and_play.assert_awaited_once()


@pytest.mark.asyncio
async def test_station_chosen_while_a_track_loads_is_kept(music):
    async def resolve(track):
        music.radio.stream_url = "https://radio.invalid/rock"
        return track.title, None

    music.cog._resolve_stream = resolve
    music.cog.queue.extend([make_track("a"), make_track("b")])

    await music.cog._play_next()

    assert music.played == []
    assert music.cog.current is None
    assert not music.cog.queue
    assert music.radio.stream_url == "https://radio.invalid/rock"


# ── M5 : reconnexion vocale en cours ────────────────────────


@pytest.mark.asyncio
async def test_queue_survives_a_voice_reconnection(music, monkeypatch):
    monkeypatch.setattr(
        music2, "MUSIC2_VOICE_RETRY_DELAY_SECONDS", 0.01, raising=False
    )
    music.cog._resolve_stream = AsyncMock(side_effect=lambda t: (t.title, None))
    music.cog.queue.extend([make_track("a"), make_track("b")])
    music.voice.connected = False

    await music.cog._play_next()
    await asyncio.sleep(0.05)

    assert [track.title for track in music.cog.queue] == ["a", "b"]
    assert music.cog.current is None

    music.voice.connected = True
    await asyncio.sleep(0.05)

    assert music.played == ["a"]
    assert music.cog.current.title == "a"
    assert [track.title for track in music.cog.queue] == ["b"]


@pytest.mark.asyncio
async def test_station_chosen_during_a_reconnection_wins(music, monkeypatch):
    monkeypatch.setattr(
        music2, "MUSIC2_VOICE_RETRY_DELAY_SECONDS", 0.01, raising=False
    )
    music.cog._resolve_stream = AsyncMock(side_effect=lambda t: (t.title, None))
    music.cog.queue.extend([make_track("a"), make_track("b")])
    music.voice.connected = False
    await music.cog._play_next()

    music.radio.stream_url = "https://radio.invalid/rock"
    music.voice.connected = True
    await asyncio.sleep(0.05)

    assert music.played == []
    assert not music.cog.queue
    assert music.radio.stream_url == "https://radio.invalid/rock"


# ── H10 : coupure réseau ────────────────────────────────────


def test_on_demand_profile_reconnects_a_seekable_stream():
    assert "-reconnect 1 " in FFMPEG_VOD_BEFORE


# ── H12 : lien de playlist ou de chaîne ─────────────────────


def test_playlist_link_only_extracts_its_first_video(monkeypatch):
    captured = {}

    class FakeYoutubeDL:
        def __init__(self, options):
            captured.update(options)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _target, download=False):
            # Une chaîne renvoie des onglets, qui contiennent les vidéos.
            return {"entries": [{"title": "Vidéos", "entries": [{"title": "Un"}]}]}

    monkeypatch.setattr(music2.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    cog = music2.Music2Cog(SimpleNamespace(get_channel=lambda _cid: None))

    info = cog._extract_info_sync("https://www.youtube.com/@chaine")

    assert info["title"] == "Un"
    assert captured["playlist_items"] == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "worker"),
    [("_extract_info", "_extract_info_sync"), ("_search_info", "_search_info_sync")],
)
async def test_stuck_extraction_frees_the_other_requests(monkeypatch, method, worker):
    monkeypatch.setattr(
        music2, "MUSIC2_EXTRACTION_TIMEOUT_SECONDS", 0.05, raising=False
    )
    cog = music2.Music2Cog(SimpleNamespace(get_channel=lambda _cid: None))
    calls = []

    def stuck(target):
        calls.append(target)
        time.sleep(0.4)
        return {"title": "trop tard"}

    monkeypatch.setattr(cog, worker, stuck)

    with pytest.raises(TimeoutError):
        await getattr(cog, method)("lien-bloque")

    assert calls == ["lien-bloque"]
    assert not cog._extract_lock.locked()


# ── M8 : station changée pendant une pause ──────────────────


def test_paused_player_is_stopped_before_the_next_stream(monkeypatch):
    monkeypatch.setattr(voice_utils.shutil, "which", lambda _name: "ffmpeg")
    monkeypatch.setattr(voice_utils.discord, "FFmpegPCMAudio", Mock())
    voice = FakeVoice(paused=True)

    voice_utils.play_stream(voice, "https://radio.invalid/rock")

    assert voice.calls == ["stop", "play"]


# ── H11 : serveur Discord indisponible ──────────────────────


class FakeChannel:
    def __init__(self, channel_id, *, age_seconds=3600):
        self.id = channel_id
        self.category_id = 500
        self.members = []
        self.created_at = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
        self.delete = AsyncMock()
        self.send = AsyncMock()


def record_for(channel_id):
    return build_temp_vc_record(channel_id, 7, "2026-12-23T00:00:00+00:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [False, True])
async def test_registry_is_only_purged_when_the_guild_is_loaded(
    monkeypatch, available
):
    monkeypatch.setattr(temp_vc, "TEMP_VC_CATEGORY", 500)
    monkeypatch.setattr(temp_vc, "TEMP_VC_REGISTRY", {99: record_for(99)})
    monkeypatch.setattr(temp_vc, "TEMP_VC_IDS", {99})
    monkeypatch.setattr(temp_vc, "save_temp_vc_registry_async", AsyncMock())
    monkeypatch.setattr(temp_vc, "save_last_names_cache", AsyncMock())
    monkeypatch.setattr(
        temp_vc.rename_manager, "_worker", SimpleNamespace(done=lambda: False)
    )
    channels = {500: object()} if available else {}
    cog = temp_vc.TempVCCog.__new__(temp_vc.TempVCCog)
    cog.bot = SimpleNamespace(get_channel=channels.get)
    cog._rename_tasks = {}
    cog._last_names = {}

    await temp_vc.TempVCCog.health_check.coro(cog)

    assert temp_vc.TEMP_VC_IDS == (set() if available else {99})


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [False, True])
async def test_owners_are_only_purged_when_the_guild_is_loaded(
    monkeypatch, available
):
    monkeypatch.setattr(controls, "TEMP_VC_CATEGORY", 500)
    monkeypatch.setattr(controls, "load_temp_vc_owners", lambda: {99: 7})
    monkeypatch.setattr(controls, "save_temp_vc_owners_async", AsyncMock())
    channels = {500: object()} if available else {}
    cog = controls.TempVCControlsCog(SimpleNamespace(get_channel=channels.get))

    await cog.on_ready()

    assert cog.owner_id(99) == (None if available else 7)


# ── M6 : salon neuf encore vide ─────────────────────────────


@pytest.mark.asyncio
async def test_new_channel_is_kept_until_its_member_arrives(monkeypatch):
    monkeypatch.setattr(cleanup_module.discord, "VoiceChannel", FakeChannel)
    channels = {1: FakeChannel(1, age_seconds=2), 2: FakeChannel(2)}
    records = {
        cid: build_temp_vc_record(cid, 7, channel.created_at.isoformat())
        for cid, channel in channels.items()
    }

    deleted = await cleanup_module.delete_empty_managed_temp_vcs(
        SimpleNamespace(get_channel=channels.get), records
    )

    assert deleted == {2}
    channels[1].delete.assert_not_awaited()


# ── M7 : propriété d'un vocal permanent ─────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("temporary", [False, True])
async def test_only_a_registered_temp_channel_gets_an_owner(monkeypatch, temporary):
    monkeypatch.setattr(controls, "LOBBY_VC_ID", 10)
    monkeypatch.setattr(controls, "TEMP_VC_CATEGORY", 500)
    monkeypatch.setattr(controls, "load_temp_vc_owners", lambda: {})
    monkeypatch.setattr(controls, "save_temp_vc_owners_async", AsyncMock())
    monkeypatch.setattr(
        controls,
        "load_temp_vc_registry",
        lambda: {99: record_for(99)} if temporary else {},
        raising=False,
    )
    monkeypatch.setattr(controls.discord, "VoiceChannel", FakeChannel)
    cog = controls.TempVCControlsCog(SimpleNamespace())

    await cog.on_voice_state_update(
        SimpleNamespace(id=7),
        SimpleNamespace(channel=SimpleNamespace(id=10)),
        SimpleNamespace(channel=FakeChannel(99)),
    )

    assert cog.owner_id(99) == (7 if temporary else None)
