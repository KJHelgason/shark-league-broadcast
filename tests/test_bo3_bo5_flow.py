"""Comprehensive Bo3 & Bo5 End-to-End Integration Suite for Shark_Broadcast.

Covers:
1. Drafter.lol Bo3/Bo5 URL/slug parsing, auto-advance past finished games,
   roleConfirmation swaps, MonkeyKing->Wukong display normalization,
   Fearless burned pool accumulation, and Blue/Red side-swap detection.
2. LiveClientPoller DragonKill (all dragon types + Elder), HordeKill (Voidgrubs),
   HeraldKill, BaronKill with Riot ID #TAG & Assisters fallback, plus automatic
   and explicit Game 1 -> Game 2 multi-game state reset (gold, towers, events,
   and TeamfightDetector).
3. Real live post-game stats snapshot (zero fabricated damage/WPA, full 0m->end
   gold history, zero stray MAJESTICS/WHK/MAJ team names, ORDER/CHAOS mapping).
4. Post-game montage HTTP clip serving (/api/clips/<file> 200/206/403) and
   ffmpeg-free sequential MP4 clip playlist fallback.
5. Automated OBS camera positioning & sizing across Scene_PreGame, Scene_Draft,
   and unified Scene_PostGame (debrief/breakdown/awaiting_next_draft) for 0/1/2
   cameras + pregame spotlight hide + /api/obs/inputs discovery.
6. Full Bo5 Game 1 -> Game 5 progression, accurate game_number increments,
   Fearless accumulation, and automatic 2-2 Game 5 Silver Scrapes trigger.
7. Read-only League game.cfg handling in tools/setup_caster.py.
"""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from typing import Any, Dict, List

import httpx

from broadcast.config.match_config import CAMERA_CUTOUT_LAYOUTS, load_match_config, save_match_config
from broadcast.director.show_flow import ShowFlowController
from broadcast.director.teamfight import FightEvent, TeamfightDetector
from broadcast.ingest.draft_connectors import CHAMP_DISPLAY_OVERRIDES, DrafterLolConnector, DraftWaterfall
from broadcast.ingest.live_client import LiveClientPoller
from broadcast.models.adapters import BroadcastModels
from broadcast.obs.mock_obs import MockOBSClient
from broadcast.schema import (
    BroadcastState,
    GameEvent,
    HighlightMoment,
    MatchConfig,
    PlayerFrame,
    TeamFrame,
    TeamIdentity,
    TelemetryFrame,
)
from broadcast.server.app import BroadcastServerApp
from tools.setup_caster import ensure_enable_replay_api

REPO_ROOT = Path(__file__).resolve().parents[1]
SIM_MATCH_PATH = REPO_ROOT / "broadcast" / "sim" / "whisky_danish_match.jsonl"


def _make_clean_config(tmp_path: Path, *, series_format: str = "BO3") -> Path:
    cfg = MatchConfig(
        tournament="Shark Gaming-Ligaen",
        division="2. Division",
        series_format=series_format,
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
    path = tmp_path / "clean_match_config.json"
    save_match_config(cfg, path)
    return path


def _make_riot_allgamedata(
    *,
    t_game_s: float,
    blue_champs: List[str],
    red_champs: List[str],
    blue_cs: int = 120,
    red_cs: int = 115,
    blue_items: List[Dict[str, Any]] | None = None,
    red_items: List[Dict[str, Any]] | None = None,
    events: List[Dict[str, Any]] | None = None,
    map_terrain: str = "Default",
    swapped_sides: bool = False,
) -> Dict[str, Any]:
    blue_names = ["Marc1305#EUW", "De Lasson#DK1", "Magneficents#EUW", "Underhylermanden#EUW", "Enimicus#EUW"]
    red_names = ["Baunadós#EUW", "Icelandic Hero#IS1", "SigginnV2#IS1", "Meoki#EUW", "CatManiac#EUW"]
    if swapped_sides:
        blue_names, red_names = red_names, blue_names

    roles = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
    players: List[Dict[str, Any]] = []
    for i in range(5):
        bn = blue_names[i]
        players.append(
            {
                "summonerName": bn,
                "riotId": bn,
                "riotIdGameName": bn.split("#")[0],
                "championName": blue_champs[i],
                "team": "ORDER",
                "position": roles[i],
                "level": max(1, min(18, int(t_game_s / 95) + 1)),
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 1 if i == 2 else 0, "deaths": 0, "assists": 1, "creepScore": blue_cs, "wardScore": 12.0},
                "items": list(blue_items or [{"itemID": 3078, "price": 3333, "count": 1}]),
                "summonerSpells": {
                    "summonerSpellOne": {"displayName": "Flash"},
                    "summonerSpellTwo": {"displayName": "Smite" if i == 1 else "Teleport"},
                },
                "runes": {"keystone": {"displayName": "Conqueror"}},
            }
        )
    for i in range(5):
        rn = red_names[i]
        players.append(
            {
                "summonerName": rn,
                "riotId": rn,
                "riotIdGameName": rn.split("#")[0],
                "championName": red_champs[i],
                "team": "CHAOS",
                "position": roles[i],
                "level": max(1, min(18, int(t_game_s / 95) + 1)),
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 1 if i == 3 else 0, "deaths": 1 if i == 0 else 0, "assists": 1, "creepScore": red_cs, "wardScore": 14.0},
                "items": list(red_items or [{"itemID": 3031, "price": 3400, "count": 1}]),
                "summonerSpells": {
                    "summonerSpellOne": {"displayName": "Flash"},
                    "summonerSpellTwo": {"displayName": "Smite" if i == 1 else "Ignite"},
                },
                "runes": {"keystone": {"displayName": "Lethal Tempo"}},
            }
        )
    return {
        "allPlayers": players,
        "events": {"Events": list(events or [])},
        "gameData": {"gameTime": t_game_s, "mapTerrain": map_terrain},
    }


