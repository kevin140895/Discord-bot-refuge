"""Défauts bas de l'audit : casino, XP, Journal, file, rôles et commandes."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from zoneinfo import ZoneInfo

import discord
import pytest
from discord import app_commands
from discord.ext import tasks

import bot as bot_module
import cogs.community_goals as goals_cog
import cogs.game_events as game_cog
import cogs.machine_a_sous.machine_a_sous as slot
import cogs.queue as queue_cog
import cogs.refuge_journal as journal_cog
import cogs.temp_vc as temp_vc
import cogs.update_announce as update_cog
import config
import storage.refuge_journal_store as journal_store
import storage.transaction_store as transaction_store
from cogs import xp
from storage.radio_store import RadioStore
from storage.roulette_store import RouletteStore
from utils import level_feed
from utils.game_events import EVENTS, GameEvent
from view import PlayerTypeView, RoleView

UTC = timezone.utc
ROOT = Path(__file__).resolve().parents[1]


def _http_error(cls, status: int):
    return cls(SimpleNamespace(status=status, reason="refus"), "refus")


def _interaction(user_id: int = 42, **extra):
    """Interaction dont ``is_done`` suit le premier accusé envoyé."""
    state = {"done": False}

    async def acknowledge(*_args, **_kwargs):
        state["done"] = True

    return SimpleNamespace(
        user=SimpleNamespace(id=user_id, mention=f"<@{user_id}>"),
        is_expired=lambda: False,
        response=SimpleNamespace(
            is_done=lambda: state["done"],
            defer=AsyncMock(side_effect=acknowledge),
            send_message=AsyncMock(side_effect=acknowledge),
            edit_message=AsyncMock(side_effect=acknowledge),
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        **extra,
    )


# ── Machine à sous ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_super_jackpot_announces_its_real_chance(monkeypatch):
    class Channel(discord.TextChannel):
        def __init__(self):  # noqa: D107 - pas de connexion Discord
            self.id = 5
            self.sent = []

        async def send(self, **kwargs):
            self.sent.append(kwargs["embed"].description)
            return SimpleNamespace(id=9)

        def history(self, **_kwargs):
            async def empty():
                for item in ():
                    yield item

            return empty()

    channel = Channel()
    monkeypatch.setattr(slot, "ANNOUNCE_CHANNEL_ID", 5)
    monkeypatch.setattr(slot, "GENERAL_CHANNEL_ID", 6)
    cog = SimpleNamespace(
        bot=SimpleNamespace(
            get_channel=lambda _cid: channel, user=SimpleNamespace(id=1)
        ),
        store=Mock(get_state_message=Mock(return_value=None)),
    )

    await slot.MachineASousCog._post_state_message(cog, True)

    chance = slot.WEIGHTS[slot.REWARDS.index(1000)] / sum(slot.WEIGHTS)
    assert f"{chance:.1%}".replace(".", ",") in channel.sent[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "kept"),
    [
        (_http_error(discord.HTTPException, 500), True),
        (_http_error(discord.NotFound, 404), False),
        (None, False),
    ],
)
async def test_winner_role_removal_is_retried_after_a_failure(
    monkeypatch, tmp_path, error, kept
):
    monkeypatch.setattr(slot, "_is_casino_open", lambda *_a: True)
    member = SimpleNamespace(remove_roles=AsyncMock(side_effect=error))
    guild = SimpleNamespace(
        get_member=lambda _uid: member, get_role=lambda _rid: object()
    )
    store = RouletteStore(data_dir=str(tmp_path))
    store.upsert_role_assignment(
        user_id="42",
        guild_id="1",
        role_id="2",
        expires_at=(datetime.now(UTC) - timedelta(hours=1)).isoformat(),
    )
    cog = SimpleNamespace(
        tz=ZoneInfo(slot.PARIS_TZ),
        store=store,
        current_view_enabled=True,
        _last_announced_state=True,
        _replace_poster_message=AsyncMock(),
        _ensure_state_message=AsyncMock(),
        bot=SimpleNamespace(
            get_channel=lambda _cid: None, get_guild=lambda _gid: guild
        ),
    )

    await slot.MachineASousCog.maintenance_loop.coro(cog)

    member.remove_roles.assert_awaited_once()
    assert ("42" in store.get_all_role_assignments()) is kept
    await store.flush()


@pytest.mark.asyncio
async def test_expired_click_does_not_consume_a_ticket(monkeypatch, tmp_path):
    consume = AsyncMock(return_value=True)
    monkeypatch.setattr(slot, "consume_any_ticket", consume)
    interaction = _interaction()
    interaction.response.defer = AsyncMock(
        side_effect=_http_error(discord.NotFound, 404)
    )
    cog = SimpleNamespace(
        store=RouletteStore(data_dir=str(tmp_path)), tz=ZoneInfo(slot.PARIS_TZ)
    )

    with pytest.raises(discord.NotFound):
        await slot.MachineASousView()._play_reserved_spin(interaction, cog, "42")

    consume.assert_not_awaited()


# ── XP ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_rang_answers_outside_the_xp_lock(monkeypatch):
    lock = asyncio.Lock()
    monkeypatch.setattr(xp, "XP_LOCK", lock)
    monkeypatch.setattr(xp, "XP_CACHE", {})
    interaction = _interaction()
    locked: list[bool] = []

    async def send(*_args, **_kwargs):
        locked.append(lock.locked())

    interaction.followup.send = send

    await xp.XPCog.rang.callback(SimpleNamespace(), interaction)

    assert locked == [False]


@pytest.mark.asyncio
async def test_deleted_level_message_is_replaced(monkeypatch):
    class Channel(discord.abc.Messageable):
        def __init__(self):
            self.messages = []

        async def _get_channel(self):  # pragma: no cover - requis par l'ABC
            return self

        async def send(self, **_kwargs):
            message = SimpleNamespace(
                embeds=[],
                channel=self,
                edit=AsyncMock(side_effect=_http_error(discord.NotFound, 404)),
            )
            self.messages.append(message)
            return message

    channel = Channel()
    monkeypatch.setattr(level_feed, "ENABLE_GAME_LEVEL_FEED", True)
    router = level_feed.LevelFeedRouter()
    router.setup(
        SimpleNamespace(get_channel=lambda _cid: channel, get_user=lambda _uid: None)
    )
    event = level_feed.LevelChange(42, 1, 1, 2, 100, 400, "pari_xp")

    await router._handle(event)
    await router._handle(event)

    assert len(channel.messages) == 2
    assert router._pari_xp_messages[(42, "up")] is channel.messages[1]


# ── Objectifs et Journal ──────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("total", "status"), [(100, "completed"), (99, "expired")]
)
async def test_goal_reached_in_its_last_minute_is_completed(
    monkeypatch, total, status
):
    metric = goals_cog.COMMUNITY_GOAL_METRICS[0]
    goal = {
        "id": "g1",
        "metric_key": metric.key,
        "target": 100,
        "baseline_total": 0,
        "ends_at": (datetime.now(UTC) - timedelta(seconds=30)).isoformat(),
    }
    finish = AsyncMock(return_value=None)
    monkeypatch.setattr(
        goals_cog,
        "community_goal_store",
        SimpleNamespace(list_goals=AsyncMock(return_value=[goal]), finish_goal=finish),
    )
    cog = goals_cog.CommunityGoalsCog(SimpleNamespace())
    monkeypatch.setattr(cog, "_metric_total", AsyncMock(return_value=total))

    await cog._evaluate_goals()

    finish.assert_awaited_once()
    assert finish.await_args.kwargs["status"] == status


def _journal_users():
    return {"10": {"xp_earned": 5}}


@pytest.mark.asyncio
async def test_journal_is_published_once_when_both_paths_meet(monkeypatch, tmp_path):
    now = datetime(2026, 12, 20, 20, tzinfo=UTC)
    issue = SimpleNamespace(
        publication_key="2026-W51",
        issue_number=1,
        period_start=now - timedelta(days=7),
        period_end=now,
        users_snapshot=_journal_users(),
    )

    async def slow_send(**_kwargs):
        await asyncio.sleep(0.01)
        return SimpleNamespace(id=9)

    channel = SimpleNamespace(send=AsyncMock(side_effect=slow_send))
    monkeypatch.setattr(
        journal_cog,
        "refuge_journal_store",
        journal_store.RefugeJournalStore(tmp_path / "journal.json"),
    )
    monkeypatch.setattr(journal_cog, "RefugeJournalView", Mock())
    cog = journal_cog.RefugeJournalCog(SimpleNamespace())
    monkeypatch.setattr(cog, "_build_issue", AsyncMock(return_value=issue))
    monkeypatch.setattr(cog, "_journal_channel", AsyncMock(return_value=channel))

    results = await asyncio.gather(cog._publish(at=now), cog._publish(at=now))

    channel.send.assert_awaited_once()
    assert sorted(success for success, _detail in results) == [False, True]


@pytest.mark.asyncio
async def test_failed_journal_write_leaves_the_week_publishable(monkeypatch, tmp_path):
    store = journal_store.RefugeJournalStore(tmp_path / "journal.json")
    now = datetime(2026, 12, 20, 20, tzinfo=UTC)
    monkeypatch.setattr(
        journal_store,
        "atomic_write_json_async",
        AsyncMock(side_effect=OSError("disque plein")),
    )

    with pytest.raises(OSError):
        await store.ensure_baseline(captured_at=now, users=_journal_users())
    with pytest.raises(OSError):
        await store.commit_publication(
            publication_key="2026-W51",
            issue_number=1,
            message_id=9,
            published_at=now,
            period_start=now - timedelta(days=7),
            period_end=now,
            users=_journal_users(),
        )

    assert not await store.was_published("2026-W51")
    state = await store.get_state()
    assert state["baseline"] is None
    assert state["last_issue_number"] == 0


# ── Salons temporaires et événements ──────────────────────────


@pytest.mark.asyncio
async def test_muting_in_the_lobby_does_not_create_a_second_channel(monkeypatch):
    monkeypatch.setattr(tasks.Loop, "start", lambda self, *_a, **_k: None)
    cog = temp_vc.TempVCCog(SimpleNamespace(get_channel=lambda _cid: None))
    create = AsyncMock()
    monkeypatch.setattr(cog, "_create_temp_vc", create)
    lobby = SimpleNamespace(id=temp_vc.LOBBY_VC_ID, members=[])
    voice = SimpleNamespace(channel=lobby)

    member = SimpleNamespace(id=42, move_to=AsyncMock())
    await cog.on_voice_state_update(member, voice, voice)

    create.assert_not_awaited()


def test_running_event_buttons_work_after_a_restart(monkeypatch):
    monkeypatch.setattr(tasks.Loop, "start", lambda self, *_a, **_k: None)
    monkeypatch.setattr(game_cog, "load_events", lambda: None)
    event = GameEvent(
        "e1", 1, 42, "Coop", "Portal", datetime.now(UTC), 5, 77, state="running"
    )
    monkeypatch.setitem(EVENTS, "e1", event)
    fake_bot = SimpleNamespace(add_view=Mock())

    game_cog.GameEventsCog(fake_bot)

    fake_bot.add_view.assert_called_once()
    assert fake_bot.add_view.call_args.kwargs["message_id"] == 77


# ── File de joueurs ───────────────────────────────────────────


def test_queue_menus_never_exceed_the_discord_limit():
    cog = queue_cog.QueueCog(SimpleNamespace(get_guild=lambda _gid: None))
    ids = list(range(1, 31))
    queue = queue_cog.QueueState(1, "File", 1, member_ids=ids, selected_ids=ids)
    cog.queues[77] = queue
    menu = queue_cog.QueueSelect(cog, 77)

    menu.update_options(queue)

    assert len(menu.options) == 25
    assert len(queue_cog.RemoveSelectedSelect(cog, 77).options) == 25


@pytest.mark.asyncio
async def test_queue_survives_a_restart_until_it_is_closed(monkeypatch, tmp_path):
    path = tmp_path / "queues.json"
    monkeypatch.setattr(queue_cog, "QUEUES_FILE", path, raising=False)

    def make_cog():
        return queue_cog.QueueCog(
            SimpleNamespace(get_guild=lambda _gid: None, add_view=Mock(), user=None)
        )

    def click(user_id):
        return _interaction(
            user_id,
            guild=SimpleNamespace(id=1),
            channel=SimpleNamespace(),
            channel_id=77,
            message=None,
        )

    first = make_cog()
    await first.cog_load()
    await queue_cog.QueueCog.file.callback(first, click(1), "Soirée")
    await first.handle_join(click(42), queue_cog.QueueView(first, 77))

    second = make_cog()
    await second.cog_load()

    assert second.queues[77] == first.queues[77]
    assert second.queues[77].member_ids == [42]
    second.bot.add_view.assert_called_once()
    view = second.bot.add_view.call_args.args[0]
    assert view.is_persistent()

    # Le bouton rattaché agit bien sur la file relue.
    await view._leave(click(42))
    assert second.queues[77].member_ids == []
    await second.handle_close_confirm(click(1), 77, 9)

    third = make_cog()
    await third.cog_load()
    assert third.queues == {}


# ── Stockages ─────────────────────────────────────────────────


def test_radio_and_music_do_not_erase_each_other(tmp_path):
    radio, music = RadioStore(str(tmp_path)), RadioStore(str(tmp_path))

    radio.set_radio_message(1, 10)
    music.set_music_message(1, 20)
    radio.set_radio_message(1, 11)

    saved = json.loads((tmp_path / "radio.json").read_text(encoding="utf-8"))
    assert saved["message"]["message_id"] == "11"
    assert saved["music_message"]["message_id"] == "20"
    assert music.get_radio_message()["message_id"] == "11"


@pytest.mark.asyncio
async def test_transaction_ledger_keeps_only_the_latest_entries(monkeypatch, tmp_path):
    monkeypatch.setattr(transaction_store, "MAX_TRANSACTIONS", 3, raising=False)
    path = tmp_path / "transactions.json"
    store = transaction_store.TransactionStore(path)

    for index in range(5):
        await store.add({"id": index})

    assert [entry["id"] for entry in await store.all()] == [2, 3, 4]
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 3


# ── Rôles, annonces et erreurs de commande ────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "press",
    [
        lambda i: RoleView()._set_platform_role(i, config.ROLE_PC),
        lambda i: RoleView()._toggle_role(i, config.ROLE_NOTIFICATION),
        lambda i: RoleView()._reset_roles(i),
        lambda i: PlayerTypeView()._set_platform_role(i, config.ROLE_PC, "PC"),
        lambda i: PlayerTypeView()._toggle_role(i, config.ROLE_NOTIFICATION, "Notif"),
    ],
)
async def test_role_buttons_acknowledge_before_changing_roles(press):
    roles = {rid: MagicMock(name=str(rid)) for rid in (config.ROLE_PC, config.ROLE_NOTIFICATION)}
    guild = SimpleNamespace(
        me=SimpleNamespace(guild_permissions=SimpleNamespace(manage_roles=True)),
        get_role=roles.get,
    )
    interaction = _interaction(guild=guild)
    acknowledged: list[bool] = []

    async def change(*_args, **_kwargs):
        acknowledged.append(interaction.response.is_done())

    interaction.user = SimpleNamespace(
        id=42, roles=[], add_roles=change, remove_roles=change
    )

    await press(interaction)

    assert all(acknowledged)
    interaction.response.defer.assert_awaited_once()
    interaction.followup.send.assert_awaited_once()
    assert interaction.followup.send.await_args.kwargs["ephemeral"] is True


def _announce(monkeypatch, tmp_path, send):
    monkeypatch.setattr(update_cog, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(update_cog, "VERSION_FILE", str(tmp_path / "version.json"))
    channel = SimpleNamespace(send=send, mention="#maj")
    return _interaction(
        guild=SimpleNamespace(get_channel=lambda _cid: channel), channel=channel
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    ["\n".join(f"- Correction {i:02d} {'x' * 40}" for i in range(33)), "- " + "y" * 1800],
)
async def test_long_update_section_is_split(monkeypatch, tmp_path, content):
    send = AsyncMock(return_value=SimpleNamespace(jump_url="lien"))
    interaction = _announce(monkeypatch, tmp_path, send)

    await update_cog.UpdateAnnounceCog(Mock())._handle_submit(
        interaction, "Titre", None, content, ""
    )

    fields = send.await_args.kwargs["embed"].fields
    assert all(len(field.value) <= 1024 for field in fields)
    published = "".join(field.value for field in fields).replace("\n", "")
    assert published == content.replace("- ", "• ").replace("\n", "")
    version = json.loads((tmp_path / "version.json").read_text(encoding="utf-8"))
    assert version == {"current": "1.0.1"}


@pytest.mark.asyncio
async def test_refused_update_keeps_the_version(monkeypatch, tmp_path):
    send = AsyncMock(side_effect=_http_error(discord.HTTPException, 400))
    interaction = _announce(monkeypatch, tmp_path, send)

    await update_cog.UpdateAnnounceCog(Mock())._handle_submit(
        interaction, "Titre", None, "- Correction", ""
    )

    assert not (tmp_path / "version.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "text"),
    [
        (app_commands.MissingPermissions(["manage_guild"]), "permission"),
        (app_commands.AppCommandError("panne"), "erreur"),
    ],
)
async def test_command_error_always_gets_an_answer(error, text):
    test_bot = bot_module.RefugeBot(
        command_prefix="!", intents=discord.Intents.none()
    )
    interaction = _interaction(command=None)

    await test_bot.tree.on_error(interaction, error)

    interaction.response.send_message.assert_awaited_once()
    call = interaction.response.send_message.await_args
    assert text in call.args[0]
    assert call.kwargs["ephemeral"] is True


# ── Exemple de configuration ──────────────────────────────────


def test_env_example_uses_the_volume_accepted_by_the_container():
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()

    assert "DATA_DIR=/app/data" in lines
    assert "GAMES_DATA_DIR=/app/data/games" in lines
