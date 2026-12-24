"""Défauts moyens du lot 5 : Double XP, mesures, saisons, événements, Refuge."""

from __future__ import annotations

import asyncio
import importlib.util
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import discord
import pytest
from yarl import URL

import cogs.game_events as game_cog
import cogs.streamer_temp_vc as streamer_cog
from cogs import xp
from cogs.feedback_portal import BugReportModal, OpinionModal, SuggestionModal
from cogs.maitre_du_jeu import AssistantIntent, classify_question
from cogs.refuge_panel import RefugePanelCog
from models.refuge_world import (
    RefugeBuildingState,
    RefugePanelState,
    RefugeWorldState,
)
from services.refuge_construction import (
    CONSTRUCTION_PROJECTS,
    CONSTRUCTION_STATUS_BUILDING,
    RefugeConstructionConfig,
    RefugeConstructionService,
)
from storage.community_goal_store import CommunityGoalStore
from storage.refuge_world_store import RefugeWorldStore
from utils.api_meter import APIMeter
from utils.discord_api_trace import _normalise_route
from utils.game_events import EVENTS, GameEvent
from utils.seasons import split_interval_by_season

UTC = timezone.utc


# ── M2 : gagner un Double XP prolonge celui en cours ────────


@pytest.mark.asyncio
async def test_won_double_xp_extends_the_active_one(monkeypatch):
    monkeypatch.setattr(xp, "save_xp_boosts_to_disk", AsyncMock())
    now = datetime.now(UTC)
    monkeypatch.setattr(xp, "XP_BOOSTS", {"42": now + timedelta(minutes=120)})
    monkeypatch.setattr(xp, "XP_BOOST_STARTS", {"42": now})
    monkeypatch.setattr(xp, "XP_BOOST_HISTORY", {})

    xp.add_xp_boost(42, 60)
    await asyncio.sleep(0)

    assert xp.XP_BOOSTS["42"] == now + timedelta(minutes=180)
    assert xp.XP_BOOST_STARTS["42"] == now


# ── M9 et M10 : mesures d'API ───────────────────────────────


def test_interaction_token_never_reaches_the_metrics():
    route, major = _normalise_route(
        URL("https://discord.com/api/v10/interactions/123456/s3cretToken/callback")
    )
    assert route == "/interactions/{id}/{token}/callback"
    assert "s3cretToken" not in str(major)


def test_raw_metric_files_older_than_30_days_are_removed(tmp_path):
    meter = APIMeter()
    meter.data_dir = tmp_path
    old = tmp_path / "api_metrics-2026-08-01.jsonl"
    recent = tmp_path / "api_metrics-2026-08-02.jsonl"
    monthly = tmp_path / "api_metrics-2026-07.json"
    other = tmp_path / "refuge.jsonl"
    for path in (old, recent, monthly, other):
        path.write_text("{}\n", encoding="utf-8")

    meter._flush([{"ts": "2026-09-01T12:00:00+02:00"}])

    assert not old.exists()
    assert recent.exists() and monthly.exists() and other.exists()
    assert (tmp_path / "api_metrics-2026-09-01.jsonl").exists()


# ── M13 : durées vocales au changement d'heure ──────────────


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        # Passage à l'heure d'hiver, puis à l'heure d'été.
        ((2026, 10, 25, 0, 0), (2026, 10, 25, 2, 0), [("2026-10", 7200)]),
        ((2026, 10, 25, 0, 50), (2026, 10, 25, 1, 10), [("2026-10", 1200)]),
        ((2027, 3, 28, 0, 30), (2027, 3, 28, 1, 30), [("2027-03", 3600)]),
        # Témoin : minuit à Paris reste la limite entre deux saisons.
        (
            (2026, 10, 31, 22, 0),
            (2026, 11, 1, 0, 0),
            [("2026-10", 3600), ("2026-11", 3600)],
        ),
    ],
)
def test_season_voice_time_is_real_elapsed_time(start, end, expected):
    assert (
        split_interval_by_season(
            datetime(*start, tzinfo=UTC), datetime(*end, tzinfo=UTC)
        )
        == expected
    )


# ── M14 et M15 : événements de jeu ──────────────────────────


@pytest.fixture
def game_events(monkeypatch):
    EVENTS.clear()
    monkeypatch.setattr(game_cog.tasks.Loop, "start", lambda self, *a, **k: None)
    monkeypatch.setattr(game_cog, "load_events", lambda: None)
    monkeypatch.setattr(game_cog, "save_event", AsyncMock())
    yield
    EVENTS.clear()


def _event(**changes) -> GameEvent:
    values = {
        "id": "e1",
        "guild_id": 1,
        "creator_id": 42,
        "game_type": "FPS",
        "game_name": "Apex",
        "time": datetime.now(UTC) + timedelta(minutes=5),
        "channel_id": 123,
        "message_id": 456,
        "rsvps": {"7": "yes", "8": "yes"},
        "reminder_sent": True,
    }
    return GameEvent(**{**values, **changes})