# ---------------------------------------------------------------------------
# 1. Drafter.lol Bo3 / Bo5 Slug, Auto-Advance, Fearless & Side-Swap Detection
# ---------------------------------------------------------------------------


def test_drafter_lol_bo3_bo5_slug_auto_advance_fearless_and_side_swap(tmp_path: Path):
    conn = DrafterLolConnector()

    # Bare slug, scheme-less URL, trailing slash, explicit ?game= query
    assert conn._parse_drafter_lol_url("u-jcPjza") == ("u-jcPjza", None)
    assert conn._parse_drafter_lol_url("u-jcPjza?game=2") == ("u-jcPjza", 2)
    assert conn._parse_drafter_lol_url("drafter.lol/draft/u-jcPjza/") == ("u-jcPjza", None)
    assert conn._parse_drafter_lol_url("https://www.drafter.lol/draft/u-jcPjza?game=1") == ("u-jcPjza", 1)

    # MonkeyKing -> Wukong display normalization
    assert CHAMP_DISPLAY_OVERRIDES.get("MonkeyKing") == "Wukong"

    # Simulate a 5-game Bo5 room where Game 1 is DONE and Game 2 is LIVE (side-swapped!)
    conn.series_slug = "u-bo5test"
    conn.series_team1_name = "AaB CDEFG"
    conn.series_team2_name = "Whisky"
    conn.series_games = [
        {"draftId": "G1_ID", "blueName": "AaB CDEFG", "redName": "Whisky", "done": True, "picks": ["KSante", "Viego", "Azir", "Kaisa", "Nautilus", "Jax", "Vi", "Orianna", "Jinx", "Rell"]},
        {"draftId": "G2_ID", "blueName": "Whisky", "redName": "AaB CDEFG", "done": False, "picks": []},
        {"draftId": "G3_ID", "blueName": "AaB CDEFG", "redName": "Whisky", "done": False, "picks": []},
        {"draftId": "G4_ID", "blueName": "Whisky", "redName": "AaB CDEFG", "done": False, "picks": []},
        {"draftId": "G5_ID", "blueName": "AaB CDEFG", "redName": "Whisky", "done": False, "picks": []},
    ]
    conn.total_games = 5

    # Advance to Game 2 explicitly -> clears previous game cache and requests Game 2
    conn.advance_to_game(2)
    assert conn.requested_game == 2
    assert conn.active_draft_id is None

    # Simulate discovery selecting Game 2 (side-swapped: Whisky on Blue, AaB on Red)
    conn.active_draft_id = "G2_ID"
    conn.active_game_index = 2
    conn.detected_blue_name = "Whisky"
    conn.detected_red_name = "AaB CDEFG"

    cfg = load_match_config(_make_clean_config(tmp_path, series_format="BO5"))
    # Config currently has AaB on Blue and Whisky on Red -> Drafter.lol Game 2 has Whisky on Blue -> side swap detected!
    assert conn.detect_side_swap(cfg) is True

    # Parse authentic socket.drafter.lol/guest payload with MonkeyKing + roleConfirmation reveal
    sock_payload = {
        "blueName": "Whisky",
        "redName": "AaB CDEFG",
        "step": "end",
        "done": True,
        "currentTime": 0,
        "draft": {
            "ban": {
                "blue": ["Rumble", "Skarner", "Aurora", "Yone", "Poppy"],
                "red": ["Ahri", "Corki", "Kalista", "Braum", "Nocturne"],
            },
            "pick": {
                "blue": ["MonkeyKing", "Ornn", "Orianna", "Jinx", "Rell"],
                "red": ["KSante", "Viego", "Azir", "Kaisa", "Nautilus"],
            },
        },
        "roleConfirmation": {
            "phase": "revealed",
            "assignments": {
                "blue": {"top": "Ornn", "jungle": "MonkeyKing", "mid": "Orianna", "bot": "Jinx", "sup": "Rell"},
                "red": {"top": "KSante", "jungle": "Viego", "mid": "Azir", "bot": "Kaisa", "sup": "Nautilus"},
            },
        },
        "fearlessBurned": ["KSante", "Viego", "Azir", "Kaisa", "Nautilus", "Jax", "Vi", "Orianna", "Jinx", "Rell"],
    }
    draft = conn._parse_drafter_lol_socket_state(sock_payload, cfg, BroadcastModels())
    assert draft is not None
    assert draft.roles_confirmed is True
    # MonkeyKing normalized to Wukong and role-swapped into JUNGLE while Ornn is TOP!
    blue_by_role = {s.role: s.champion for s in draft.picks_blue}
    assert blue_by_role.get("TOP") == "Ornn"
    assert blue_by_role.get("JUNGLE") == "Wukong"
    assert "MonkeyKing" not in [s.champion for s in draft.picks_blue]
    assert len(draft.fearless_burned) >= 10

    st = conn.status()
    assert st["series_slug"] == "u-bo5test"
    assert st["active_game_index"] == 2
    assert st["total_games"] == 5
    assert st["blue_name"] == "Whisky"
    assert st["red_name"] == "AaB CDEFG"

    # Advance through Games 3, 4, 5
    for g in (3, 4, 5):
        conn.advance_to_game(g)
        assert conn.requested_game == g


# ---------------------------------------------------------------------------
# 2. Riot :2999 Dragons / Grubs / Herald / Baron + Multi-Game G1 -> G2 Reset
# ---------------------------------------------------------------------------


