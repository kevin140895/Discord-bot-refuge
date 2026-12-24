"""Régressions : actions qu'un membre ordinaire ne doit pas pouvoir détourner."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import discord
import pytest
from discord import app_commands

import cogs.game_events as game_cog
import cogs.machine_a_sous.machine_a_sous as slot
import cogs.pari_xp as pari_xp
import cogs.update_announce as update_announce
import cogs.xp as xp
import view
from bot import RefugeBot
from cogs.misc import MiscCog
from cogs.music2 import Music2Cog
from config import RADIO_VC_ID
from storage.roulette_store import RouletteStore
from utils.game_events import EVENTS, GameEvent


# ── Permissions des commandes ─────────────────────────────────


@pytest.mark.parametrize(
    "command",
    [
        update_announce.UpdateAnnounceCog.update,
        MiscCog.roles,
        MiscCog.type_joueur,
    ],
    ids=["update", "roles", "type_joueur"],
)
def test_publishing_commands_require_manage_guild(command):
    def run_checks(*, manage_guild: bool):
        interaction = SimpleNamespace(
            permissions=discord.Permissions(manage_guild=manage_guild),
            # Le membre possède tous les rôles communautaires, dont Argent.
            user=SimpleNamespace(get_role=lambda _role_id: object()),
        )
        return all(check(interaction) for check in command.checks)

    with pytest.raises(app_commands.MissingPermissions):
        run_checks(manage_guild=False)
    assert command.checks and run_checks(manage_guild=True)


# ── Mentions ──────────────────────────────────────────────────


def test_bot_blocks_everyone_mentions_by_default():
    bot = RefugeBot(command_prefix="!", intents=discord.Intents.none())

    assert bot.allowed_mentions is not None
    assert "everyone" not in bot.allowed_mentions.to_dict()["parse"]
    assert "users" in bot.allowed_mentions.to_dict()["parse"]


@pytest.mark.asyncio
async def test_update_can_still_ping_everyone_on_purpose(monkeypatch):
    monkeypatch.setattr(
        update_announce, "atomic_write_json_async", AsyncMock()
    )
    channel = SimpleNamespace(
        send=AsyncMock(return_value=SimpleNamespace(jump_url="url")), mention="#maj"
    )
    interaction = SimpleNamespace(
        guild=SimpleNamespace(get_channel=lambda _cid: channel),
        channel=channel,
        response=SimpleNamespace(is_done=lambda: False, send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )

    await update_announce.UpdateAnnounceCog(Mock())._handle_submit(
        interaction, "Titre", None, "- correctif", "everyone"
    )

    sent = channel.send.await_args
    assert sent.args[0] == "@everyone"
    assert sent.kwargs["allowed_mentions"].everyone is True


def _make_event(event_id: str = "e1", **overrides) -> GameEvent:
    values = {
        "id": event_id,
        "guild_id": 1,
        "creator_id": 42,
        "game_type": "FPS",
        "game_name": "Apex",
        "time": datetime.now(timezone.utc) + timedelta(minutes=30),
        "channel_id": 123,
        "message_id": 456,
    }
    return GameEvent(**{**values, **overrides})


def _make_game_cog(bot) -> game_cog.GameEventsCog:
    with patch.object(game_cog.tasks.Loop, "start", lambda self, *a, **k: None):
        with patch.object(game_cog, "load_events", lambda: None):
            return game_cog.GameEventsCog(bot)


@pytest.mark.asyncio
async def test_event_reminder_cannot_mention_anyone(monkeypatch):
    EVENTS.clear()
    monkeypatch.setattr(game_cog, "save_event", AsyncMock())
    channel = Mock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    guild = SimpleNamespace(get_channel=lambda _cid: channel)
    cog = _make_game_cog(SimpleNamespace(get_guild=lambda _gid: guild))

    await cog._process_event(
        _make_event(game_name="@everyone <@&123>"), datetime.now(timezone.utc)
    )

    allowed = channel.send.await_args.kwargs["allowed_mentions"]
    assert allowed.to_dict() == discord.AllowedMentions.none().to_dict()


# ── Événements : bonus de 50 XP ───────────────────────────────


@pytest.mark.asyncio
async def test_event_bonus_goes_to_first_member_other_than_creator(monkeypatch):
    EVENTS.clear()
    event = EVENTS["e1"] = _make_event()
    award = AsyncMock()
    monkeypatch.setattr(xp, "award_xp", award)
    monkeypatch.setattr("utils.game_events.save_event", AsyncMock())
    rsvp = view.RSVPView("e1")

    async def click(user_id: int) -> None:
        await rsvp._handle(
            SimpleNamespace(
                user=SimpleNamespace(id=user_id),
                response=SimpleNamespace(send_message=AsyncMock()),
            ),
            "yes",
        )

    await click(event.creator_id)
    award.assert_not_awaited()

    await click(7)
    await click(8)
    award.assert_awaited_once_with(7, 50)
    EVENTS.clear()


@pytest.mark.asyncio
async def test_event_creation_is_limited_per_member_and_day(monkeypatch):
    EVENTS.clear()
    monkeypatch.setattr(game_cog, "save_event", AsyncMock())
    respond = AsyncMock()
    monkeypatch.setattr(game_cog, "safe_respond", respond)
    channel = Mock(spec=discord.TextChannel)
    channel.send = AsyncMock(return_value=SimpleNamespace(id=99))
    cog = _make_game_cog(SimpleNamespace(add_view=Mock()))

    async def create(user_id: int) -> None:
        await cog._create_event(
            SimpleNamespace(
                guild_id=1,
                channel_id=123,
                channel=channel,
                user=SimpleNamespace(id=user_id),
            ),
            "FPS",
            "Apex",
            "22/10/2099 20:30",
        )

    limit = game_cog.MAX_EVENTS_PER_MEMBER_PER_DAY
    for _ in range(limit + 2):
        await create(42)
    assert len(EVENTS) == channel.send.await_count == limit
    assert "24 h" in respond.await_args.args[1]

    # Un autre membre n'est pas bloqué, et la limite expire après 24 h.
    await create(43)
    assert len(EVENTS) == limit + 1
    for event in EVENTS.values():
        event.created_at -= timedelta(hours=25)
    await create(42)
    assert len(EVENTS) == limit + 2
    EVENTS.clear()


# ── Casino ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_personal_double_xp_does_not_double_roulette_payout(monkeypatch):
    cog = object.__new__(pari_xp.PariXPCog)
    cog.bot = object()
    cog.tz = pari_xp.PARIS_TZ
    cog.state = {"is_open": True, "players": {}}
    cog.is_open = True
    cog._message_id = None
    cog._last_announced_state = None
    cog._save_state = AsyncMock()
    cog._bet_lock = asyncio.Lock()
    cog._record_living_event = AsyncMock()

    monkeypatch.setattr(
        pari_xp.xp_store,
        "get_user_data",
        AsyncMock(return_value={"xp": 1000, "level": 3}),
    )
    monkeypatch.setattr(pari_xp.xp_adapter, "add_xp", AsyncMock())
    monkeypatch.setattr(pari_xp.random, "random", lambda: 0.04)
    monkeypatch.setattr(pari_xp.asyncio, "sleep", AsyncMock())
    monkeypatch.setitem(
        xp.XP_BOOSTS, "42", datetime.now(timezone.utc) + timedelta(hours=1)
    )
    credited = AsyncMock(return_value=(3, 3, 980, 1180))
    monkeypatch.setattr(xp.xp_store, "add_xp", credited)
    season_record = AsyncMock()
    monkeypatch.setattr(xp.season_store, "record", season_record)
    monkeypatch.setattr(xp, "observe_casino_xp_transaction", Mock())

    interaction = SimpleNamespace(
        user=SimpleNamespace(id=42),
        guild_id=123,
        guild=None,
        response=SimpleNamespace(send_message=AsyncMock()),
        original_response=AsyncMock(return_value=SimpleNamespace(edit=AsyncMock())),
    )
    await cog._handle_bet(interaction, "number", 20, 17)

    credited.assert_awaited_once_with(42, 200, guild_id=123, source="pari_xp")
    # La saison ne compte que le gain net : la mise rendue n'est pas gagnée.
    assert season_record.await_args.kwargs["xp_earned"] == 180


@pytest.mark.asyncio
async def test_slot_machine_double_click_gives_a_single_daily_spin(
    monkeypatch, tmp_path
):
    cog = SimpleNamespace(
        store=RouletteStore(data_dir=str(tmp_path)),
        tz=ZoneInfo(slot.PARIS_TZ),
        active_spins=set(),
    )
    award = AsyncMock(return_value=(0, 0, 0, 100))
    monkeypatch.setattr(slot, "award_xp", award)
    monkeypatch.setattr(slot, "_is_casino_open", lambda *_a: True)
    monkeypatch.setattr(slot, "consume_any_ticket", AsyncMock(return_value=False))
    monkeypatch.setattr(slot.random, "choices", lambda *_a, **_k: [100])
    monkeypatch.setattr(slot, "safe_message_edit", AsyncMock())
    real_sleep = asyncio.sleep
    monkeypatch.setattr(slot.asyncio, "sleep", lambda _s: real_sleep(0))

    async def slow_defer(**_kwargs) -> None:
        # Laisse la main, comme le ferait l'appel réseau à Discord.
        await real_sleep(0.01)

    def make_interaction():
        return SimpleNamespace(
            user=SimpleNamespace(id=42, mention="<@42>"),
            guild=None,
            guild_id=1,
            client=SimpleNamespace(get_cog=lambda _name: cog),
            response=SimpleNamespace(
                defer=slow_defer,
                send_message=AsyncMock(),
            ),
            followup=SimpleNamespace(send=AsyncMock()),
        )

    panel = slot.MachineASousView()
    clicks = [make_interaction(), make_interaction()]
    await asyncio.gather(*(panel.handle_play(click) for click in clicks))

    award.assert_awaited_once()
    clicks[1].response.send_message.assert_awaited_once()

    # Le verrou est libéré : l'essai suivant reçoit le refus quotidien normal.
    third = make_interaction()
    await panel.handle_play(third)
    assert "déjà joué" in third.followup.send.await_args.args[0]
    award.assert_awaited_once()
    await cog.store.flush()


# ── Liens de Music 2.0 ────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/audio.mp3",
        "http://youtube-pot.railway.internal:4416/ping",
        "http://169.254.169.254/latest/meta-data",
        "https://youtube.com.attaquant.example/watch?v=1",
        "https://faux-youtube.com/watch?v=1",
        "https://youtube.com@127.0.0.1/watch?v=1",
    ],
)
@pytest.mark.asyncio
async def test_music_link_outside_allowed_sites_is_never_fetched(monkeypatch, url):
    cog = Music2Cog(SimpleNamespace(get_cog=lambda _name: None))
    extract = AsyncMock()
    monkeypatch.setattr(cog, "_extract_info", extract)
    member = Mock(spec=discord.Member)
    member.id = 42
    member.voice = SimpleNamespace(channel=SimpleNamespace(id=RADIO_VC_ID))
    interaction = SimpleNamespace(
        user=member,
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )

    await cog.add_track_from_interaction(interaction, url)

    extract.assert_not_awaited()
    interaction.response.send_message.assert_awaited_once()
    # Le refus ne consomme ni place dans la file ni délai entre deux ajouts.
    assert cog._pending_adds == {} and cog._last_add_at == {}


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=abc",
        "https://music.youtube.com/watch?v=abc",
        "https://youtu.be/abc",
        "https://on.soundcloud.com/abc",
        "https://artiste.bandcamp.com/track/titre",
    ],
)
def test_music_sites_stay_allowed(url):
    from cogs.music2 import is_allowed_music_url

    assert is_allowed_music_url(url)


def test_ytdlp_generic_extractor_is_disabled():
    cog = Music2Cog(SimpleNamespace(get_cog=lambda _name: None))

    with pytest.raises(Exception, match="No suitable extractor"):
        cog._extract_info_sync("http://127.0.0.1:9/audio.mp3")


def test_local_file_is_never_accepted_as_audio_stream():
    with pytest.raises(RuntimeError):
        Music2Cog._stream_from_info({"url": "file:///etc/hostname"})