@pytest.mark.asyncio
async def test_rsvp_during_private_messages_keeps_a_single_voice_channel(game_events):
    event = EVENTS["e1"] = _event()

    async def click_during_send(_text):
        event.rsvps["9"] = "yes"

    members = {
        uid: SimpleNamespace(
            id=uid, display_name="Bob", send=AsyncMock(side_effect=click_during_send)
        )
        for uid in (7, 8)
    }
    guild = SimpleNamespace(
        get_member=members.get,
        get_channel=lambda _cid: None,
        create_voice_channel=AsyncMock(return_value=SimpleNamespace(id=999)),
    )
    cog = game_cog.GameEventsCog(SimpleNamespace(get_guild=lambda _gid: guild))

    await cog.scheduler.coro(cog)
    await cog.scheduler.coro(cog)

    guild.create_voice_channel.assert_awaited_once()
    for member in members.values():
        member.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_event_in_the_past_is_refused(game_events, monkeypatch):
    respond = AsyncMock()
    monkeypatch.setattr(game_cog, "safe_respond", respond)
    channel = Mock(spec=discord.TextChannel)
    channel.send = AsyncMock(return_value=SimpleNamespace(id=99))
    cog = game_cog.GameEventsCog(SimpleNamespace(add_view=Mock()))

    await cog._create_event(
        SimpleNamespace(
            guild_id=1, channel_id=123, channel=channel, user=SimpleNamespace(id=42)
        ),
        "FPS",
        "Apex",
        "22/10/2020 20:30",
    )

    assert EVENTS == {}
    channel.send.assert_not_awaited()
    assert "passée" in respond.await_args.args[1]


@pytest.mark.asyncio
async def test_long_game_name_fits_discord_limits(game_events):
    modal = game_cog.GameEventModal(Mock())
    assert modal.game_name.max_length is not None
    assert len(f"🎲 C'est parti pour **{'x' * modal.game_name.max_length}** !") <= 256

    # Un événement déjà enregistré avec un nom trop long doit aussi passer.
    guild = SimpleNamespace(
        get_member=lambda _uid: None,
        get_channel=lambda _cid: None,
        create_voice_channel=AsyncMock(return_value=SimpleNamespace(id=999)),
    )
    cog = game_cog.GameEventsCog(SimpleNamespace(get_guild=lambda _gid: guild))
    await cog._process_event(_event(game_name="x" * 300), datetime.now(UTC))
    assert len(guild.create_voice_channel.await_args.args[0]) <= 100


# ── M16 : retours trop longs ────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("modal_type", [SuggestionModal, BugReportModal, OpinionModal])
async def test_feedback_inputs_fit_in_an_embed_field(modal_type):
    inputs = [
        item
        for item in modal_type(Mock()).walk_children()
        if isinstance(item, discord.ui.TextInput)
    ]
    assert inputs
    assert all(item.max_length and item.max_length <= 1024 for item in inputs)


# ── M17 : mots qui contiennent « xp » ou « rang » ───────────


@pytest.mark.parametrize(
    ("question", "intent"),
    [
        ("explique moi les échecs", AssistantIntent.UNKNOWN),
        ("quelle est la couleur d'une orange", AssistantIntent.UNKNOWN),
        ("un film étranger à voir", AssistantIntent.UNKNOWN),
        ("j'ai 50xp", AssistantIntent.XP),
        ("comment marchent les niveaux", AssistantIntent.XP),
        ("quel est mon rang", AssistantIntent.XP),
    ],
)
def test_xp_card_only_answers_xp_questions(question, intent):
    assert classify_question(question) is intent


# ── M19 : un monument bâti n'est plus proposé ───────────────