def test_live_client_dragons_grubs_herald_baron_riot_id_and_multi_game_reset(tmp_path: Path):
    cfg = load_match_config(_make_clean_config(tmp_path, series_format="BO3"))
    poller = LiveClientPoller()

    g1_events = [
        {"EventID": 0, "EventName": "GameStart", "EventTime": 0.0},
        {"EventID": 1, "EventName": "HordeKill", "EventTime": 370.0, "KillerName": "De Lasson#DK1", "Assisters": ["Marc1305#EUW"]},
        {"EventID": 2, "EventName": "HordeKill", "EventTime": 373.0, "KillerName": "UnknownNeutral", "Assisters": ["De Lasson"]},
        {"EventID": 3, "EventName": "HordeKill", "EventTime": 376.0, "KillerName": "de lasson", "Assisters": []},
        {"EventID": 4, "EventName": "DragonKill", "EventTime": 420.0, "DragonType": "Water", "KillerName": "Icelandic Hero#IS1", "Assisters": ["Meoki#EUW"]},
        {"EventID": 5, "EventName": "DragonKill", "EventTime": 740.0, "DragonType": "Fire", "KillerName": "Baunadós#EUW", "Assisters": []},
        {"EventID": 6, "EventName": "HeraldKill", "EventTime": 910.0, "KillerName": "Icelandic Hero", "Assisters": []},
        {"EventID": 7, "EventName": "DragonKill", "EventTime": 1060.0, "DragonType": "Hextech", "KillerName": "Meoki", "Assisters": []},
        {"EventID": 8, "EventName": "DragonKill", "EventTime": 1380.0, "DragonType": "Hextech", "KillerName": "SigginnV2#IS1", "Assisters": []},
        {"EventID": 9, "EventName": "BaronKill", "EventTime": 1520.0, "KillerName": "Icelandic Hero#IS1", "Assisters": ["Baunadós#EUW"]},
        {"EventID": 10, "EventName": "DragonKill", "EventTime": 1750.0, "DragonType": "Elder", "KillerName": "Icelandic Hero#IS1", "Assisters": []},
        {"EventID": 11, "EventName": "TurretKilled", "EventTime": 1800.0, "TurretKilled": "Turret_T1_L_03_A", "KillerName": "Baunadós#EUW", "Assisters": []},
    ]
    g1_payload = _make_riot_allgamedata(
        t_game_s=1820.0,
        blue_champs=["KSante", "Viego", "Azir", "Kaisa", "Nautilus"],
        red_champs=["Jax", "Vi", "Orianna", "Jinx", "Rell"],
        blue_cs=260,
        red_cs=290,
        blue_items=[{"itemID": 3078, "price": 3333, "count": 1}, {"itemID": 3053, "price": 3200, "count": 1}, {"itemID": 3026, "price": 3200, "count": 1}],
        red_items=[{"itemID": 3031, "price": 3400, "count": 1}, {"itemID": 3085, "price": 2650, "count": 1}, {"itemID": 3036, "price": 3000, "count": 1}],
        events=g1_events,
        map_terrain="Hextech",
    )
    f1, ev1 = poller.build_frame(
        gamestats=g1_payload["gameData"],
        playerlist=g1_payload["allPlayers"],
        raw_events=g1_payload["events"]["Events"],
        config=cfg,
    )
    assert f1.blue.grubs == 3, f"Expected 3 Blue Voidgrubs, got {f1.blue.grubs}"
    assert f1.red.drakes == ["Ocean", "Infernal", "Hextech", "Hextech"]
    assert f1.red.elders == 1
    assert f1.red.heralds == 1
    assert f1.red.barons == 1
    assert f1.red.towers == 1
    assert f1.blue.gold > 45000
    assert f1.red.gold > 45000

    # Game 2 starts automatically (t_game_s rewinds to 310s, EventID restarts at 0, side-swapped & new champions!)
    g2_events = [
        {"EventID": 0, "EventName": "GameStart", "EventTime": 0.0},
        {"EventID": 1, "EventName": "HordeKill", "EventTime": 305.0, "KillerName": "Icelandic Hero#IS1", "Assisters": []},
        {"EventID": 2, "EventName": "DragonKill", "EventTime": 308.0, "DragonType": "Earth", "KillerName": "De Lasson#DK1", "Assisters": []},
    ]
    g2_payload = _make_riot_allgamedata(
        t_game_s=310.0,
        blue_champs=["Renekton", "Sejuani", "Ahri", "Xayah", "Rakan"],
        red_champs=["Gnar", "LeeSin", "Syndra", "Lucian", "Milio"],
        blue_cs=38,
        red_cs=40,
        blue_items=[{"itemID": 1055, "price": 450, "count": 1}],
        red_items=[{"itemID": 1055, "price": 450, "count": 1}],
        events=g2_events,
        map_terrain="Default",
        swapped_sides=True,  # Whisky now on Blue, AaB on Red!
    )
    prev_seq = poller.last_auto_reset_seq
    f2, ev2 = poller.build_frame(
        gamestats=g2_payload["gameData"],
        playerlist=g2_payload["allPlayers"],
        raw_events=g2_payload["events"]["Events"],
        config=cfg,
    )
    assert poller.last_auto_reset_seq > prev_seq, "Expected automatic Game 2 reset on clock rewind + roster change"
    assert f2.blue.gold < 20000, f"Game 1 gold floor leaked into Game 2: {f2.blue.gold}"
    assert f2.red.gold < 20000, f"Game 1 gold floor leaked into Game 2: {f2.red.gold}"
    assert f2.blue.towers == 0 and f2.red.towers == 0
    assert f2.blue.barons == 0 and f2.red.barons == 0
    # EventID 1 & 2 processed cleanly despite Game 1 having reached EventID 11!
    assert f2.blue.grubs == 1  # Icelandic Hero is now Blue after side swap!
    assert f2.red.drakes == ["Mountain"]  # De Lasson is now Red after side swap!

    # TeamfightDetector auto-resets cleanly on Game 2 clock rewind
    det = TeamfightDetector()
    out1 = det.update(f1, ev1)
    assert out1 is not None
    out2 = det.update(f2, ev2)
    assert det.state == "IDLE"


