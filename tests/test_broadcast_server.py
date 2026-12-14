"""Comprehensive integration tests for BroadcastModels (real Demon_Drafter data),
Vanguard-safe Ingestors (LiveClientPoller, ReconciledGoldEstimator, ReplayAPIClient,
DraftWaterfall, SimFileIngestor), and BroadcastServerApp (live HTTP + WebSocket).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
import websockets

from broadcast.config.match_config import (
    apply_team_preset,
    best_of_int,
    extract_lineup,
    load_league_teams,
    load_match_config,
    save_match_config,
    update_match_config,
)
from broadcast.ingest.draft_connectors import (
    CompanionDraftManager,
    DrafterLolConnector,
    DraftWaterfall,
    LCUDraftConnector,
)
from broadcast.ingest.hybrid import SimFileIngestor
from broadcast.ingest.live_client import LiveClientPoller, ReconciledGoldEstimator
from broadcast.ingest.replay_api import ReplayAPIClient
from broadcast.models.adapters import BroadcastModels
from broadcast.schema import BroadcastState, MatchConfig
from broadcast.server.app import BroadcastServerApp

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
SIM_MATCH_PATH = WORKTREE_ROOT / "broadcast" / "sim" / "whisky_danish_match.jsonl"


# ---------------------------------------------------------------------------
# 1. Config & Real Linked Demon_Drafter Model Adapter Tests
# ---------------------------------------------------------------------------


def test_match_config_load_update_and_save(tmp_path: Path):
    cfg = load_match_config()
    assert cfg.blue_team.name == "AaB CDEFG"
    assert cfg.blue_team.tag == "AaB"
    assert cfg.red_team.name == "Whisky"
    assert cfg.red_team.tag == "WHSK"
    assert len(extract_lineup(cfg.blue_team)) == 5
    assert len(extract_lineup(cfg.red_team)) == 5
    assert best_of_int(cfg) == 3

    updated = update_match_config(cfg, {"game_number": 3, "blue_team": {"series_score": 1}})
    assert updated.game_number == 3
    assert updated.blue_team.series_score == 1

    saved_path = save_match_config(updated, tmp_path / "custom_match.json")
    reloaded = load_match_config(saved_path)
    assert reloaded.game_number == 3
    assert reloaded.blue_team.series_score == 1


def test_league_teams_loader_and_apply_team_preset():
    reg = load_league_teams()
    assert len(reg["teams"]) == 10
    assert len(reg.get("whisky_schedule") or []) >= 1

    cfg = load_match_config()
    cfg_blue = apply_team_preset(cfg, "blue", "whsk")
    assert cfg_blue.blue_team.tag == "WHSK"
    assert cfg_blue.blue_team.name == "Whisky"
    assert cfg_blue.blue_team.logo_url == "/assets/teams/whsk.png"
    assert len(cfg_blue.blue_team.roster) == 5
    assert cfg_blue.blue_team.color == "#2B7FFF"  # Preserves blue side color

    cfg_red = apply_team_preset(cfg_blue, "red", "aab")
    assert cfg_red.red_team.tag == "AaB"
    assert cfg_red.red_team.name == "AaB CDEFG"
    assert cfg_red.red_team.logo_url == "/assets/teams/aab_square.png"
    assert len(cfg_red.red_team.roster) == 5
    assert cfg_red.red_team.color == "#EE3E54"  # Preserves red side color

    with pytest.raises(ValueError):
        apply_team_preset(cfg, "blue", "UNKNOWN_TAG_XYZ")
    with pytest.raises(ValueError):
        apply_team_preset(cfg, "green", "WHSK")


def test_broadcast_models_real_demon_drafter_integration():
    models = BroadcastModels(worktree_root=WORKTREE_ROOT)
    cfg = load_match_config()

    # 1a. Real XElo for Whisky vs Majestics
    xelo = models.pregame_xelo(
        cfg.blue_team.name,
        cfg.red_team.name,
        bo=3,
        lineup_blue=extract_lineup(cfg.blue_team),
        lineup_red=extract_lineup(cfg.red_team),
    )
    assert xelo["source"] in ("xelo", "fallback")
    assert 0.05 < xelo["p_game_blue"] < 0.95
    assert isinstance(xelo["elo_gap"], int)

    # 1b. Series Shape (pricing/series_shape.py or standalone binomial fallback)
    shape = models.series_probabilities(xelo["p_series"], best_of=3, blue_wins=1, red_wins=0)
    assert shape["source"] in ("series_shape", "fallback")
    assert set(shape["score_dist"].keys()) == {"2-0", "2-1", "1-2"}
    assert sum(shape["score_dist"].values()) == pytest.approx(1.0, abs=0.01)

    # 1c. LiveV2 full 32-input win probability
    models.reset_game(xelo_logit=xelo["xelo_logit"], pre_game_wp_blue=xelo["p_game_blue"])
    players_mat = {
        "blue": [
            [13, 3, 1, 4, 9800, 195, 2200, 2200],
            [12, 4, 1, 6, 8900, 140, 2000, 2000],
            [13, 5, 0, 5, 10200, 210, 1750, 1750],
            [12, 4, 1, 4, 9600, 205, 1600, 1600],
            [10, 0, 2, 11, 5600, 32, 1850, 1850],
        ],
        "red": [
            [12, 1, 3, 1, 7900, 170, 2100, 2100],
            [11, 1, 4, 3, 7400, 128, 1900, 1900],
            [12, 2, 3, 2, 8300, 188, 1680, 1680],
            [11, 1, 3, 2, 7900, 180, 1520, 1520],
            [9, 0, 3, 4, 4900, 28, 1700, 1700],
        ],
    }
    wp = models.update_live_wp(
        clock_s=1320.0,
        blue_team={"gold": 44100, "kills": 16, "towers": 5, "inhib": 0, "barons": 1, "dragons": ["Infernal", "Ocean"]},
        red_team={"gold": 36400, "kills": 5, "towers": 2, "inhib": 0, "barons": 0, "dragons": ["Mountain"]},
        players=players_mat,
    )
    assert wp["version"].startswith(("win_model", "heuristic", "fallback"))
    assert wp["wp_blue"] > 0.70
    assert wp["driver"]

    # 1d. Item spike & keystone matchup edge (graceful standalone fallback when CoachlessWPA absent)
    spike = models.item_spike_info("Vi", "jungle", 3071)  # Black Cleaver
    assert spike is not None
    assert spike["item_id"] == 3071

    ks = models.keystone_matchup_edge("Aatrox", "top", 8010, opponent="JarvanIV")
    assert ks["champion"] == "Aatrox"
    assert ks["source"] in ("matchup", "overall", "unavailable", "fallback")

    # 1e. Champion resources (pricing/resources.py)
    hp = models.estimate_max_hp("Ahri", level=11, items=[6655])
    assert 1200.0 < hp < 2500.0
    mana, res_type = models.estimate_max_mana("Ahri", level=11, items=[6655])
    assert res_type == "mana" and (mana is None or mana > 500.0)

    # 1f. 2026 Map Pit Zones (demon/definitions.py — NO Atakhan!)
    assert models.pit_zone("dragon", 9866.0, 4414.0) == "pit"
    assert models.pit_zone("baron", 5007.0, 10471.0) == "pit"
    assert models.pit_zone("atakhan", 5007.0, 10471.0) is None

    # 1g. Offline local asset resolver + traversal guard
    jax_png = models.resolve_local_asset("champion/Jax.png")
    assert jax_png is not None and jax_png.is_file()
    assert models.resolve_local_asset("../../README.md") is None


# ---------------------------------------------------------------------------
# 2. Ingestor Unit Tests (LiveClientPoller, Gold Reconciliation, ReplayAPI, Draft, Sim)
# ---------------------------------------------------------------------------


def test_reconciled_gold_estimator_and_2026_role_quests():
    est = ReconciledGoldEstimator()

    # Track initial boots & jungle pet
    est.detect_role_quest(1, "JUNGLE", 5, 45, [1102, 1001], 300.0)
    est.detect_role_quest(2, "MIDDLE", 9, 95, [3020, 6655], 600.0)
    est.detect_role_quest(3, "BOTTOM", 9, 100, [3006, 3031], 600.0)

    # Trigger all 5 2026 Role Quests
    assert est.detect_role_quest(0, "TOP", 19, 210, [3078], 1300.0) == (True, "TOP L20 + UNLEASHED TP")
    assert est.detect_role_quest(1, "JUNGLE", 10, 90, [3071, 3111], 700.0) == (True, "PRIMAL SMITE 1400")
    assert est.detect_role_quest(2, "MIDDLE", 13, 150, [6655, 3089], 960.0) == (True, "MID T3 BOOTS")
    assert est.detect_role_quest(3, "BOTTOM", 13, 160, [3031, 3046], 960.0) == (True, "BOT 7TH-SLOT BOOTS")
    assert est.detect_role_quest(4, "UTILITY", 9, 25, [3870], 660.0) == (True, "SUPPORT WARD UPGRADE")

    # Exact OCR team gold reconciliation
    roles = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
    raw_players = [
        {"slot": i, "role": roles[i % 5], "items_gold": 4000 + (i % 5) * 400, "cs": 120, "kills": 2, "assists": 3}
        for i in range(10)
    ]
    golds, totals = est.estimate_players(960.0, raw_players, ocr_team_gold={"blue": 31250, "red": 28900})
    assert sum(golds[:5]) == 31250
    assert sum(golds[5:]) == 28900
    assert totals == {"blue": 31250, "red": 28900}


def test_live_client_poller_build_frame_and_synthetic_events():
    models = BroadcastModels(worktree_root=WORKTREE_ROOT)
    poller = LiveClientPoller(models=models)
    cfg = load_match_config()

    roles = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
    blue_champs = ("Jax", "Vi", "Orianna", "Kai'Sa", "Rell")
    red_champs = ("KSante", "Sejuani", "Azir", "Xayah", "Rakan")

    def _plist(vi_items: List[Dict[str, Any]], sup_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out = []
        for idx, role in enumerate(roles):
            items = vi_items if idx == 1 else (sup_items if idx == 4 else [{"itemID": 1055, "price": 450, "slot": 0}])
            out.append(
                {
                    "team": "ORDER",
                    "position": role,
                    "championName": blue_champs[idx],
                    "riotId": f"{cfg.blue_team.roster[idx]}#DK",
                    "riotIdGameName": cfg.blue_team.roster[idx],
                    "level": 11,
                    "isDead": False,
                    "respawnTimer": 0.0,
                    "scores": {"kills": 2, "deaths": 0, "assists": 3, "creepScore": 140, "wardScore": 20.0},
                    "items": items + [{"itemID": 3340, "price": 0, "slot": 6}],
                    "summonerSpells": {
                        "summonerSpellOne": {"displayName": "Flash"},
                        "summonerSpellTwo": {"displayName": "Smite" if idx == 1 else "Teleport"},
                    },
                    "runes": {"keystone": {"displayName": "Conqueror"}},
                }
            )
            out.append(
                {
                    "team": "CHAOS",
                    "position": role,
                    "championName": red_champs[idx],
                    "riotId": f"{cfg.red_team.roster[idx]}#DK",
                    "riotIdGameName": cfg.red_team.roster[idx],
                    "level": 10,
                    "isDead": False,
                    "respawnTimer": 0.0,
                    "scores": {"kills": 0, "deaths": 2, "assists": 1, "creepScore": 120, "wardScore": 15.0},
                    "items": [{"itemID": 1055, "price": 450, "slot": 0}],
                    "summonerSpells": {
                        "summonerSpellOne": {"displayName": "Flash"},
                        "summonerSpellTwo": {"displayName": "Teleport"},
                    },
                    "runes": {"keystone": {"displayName": "Grasp of the Undying"}},
                }
            )
        return out

    # Tick 1: baseline + DragonKill & TurretKilled events
    f1, evs1 = poller.build_frame(
        gamestats={"gameTime": 680.0, "mapTerrain": "Fire"},
        playerlist=_plist([{"itemID": 1102, "price": 450, "slot": 0}], [{"itemID": 3865, "price": 400, "slot": 0}]),
        raw_events=[
            {"EventID": 10, "EventName": "DragonKill", "EventTime": 675.0, "DragonType": "Fire", "KillerName": f"{cfg.blue_team.roster[1]}#DK"},
            {"EventID": 11, "EventName": "TurretKilled", "EventTime": 678.0, "TurretKilled": "Turret_T2_C_05_A", "KillerName": f"{cfg.blue_team.roster[2]}#DK"},
        ],
        config=cfg,
        ocr_team_gold={"blue": 21400, "red": 19200},
    )
    assert f1.blue.gold == 21400
    assert f1.blue.towers == 1
    assert f1.blue.drakes == ["Infernal"]
    assert f1.objectives.top_pit_type == "GRUBS"

    # Tick 2: Vi completes Black Cleaver (3071) & Support upgrades ward item (3870), plus duplicate EventID 11 ignored
    f2, evs2 = poller.build_frame(
        gamestats={"gameTime": 710.0, "mapTerrain": "Fire"},
        playerlist=_plist(
            [{"itemID": 3071, "price": 3000, "slot": 0}],
            [{"itemID": 3870, "price": 400, "slot": 0}],
        ),
        raw_events=[
            {"EventID": 11, "EventName": "TurretKilled", "EventTime": 678.0, "TurretKilled": "Turret_T2_C_05_A"},
        ],
        config=cfg,
    )
    ev_names = {e.event_name for e in evs2}
    assert "TurretKilled" not in ev_names  # Incremental eventID dedupe
    assert "ItemSpike" in ev_names
    assert "RoleQuestComplete" in ev_names
    assert "UTILITY" in f2.blue.role_quests_done


def test_replay_api_client_live_seek_guard():
    client = ReplayAPIClient(live_mode=True)
    with pytest.raises(RuntimeError, match="refuses backward/manual playback seek"):
        client.set_playback(time=120.0)


def test_draft_waterfall_and_sim_file_ingestor():
    cfg = load_match_config()
    models = BroadcastModels(worktree_root=WORKTREE_ROOT)

    # Tier 1 parser
    t1 = DrafterLolConnector()
    st1 = t1.parse_payload(
        {
            "blueBans": ["Rumble", "Skarner", "Corki"],
            "redBans": ["Aurora", "Yone", "Ashe"],
            "bluePicks": ["Jax", "Vi", "Orianna", "Kai'Sa", "Rell"],
            "redPicks": ["KSante", "Sejuani", "Azir", "Xayah", "Rakan"],
            "timer": 15,
        },
        cfg,
        models,
    )
    assert st1.phase == "COMPLETE"
    assert st1.picks_blue[3].champion_key == "Kaisa"

    # Tier 3 Companion Draft Waterfall + XElo enrichment + undo
    wf = DraftWaterfall(config=cfg, models=models)
    st_hover = wf.apply_companion_action({"op": "hover", "champion": "Rumble"})
    assert st_hover.active_slot is not None and st_hover.active_slot.champion == "Rumble"
    st_ban = wf.apply_companion_action({"op": "lock", "champion": "Rumble"})
    assert "Rumble" in st_ban.bans_blue
    assert st_ban.xelo_preview is not None and st_ban.xelo_preview["source"] in ("xelo", "fallback")
    st_undo = wf.apply_companion_action({"op": "undo"})
    assert "Rumble" not in st_undo.bans_blue

    # SimFileIngestor 9 chapters (incl. loading) + seek + pause/play/speed
    ing = SimFileIngestor(SIM_MATCH_PATH, config=cfg, models=models, speed=2.0, autoplay=True)
    chapters = ing.chapters()
    assert len(chapters) == 9
    ch_ids = {c["id"] for c in chapters}
    assert {"draft", "loading", "early_lull", "dragon_teamfight", "baron_powerplay", "elder_finale"}.issubset(ch_ids)
    assert ing.seek_chapter("dragon_teamfight") is True
    f_tf, _, _ = ing.step(0.1)
    assert f_tf.t_game_s >= 900.0
    ing.pause()
    assert ing.status().playing is False
    ing.set_speed(4.0)
    assert ing.status().speed == 4.0


# ---------------------------------------------------------------------------
# 3. Live BroadcastServerApp HTTP + WebSocket Integration Tests
# ---------------------------------------------------------------------------


def test_broadcast_server_http_and_websocket_e2e(tmp_path: Path):
    async def _run():
        # Copy config to tmp_path so update_config(persist=True) never modifies repo files
        # and obs.enabled=False so tests never touch a caster's live OBS instance on :4455
        tmp_cfg = tmp_path / "test_match_config.json"
        base_cfg = load_match_config()
        base_cfg.obs.enabled = False
        save_match_config(base_cfg, tmp_cfg)

        app = BroadcastServerApp(
            mode="sim",
            host="127.0.0.1",
            port=0,
            config_path=tmp_cfg,
            sim_file=SIM_MATCH_PATH,
            speed=2.0,
            enable_cv=False,
            tick_hz=10.0,
        )
        await app.start()
        base = f"http://127.0.0.1:{app.bound_port}"
        ws_url = f"ws://127.0.0.1:{app.bound_port}/ws/broadcast"

        try:
            async with httpx.AsyncClient(base_url=base, follow_redirects=False, timeout=5.0) as client:
                # 1. Root redirect -> /companion
                r_root = await client.get("/")
                assert r_root.status_code == 302
                assert r_root.headers["location"] == "/companion"

                # 2. All 5 HTML routes (incl. /loading)
                for route in ("/draft", "/loading", "/overlay", "/replay-hud", "/companion"):
                    r = await client.get(route)
                    assert r.status_code == 200, f"{route} returned {r.status_code}"
                    assert "text/html" in r.headers["content-type"]

                # 3. /ui/* static assets with no-store
                for ui_path, ctype in (
                    ("/ui/tokens.css", "text/css"),
                    ("/ui/shared.js", "application/javascript"),
                    ("/ui/overlay.js", "application/javascript"),
                    ("/ui/draft.js", "application/javascript"),
                    ("/ui/companion.js", "application/javascript"),
                ):
                    r = await client.get(ui_path)
                    assert r.status_code == 200
                    assert ctype in r.headers["content-type"]
                    assert "no-store" in r.headers.get("cache-control", "")

                # 4. Offline PNG bank + plural folder alias + traversal rejection
                r_jax = await client.get("/assets/16.22.1/champion/Jax.png")
                assert r_jax.status_code == 200
                assert r_jax.headers["content-type"] == "image/png"
                assert r_jax.content[:8] == b"\x89PNG\r\n\x1a\n"

                r_alias = await client.get("/assets/16.22.1/champions/Jax.png")
                assert r_alias.status_code == 200

                for bad_path in (
                    "/assets/16.22.1/../../README.md",
                    "/assets/%2e%2e/%2e%2e/broadcast/schema.py",
                    "/ui/../schema.py",
                ):
                    r_bad = await client.get(bad_path)
                    assert r_bad.status_code in (403, 404), f"Traversal not rejected for {bad_path}: {r_bad.status_code}"

                # 5. REST API endpoints (/api/state, /api/health, /api/chapters)
                r_state = await client.get("/api/state")
                assert r_state.status_code == 200
                parsed_state = BroadcastState.model_validate(r_state.json())
                assert parsed_state.mode == "sim"

                r_health = await client.get("/api/health")
                assert r_health.status_code == 200
                assert r_health.json()["status"] == "ok"

                r_chap = await client.get("/api/chapters")
                assert r_chap.status_code == 200
                assert len(r_chap.json()["chapters"]) == 9

                # 5b. /api/teams + /assets/teams/* + /assets/splash/* + traversal guards
                r_teams = await client.get("/api/teams")
                assert r_teams.status_code == 200
                teams_json = r_teams.json()
                assert len(teams_json["teams"]) == 10
                assert len(teams_json.get("whisky_schedule") or []) >= 1

                r_whsk = await client.get("/assets/teams/whsk.png")
                assert r_whsk.status_code == 200
                assert r_whsk.headers["content-type"] == "image/png"
                assert r_whsk.content[:8] == b"\x89PNG\r\n\x1a\n"

                r_svg = await client.get("/assets/teams/nsw.svg")
                assert r_svg.status_code == 200
                assert r_svg.headers["content-type"] == "image/svg+xml"

                r_splash = await client.get("/assets/splash/Jax.jpg")
                assert r_splash.status_code == 200
                assert r_splash.headers["content-type"] in ("image/jpeg", "image/png", "image/webp")

                # Splash fallback when splash dir unavailable -> serves 16.22.1 champion PNG gracefully
                orig_splash_dir = app.models._splash_dir
                try:
                    app.models._splash_dir = None
                    r_splash_fb = await client.get("/assets/splash/Jax.jpg")
                    assert r_splash_fb.status_code == 200
                    assert r_splash_fb.headers["content-type"] in ("image/jpeg", "image/png", "image/webp")
                finally:
                    app.models._splash_dir = orig_splash_dir

                for bad_asset in (
                    "/assets/teams/%2e%2e/%2e%2e/schema.py",
                    "/assets/teams/..%5cschema.py",
                    "/assets/splash/%2e%2e/%2e%2e/schema.py",
                    "/assets/splash/..%2fJax.jpg",
                ):
                    r_bad_a = await client.get(bad_asset)
                    assert r_bad_a.status_code in (403, 404), f"Traversal not rejected for {bad_asset}: {r_bad_a.status_code}"

                # 6. POST /api/command coverage
                r_seek = await client.post(
                    "/api/command",
                    json={"action": "sim_control", "payload": {"op": "seek_chapter", "chapter": "dragon_teamfight"}},
                )
                assert r_seek.status_code == 200 and r_seek.json()["ok"] is True

                r_slot = await client.post(
                    "/api/command",
                    json={"action": "force_slot", "payload": {"slot": "bottom_dock", "kind": "gold_graph"}},
                )
                assert r_slot.status_code == 200 and r_slot.json()["kind"] == "gold_graph"

                r_clr = await client.post("/api/command", json={"action": "clear_override", "payload": {}})
                assert r_clr.status_code == 200 and r_clr.json()["ok"] is True

                r_skin = await client.post(
                    "/api/command", json={"action": "set_draft_skin", "payload": {"skin": "bottom"}}
                )
                assert r_skin.status_code == 200 and r_skin.json()["skin"] == "bottom"

                r_sting = await client.post(
                    "/api/command", json={"action": "trigger_stinger", "payload": {"label": "WHISKY"}}
                )
                assert r_sting.status_code == 200 and r_sting.json()["stinger_seq"] >= 1

                r_rep = await client.post("/api/command", json={"action": "force_replay", "payload": {}})
                assert r_rep.status_code == 200 and r_rep.json()["replay_status"] == "playing"

                r_veto = await client.post("/api/command", json={"action": "veto_replay", "payload": {}})
                assert r_veto.status_code == 200 and r_veto.json()["replay_status"] in ("aborted", "idle")

                r_draft = await client.post(
                    "/api/command",
                    json={"action": "draft_action", "payload": {"op": "ban", "side": "blue", "champion": "Rumble"}},
                )
                assert r_draft.status_code == 200 and r_draft.json()["ok"] is True

                r_cfg = await client.post(
                    "/api/command",
                    json={"action": "update_config", "payload": {"game_number": 3, "persist": True}},
                )
                assert r_cfg.status_code == 200
                cfg_resp = r_cfg.json()
                assert cfg_resp["ok"] is True
                assert cfg_resp["config"]["game_number"] == 3
                assert cfg_resp.get("persisted") is True, f"Persist failed: {cfg_resp}"

                # 6b. AutoCameraDirector virtual tracking (sim mode) + camera_control + set_features auto_camera
                assert app._replay_api is None  # Sim mode never touches port 2999
                assert app.camera_director is not None
                st_live = (await client.get("/api/state")).json()
                assert st_live["camera"]["enabled"] is True
                assert st_live["camera"]["target_name"] is not None

                r_cam = await client.post(
                    "/api/command",
                    json={
                        "action": "camera_control",
                        "payload": {"mode": "free_centroid", "focus_player": "Sigginn", "yield_now": True},
                    },
                )
                assert r_cam.status_code == 200
                cam_resp = r_cam.json()
                assert cam_resp["ok"] is True
                assert cam_resp["camera"]["mode"] == "manual_yield"
                assert cam_resp["camera"]["yield_remaining_s"] > 0.0

                r_cam_off = await client.post(
                    "/api/command",
                    json={"action": "camera_control", "payload": {"enabled": False}},
                )
                assert r_cam_off.status_code == 200
                assert r_cam_off.json()["camera"]["enabled"] is False
                assert app.config.features.auto_camera is False

                r_feat_on = await client.post(
                    "/api/command",
                    json={"action": "set_features", "payload": {"features": {"auto_camera": True}, "persist": False}},
                )
                assert r_feat_on.status_code == 200
                assert app.camera_director.enabled is True

                # 6c. load_team_preset command (updates team, preserves side color, refreshes XElo & persists)
                r_preset = await client.post(
                    "/api/command",
                    json={"action": "load_team_preset", "payload": {"side": "red", "tag": "AaB", "persist": True}},
                )
                assert r_preset.status_code == 200
                p_resp = r_preset.json()
                assert p_resp["ok"] is True
                assert p_resp["tag"] == "AaB"
                assert p_resp["team"]["name"] == "AaB CDEFG"
                assert p_resp["team"]["color"] == "#EE3E54"
                assert p_resp.get("persisted") is True
                reloaded_preset = load_match_config(tmp_cfg)
                assert reloaded_preset.red_team.tag == "AaB"
                assert reloaded_preset.red_team.logo_url == "/assets/teams/aab_square.png"

            # 7. Live /ws/broadcast WebSocket streaming & inbound command ack
            async with websockets.connect(ws_url) as ws:
                msg1 = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                st1 = BroadcastState.model_validate(msg1)

                msg2 = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                st2 = BroadcastState.model_validate(msg2)
                assert st2.seq > st1.seq

                # Send inbound CasterCommand over WS and wait for command_ack
                await ws.send(json.dumps({"action": "trigger_stinger", "payload": {"label": "WS TEST"}}))
                ack = None
                for _ in range(15):
                    raw = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                    if raw.get("type") == "command_ack":
                        ack = raw
                        break
                assert ack is not None and ack.get("ok") is True
        finally:
            await app.stop()

    asyncio.run(_run())


def test_selected_champion_stats_model_and_server(tmp_path: Path):
    """Verify DDragon combat stats math and live TelemetryFrame.selected_champion_stats population."""
    models = BroadcastModels(worktree_root=WORKTREE_ROOT)

    # 1. Direct BroadcastModels.estimate_champion_combat_stats checks
    jinx = models.estimate_champion_combat_stats(
        "Jinx",
        level=13,
        item_ids=[3031, 3046, 3006],  # Infinity Edge + Phantom Dancer + Berserker's Greaves
        hp_pct=0.8,
        mana_pct=0.6,
    )
    assert jinx["ad"] > 140
    assert jinx["armor"] > 50
    assert jinx["mr"] > 35
    assert jinx["attack_speed"] > 1.2
    assert jinx["crit_pct"] == 50
    assert jinx["move_speed"] > 380
    assert jinx["hp_max"] > 1400
    assert 0 < jinx["hp_cur"] < jinx["hp_max"]
    assert jinx["mana_max"] > 400
    assert 0 < jinx["mana_cur"] < jinx["mana_max"]
    assert jinx["resource_type"] == "mana"

    # Ability Haste parsed from item description (Black Cleaver 3071 -> 20 AH, Ionian Boots 3158 -> 10 AH)
    vi = models.estimate_champion_combat_stats("Vi", level=11, item_ids=[3071, 3158])
    assert vi["ability_haste"] >= 30
    assert vi["hp_max"] > 1800

    # AP + Rabadon's + Luden's
    ori = models.estimate_champion_combat_stats("Orianna", level=14, item_ids=[6655, 3089])
    assert ori["ap"] >= 280
    assert ori["ability_haste"] >= 10

    # Non-mana champion (Viego)
    viego = models.estimate_champion_combat_stats("Viego", level=11, item_ids=[3071])
    assert viego["resource_type"] == "none"
    assert viego["mana_max"] == 0 and viego["mana_cur"] == 0

    # 2. BroadcastServerApp populates state.frame.selected_champion_stats on live in-game frames
    async def _run():
        tmp_cfg = tmp_path / "sel_stats_cfg.json"
        save_match_config(load_match_config(), tmp_cfg)
        app = BroadcastServerApp(
            mode="sim",
            host="127.0.0.1",
            port=0,
            config_path=tmp_cfg,
            sim_file=SIM_MATCH_PATH,
            speed=1.0,
            enable_cv=False,
        )
        await app.execute_command(
            {"action": "sim_control", "payload": {"op": "seek_chapter", "chapter": "dragon_teamfight"}}
        )
        state = await app.step_once(dt=0.1)
        sel = state.frame.selected_champion_stats
        assert isinstance(sel, dict), "selected_champion_stats must populate on active game frames"
        expected_keys = {
            "display_name",
            "champion",
            "champion_key",
            "team",
            "team_tag",
            "role",
            "level",
            "kills",
            "deaths",
            "assists",
            "cs",
            "is_dead",
            "hp_pct",
            "mana_pct",
            "keystone",
            "items",
            "summs",
            "ad",
            "ap",
            "armor",
            "mr",
            "attack_speed",
            "ability_haste",
            "crit_pct",
            "move_speed",
            "hp_cur",
            "hp_max",
            "mana_cur",
            "mana_max",
            "resource_type",
        }
        assert expected_keys.issubset(sel.keys())
        assert sel["ad"] > 0
        assert sel["armor"] > 0
        assert sel["mr"] > 0
        assert sel["move_speed"] > 0
        assert sel["hp_max"] > 0
        if state.camera.target_name:
            assert sel["display_name"].lower() == state.camera.target_name.lower() or (
                state.camera.target_name.lower() in sel["display_name"].lower()
            )

    asyncio.run(_run())


def test_live_mode_pregame_to_live_obs_scene_sync_across_replays(tmp_path: Path):
    """Live server booting in pregame transitions cleanly to live + Scene_Live when liveclient arrives (including Replay 2)."""
    from broadcast.obs.mock_obs import MockOBSClient
    from broadcast.schema import PlayerFrame, TeamFrame, TelemetryFrame

    def _make_live_players(cfg) -> List[PlayerFrame]:
        roles = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
        b_champs = ("KSante", "Viego", "Azir", "Kaisa", "Nautilus")
        r_champs = ("Jax", "Vi", "Orianna", "Jinx", "Rell")
        out: List[PlayerFrame] = []
        for idx, role in enumerate(roles):
            b_name = cfg.blue_team.roster[idx] if idx < len(cfg.blue_team.roster) else f"Blue{idx}"
            out.append(
                PlayerFrame(
                    slot=idx,
                    team="blue",
                    role=role,  # type: ignore[arg-type]
                    riot_id=f"{b_name}#DK",
                    display_name=b_name,
                    champion=b_champs[idx],
                    champion_key=b_champs[idx],
                    level=9,
                    hp_pct=1.0,
                    mana_pct=1.0,
                )
            )
            r_name = cfg.red_team.roster[idx] if idx < len(cfg.red_team.roster) else f"Red{idx}"
            out.append(
                PlayerFrame(
                    slot=5 + idx,
                    team="red",
                    role=role,  # type: ignore[arg-type]
                    riot_id=f"{r_name}#DK",
                    display_name=r_name,
                    champion=r_champs[idx],
                    champion_key=r_champs[idx],
                    level=9,
                    hp_pct=1.0,
                    mana_pct=1.0,
                )
            )
        return out

    class _StubLiveIngestor:
        def __init__(self, frame: TelemetryFrame) -> None:
            self.current_frame = frame

        def step(self):
            return self.current_frame, [], None

    async def _run():
        cfg = load_match_config()
        cfg.obs.enabled = True
        tmp_cfg = tmp_path / "live_obs_cfg.json"
        save_match_config(cfg, tmp_cfg)

        app = BroadcastServerApp(
            mode="live",
            host="127.0.0.1",
            port=0,
            config_path=tmp_cfg,
            enable_cv=False,
        )
        # Replace OBS client with deterministic MockOBSClient starting on Scene_PreGame
        mock_obs = MockOBSClient(config=app.config.obs)
        mock_obs.connected = False
        mock_obs.current_scene = app.config.obs.scene_pregame
        app.obs_client = mock_obs
        app._replay_api = None  # Never touch port 2999 in unit test
        if app.camera_director is not None:
            app.camera_director.replay_api = None
            app.camera_director.stop()
        app._last_obs_reconnect_wall = 0.0

        # Start ShowFlow in pregame (no manual lock)
        assert app.show_flow is not None
        app.show_flow.set_phase("pregame")
        app._manual_phase_lock = None

        idle_frame = TelemetryFrame(
            t_game_s=0.0,
            t_wall_ms=1000,
            game_phase="DRAFT",
            blue=TeamFrame(side="blue", tag=cfg.blue_team.tag, name=cfg.blue_team.name),
            red=TeamFrame(side="red", tag=cfg.red_team.tag, name=cfg.red_team.name),
            players=[],
            source_health={"liveclient": False, "cv_sidebar": False, "cv_minimap": False, "ocr_gold": False, "draft": False},
        )
        stub_ing = _StubLiveIngestor(idle_frame)
        app.ingestor = stub_ing

        # Tick 1: OBS auto-connects during idle pregame -> stays pregame / Scene_PreGame
        st0 = await app.step_once(dt=0.1)
        assert mock_obs.connected is True
        assert st0.show_flow.phase == "pregame"
        assert mock_obs.current_scene == app.config.obs.scene_pregame

        # Tick 2: Replay 1 launches (liveclient=True & 10 players) -> phase=live & Scene_Live
        live_frame_1 = TelemetryFrame(
            t_game_s=12.0,
            t_wall_ms=2000,
            game_phase="EARLY",
            blue=TeamFrame(side="blue", tag=cfg.blue_team.tag, name=cfg.blue_team.name),
            red=TeamFrame(side="red", tag=cfg.red_team.tag, name=cfg.red_team.name),
            players=_make_live_players(cfg),
            source_health={"liveclient": True, "cv_sidebar": False, "cv_minimap": False, "ocr_gold": False, "draft": True},
        )
        stub_ing.current_frame = live_frame_1
        st1 = await app.step_once(dt=0.1)
        assert st1.show_flow.phase == "live"
        assert mock_obs.current_scene == app.config.obs.scene_live

        # Replay 2 launches with SAME game_number (_comms_armed_for_game already set!) and OBS reconnecting while phase=pregame
        app.show_flow.set_phase("pregame")
        mock_obs.connected = False
        mock_obs.current_scene = app.config.obs.scene_pregame
        app._last_obs_reconnect_wall = 0.0
        live_frame_2 = live_frame_1.model_copy(update={"t_game_s": 0.2, "t_wall_ms": 3000})
        stub_ing.current_frame = live_frame_2

        st2 = await app.step_once(dt=0.1)
        assert mock_obs.connected is True
        assert st2.show_flow.phase == "live"
        assert mock_obs.current_scene == app.config.obs.scene_live

    asyncio.run(_run())


def test_camera_riot_directed_emergency_fallback(tmp_path: Path):
    """Verify 1-click Emergency Riot Directed Camera fallback and seamless restore to free_centroid."""
    async def _run():
        tmp_cfg = tmp_path / "riot_dir_cfg.json"
        save_match_config(load_match_config(), tmp_cfg)
        app = BroadcastServerApp(
            mode="sim",
            host="127.0.0.1",
            port=0,
            config_path=tmp_cfg,
            sim_file=SIM_MATCH_PATH,
            speed=1.0,
            enable_cv=False,
        )
        await app.execute_command(
            {"action": "sim_control", "payload": {"op": "seek_chapter", "chapter": "dragon_teamfight"}}
        )
        await app.step_once(dt=0.1)

        # 1. Switch to Riot Directed via camera_mode
        r1 = await app.execute_command({"action": "camera_mode", "payload": {"mode": "riot_directed"}})
        assert r1["ok"] is True
        assert r1["camera"]["mode"] == "riot_directed"

        # Remains in riot_directed across subsequent ticks
        st_mid = await app.step_once(dt=0.1)
        assert st_mid.camera.mode == "riot_directed"

        # 2. Switch back cleanly to free_centroid via camera_mode
        r2 = await app.execute_command({"action": "camera_mode", "payload": {"mode": "free_centroid"}})
        assert r2["ok"] is True
        assert r2["camera"]["mode"] == "free_centroid"
        assert r2["camera"]["enabled"] is True

        # 3. Direct 1-click camera_riot_directed action + restore via Auto-Cam ON
        r3 = await app.execute_command({"action": "camera_riot_directed", "payload": {}})
        assert r3["ok"] is True
        assert r3["camera"]["mode"] == "riot_directed"

        r4 = await app.execute_command({"action": "camera_control", "payload": {"enabled": True}})
        assert r4["ok"] is True
        assert r4["camera"]["mode"] == "free_centroid"
        assert r4["camera"]["enabled"] is True

    asyncio.run(_run())


def test_live_client_dragon_type_neutral_then_rift_then_elder():
    """Verify neutral 'Dragon' before Rift transform, exact element on transform, and 'Elder' after Soul."""
    models = BroadcastModels(worktree_root=WORKTREE_ROOT)
    poller = LiveClientPoller(models=models)
    cfg = load_match_config()

    roles = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
    plist = []
    for idx, role in enumerate(roles):
        plist.append(
            {
                "team": "ORDER",
                "position": role,
                "championName": "KSante",
                "riotId": f"Blue{idx}#DK",
                "riotIdGameName": f"Blue{idx}",
                "level": 9,
                "isDead": False,
                "scores": {"kills": 0, "deaths": 0, "assists": 0, "creepScore": 80, "wardScore": 10.0},
                "items": [],
                "summonerSpells": {
                    "summonerSpellOne": {"displayName": "Flash"},
                    "summonerSpellTwo": {"displayName": "Teleport"},
                },
            }
        )
        plist.append(
            {
                "team": "CHAOS",
                "position": role,
                "championName": "Jax",
                "riotId": f"Red{idx}#DK",
                "riotIdGameName": f"Red{idx}",
                "level": 9,
                "isDead": False,
                "scores": {"kills": 0, "deaths": 0, "assists": 0, "creepScore": 80, "wardScore": 10.0},
                "items": [],
                "summonerSpells": {
                    "summonerSpellOne": {"displayName": "Flash"},
                    "summonerSpellTwo": {"displayName": "Teleport"},
                },
            }
        )

    # 1. Early game with mapTerrain="Default" -> neutral "Dragon" (NOT false "Infernal")
    f1, _ = poller.build_frame(
        gamestats={"gameTime": 260.0, "mapTerrain": "Default"},
        playerlist=plist,
        raw_events=[],
        config=cfg,
    )
    assert f1.objectives.next_drake_type == "Dragon"

    # 2. After 1st drake killed while terrain is still Default -> still neutral "Dragon"
    f2, _ = poller.build_frame(
        gamestats={"gameTime": 340.0, "mapTerrain": "Default"},
        playerlist=plist,
        raw_events=[
            {"EventID": 1, "EventName": "DragonKill", "EventTime": 330.0, "DragonType": "Air", "KillerName": "Blue1#DK"}
        ],
        config=cfg,
    )
    assert f2.objectives.next_drake_type == "Dragon"

    # 3. After 2nd drake kills & Rift transforms to Ocean ("Water") -> exact "Ocean"
    f3, _ = poller.build_frame(
        gamestats={"gameTime": 680.0, "mapTerrain": "Water"},
        playerlist=plist,
        raw_events=[
            {"EventID": 2, "EventName": "DragonKill", "EventTime": 660.0, "DragonType": "Fire", "KillerName": "Blue1#DK"}
        ],
        config=cfg,
    )
    assert f3.objectives.next_drake_type == "Ocean"

    # 4. After 3rd & 4th drakes (Soul claimed) -> "Elder"
    f4, _ = poller.build_frame(
        gamestats={"gameTime": 1400.0, "mapTerrain": "Water"},
        playerlist=plist,
        raw_events=[
            {"EventID": 3, "EventName": "DragonKill", "EventTime": 1000.0, "DragonType": "Water", "KillerName": "Blue1#DK"},
            {"EventID": 4, "EventName": "DragonKill", "EventTime": 1350.0, "DragonType": "Water", "KillerName": "Blue1#DK"},
        ],
        config=cfg,
    )
    assert f4.objectives.next_drake_type == "Elder"
    assert f4.blue.soul_type == "Ocean"


def test_live_mode_hud_hiding_reverify_and_watchdog(tmp_path: Path):
    """Verify Riot HUD hiding runs on connect, re-applies at t>=3s (unlock_camera=False), and heals if flags flip back."""
    from broadcast.schema import PlayerFrame, TeamFrame, TelemetryFrame

    class _StubReplayAPI:
        def __init__(self) -> None:
            self.calls: List[Dict[str, Any]] = []
            self.render_state: Dict[str, Any] = {
                "interfaceScore": False,
                "interfaceScoreboard": False,
                "interfaceTarget": False,
                "interfaceReplay": False,
            }

        def configure_broadcast_hud(self, **kwargs: Any) -> Dict[str, Any]:
            self.calls.append(dict(kwargs))
            self.render_state = {
                "interfaceScore": False,
                "interfaceScoreboard": False,
                "interfaceTarget": False,
                "interfaceReplay": False,
            }
            return self.render_state

        def get_render(self) -> Dict[str, Any]:
            return dict(self.render_state)

        def get_camera_state(self) -> Dict[str, Any]:
            return {"selectionName": ""}

    class _StubIng:
        def __init__(self, frame: TelemetryFrame) -> None:
            self.frame = frame

        def step(self):
            return self.frame, [], None

    async def _run():
        cfg = load_match_config()
        tmp_cfg = tmp_path / "hud_watchdog_cfg.json"
        save_match_config(cfg, tmp_cfg)

        app = BroadcastServerApp(
            mode="live",
            host="127.0.0.1",
            port=0,
            config_path=tmp_cfg,
            enable_cv=False,
        )
        stub_api = _StubReplayAPI()
        app._replay_api = stub_api
        app._replay_sel_client = stub_api
        if app.camera_director is not None:
            app.camera_director.replay_api = None
            app.camera_director.stop()

        roles = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
        players = [
            PlayerFrame(
                slot=i,
                team="blue" if i < 5 else "red",
                role=roles[i % 5],  # type: ignore[arg-type]
                riot_id=f"P{i}#DK",
                display_name=f"P{i}",
                champion="Jax",
                champion_key="Jax",
                level=5,
            )
            for i in range(10)
        ]
        base_frame = TelemetryFrame(
            t_game_s=0.8,
            t_wall_ms=1000,
            game_phase="EARLY",
            blue=TeamFrame(side="blue", tag=cfg.blue_team.tag, name=cfg.blue_team.name),
            red=TeamFrame(side="red", tag=cfg.red_team.tag, name=cfg.red_team.name),
            players=players,
            source_health={"liveclient": True, "cv_sidebar": False, "cv_minimap": False, "ocr_gold": False, "draft": True},
        )
        ing = _StubIng(base_frame)
        app.ingestor = ing

        # 1. Initial connect at t=0.8s -> configure_broadcast_hud(unlock_camera=True)
        await app.step_once(dt=0.1)
        assert len(stub_api.calls) == 1
        assert stub_api.calls[0]["unlock_camera"] is True

        # 2. At t=3.5s -> post-init re-apply with unlock_camera=False (never disturbs camera!)
        ing.frame = base_frame.model_copy(update={"t_game_s": 3.5, "t_wall_ms": 4000})
        await app.step_once(dt=0.1)
        assert len(stub_api.calls) == 2
        assert stub_api.calls[1]["unlock_camera"] is False

        # 3. 8s watchdog check: clean render -> no extra POST; dirty interfaceTarget=True -> heals with unlock_camera=False
        app._last_hud_verify_wall = 0.0
        ing.frame = base_frame.model_copy(update={"t_game_s": 12.0, "t_wall_ms": 12000})
        await app.step_once(dt=0.1)
        assert len(stub_api.calls) == 2

        stub_api.render_state["interfaceScore"] = True
        stub_api.render_state["interfaceTarget"] = True
        app._last_hud_verify_wall = 0.0
        ing.frame = base_frame.model_copy(update={"t_game_s": 20.5, "t_wall_ms": 20500})
        await app.step_once(dt=0.1)
        assert len(stub_api.calls) == 3
        assert stub_api.calls[2]["unlock_camera"] is False

        # 4. Side frames (interfaceFrames=True) stay visible for live HP/Mana/Ult CV (must NOT trigger heal)
        stub_api.render_state["interfaceFrames"] = True
        app._last_hud_verify_wall = 0.0
        ing.frame = base_frame.model_copy(update={"t_game_s": 29.0, "t_wall_ms": 29000})
        await app.step_once(dt=0.1)
        assert len(stub_api.calls) == 3
        assert stub_api.calls[0].get("hide_side_frames", False) is False

    asyncio.run(_run())


def test_break_scene_route_timer_hold_and_selective_mic_mute_restore(tmp_path: Path):
    """Verify /break route, Scene_Break switch, selective mic mute/restore, 00:00 hold, password redaction & OBS JSON."""
    from broadcast.obs.mock_obs import MockOBSClient

    # 1. Validate OBS scene collection JSON has Scene_Break + Overlay_Break with ZERO cams/game capture
    obs_json_path = WORKTREE_ROOT / "obs" / "Shark_Gaming_Ligaen_OBS_Scenes.json"
    obs_data = json.loads(obs_json_path.read_text(encoding="utf-8"))
    scene_names = [s["name"] for s in obs_data["scene_order"]]
    assert "Scene_Break" in scene_names
    sources_by_name = {s["name"]: s for s in obs_data["sources"]}
    assert "Overlay_Break" in sources_by_name
    assert sources_by_name["Overlay_Break"]["settings"]["url"].endswith("/break")
    break_items = [it["name"] for it in sources_by_name["Scene_Break"]["settings"]["items"]]
    assert "Overlay_Break" in break_items
    assert all(
        bad not in break_items
        for bad in ("VDO_CoCaster_Cam", "League_Spectator_Capture", "Replay_Media")
    )

    async def _run():
        cfg = load_match_config()
        cfg.obs.enabled = False
        cfg.obs.password = "super_secret_should_never_persist"
        tmp_cfg = tmp_path / "break_cfg.json"
        save_match_config(cfg, tmp_cfg)

        app = BroadcastServerApp(
            mode="sim",
            host="127.0.0.1",
            port=0,
            config_path=tmp_cfg,
            sim_file=SIM_MATCH_PATH,
            speed=1.0,
            enable_cv=False,
        )
        mock_obs = MockOBSClient(config=app.config.obs)
        app.obs_client = mock_obs
        app.config.obs.password = "super_secret_should_never_persist"

        await app.start()
        base = f"http://127.0.0.1:{app.bound_port}"
        try:
            async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
                # 2. GET /break serves break.html
                r_brk = await client.get("/break")
                assert r_brk.status_code == 200
                assert "text/html" in r_brk.headers["content-type"]

                # 3. Enter Break -> OBS switches to Scene_Break & mutes ONLY active mic/discord inputs
                r_enter = await client.post(
                    "/api/command",
                    json={"action": "set_show_phase", "payload": {"phase": "break"}},
                )
                assert r_enter.status_code == 200 and r_enter.json()["ok"] is True
                sf_st = r_enter.json()["show_flow"]
                assert sf_st["phase"] == "break"
                assert sf_st["break_mics_muted"] is True
                assert sf_st["phase_remaining_s"] == pytest.approx(300.0, abs=1.0)
                assert mock_obs.current_scene == app.config.obs.scene_break

                mutes = {inp["inputName"]: inp["muted"] for inp in mock_obs.mock_inputs}
                assert mutes["Mic/Aux"] is True
                assert mutes["Discord_Comms"] is True
                assert mutes["CoCaster_PreMuted_Mic"] is True
                assert mutes["Break_BGM_Music"] is False
                assert mutes["Replay_Media"] is False

                # 4. Timer adjustments (+30s / -30s / hold cleanly at 00:00 without auto-jumping!)
                r_add = await client.post(
                    "/api/command",
                    json={"action": "adjust_timer", "payload": {"delta_s": 30}},
                )
                assert r_add.status_code == 200
                assert r_add.json()["show_flow"]["phase_remaining_s"] >= 325.0

                assert app.show_flow is not None
                # Tick well past 00:00 -> MUST stay on "break" at 0.0s!
                nxt = app.show_flow.tick(400.0)
                assert nxt is None
                assert app.show_flow.state.phase == "break"
                assert app.show_flow.state.phase_remaining_s == 0.0

                # 5. Leave Break -> restores ONLY the mics we muted (CoCaster_PreMuted_Mic stays muted!)
                r_leave = await client.post(
                    "/api/command",
                    json={"action": "set_show_phase", "payload": {"phase": "pregame"}},
                )
                assert r_leave.status_code == 200 and r_leave.json()["ok"] is True
                assert r_leave.json()["show_flow"]["phase"] == "pregame"
                assert r_leave.json()["show_flow"]["break_mics_muted"] is False
                assert mock_obs.current_scene == app.config.obs.scene_pregame

                mutes_after = {inp["inputName"]: inp["muted"] for inp in mock_obs.mock_inputs}
                assert mutes_after["Mic/Aux"] is False
                assert mutes_after["Discord_Comms"] is False
                assert mutes_after["CoCaster_PreMuted_Mic"] is True
                assert mutes_after["Break_BGM_Music"] is False

                # 6. Persisting config from Companion NEVER writes obs.password to disk!
                r_save = await client.post(
                    "/api/command",
                    json={"action": "update_config", "payload": {"game_number": 2, "persist": True}},
                )
                assert r_save.status_code == 200 and r_save.json().get("persisted") is True
                saved_raw = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                assert saved_raw["obs"]["password"] == ""
                assert app.config.obs.password == "super_secret_should_never_persist"
        finally:
            await app.stop()

    asyncio.run(_run())


def test_broadcast_music_engine_folders_routes_bo5_silver_scrapes_and_controls(tmp_path: Path):
    """Verify drop-in music/ scanning, /music & /music-files/ Range serving, phase buckets, Bo5 Game 5 Silver Scrapes, OBS Audio_Music & music_control."""
    # 1. Verify OBS scene collection wires Audio_Music ONLY to non-live/non-replay/non-montage scenes
    obs_json_path = WORKTREE_ROOT / "obs" / "Shark_Gaming_Ligaen_OBS_Scenes.json"
    obs_data = json.loads(obs_json_path.read_text(encoding="utf-8"))
    sources_by_name = {s["name"]: s for s in obs_data["sources"]}
    assert "Audio_Music" in sources_by_name
    am = sources_by_name["Audio_Music"]
    assert am["settings"]["url"].endswith("/music")
    assert am["settings"]["reroute_audio"] is True
    for s_with in ("Scene_PreGame", "Scene_Draft", "Scene_Loading", "Scene_PostGame", "Scene_Break"):
        names = [it["name"] for it in sources_by_name[s_with]["settings"]["items"]]
        assert "Audio_Music" in names, f"Audio_Music missing from {s_with}"
    for s_without in ("Scene_Live", "Scene_Replay", "Scene_Montage"):
        names = [it["name"] for it in sources_by_name[s_without]["settings"]["items"]]
        assert "Audio_Music" not in names, f"Audio_Music must NOT be in {s_without}"

    # 2. Verify all 4 tracked music/*/README.txt files exist
    for bucket in ("break", "draft", "postgame", "silver_scrapes"):
        assert (WORKTREE_ROOT / "music" / bucket / "README.txt").is_file()

    # 3. Create temp drop-in music directory under tmp_path
    fake_root = tmp_path / "music_root"
    for bucket, fname, payload_bytes in (
        ("break", "Sessions Vi 01.mp3", b"ID3BREAK_MP3_PAYLOAD_0123456789" * 4),
        ("draft", "Champ Select Theme.ogg", b"OggS_DRAFT_OGG_PAYLOAD_0123456789" * 4),
        ("postgame", "Victory Chill.wav", b"RIFF_POSTGAME_WAV_PAYLOAD_0123456789" * 4),
        ("silver_scrapes", "silver_scrapes.mp3", b"ID3SILVER_SCRAPES_HYPE_0123456789" * 4),
    ):
        bdir = fake_root / "music" / bucket
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / fname).write_bytes(payload_bytes)
        (bdir / "README.txt").write_text("ignored non-audio", encoding="utf-8")

    async def _run():
        cfg = load_match_config()
        cfg.obs.enabled = False
        cfg.series_format = "BO3"
        cfg.game_number = 1
        cfg.blue_team.series_score = 0
        cfg.red_team.series_score = 0
        tmp_cfg = tmp_path / "music_cfg.json"
        save_match_config(cfg, tmp_cfg)

        app = BroadcastServerApp(
            mode="sim",
            host="127.0.0.1",
            port=0,
            config_path=tmp_cfg,
            sim_file=SIM_MATCH_PATH,
            speed=1.0,
            enable_cv=False,
        )
        app.worktree_root = fake_root
        app._scan_music_folders(force=True)
        app._update_music_state(app._state)

        await app.start()
        base = f"http://127.0.0.1:{app.bound_port}"
        try:
            async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
                # GET /music serves music.html
                r_page = await client.get("/music")
                assert r_page.status_code == 200
                assert "text/html" in r_page.headers["content-type"]

                # Folder scan found all 4 buckets URL-encoded (ignoring README.txt)
                st0 = (await client.get("/api/state")).json()
                tracks = st0["music"]["tracks"]
                assert tracks["break"] == ["/music-files/break/Sessions%20Vi%2001.mp3"]
                assert tracks["draft"] == ["/music-files/draft/Champ%20Select%20Theme.ogg"]
                assert tracks["postgame"] == ["/music-files/postgame/Victory%20Chill.wav"]
                assert tracks["silver_scrapes"] == ["/music-files/silver_scrapes/silver_scrapes.mp3"]

                # GET /music-files/<bucket>/<file> serves full + 206 Partial Content & blocks traversal / non-audio
                r_mp3 = await client.get(tracks["break"][0])
                assert r_mp3.status_code == 200
                assert r_mp3.headers["content-type"] == "audio/mpeg"
                assert r_mp3.headers.get("accept-ranges") == "bytes"
                assert r_mp3.content.startswith(b"ID3BREAK_MP3")

                r_rng = await client.get(tracks["break"][0], headers={"Range": "bytes=0-15"})
                assert r_rng.status_code == 206
                assert len(r_rng.content) == 16
                assert r_rng.headers.get("content-range", "").startswith("bytes 0-15/")

                assert (await client.get("/music-files/break/README.txt")).status_code == 403
                assert (await client.get("/music-files/invalid/test.mp3")).status_code == 403
                assert (await client.get("/music-files/break/%2e%2e/secret.mp3")).status_code in (403, 404)

                # Phase -> Bucket transitions
                await client.post("/api/command", json={"action": "set_show_phase", "payload": {"phase": "pregame"}})
                st_pre = (await client.get("/api/state")).json()["music"]
                assert st_pre["active_bucket"] == "break" and st_pre["silver_scrapes_active"] is False

                await client.post("/api/command", json={"action": "set_show_phase", "payload": {"phase": "draft"}})
                st_dr = (await client.get("/api/state")).json()["music"]
                assert st_dr["active_bucket"] == "draft" and st_dr["silver_scrapes_active"] is False

                await client.post("/api/command", json={"action": "set_show_phase", "payload": {"phase": "live"}})
                st_lv = (await client.get("/api/state")).json()["music"]
                assert st_lv["active_bucket"] == "none" and st_lv["silver_scrapes_active"] is False

                # Automatic Bo5 2-2 Game 5 Silver Scrapes trigger!
                await client.post("/api/command", json={"action": "set_show_phase", "payload": {"phase": "break"}})
                await client.post(
                    "/api/command",
                    json={
                        "action": "update_config",
                        "payload": {"series_format": "BO5", "game_number": 5, "series_score": {"blue": 2, "red": 2}},
                    },
                )
                st_g5 = (await client.get("/api/state")).json()["music"]
                assert st_g5["silver_scrapes_active"] is True
                assert st_g5["active_bucket"] == "silver_scrapes"

                # Going live during Bo5 Game 5 still auto-fades out to "none"
                await client.post("/api/command", json={"action": "set_show_phase", "payload": {"phase": "live"}})
                st_g5_live = (await client.get("/api/state")).json()["music"]
                assert st_g5_live["active_bucket"] == "none"
                assert st_g5_live["silver_scrapes_active"] is False

                # music_control commands: volume, mute, skip, force_silver_scrapes, fallback_urls, report_track, rescan
                await client.post(
                    "/api/command",
                    json={"action": "update_config", "payload": {"series_format": "BO3", "game_number": 1, "series_score": {"blue": 0, "red": 0}}},
                )
                await client.post("/api/command", json={"action": "set_show_phase", "payload": {"phase": "break"}})
                r_mc = await client.post(
                    "/api/command",
                    json={
                        "action": "music_control",
                        "payload": {
                            "volume": 0.62,
                            "muted": True,
                            "skip": True,
                            "force_silver_scrapes": "toggle",
                            "fallback_urls": {"break": "https://example.com/sessions.mp3"},
                            "report_track": "Silver Scrapes (Live)",
                            "rescan": True,
                        },
                    },
                )
                assert r_mc.status_code == 200 and r_mc.json()["ok"] is True
                m_out = r_mc.json()["music"]
                assert m_out["volume"] == pytest.approx(0.62, abs=0.001)
                assert m_out["muted"] is True
                assert m_out["skip_seq"] == 1
                assert m_out["silver_scrapes_forced"] is True
                assert m_out["silver_scrapes_active"] is True
                assert m_out["active_bucket"] == "silver_scrapes"
                assert m_out["fallback_urls"]["break"] == "https://example.com/sessions.mp3"
                assert m_out["current_track"] == "Silver Scrapes (Live)"
        finally:
            await app.stop()

    asyncio.run(_run())
