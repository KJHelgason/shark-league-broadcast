"""Comprehensive Verification Suite for All 10 Pro Broadcast Upgrades.

Covers:
1. Top-bar Team Gold OCR (Rust _cv_native + pure-Python fallback) & ReplayAPIClient
   (interfaceScore=True default, set_fog_of_war, set_clean_feed).
2. Per-lane Inhibitor respawn timers (InhibKilled L1/C1/R1 -> 300s countdown ->
   InhibRespawningSoon -> InhibRespawned + reset_for_new_game()).
3. CommunityDragon VO cache (ensure_champ_vo + GET /api/vo/pick/...) &
   Runes Reforged map (GET /api/runes + offline fallback).
4. Killfeed entries (with assisters), Multikill banners (Double-Penta),
   Level 6/11/16 & Legendary Item / T2 Boots portrait popups.
5. Multi-tab Lull Leaderboards (leaderboard_vision, leaderboard_cs,
   leaderboard_role_gold) + 60s/30s Objective Spawning banners.
6. Caster Lower-Thirds, Sponsor Carousel, Panic Hide HUD, Fog-of-War & Draft Audio.
7. Post-Game exact stats enrichment (eog_enricher.py mocked LCU EOG & Match-V5 +
   ShowFlowController.enrich_postgame_exact_stats).
8. Unified GET /stage, GET /api/integrations/bitfocus-profile valid JSON, and
   TwitchPredictionsBridge safe no-op + mocked create/resolve lifecycle.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import httpx
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from broadcast.config.match_config import load_match_config, save_match_config
from broadcast.director.engine import BroadcastDirectorEngine
from broadcast.director.show_flow import ShowFlowController
from broadcast.ingest import eog_enricher
from broadcast.ingest.live_client import LiveClientPoller
from broadcast.ingest.replay_api import ReplayAPIClient
from broadcast.ingest.screen_cv import read_top_bar_gold_crop
from broadcast.integrations.twitch_predictions import TwitchPredictionsBridge
from broadcast.models.adapters import BroadcastModels
from broadcast.schema import (
    GameEvent,
    MatchConfig,
    ObjectiveState,
    PlayerFrame,
    PostGamePlayerRow,
    PostGameSummary,
    TeamFrame,
    TeamIdentity,
    TelemetryFrame,
)
from broadcast.server.app import BroadcastServerApp
from broadcast.server.ddragon_cache import ensure_champ_vo, get_runes_map, resolve_champ_numeric_key

REPO_ROOT = Path(__file__).resolve().parents[1]
SIM_MATCH_PATH = REPO_ROOT / "broadcast" / "sim" / "whisky_danish_match.jsonl"


def _make_clean_config(tmp_path: Path) -> Path:
    cfg = MatchConfig(
        tournament="Shark Gaming-Ligaen",
        division="2. Division",
        series_format="BO3",
        game_number=1,
        hard_fearless=True,
        featured_team="Whisky",
        featured_player="SigginnV2",
        featured_player_blue="Marc1305",
        featured_player_red="SigginnV2",
        blue_team=TeamIdentity(
            tag="AaB",
            name="AaB CDEFG",
            logo_url="/assets/teams/aab_square.png",
            series_score=0,
            roster=["Marc1305", "De Lasson", "Magneficents", "Underhylermanden", "Enimicus"],
            color="#2B7FFF",
        ),
        red_team=TeamIdentity(
            tag="WHSK",
            name="Whisky",
            logo_url="/assets/teams/whsk.png",
            series_score=0,
            roster=["Baunadós", "Icelandic Hero", "SigginnV2", "Meoki", "CatManiac"],
            color="#EE3E54",
        ),
    )
    cfg.obs.enabled = False
    cfg.obs.password = ""
    path = tmp_path / "pro_test_config.json"
    save_match_config(cfg, path)
    return path


def _render_gold_crop(text: str, width: int = 110, height: int = 32) -> np.ndarray:
    """Render crisp white top-bar gold text (plus a yellow coin dot) on dark navy backdrop (BGR)."""
    img = Image.new("RGB", (width, height), (14, 20, 32))
    draw = ImageDraw.Draw(img)
    # Yellow coin icon on the left (OCR must ignore saturated yellow!)
    draw.ellipse((4, 8, 16, 20), fill=(240, 195, 45))
    try:
        font = ImageFont.truetype("arialbd.ttf", 18)
    except OSError:
        font = ImageFont.load_default()
    draw.text((22, 5), text, fill=(246, 248, 252), font=font)
    rgb = np.asarray(img, dtype=np.uint8)
    return rgb[:, :, ::-1].copy()  # RGB -> BGR


def _make_allplayers(
    *,
    level: int = 5,
    blue_items: List[Dict[str, Any]] | None = None,
    red_items: List[Dict[str, Any]] | None = None,
) -> List[Dict[str, Any]]:
    blue_names = ["Marc1305", "De Lasson", "Magneficents", "Underhylermanden", "Enimicus"]
    red_names = ["Baunadós", "Icelandic Hero", "SigginnV2", "Meoki", "CatManiac"]
    blue_champs = ["KSante", "Viego", "Azir", "Kaisa", "Nautilus"]
    red_champs = ["Jax", "Vi", "Orianna", "Jinx", "Rell"]
    roles = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
    out: List[Dict[str, Any]] = []
    for i in range(5):
        out.append(
            {
                "summonerName": blue_names[i],
                "riotId": f"{blue_names[i]}#EUW",
                "riotIdGameName": blue_names[i],
                "championName": blue_champs[i],
                "team": "ORDER",
                "position": roles[i],
                "level": level,
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 2 if i == 2 else 0, "deaths": 0, "assists": 1, "creepScore": 140, "wardScore": 24.0 + i},
                "items": list(blue_items or []),
                "summonerSpells": {
                    "summonerSpellOne": {"displayName": "Flash"},
                    "summonerSpellTwo": {"displayName": "Teleport"},
                },
                "runes": {
                    "keystone": {"displayName": "Conqueror"},
                    "primaryRuneTree": {"displayName": "Precision"},
                    "secondaryRuneTree": {"displayName": "Resolve"},
                },
            }
        )
    for i in range(5):
        out.append(
            {
                "summonerName": red_names[i],
                "riotId": f"{red_names[i]}#EUW",
                "riotIdGameName": red_names[i],
                "championName": red_champs[i],
                "team": "CHAOS",
                "position": roles[i],
                "level": level,
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 3 if i == 3 else 0, "deaths": 1 if i == 0 else 0, "assists": 1, "creepScore": 152, "wardScore": 30.0 + i},
                "items": list(red_items or []),
                "summonerSpells": {
                    "summonerSpellOne": {"displayName": "Flash"},
                    "summonerSpellTwo": {"displayName": "Ignite"},
                },
                "runes": {
                    "keystone": {"displayName": "Lethal Tempo"},
                    "primaryRuneTree": {"displayName": "Precision"},
                    "secondaryRuneTree": {"displayName": "Inspiration"},
                },
            }
        )
    return out


# ---------------------------------------------------------------------------
# 1. Top-Bar Team Gold OCR (Rust + Pure-Python) & ReplayAPIClient Controls
# ---------------------------------------------------------------------------


def test_top_bar_gold_ocr_rust_and_python_plus_replay_api_controls():
    # Crisp rendered gold crops (Rust + pure-Python parity)
    crop_blue = _render_gold_crop("43.1k")
    crop_red = _render_gold_crop("49.3k")
    blank = np.full((24, 92, 3), 18, dtype=np.uint8)

    g_blue_rust = read_top_bar_gold_crop(crop_blue, force_python=False)
    g_blue_py = read_top_bar_gold_crop(crop_blue, force_python=True)
    g_red_rust = read_top_bar_gold_crop(crop_red, force_python=False)
    g_red_py = read_top_bar_gold_crop(crop_red, force_python=True)

    assert g_blue_rust == 43100, f"Rust OCR mismatch: {g_blue_rust}"
    assert g_blue_py == 43100, f"Python OCR mismatch: {g_blue_py}"
    assert g_red_rust == 49300, f"Rust OCR mismatch: {g_red_rust}"
    assert g_red_py == 49300, f"Python OCR mismatch: {g_red_py}"
    assert read_top_bar_gold_crop(blank, force_python=False) is None
    assert read_top_bar_gold_crop(blank, force_python=True) is None

    # ReplayAPIClient: interfaceScore=True default, set_fog_of_war, set_clean_feed
    api = ReplayAPIClient()
    captured_payloads: List[Dict[str, Any]] = []

    def _fake_set_render(**payload: Any) -> Dict[str, Any]:
        captured_payloads.append(dict(payload))
        return dict(payload)

    api.set_render = _fake_set_render  # type: ignore[method-assign]

    api.configure_broadcast_hud()
    assert captured_payloads[-1]["interfaceScore"] is True
    assert captured_payloads[-1]["interfaceFrames"] is True
    assert captured_payloads[-1]["interfaceMinimap"] is True
    assert captured_payloads[-1]["interfaceScoreboard"] is False

    api.set_fog_of_war("blue", blue_anchor="Marc1305")
    assert captured_payloads[-1].get("fogOfWar") is True
    assert captured_payloads[-1].get("selectionName") == "Marc1305"

    api.set_fog_of_war("all")
    assert captured_payloads[-1].get("fogOfWar") is False

    api.set_clean_feed(True)
    assert captured_payloads[-1].get("interfaceAll") is False
    api.set_clean_feed(False)
    assert captured_payloads[-1].get("interfaceAll") is True


# ---------------------------------------------------------------------------
# 2 & 4. Inhibitor Timers, Runes, Killfeed, Multikills & Portrait Popups
# ---------------------------------------------------------------------------


def test_inhibitor_timers_runes_killfeed_multikills_and_portrait_popups(tmp_path: Path):
    cfg = load_match_config(_make_clean_config(tmp_path))
    poller = LiveClientPoller()

    # Tick 1 (t=600s, level 5, no completed items yet) -> sets baseline
    p_base = _make_allplayers(level=5, blue_items=[{"itemID": 1055, "price": 450, "count": 1}])
    f0, _ = poller.build_frame(
        gamestats={"gameTime": 600.0, "mapTerrain": "Default"},
        playerlist=p_base,
        raw_events=[{"EventID": 0, "EventName": "GameStart", "EventTime": 0.0}],
        config=cfg,
    )
    assert f0.players[0].primary_rune_tree == "Precision"
    assert f0.players[0].secondary_rune_tree == "Resolve"
    assert f0.players[0].keystone == "Conqueror"
    assert f0.players[0].keystone_icon.startswith("http")
    assert f0.players[0].secondary_rune_icon.startswith("http")

    # Tick 2 (t=1200s): Level 6 milestone + Trinity Force (3333g) + Plated Steelcaps (1200g)
    # + InhibKilled (Blue Top L1, Red Mid C1) + ChampionKill with assisters + Multikill (Triple)
    p_up = _make_allplayers(
        level=6,
        blue_items=[
            {"itemID": 3078, "displayName": "Trinity Force", "price": 3333, "count": 1},
            {"itemID": 3047, "displayName": "Plated Steelcaps", "price": 1200, "count": 1},
        ],
    )
    events = [
        {"EventID": 0, "EventName": "GameStart", "EventTime": 0.0},
        {"EventID": 1, "EventName": "InhibKilled", "EventTime": 1198.0, "InhibKilled": "Barracks_T1_L1", "KillerName": "Baunadós"},
        {"EventID": 2, "EventName": "InhibKilled", "EventTime": 1199.0, "InhibKilled": "Barracks_T2_C1", "KillerName": "Magneficents"},
        {"EventID": 3, "EventName": "ChampionKill", "EventTime": 1199.5, "KillerName": "Meoki", "VictimName": "Enimicus", "Assisters": ["CatManiac", "SigginnV2"]},
        {"EventID": 4, "EventName": "Multikill", "EventTime": 1199.8, "KillerName": "Meoki", "KillStreak": 3},
    ]
    f1, ev1 = poller.build_frame(
        gamestats={"gameTime": 1200.0, "mapTerrain": "Infernal"},
        playerlist=p_up,
        raw_events=events,
        config=cfg,
    )

    # Inhibitors: exact 300s countdown per (team, lane)
    inhib_map = {(ih.team, ih.lane): ih for ih in f1.inhibitors}
    assert ("blue", "TOP") in inhib_map and 297.0 <= inhib_map[("blue", "TOP")].remaining_s <= 299.0
    assert ("red", "MID") in inhib_map and 298.0 <= inhib_map[("red", "MID")].remaining_s <= 300.0
    assert inhib_map[("blue", "TOP")].respawning_soon is False

    # Killfeed entry with assister champions
    assert len(f1.killfeed) >= 1
    kf = f1.killfeed[-1]
    assert kf.killer_name == "Meoki"
    assert kf.victim_name == "Enimicus"
    assert kf.killer_team == "red"
    assert len(kf.assister_champs) == 2

    # Level 6 & Legendary Item / T2 Boots portrait popups
    popup_kinds = {p.kind for p in f1.portrait_popups}
    assert "level" in popup_kinds and "item" in popup_kinds
    assert any(p.level == 6 for p in f1.portrait_popups if p.kind == "level")
    assert any(p.item_id == 3078 for p in f1.portrait_popups if p.kind == "item")

    # InhibRespawningSoon at t=1485s (<= 15s left) & InhibRespawned at t=1500s
    events_soon = events + [
        {"EventID": 5, "EventName": "InhibRespawningSoon", "EventTime": 1485.0, "InhibRespawningSoon": "Barracks_T1_L1"},
        {"EventID": 6, "EventName": "InhibRespawned", "EventTime": 1485.5, "InhibRespawned": "Barracks_T2_C1"},
    ]
    f2, _ = poller.build_frame(
        gamestats={"gameTime": 1486.0, "mapTerrain": "Infernal"},
        playerlist=p_up,
        raw_events=events_soon,
        config=cfg,
    )
    inhib_map2 = {(ih.team, ih.lane): ih for ih in f2.inhibitors}
    assert ("blue", "TOP") in inhib_map2 and inhib_map2[("blue", "TOP")].respawning_soon is True
    assert ("red", "MID") not in inhib_map2

    # Director engine emits Multikill banner & 30s Baron Objective Spawning banner
    engine = BroadcastDirectorEngine(config=cfg, models=BroadcastModels())
    f1.objectives = ObjectiveState(next_drake_eta_s=180.0, top_pit_eta_s=28.0, top_pit_type="BARON")
    bstate = engine.step(f1, ev1)
    assert bstate.multikill_banner is not None
    assert bstate.multikill_banner["kill_streak"] == 3
    assert "TRIPLE" in bstate.multikill_banner["title"].upper()
    assert bstate.objective_spawn_banner is not None
    assert "BARON" in bstate.objective_spawn_banner["label"].upper()

    # Reset clears inhibitors, killfeed, popups cleanly for Game 2
    poller.reset_for_new_game()
    assert poller.active_inhibitors == []
    assert poller.recent_killfeed == []
    assert poller.active_popups == []


# ---------------------------------------------------------------------------
# 3, 5, 6, 8. Server Routes (/stage, /api/vo, /api/runes, bitfocus) & Commands
# ---------------------------------------------------------------------------


def test_pro_server_routes_leaderboards_lower_third_sponsors_panic_fog_and_vo(tmp_path: Path):
    async def _run():
        cfg_path = _make_clean_config(tmp_path)
        app = BroadcastServerApp(
            mode="sim",
            host="127.0.0.1",
            port=0,
            config_path=cfg_path,
            sim_file=SIM_MATCH_PATH,
            speed=1.0,
            enable_cv=False,
            tick_hz=10.0,
        )
        await app.start()
        base = f"http://127.0.0.1:{app.bound_port}"
        try:
            async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
                # 1. Unified GET /stage
                r_stage = await client.get("/stage")
                assert r_stage.status_code == 200
                assert "text/html" in r_stage.headers["content-type"]
                assert "/ui/shared.js" in r_stage.text

                # 2. GET /api/runes returns all 5 rune trees & keystones
                r_runes = await client.get("/api/runes")
                assert r_runes.status_code == 200
                rmap = r_runes.json()["runes"]
                for key in ("precision", "domination", "sorcery", "resolve", "inspiration", "conqueror"):
                    assert key in rmap and rmap[key].startswith("http")

                # 3. GET /api/vo/pick/Ahri using local cached .ogg (offline-safe) + traversal guard
                vo_dir = tmp_path / "vo_cache"
                pick_dir = vo_dir / "vo" / "pick"
                pick_dir.mkdir(parents=True, exist_ok=True)
                ahri_key = resolve_champ_numeric_key("Ahri") or "103"
                dummy_ogg = pick_dir / f"{ahri_key}.ogg"
                dummy_ogg.write_bytes(b"OggS" + b"\x00" * 512)
                assert ensure_champ_vo("Ahri", kind="pick", cache_dir=vo_dir) == dummy_ogg

                with patch("broadcast.server.ddragon_cache.ensure_champ_vo", return_value=dummy_ogg):
                    r_vo = await client.get("/api/vo/pick/Ahri")
                    assert r_vo.status_code == 200
                    assert "audio/ogg" in r_vo.headers["content-type"]
                    assert r_vo.content[:4] == b"OggS"

                r_vo_bad = await client.get("/api/vo/pick/..%2f..%2fschema")
                assert r_vo_bad.status_code in (400, 403, 404)

                # 4. GET /api/integrations/bitfocus-profile returns valid Bitfocus JSON
                r_bf = await client.get("/api/integrations/bitfocus-profile")
                assert r_bf.status_code == 200
                bf = r_bf.json()
                assert isinstance(bf, dict) and len(bf) >= 3
                assert "set_panic_hide_hud" in json.dumps(bf)

                # 5. Seek into active game & test all 3 Lull Leaderboard tabs via force_leaderboard
                await client.post("/api/command", json={"action": "sim_control", "payload": {"op": "seek_chapter", "chapter": "baron_powerplay"}})
                await asyncio.sleep(0.2)
                for lb_kind in ("leaderboard_vision", "leaderboard_cs", "leaderboard_role_gold"):
                    r_lb = await client.post("/api/command", json={"action": "force_leaderboard", "payload": {"kind": lb_kind}})
                    assert r_lb.status_code == 200 and r_lb.json()["ok"] is True
                    st_lb = (await client.get("/api/state")).json()
                    assert st_lb["slots"]["bottom_dock"]["kind"] == lb_kind
                    assert len(st_lb["slots"]["bottom_dock"]["data"]["rows"]) == 5

                r_auto = await client.post("/api/command", json={"action": "force_leaderboard", "payload": {"kind": "auto"}})
                assert r_auto.status_code == 200 and r_auto.json()["ok"] is True

                # 6. Lower-Third trigger & clear
                r_lt = await client.post(
                    "/api/command",
                    json={"action": "trigger_lower_third", "payload": {"title": "CASTER 1", "subtitle": "Play-by-Play", "accent": "gold", "duration_s": 10}},
                )
                assert r_lt.status_code == 200 and r_lt.json()["ok"] is True
                st_lt = (await client.get("/api/state")).json()
                assert st_lt["lower_third"]["active"] is True
                assert st_lt["lower_third"]["title"] == "CASTER 1"

                r_ltc = await client.post("/api/command", json={"action": "clear_lower_third", "payload": {}})
                assert r_ltc.status_code == 200
                assert (await client.get("/api/state")).json()["lower_third"]["active"] is False

                # 7. Sponsor Carousel update, Panic Hide HUD, Fog-of-War & Draft Audio
                r_sp = await client.post(
                    "/api/command",
                    json={"action": "update_sponsors", "payload": {"sponsors": [{"name": "Shark Gaming", "tagline": "Official Partner"}], "persist": False}},
                )
                assert r_sp.status_code == 200 and r_sp.json()["ok"] is True
                assert (await client.get("/api/state")).json()["config"]["sponsors"][0]["name"] == "Shark Gaming"

                r_ph = await client.post("/api/command", json={"action": "set_panic_hide_hud", "payload": {"hidden": True}})
                assert r_ph.status_code == 200 and (await client.get("/api/state")).json()["panic_hide_hud"] is True
                await client.post("/api/command", json={"action": "set_panic_hide_hud", "payload": {"hidden": False}})
                assert (await client.get("/api/state")).json()["panic_hide_hud"] is False

                r_fog = await client.post("/api/command", json={"action": "set_fog_of_war", "payload": {"mode": "blue"}})
                assert r_fog.status_code == 200 and (await client.get("/api/state")).json()["fog_of_war"] == "blue"

                r_vo_cfg = await client.post("/api/command", json={"action": "set_draft_audio", "payload": {"enabled": True, "volume": 0.55}})
                assert r_vo_cfg.status_code == 200
                assert abs((await client.get("/api/state")).json()["config"]["draft_vo_volume"] - 0.55) < 0.01

                # 8. Twitch predictions command safe no-op when unconfigured
                r_tw = await client.post("/api/command", json={"action": "twitch_prediction_control", "payload": {"op": "status"}})
                assert r_tw.status_code == 200 and r_tw.json()["ok"] is True
        finally:
            await app.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Post-Game Exact Stats Enrichment (Mocked LCU EOG & Match-V5 + ShowFlow)
# ---------------------------------------------------------------------------


def test_postgame_eog_enricher_lcu_matchv5_and_showflow_patch(tmp_path: Path):
    # Tier 1: Mocked local LCU lockfile + /lol-end-of-game/v1/eog-stats-block
    lockfile = tmp_path / "lockfile"
    lockfile.write_text("LeagueClient:1234:54321:secretpass:https", encoding="utf-8")
    lcu_payload = {
        "teams": [
            {
                "players": [
                    {
                        "riotIdGameName": "Magneficents",
                        "summonerName": "Magneficents",
                        "stats": {
                            "TOTAL_DAMAGE_DEALT_TO_CHAMPIONS": 28450,
                            "TOTAL_DAMAGE_TAKEN": 15200,
                            "VISION_SCORE": 34,
                            "WARD_PLACED": 14,
                            "WARD_KILLED": 5,
                            "GOLD_EARNED": 14900,
                        },
                    },
                    {
                        "riotIdGameName": "SigginnV2",
                        "summonerName": "SigginnV2",
                        "stats": {
                            "TOTAL_DAMAGE_DEALT_TO_CHAMPIONS": 24100,
                            "TOTAL_DAMAGE_TAKEN": 18300,
                            "VISION_SCORE": 29,
                            "WARD_PLACED": 11,
                            "WARD_KILLED": 4,
                            "GOLD_EARNED": 13400,
                        },
                    },
                ]
            }
        ]
    }
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = lcu_payload

    with patch("broadcast.ingest.eog_enricher.requests.get", return_value=mock_resp):
        exact = eog_enricher.fetch_postgame_exact_stats(
            ["Magneficents", "SigginnV2"],
            lockfile_path=lockfile,
        )
    assert exact is not None
    assert exact["magneficents"]["damage_dealt"] == 28450
    assert exact["magneficents"]["vision_score"] == 34
    assert exact["sigginnv2"]["damage_dealt"] == 24100

    # Tier 2: Offline / missing lockfile & no API key -> returns None cleanly (never raises)
    assert eog_enricher.fetch_postgame_exact_stats(["Magneficents"], lockfile_path=tmp_path / "missing_lockfile") is None

    # ShowFlowController.enrich_postgame_exact_stats patches PostGameSummary seamlessly
    cfg = load_match_config(_make_clean_config(tmp_path))
    sf = ShowFlowController(config=cfg)
    sf.postgame = PostGameSummary(
        game_number=1,
        winner_side="blue",
        winner_tag="AaB",
        stats_source="live",
        duration_s=1800.0,
        players=[
            PostGamePlayerRow(slot=0, team="blue", role="MIDDLE", riot_id="Magneficents#EUW", display_name="Magneficents", champ="Azir", champion_key="Azir", level=16, kda="6/1/5", cs=280, gold=14500, damage_dealt=0, damage_estimated=False),
            PostGamePlayerRow(slot=5, team="red", role="MIDDLE", riot_id="SigginnV2#EUW", display_name="SigginnV2", champ="Orianna", champion_key="Orianna", level=15, kda="4/2/4", cs=260, gold=13100, damage_dealt=0, damage_estimated=False),
        ],
    )
    updated = sf.enrich_postgame_exact_stats(exact)
    assert updated is True
    assert sf.postgame is not None
    assert sf.postgame.players[0].damage_dealt == 28450
    assert sf.postgame.players[0].damage_estimated is False
    assert sf.postgame.players[0].dpm > 900.0
    assert sf.postgame.players[0].damage_share > 0.0
    assert sf.postgame.players[1].damage_dealt == 24100


# ---------------------------------------------------------------------------
# 8. Optional Twitch Predictions Bridge (Safe No-Op + Mocked Lifecycle)
# ---------------------------------------------------------------------------


def test_twitch_predictions_bridge_safe_noop_and_mocked_lifecycle():
    async def _run():
        # Unconfigured -> safe no-op, never raises
        noop = TwitchPredictionsBridge(enabled=False, client_id="", access_token="", broadcaster_id="")
        assert noop.configured is False
        assert noop.is_ready() is False
        res_noop = await noop.create_prediction(title="Who wins Game 1?", outcomes=["AaB", "WHSK"])
        assert res_noop["ok"] is False

        # Configured with mocked Helix HTTP POST/PATCH
        bridge = TwitchPredictionsBridge(
            enabled=True,
            client_id="cid_test",
            access_token="tok_test",
            broadcaster_id="12345",
        )
        assert bridge.is_ready() is True

        create_resp = MagicMock(status_code=200)
        create_resp.json.return_value = {
            "data": [
                {
                    "id": "pred_001",
                    "title": "Who wins Game 1?",
                    "status": "ACTIVE",
                    "outcomes": [{"id": "out_blue", "title": "AaB"}, {"id": "out_red", "title": "WHSK"}],
                }
            ]
        }
        resolve_resp = MagicMock(status_code=200)
        resolve_resp.json.return_value = {"data": [{"id": "pred_001", "status": "RESOLVED"}]}

        with patch("httpx.AsyncClient.post", return_value=create_resp), patch(
            "httpx.AsyncClient.patch", return_value=resolve_resp
        ):
            cr = await bridge.create_prediction(title="Who wins Game 1?", outcomes=["AaB", "WHSK"])
            assert cr["ok"] is True
            assert bridge.status()["active_prediction_id"] == "pred_001"

            rr = await bridge.resolve_prediction(winner_side="blue")
            assert rr["ok"] is True
            assert bridge.status()["status"] == "RESOLVED"

    asyncio.run(_run())


def test_canonical_summoner_spell_icons_never_return_retro_jade():
    models = BroadcastModels()
    for spell, expected in (
        ("Barrier", "SummonerBarrier.png"),
        ("Cleanse", "SummonerBoost.png"),
        ("Flash", "SummonerFlash.png"),
        ("Exhaust", "SummonerExhaust.png"),
        ("Heal", "SummonerHeal.png"),
        ("Ignite", "SummonerDot.png"),
        ("Teleport", "SummonerTeleport.png"),
        ("Ghost", "SummonerHaste.png"),
    ):
        url = models.spell_icon_url(spell)
        assert "_Jade" not in url, f"Retro _Jade icon returned for {spell}: {url}"
        assert url.endswith(expected), f"Expected {expected} for {spell}, got {url}"


def test_item_spike_deduplicated_to_champion_sidebar_when_sidebars_enabled():
    from broadcast.director.scheduler import BroadcastScheduler, SchedulerContext
    from broadcast.schema import FeatureToggles, GameEvent, TelemetryFrame

    ev = GameEvent(
        t_game_s=620.0,
        event_id=99,
        event_name="ItemSpike",
        payload={
            "slot": 0,
            "team": "blue",
            "player_name": "Marc1305",
            "champion": "Gwen",
            "champion_key": "Gwen",
            "item_id": 3115,
            "item_name": "Nashor's Tooth",
            "price": 3000,
        },
    )
    frame = TelemetryFrame(t_game_s=620.0, game_active=True)
    ctx = SchedulerContext(
        combat_intensity=0.0,
        fight_state="IDLE",
        fight_duration_s=0.0,
        last_fight_end_s=-999.0,
        delta_gold_120s=0,
        gold_lead_flipped=False,
        delta_wp_90s=0.0,
        featured_player="",
        featured_team="blue",
    )

    # Default: custom_sidebars=True -> item spike appears ONLY beside champion portrait, NOT top-left micro_toast
    sched_sb = BroadcastScheduler(features=FeatureToggles(custom_sidebars=True, item_quest_toasts=True))
    sched_sb.update(frame, [ev], ctx)
    assert sched_sb.slots.micro_toast is None

    # Fallback: custom_sidebars=False -> top-left micro_toast shows the item spike
    sched_no_sb = BroadcastScheduler(features=FeatureToggles(custom_sidebars=False, item_quest_toasts=True))
    sched_no_sb.update(frame, [ev], ctx)
    assert sched_no_sb.slots.micro_toast is not None
    assert sched_no_sb.slots.micro_toast.kind == "item_spike"