# ---------------------------------------------------------------------------
# 3 & 4. Real Live Post-Game Stats (Zero Fabrication) + Montage /api/clips
# ---------------------------------------------------------------------------


def test_live_postgame_real_stats_zero_fabrication_and_montage_http_clips(tmp_path: Path):
    async def _run():
        cfg_path = _make_clean_config(tmp_path, series_format="BO3")
        app = BroadcastServerApp(
            mode="live",
            host="127.0.0.1",
            port=0,
            config_path=cfg_path,
            enable_cv=False,
            tick_hz=10.0,
        )
        # Isolate unit test from any real League replay running locally on :2999
        app.ingestor = None
        # Keep archive & montage inside tmp_path
        archive_dir = tmp_path / "clips"
        archive_dir.mkdir(parents=True, exist_ok=True)
        app.config.obs.highlight_archive_dir = str(archive_dir)
        app.replay_controller.highlight_archive_dir = archive_dir
        if app.montage_builder is not None:
            app.montage_builder.runtime_root = tmp_path / "montage"
            app.montage_builder.ffmpeg_path = None  # Force ffmpeg-free sequential playlist path

        # Write two real dummy MP4 clips (>2KB)
        clip1 = archive_dir / "ace_001.mp4"
        clip2 = archive_dir / "baron_002.mp4"
        clip1.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"A" * 4096)
        clip2.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"B" * 4096)

        await app.start()
        base = f"http://127.0.0.1:{app.bound_port}"
        try:
            # Build a realistic 30-minute live frame snapshot + full 0m..30m gold history
            players: List[PlayerFrame] = []
            blue_specs = [
                ("Marc1305", "KSante", "TOP", 2, 1, 5, 240, 12800),
                ("De Lasson", "Wukong", "JUNGLE", 4, 2, 7, 185, 11900),
                ("Magneficents", "Azir", "MIDDLE", 6, 1, 4, 295, 14600),
                ("Underhylermanden", "Kaisa", "BOTTOM", 5, 2, 6, 280, 14100),
                ("Enimicus", "Nautilus", "UTILITY", 0, 3, 12, 34, 8200),
            ]
            red_specs = [
                ("Baunadós", "Jax", "TOP", 3, 3, 2, 235, 12100),
                ("Icelandic Hero", "Vi", "JUNGLE", 1, 4, 5, 165, 10200),
                ("SigginnV2", "Orianna", "MIDDLE", 2, 3, 4, 260, 11800),
                ("Meoki", "Jinx", "BOTTOM", 3, 3, 3, 270, 12500),
                ("CatManiac", "Rell", "UTILITY", 0, 4, 6, 30, 7600),
            ]
            for idx, (name, champ, role, k, d, a, cs, g) in enumerate(blue_specs):
                players.append(
                    PlayerFrame(
                        slot=idx,
                        riot_id=f"{name}#EUW",
                        display_name=name,
                        champion=champ,
                        champion_key=champ,
                        team="blue",
                        role=role,
                        level=15,
                        kills=k,
                        deaths=d,
                        assists=a,
                        cs=cs,
                        gold_est=g,
                        items=[3078, 3053],
                    )
                )
            for idx, (name, champ, role, k, d, a, cs, g) in enumerate(red_specs, start=5):
                players.append(
                    PlayerFrame(
                        slot=idx,
                        riot_id=f"{name}#EUW",
                        display_name=name,
                        champion=champ,
                        champion_key=champ,
                        team="red",
                        role=role,
                        level=14,
                        kills=k,
                        deaths=d,
                        assists=a,
                        cs=cs,
                        gold_est=g,
                        items=[3031, 3085],
                    )
                )

            live_frame = TelemetryFrame(
                t_game_s=1820.0,
                source_health={"liveclient": True},
                blue=TeamFrame(side="blue", tag="AaB", name="AaB CDEFG", kills=17, gold=61600, towers=9, drakes=["Infernal", "Ocean"], grubs=3, barons=1),
                red=TeamFrame(side="red", tag="WHSK", name="Whisky", kills=9, gold=54200, towers=3, drakes=["Mountain"], grubs=0, barons=0),
                players=players,
            )
            app._state.frame = live_frame
            app._last_valid_live_frame = live_frame
            app._full_gold_history = [{"t": float(m * 60), "diff": float(m * 240)} for m in range(31)]
            app._full_wp_history = [{"t": float(m * 60), "p_blue": round(0.50 + m * 0.012, 4)} for m in range(31)]
            app._state.gold_history = list(app._full_gold_history)
            app._state.wp_history = list(app._full_wp_history)

            # Verify ORDER/CHAOS -> AaB/WHSK normalization helper used on live highlight labels
            assert app._normalize_riot_team_text("ACE · ORDER") == "ACE · AaB"
            assert app._normalize_riot_team_text("ACE · CHAOS") == "ACE · WHSK"

            app.show_flow.record_fight_event(
                FightEvent(
                    kind="SOLO_HIGHLIGHT",
                    fight_id="ace_1",
                    t_start_s=1694.0,
                    t_end_s=1706.0,
                    peak_intensity=0.95,
                    highlight_score=0.95,
                    kills_blue=0,
                    kills_red=5,
                    multikill_or_ace=True,
                    reason=app._normalize_riot_team_text("ACE · CHAOS"),
                ),
                video_clip_path=str(clip1.resolve()),
            )
            app.show_flow._upsert_highlight(
                HighlightMoment(
                    moment_id="m2",
                    kind="baron",
                    t_start_s=1515.0,
                    t_end_s=1525.0,
                    title="BARON SECURED · AaB",
                    subtitle="Baron fight",
                    highlight_score=0.85,
                )
            )
            app.show_flow.attach_video_clip("m2", str(clip2.resolve()))

            async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
                # Trigger game end -> live postgame snapshot
                r_end = await client.post("/api/command", json={"action": "trigger_game_end", "payload": {"winner_side": "blue"}})
                assert r_end.status_code == 200 and r_end.json()["ok"] is True

                # Wait briefly for async montage task to populate montage_clips
                for _ in range(30):
                    st = (await client.get("/api/state")).json()
                    if (st.get("show_flow") or {}).get("montage_clips"):
                        break
                    await asyncio.sleep(0.1)

                st = (await client.get("/api/state")).json()
                pg = st["postgame"]
                assert pg["stats_source"] == "live"
                # Zero fabricated damage in live mode!
                for row in pg["players"]:
                    assert row["damage_dealt"] == 0
                    assert row["damage_estimated"] is False
                # MonkeyKing normalized to Wukong in player list
                champs = {row["champ"] for row in pg["players"]}
                assert "Wukong" in champs or "MonkeyKing" not in champs
                # Full 0m -> 30m gold timeline preserved (not truncated to last 10 min!)
                gt = pg["gold_history"]
                assert gt and gt[0]["t"] <= 60.0 and gt[-1]["t"] >= 1800.0
                # Zero stray Majestics / WHK / MAJ strings in entire state payload!
                state_upper = str(st).upper()
                assert "MAJESTICS" not in state_upper
                assert "'MAJ'" not in state_upper and '"MAJ"' not in state_upper
                assert "'WHK'" not in state_upper and '"WHK"' not in state_upper

                # Sequential HTTP montage_clips URLs (no raw Windows C:\ paths!)
                mclips = st["show_flow"]["montage_clips"]
                assert len(mclips) >= 2
                for mc in mclips:
                    assert mc["url"].startswith("/api/clips/"), f"Expected HTTP /api/clips/ URL, got {mc['url']}"
                    assert "ORDER" not in mc["title"].upper() and "CHAOS" not in mc["title"].upper()

                # Verify GET /api/clips/<file> 200 OK, 206 Partial Content, and 403/404 traversal guard
                r_200 = await client.get(mclips[0]["url"])
                assert r_200.status_code == 200
                assert "video/mp4" in r_200.headers["content-type"]
                assert r_200.headers.get("accept-ranges") == "bytes"

                r_206 = await client.get(mclips[0]["url"], headers={"Range": "bytes=0-511"})
                assert r_206.status_code == 206
                assert len(r_206.content) == 512

                r_bad = await client.get("/api/clips/%2e%2e/%2e%2e/schema.py")
                assert r_bad.status_code in (403, 404)
        finally:
            await app.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Automated OBS Camera Layout Across All Scenes & 0 / 1 / 2 Cams