@pytest.mark.asyncio
async def test_built_monument_is_not_offered_again(tmp_path):
    goals = CommunityGoalStore(tmp_path / "goals.json")
    world = RefugeWorldStore(tmp_path / "world.json")
    service = RefugeConstructionService(
        world_store=world, goal_store=goals, chooser=lambda choices: choices[0]
    )
    config = RefugeConstructionConfig(vote_hours=72, build_hours=168)
    start = datetime(2026, 8, 9, 12, 0, tzinfo=UTC)

    async def complete_goal(at: datetime) -> None:
        goal = await goals.create_goal(
            metric_key="messages",
            target=10,
            baseline_total=0,
            created_by=42,
            created_at=at - timedelta(minutes=1),
            ends_at=at + timedelta(days=2),
            title="Objectif",
        )
        await goals.finish_goal(
            str(goal["id"]), status="completed", final_progress=10, at=at
        )

    async def mark_built(*project_ids: str) -> None:
        state = await world.get_state()
        await world.save_state(
            replace(
                state,
                active_construction=None,
                buildings=tuple(
                    RefugeBuildingState(
                        building_id=f"monument:{project_id}",
                        level=1,
                        unlocked_at=start.isoformat(),
                        state={"project_name": project_id},
                    )
                    for project_id in project_ids
                ),
            )
        )

    await service.sync(at=start, config=config)
    await mark_built("lantern_tower")
    await complete_goal(start + timedelta(minutes=1))
    opened = await service.sync(at=start + timedelta(minutes=1), config=config)
    assert opened.allowed_project_ids == ("star_observatory", "memory_garden")

    # Sans aucun vote, l'égalité ne doit pas ramener le monument déjà bâti.
    await service.sync(at=start + timedelta(hours=73), config=config)
    building = await service.sync(at=start + timedelta(hours=98), config=config)
    assert building.status == CONSTRUCTION_STATUS_BUILDING
    assert building.project_id == "memory_garden"
    assert "lantern_tower" not in dict(building.final_results)

    # Tout est bâti : aucun vote ne s'ouvre et l'objectif reste en attente.
    await mark_built(*(project.project_id for project in CONSTRUCTION_PROJECTS))
    later = start + timedelta(hours=99)
    await complete_goal(later)
    assert (await service.sync(at=later, config=config)).active is False
    pending = (await world.get_state()).state["construction_pending_goals"]
    assert len(pending) == 1


# ── M20 : ancien salon du panneau devenu inaccessible ───────


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [True, False])
@pytest.mark.parametrize(
    ("error", "status", "retired"),
    [(discord.Forbidden, 403, True), (discord.HTTPException, 503, False)],
)
async def test_lost_access_to_old_panel_does_not_block_the_new_one(
    cached, error, status, retired
):
    failure = error(SimpleNamespace(status=status, reason="x"), "x")
    channel = Mock(spec=discord.TextChannel)
    channel.fetch_message = AsyncMock(side_effect=failure)
    bot = SimpleNamespace(
        get_channel=lambda _cid: channel if cached else None,
        fetch_channel=AsyncMock(side_effect=failure),
    )
    state = RefugeWorldState(panel=RefugePanelState(channel_id=1, message_id=2))
    store = SimpleNamespace(get_state=AsyncMock(return_value=state))
    cog = RefugePanelCog(bot, world_store=store)

    assert await cog._retire_previous_panel_if_moved(target_channel_id=9) is retired


# ── M21 : « Créer mon vocal » hors vocal ────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("in_voice", [False, True])
async def test_created_voice_channel_waits_for_a_member_outside_voice(
    monkeypatch, in_voice
):
    monkeypatch.setattr(streamer_cog, "load_streamer_temp_vcs", lambda: {})
    role = SimpleNamespace(id=streamer_cog.ALLOWED_ROLE_ID)
    member = Mock(spec=discord.Member)
    member.id = 7
    member.roles = [role]
    member.voice = SimpleNamespace(channel=object()) if in_voice else None
    member.move_to = AsyncMock(
        side_effect=None
        if in_voice
        else discord.HTTPException(SimpleNamespace(status=400, reason="x"), "x")
    )
    channel = SimpleNamespace(id=99, mention="<#99>", delete=AsyncMock())
    cog = streamer_cog.StreamerTempVCCog(SimpleNamespace())
    monkeypatch.setattr(
        cog, "_get_or_create_channel", AsyncMock(return_value=(channel, True))
    )
    schedule = MagicMock()
    monkeypatch.setattr(cog, "_schedule_delete", schedule)
    trigger = object()

    await cog.handle_create_request(
        SimpleNamespace(
            guild=SimpleNamespace(
                get_channel=lambda _cid: trigger, get_role=lambda _rid: role
            ),
            user=member,
            channel_id=streamer_cog.TRIGGER_CHANNEL_ID,
            response=SimpleNamespace(send_message=AsyncMock()),
        )
    )

    channel.delete.assert_not_awaited()
    if in_voice:
        member.move_to.assert_awaited_once_with(channel)
        schedule.assert_not_called()
    else:
        # Il a le délai habituel pour rejoindre ; vide, le salon est supprimé.
        schedule.assert_called_once_with(99)


# ── M22 : alerte critique trop longue ───────────────────────


@pytest.mark.asyncio
async def test_long_critical_alert_is_shortened_but_keeps_both_ends():
    # Chargé par son chemin : un autre module « main » peut masquer le nôtre.
    spec = importlib.util.spec_from_file_location(
        "refuge_main", Path(__file__).resolve().parents[1] / "main.py"
    )
    main = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main)
    channel = SimpleNamespace(send=AsyncMock())
    handler = main.DiscordCriticalHandler(
        SimpleNamespace(get_channel=lambda _cid: channel), 5
    )

    await handler._send("DEBUT " + "x" * 5000 + " ValueError: FIN")

    sent = channel.send.await_args.args[0]
    assert len(sent) <= 2000
    assert sent.startswith("```DEBUT") and sent.endswith("ValueError: FIN```")

    await handler._send("court")
    assert channel.send.await_args.args[0] == "```court```"