# ---------------------------------------------------------------------------


def test_automated_obs_camera_layout_all_scenes_and_0_1_2_cams(tmp_path: Path):
    async def _run():
        cfg_path = _make_clean_config(tmp_path, series_format="BO3")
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
                # 1. GET /api/obs/inputs discovers webcam + exposes CAMERA_CUTOUT_LAYOUTS
                r_inp = await client.get("/api/obs/inputs")
                assert r_inp.status_code == 200
                inp_json = r_inp.json()
                assert inp_json["ok"] is True
                assert "layouts" in inp_json
                assert {"pregame", "draft", "postgame_debrief", "postgame_breakdown", "awaiting_next_draft"}.issubset(set(inp_json["layouts"].keys()))

                # 2. Align 2 cameras in Scene_PostGame across debrief & breakdown -> IDENTICAL transforms!
                obs: MockOBSClient = app.obs_client  # type: ignore[assignment]

                def _item(scene: str, source: str) -> Dict[str, Any]:
                    for it in obs._scene_items.get(scene, []):
                        if it.get("sourceName") == source:
                            return it
                    raise KeyError(f"{source} not found in {scene}")

                await obs.align_cameras_for_layout(
                    camera_count=2,
                    caster1_source="Caster1_Webcam",
                    caster2_source="VDO_CoCaster_Cam",
                    active_phase="postgame_debrief",
                    show_cams_in_breakdown=True,
                )
                c1_debrief = dict(_item("Scene_PostGame", "Caster1_Webcam")["transform"])
                c2_debrief = dict(_item("Scene_PostGame", "VDO_CoCaster_Cam")["transform"])
                assert c1_debrief["positionX"] == 1412
                assert c1_debrief["positionY"] == 224
                assert c1_debrief["boundsWidth"] == 480
                assert c1_debrief["boundsHeight"] == 270
                assert c1_debrief["boundsType"] == "OBS_BOUNDS_SCALE_OUTER"
                assert c2_debrief["positionX"] == 1412
                assert c2_debrief["positionY"] == 514

                await obs.align_cameras_for_layout(
                    camera_count=2,
                    caster1_source="Caster1_Webcam",
                    caster2_source="VDO_CoCaster_Cam",
                    active_phase="postgame_breakdown",
                    show_cams_in_breakdown=True,
                )
                assert _item("Scene_PostGame", "Caster1_Webcam")["transform"] == c1_debrief
                assert _item("Scene_PostGame", "VDO_CoCaster_Cam")["transform"] == c2_debrief

                # 3. 1-cam centers vertically in Scene_PostGame (1412, 340, 480x270) and disables Caster 2
                await obs.align_cameras_for_layout(
                    camera_count=1,
                    caster1_source="Caster1_Webcam",
                    caster2_source="VDO_CoCaster_Cam",
                    active_phase="postgame_debrief",
                )
                assert _item("Scene_PostGame", "Caster1_Webcam")["transform"]["positionY"] == 340
                assert _item("Scene_PostGame", "Caster1_Webcam")["enabled"] is True
                assert _item("Scene_PostGame", "VDO_CoCaster_Cam")["enabled"] is False

                # 4. Pre-Game spotlight != "desk" hides BOTH cameras cleanly!
                await obs.align_cameras_for_layout(
                    camera_count=2,
                    caster1_source="Caster1_Webcam",
                    caster2_source="VDO_CoCaster_Cam",
                    active_phase="pregame",
                    pregame_spotlight="blue_roster",
                )
                assert _item("Scene_PreGame", "Caster1_Webcam")["enabled"] is False
                assert _item("Scene_PreGame", "VDO_CoCaster_Cam")["enabled"] is False

                # 5. 0-cam disables cameras across all scenes
                await obs.align_cameras_for_layout(
                    camera_count=0,
                    caster1_source="Caster1_Webcam",
                    caster2_source="VDO_CoCaster_Cam",
                    active_phase="draft",
                )
                assert _item("Scene_Draft", "Caster1_Webcam")["enabled"] is False
                assert _item("Scene_Draft", "VDO_CoCaster_Cam")["enabled"] is False

                # 6. Companion commands auto_align_obs_cameras & start_replay_buffer
                r_align = await client.post("/api/command", json={"action": "auto_align_obs_cameras", "payload": {"caster1_obs_source": "Caster1_Webcam"}})
                assert r_align.status_code == 200 and r_align.json()["ok"] is True

                r_buf = await client.post("/api/command", json={"action": "start_replay_buffer", "payload": {}})
                assert r_buf.status_code == 200 and r_buf.json()["ok"] is True
        finally:
            await app.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. Full Bo5 Game 1 -> Game 5 Progression & Automatic 2-2 Silver Scrapes
# ---------------------------------------------------------------------------


def test_full_bo5_g1_to_g5_show_flow_and_silver_scrapes(tmp_path: Path):
    async def _run():
        cfg_path = _make_clean_config(tmp_path, series_format="BO5")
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
                winners = ["blue", "red", "blue", "red"]  # 1-0, 1-1, 2-1, 2-2 -> Game 5!
                for idx, winner in enumerate(winners, start=1):
                    st_before = (await client.get("/api/state")).json()
                    assert st_before["config"]["game_number"] == idx, f"Expected Game {idx}, got {st_before['config']['game_number']}"

                    r_seek = await client.post("/api/command", json={"action": "sim_control", "payload": {"op": "seek_chapter", "chapter": "early_lull"}})
                    assert r_seek.status_code == 200
                    await asyncio.sleep(0.15)

                    r_end = await client.post("/api/command", json={"action": "trigger_game_end", "payload": {"winner_side": winner}})
                    assert r_end.status_code == 200 and r_end.json()["ok"] is True

                    r_next = await client.post("/api/command", json={"action": "start_next_draft", "payload": {}})
                    assert r_next.status_code == 200 and r_next.json()["ok"] is True

                # Now entering Game 5 at 2-2 in a BO5!
                st_g5 = (await client.get("/api/state")).json()
                assert st_g5["config"]["game_number"] == 5
                assert st_g5["config"]["blue_team"]["series_score"] == 2
                assert st_g5["config"]["red_team"]["series_score"] == 2
                assert len(st_g5["config"]["fearless_burned"]) >= 10
                assert st_g5["music"]["silver_scrapes_active"] is True
                assert st_g5["music"]["active_bucket"] == "silver_scrapes"
        finally:
            await app.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Read-Only League game.cfg Handling in tools/setup_caster.py
# ---------------------------------------------------------------------------


def test_setup_caster_handles_readonly_game_cfg(tmp_path: Path):
    cfg_file = tmp_path / "game.cfg"
    cfg_file.write_text("[General]\nWindowMode=2\n[HUD]\nMinimapScaleSpectator=0.5000\n", encoding="utf-8")
    os.chmod(cfg_file, stat.S_IREAD)
    try:
        res = ensure_enable_replay_api(cfg_file)
        assert isinstance(res, str) and "UPDATED" in res.upper()
        text = cfg_file.read_text(encoding="utf-8")
        assert "EnableReplayApi=1" in text
        assert "MinimapScaleSpectator=1.0000" in text
    finally:
        try:
            os.chmod(cfg_file, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 8. Dual-Side Team Dropdown Presets, Substitute Sub-In & Swap Sides
# ---------------------------------------------------------------------------


def test_team_dropdowns_substitute_sub_in_and_swap_sides(tmp_path: Path):
    """Verify load_team_preset populates subs, sub_player subs in official/custom stand-ins, swap_sides preserves subs, and reset_roster restores starters."""

    async def _run():
        cfg_path = _make_clean_config(tmp_path, series_format="BO3")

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
        try:
            base = f"http://127.0.0.1:{app.bound_port}"
            async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
                # 1. Load AaB on Blue and Whisky on Red -> official substitutes populated
                r_b = await client.post("/api/command", json={"action": "load_team_preset", "payload": {"side": "blue", "tag": "AaB", "persist": False}})
                r_r = await client.post("/api/command", json={"action": "load_team_preset", "payload": {"side": "red", "tag": "WHSK", "persist": False}})
                assert r_b.status_code == 200 and r_r.status_code == 200
                st0 = (await client.get("/api/state")).json()
                assert st0["config"]["blue_team"]["tag"] == "AaB"
                assert "louguyd" in st0["config"]["blue_team"]["substitutes"]
                assert st0["config"]["red_team"]["tag"] == "WHSK"

                # 2. Sub in official AaB sub "louguyd" at TOP (slot 0) and emergency stand-in on Whisky MID (slot 2)
                r_sub1 = await client.post("/api/command", json={"action": "sub_player", "payload": {"side": "blue", "role_idx": 0, "player_name": "louguyd", "persist": False}})
                r_sub2 = await client.post("/api/command", json={"action": "sub_player", "payload": {"side": "red", "role_idx": 2, "player_name": "EmergencyMid", "persist": False}})
                assert r_sub1.status_code == 200 and r_sub2.status_code == 200
                st1 = (await client.get("/api/state")).json()
                assert st1["config"]["blue_team"]["roster"][0] == "louguyd"
                assert st1["config"]["blue_team"]["active_subs"].get("0") == "Marc1305"
                assert st1["draft"]["picks_blue"][0]["player_name"] == "louguyd"
                assert st1["config"]["red_team"]["roster"][2] == "EmergencyMid"
                assert st1["config"]["red_team"]["active_subs"].get("2") == "SigginnV2"
                assert "EmergencyMid" in st1["config"]["red_team"]["substitutes"]
                assert st1["config"]["featured_player_red"] == "EmergencyMid"

                # 3. Swap sides preserves BOTH active substitutes cleanly
                r_swap = await client.post("/api/command", json={"action": "swap_sides", "payload": {"persist": False}})
                assert r_swap.status_code == 200
                st2 = (await client.get("/api/state")).json()
                assert st2["config"]["blue_team"]["tag"] == "WHSK"
                assert st2["config"]["blue_team"]["roster"][2] == "EmergencyMid"
                assert st2["config"]["blue_team"]["active_subs"].get("2") == "SigginnV2"
                assert st2["config"]["red_team"]["tag"] == "AaB"
                assert st2["config"]["red_team"]["roster"][0] == "louguyd"
                assert st2["config"]["red_team"]["active_subs"].get("0") == "Marc1305"

                # 4. Reset Red roster restores AaB's default 5 starters and clears active_subs
                r_rst = await client.post("/api/command", json={"action": "reset_roster", "payload": {"side": "red", "persist": False}})
                assert r_rst.status_code == 200
                st3 = (await client.get("/api/state")).json()
                assert st3["config"]["red_team"]["roster"][0] == "Marc1305"
                assert st3["config"]["red_team"]["active_subs"] == {}
        finally:
            await app.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 9. Zero-Git ZIP Auto-Updater Preservation & Safety
# ---------------------------------------------------------------------------


def test_auto_updater_zip_preserves_caster_local_files(tmp_path: Path):
    """Verify ZIP auto-update updates code while preserving obs_local.json, music/, .venv/, and local match config."""
    import io
    import zipfile

    from tools.auto_updater import VERSION_FILE, apply_zip_bytes

    # Existing caster installation
    (tmp_path / "broadcast" / "ui").mkdir(parents=True)
    (tmp_path / "broadcast" / "config").mkdir(parents=True)
    (tmp_path / "music" / "break").mkdir(parents=True)
    (tmp_path / ".venv" / "Scripts").mkdir(parents=True)
    (tmp_path / "obs").mkdir(parents=True)

    (tmp_path / "obs_local.json").write_text('{"password":"secret-obs-pw"}\n', encoding="utf-8")
    (tmp_path / "music" / "break" / "track.mp3").write_bytes(b"MP3_USER_TRACK")
    (tmp_path / ".venv" / "Scripts" / "python.exe").write_bytes(b"FAKE_VENV_PY")
    (tmp_path / "broadcast" / "config" / "whisky_danish_league.json").write_text('{"custom":true}\n', encoding="utf-8")
    (tmp_path / "broadcast" / "ui" / "draft.css").write_text("old css\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("pydantic>=2.7\n", encoding="utf-8")
    (tmp_path / "obs" / "Shark_Gaming_Ligaen_OBS_Scenes.json").write_text('{"v":1}\n', encoding="utf-8")

    # Build a simulated GitHub branch ZIP archive
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("shark-league-broadcast-main/broadcast/ui/draft.css", "new css transparent\n")
        zf.writestr("shark-league-broadcast-main/obs_local.json", '{"password":"WIPED"}\n')
        zf.writestr("shark-league-broadcast-main/music/break/track.mp3", b"WIPED_MP3")
        zf.writestr("shark-league-broadcast-main/.venv/Scripts/python.exe", b"WIPED_VENV")
        zf.writestr("shark-league-broadcast-main/broadcast/config/whisky_danish_league.json", '{"custom":false}\n')
        zf.writestr("shark-league-broadcast-main/requirements.txt", "pydantic>=2.7\nwebsockets>=14.0\n")
        zf.writestr("shark-league-broadcast-main/obs/Shark_Gaming_Ligaen_OBS_Scenes.json", '{"v":2}\n')
        zf.writestr("shark-league-broadcast-main/../../evil_escape.txt", "nope")

    res = apply_zip_bytes(tmp_path, buf.getvalue(), "abc1234567890")
    assert res["updated"] is True
    assert res["requirements_changed"] is True
    assert res["obs_scenes_changed"] is True
    assert (tmp_path / VERSION_FILE).read_text(encoding="utf-8").strip() == "abc1234567890"

    # Code updated cleanly
    assert (tmp_path / "broadcast" / "ui" / "draft.css").read_text(encoding="utf-8") == "new css transparent\n"
    # Caster-local files 100% preserved!
    assert (tmp_path / "obs_local.json").read_text(encoding="utf-8") == '{"password":"secret-obs-pw"}\n'
    assert (tmp_path / "music" / "break" / "track.mp3").read_bytes() == b"MP3_USER_TRACK"
    assert (tmp_path / ".venv" / "Scripts" / "python.exe").read_bytes() == b"FAKE_VENV_PY"
    assert (tmp_path / "broadcast" / "config" / "whisky_danish_league.json").read_text(encoding="utf-8") == '{"custom":true}\n'
    assert not (tmp_path.parent / "evil_escape.txt").exists()


def test_obs_scene_auto_install_and_live_websocket_sync(tmp_path: Path):
    """Verify 1_SETUP auto-installs OBS Scene Collection without overwriting, and live WS sync creates missing scenes/sources."""
    from broadcast.obs.client import OBSWebSocketClient
    from broadcast.schema import OBSConfig
    from tools.setup_caster import install_obs_scene_collection

    tpl_path = Path(__file__).resolve().parents[1] / "obs" / "Shark_Gaming_Ligaen_OBS_Scenes.json"
    fake_obs_dir = tmp_path / "obs_scenes"
    fake_obs_dir.mkdir()

    # 1. Fresh install copies into OBS scenes folder
    msg1 = install_obs_scene_collection(tpl_path, obs_scenes_dir=fake_obs_dir)
    assert msg1.startswith("INSTALLED")
    installed_file = fake_obs_dir / "Shark_GamingLigaen_Broadcast.json"
    assert installed_file.is_file()

    # 2. Second run never overwrites existing caster collection
    installed_file.write_text('{"name":"Shark Gaming-Ligaen Broadcast","custom_webcam":true}\n', encoding="utf-8")
    msg2 = install_obs_scene_collection(tpl_path, obs_scenes_dir=fake_obs_dir)
    assert msg2.startswith("ALREADY_INSTALLED")
    assert '"custom_webcam":true' in installed_file.read_text(encoding="utf-8")

    # 3. Live WebSocket sync creates missing Scene_Break + Overlay_Break + Audio_Music & keeps custom sources untouched
    async def _run():
        cli = OBSWebSocketClient(OBSConfig())
        cli._connected = True
        scenes = ["Scene_Live", "Scene_PreGame", "Scene_Replay"]
        inputs = [
            {"inputName": "My_Personal_Webcam", "inputKind": "dshow_input"},
            {"inputName": "Overlay_Live", "inputKind": "browser_source"},
            {"inputName": "League_Spectator_Capture", "inputKind": "game_capture"},
        ]
        scene_items: Dict[str, List[Dict[str, Any]]] = {
            "Scene_Live": [
                {"sourceName": "League_Spectator_Capture", "sceneItemId": 1},
                {"sourceName": "Overlay_Live", "sceneItemId": 2},
            ],
            "Scene_PreGame": [{"sourceName": "My_Personal_Webcam", "sceneItemId": 3}],
            "Scene_Replay": [{"sourceName": "League_Spectator_Capture", "sceneItemId": 4}],
        }
        next_id = [10]
        transforms: List[Dict[str, Any]] = []

        async def _fake_request(req_type: str, req_data=None, *, timeout: float = 4.0):
            d = req_data or {}
            if req_type == "GetSceneList":
                return {"scenes": [{"sceneName": s} for s in scenes]}
            if req_type == "CreateScene":
                scenes.append(d["sceneName"])
                scene_items.setdefault(d["sceneName"], [])
                return {}
            if req_type == "GetInputList":
                return {"inputs": list(inputs)}
            if req_type == "GetSceneItemList":
                return {"sceneItems": list(scene_items.get(d["sceneName"], []))}
            if req_type == "CreateInput":
                next_id[0] += 1
                inputs.append({"inputName": d["inputName"], "inputKind": d["inputKind"]})
                scene_items.setdefault(d["sceneName"], []).append(
                    {"sourceName": d["inputName"], "sceneItemId": next_id[0]}
                )
                return {"sceneItemId": next_id[0]}
            if req_type == "CreateSceneItem":
                next_id[0] += 1
                scene_items.setdefault(d["sceneName"], []).append(
                    {"sourceName": d["sourceName"], "sceneItemId": next_id[0]}
                )
                return {"sceneItemId": next_id[0]}
            if req_type == "SetSceneItemTransform":
                transforms.append(d)
                return {}
            return {}

        cli.request = _fake_request  # type: ignore[method-assign]
        res = await cli.sync_scenes_from_template(tpl_path, server_port=8795)
        assert res["ok"] is True
        assert "Scene_Break" in res["created_scenes"]
        assert "Overlay_Break" in res["created_inputs"]
        assert "Audio_Music" in res["created_inputs"]
        # Personal webcam stays intact
        assert any(it["sourceName"] == "My_Personal_Webcam" for it in scene_items["Scene_PreGame"])
        # Scene_Replay PiP transform set to exact 1460, 16 (436x245)
        assert any(
            t["sceneName"] == "Scene_Replay"
            and t["sceneItemId"] == 4
            and t["sceneItemTransform"]["positionX"] == 1460.0
            and t["sceneItemTransform"]["boundsWidth"] == 436.0
            for t in transforms
        )

    asyncio.run(_run())
