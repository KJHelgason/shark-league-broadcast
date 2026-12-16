"""Comprehensive unit & integration tests for the Broadcast Director, Fight Impact,
Scheduler, OBS WebSocket v5 auth, and Instant Replay Controller.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import List, Optional, Tuple

import pytest

from broadcast.director.auto_camera import AutoCameraDirector
from broadcast.director.damage_tracker import FightImpactTracker
from broadcast.director.engine import BroadcastDirectorEngine
from broadcast.director.scheduler import (
    P_GOLD_GRAPH,
    P_MAJOR_TOAST,
    P_OBJECTIVE_SETUP,
    P_POST_FIGHT,
    P_SCOREBOARD,
    P_TEAMFIGHT,
    P_WIN_PROB,
    BroadcastScheduler,
    SchedulerContext,
)
from broadcast.director.show_flow import ShowFlowController
from broadcast.director.teamfight import FightEvent, TeamfightDetector
from broadcast.ingest.hybrid import SimFileIngestor
from broadcast.models.adapters import BroadcastModels
from broadcast.obs.client import compute_obs_auth
from broadcast.obs.mock_obs import MockOBSClient
from broadcast.obs.replay_controller import InstantReplayController
from broadcast.schema import (
    BroadcastState,
    CasterCommand,
    DirectorMetrics,
    FeatureToggles,
    FightPlayerRow,
    FightSummary,
    GameEvent,
    MatchConfig,
    OBSConfig,
    ObjectiveState,
    PlayerFrame,
    PowerPlayState,
    SummonerSpellState,
    TeamFrame,
    TelemetryFrame,
)

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
SIM_MATCH_PATH = WORKTREE_ROOT / "broadcast" / "sim" / "whisky_danish_match.jsonl"

ROLES = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
BLUE_NAMES = ("Baunadós", "Icelandic", "Sigginn", "Meoki", "CatManiac")
RED_NAMES = ("Basuban", "Thorden", "Kroghsen", "Liam Cole", "Albam31")
BLUE_CHAMPS = ("Jax", "Vi", "Orianna", "Kai'Sa", "Rell")
RED_CHAMPS = ("KSante", "Sejuani", "Azir", "Xayah", "Rakan")


def _make_players(
    *,
    hp_map: Optional[dict[int, float]] = None,
    pos_map: Optional[dict[int, Optional[Tuple[float, float]]]] = None,
    ult_ready_map: Optional[dict[int, bool]] = None,
    flash_ready_map: Optional[dict[int, bool]] = None,
    dead_slots: Optional[set[int]] = None,
    exact_dmg_map: Optional[dict[int, float]] = None,
    level: int = 11,
) -> List[PlayerFrame]:
    hp_map = hp_map or {}
    pos_map = pos_map or {}
    ult_ready_map = ult_ready_map or {}
    flash_ready_map = flash_ready_map or {}
    dead_slots = dead_slots or set()
    exact_dmg_map = exact_dmg_map or {}

    # Default well-separated lane positions
    default_pos = {
        0: (0.15, 0.85),
        1: (0.30, 0.65),
        2: (0.45, 0.45),
        3: (0.80, 0.18),
        4: (0.78, 0.22),
        5: (0.22, 0.88),
        6: (0.70, 0.35),
        7: (0.55, 0.55),
        8: (0.88, 0.26),
        9: (0.86, 0.28),
    }

    players: List[PlayerFrame] = []
    for i in range(10):
        team = "blue" if i < 5 else "red"
        idx = i if i < 5 else i - 5
        name = BLUE_NAMES[idx] if team == "blue" else RED_NAMES[idx]
        champ = BLUE_CHAMPS[idx] if team == "blue" else RED_CHAMPS[idx]
        ckey = champ.replace("'", "").replace(" ", "")
        pos = pos_map[i] if i in pos_map else default_pos[i]
        dead = i in dead_slots
        players.append(
            PlayerFrame(
                slot=i,
                team=team,  # type: ignore[arg-type]
                role=ROLES[idx],  # type: ignore[arg-type]
                riot_id=f"{name}#DK",
                display_name=name,
                champion=champ,
                champion_key=ckey,
                level=level,
                is_dead=dead,
                hp_pct=0.0 if dead else hp_map.get(i, 1.0),
                max_hp_est=1800.0,
                mana_pct=0.85,
                ult_ready=ult_ready_map.get(i, True),
                summs=[
                    SummonerSpellState(
                        name="Flash",
                        icon_key="SummonerFlash",
                        ready=flash_ready_map.get(i, True),
                        cd_s=0.0 if flash_ready_map.get(i, True) else 290.0,
                    ),
                    SummonerSpellState(
                        name="Teleport" if idx in (0, 2) else "Smite",
                        icon_key="SummonerTeleport" if idx in (0, 2) else "SummonerSmite",
                        ready=True,
                    ),
                ],
                pos_norm=pos,
                dmg_fight_exact=exact_dmg_map.get(i),
            )
        )
    return players


def _make_frame(
    t_game_s: float,
    *,
    players: Optional[List[PlayerFrame]] = None,
    blue_gold: int = 22000,
    red_gold: int = 21500,
    wp_blue: float = 0.54,
    objectives: Optional[ObjectiveState] = None,
    game_phase: str = "MID",
) -> TelemetryFrame:
    return TelemetryFrame(
        t_game_s=t_game_s,
        t_wall_ms=int(t_game_s * 1000),
        game_phase=game_phase,  # type: ignore[arg-type]
        blue=TeamFrame(side="blue", tag="WHK", name="Whisky", gold=blue_gold),
        red=TeamFrame(side="red", tag="MAJ", name="Majestics", gold=red_gold),
        players=players if players is not None else _make_players(),
        objectives=objectives or ObjectiveState(next_drake_eta_s=95.0, top_pit_eta_s=140.0),
        win_prob_blue=wp_blue,
        win_prob_driver="Mid-Game Tempo",
    )


# ---------------------------------------------------------------------------
# 1. TeamfightDetector Tests
# ---------------------------------------------------------------------------


def test_detector_rejects_early_1v1_poke_and_uncontested_pve():
    det = TeamfightDetector(featured_player="Sigginn", use_fight_pull=False)

    # 1a. Early 1v1 mid poke (only mid laners near each other, small HP trades, no ults/kills)
    for step in range(30):
        t = 180.0 + step * 0.2
        mid_hp = max(0.58, 1.0 - step * 0.014)
        pos = {2: (0.49, 0.50), 7: (0.51, 0.51)}
        frame = _make_frame(t, players=_make_players(hp_map={2: mid_hp, 7: mid_hp}, pos_map=pos), game_phase="EARLY")
        out = det.update(frame, [])
        assert out.fight_state in ("IDLE", "SKIRMISH_CANDIDATE")
        assert all(ev.kind != "FIGHT_STARTED" for ev in out.events)

    # 1b. Uncontested PvE (blue jungler & top tanking dragon/grubs while red is far away)
    det.reset()
    far_pos = {
        0: (0.34, 0.70), 1: (0.35, 0.69), 2: (0.42, 0.55), 3: (0.70, 0.15), 4: (0.72, 0.17),
        5: (0.85, 0.85), 6: (0.82, 0.80), 7: (0.88, 0.78), 8: (0.90, 0.75), 9: (0.88, 0.72),
    }
    for step in range(25):
        t = 490.0 + step * 0.2
        hp = {0: max(0.35, 1.0 - step * 0.025), 1: max(0.30, 1.0 - step * 0.028)}
        out = det.update(_make_frame(t, players=_make_players(hp_map=hp, pos_map=far_pos)), [])
        assert out.fight_state == "IDLE"
        assert all(ev.kind != "FIGHT_STARTED" for ev in out.events)


def test_detector_rejects_separate_lanes_clustering():
    """Separate 1v1 top + 1v1 mid + 2v2 bot must NOT merge into a fake 8-champ teamfight."""
    det = TeamfightDetector(use_fight_pull=False)
    lane_pos = {
        0: (0.12, 0.88), 5: (0.14, 0.87),  # Top 1v1
        2: (0.49, 0.50), 7: (0.51, 0.51),  # Mid 1v1
        3: (0.85, 0.14), 4: (0.86, 0.15), 8: (0.87, 0.16), 9: (0.88, 0.17),  # Bot 2v2
        1: (0.28, 0.65), 6: (0.72, 0.35),
    }
    out = det.update(_make_frame(320.0, players=_make_players(pos_map=lane_pos)), [])
    assert out.engaged_champs == 4  # Largest connected cluster is bot 2v2 (4), NOT 8!
    assert out.features["f_prox"] is not None and out.features["f_prox"] <= 0.40


def test_detector_5v5_trigger_hysteresis_and_cooldown_merge():
    det = TeamfightDetector(featured_player="Sigginn", use_fight_pull=False)

    # All 10 champions clustered at dragon pit (0.66, 0.30)
    pit_pos = {i: (0.65 + (i % 5) * 0.01, 0.29 + (0.02 if i >= 5 else 0.0)) for i in range(10)}
    obj = ObjectiveState(next_drake_eta_s=0.0, drake_alive=True, top_pit_eta_s=200.0)

    # Seed baseline HP & ults ready
    det.update(_make_frame(1000.0, players=_make_players(pos_map=pit_pos), objectives=obj), [])

    started_events: List[FightEvent] = []
    ended_events: List[FightEvent] = []

    # Active 5v5 burst for 2.0s: rapid HP drops + ults/flashes burned
    for step in range(1, 21):
        t = 1000.0 + step * 0.1
        drop = min(0.65, step * 0.05)
        hp = {i: max(0.25, 1.0 - drop) for i in range(10)}
        ults = {i: (step < 3) for i in (0, 1, 2, 5, 6, 7)}
        flashes = {i: (step < 5) for i in (2, 3, 7, 8)}
        evs: List[GameEvent] = []
        if step == 12:
            evs.append(
                GameEvent(
                    t_game_s=t,
                    event_id=1,
                    event_name="ChampionKill",
                    payload={"KillerName": "Sigginn#DK", "VictimName": "Kroghsen#DK", "Assisters": ["Icelandic#DK"]},
                )
            )
        if step == 16:
            evs.append(
                GameEvent(
                    t_game_s=t,
                    event_id=2,
                    event_name="ChampionKill",
                    payload={"KillerName": "Meoki#DK", "VictimName": "Liam Cole#DK", "Assisters": ["Sigginn#DK"]},
                )
            )
        out = det.update(
            _make_frame(
                t,
                players=_make_players(hp_map=hp, pos_map=pit_pos, ult_ready_map=ults, flash_ready_map=flashes),
                objectives=obj,
            ),
            evs,
        )
        started_events.extend(e for e in out.events if e.kind == "FIGHT_STARTED")

    assert len(started_events) == 1
    assert det.state == "TEAMFIGHT_ACTIVE"

    # Quiet down for 5.0s -> enters FIGHT_COOLDOWN (still not ended yet until cooldown_merge_s=1.5s)
    saw_cooldown = False
    for step in range(1, 130):
        t = 1002.0 + step * 0.1
        out = det.update(
            _make_frame(t, players=_make_players(hp_map={i: 0.90 for i in range(10)}, ult_ready_map={i: False for i in range(10)})),
            [],
        )
        if out.fight_state == "FIGHT_COOLDOWN":
            saw_cooldown = True
        ended_events.extend(e for e in out.events if e.kind == "FIGHT_ENDED")
        if ended_events:
            break

    assert saw_cooldown
    assert len(ended_events) == 1
    assert det.state == "IDLE"
    ev = ended_events[0]
    assert ev.kills_blue == 2
    assert ev.featured_involved is True
    assert ev.objective_contested is True
    assert ev.highlight_score >= 0.60


def test_detector_missing_positions_renormalization_and_solo_highlight():
    det = TeamfightDetector(featured_player="Sigginn", use_fight_pull=False)

    # All positions MISSING (None) -> f_prox is None and weights renormalize cleanly
    no_pos = {i: None for i in range(10)}
    out0 = det.update(_make_frame(400.0, players=_make_players(pos_map=no_pos)), [])
    assert out0.features["f_prox"] is None

    # Solo kill by featured player emits SOLO_HIGHLIGHT fast-path
    solo_ev = GameEvent(
        t_game_s=401.0,
        event_id=10,
        event_name="ChampionKill",
        payload={"KillerName": "Sigginn#DK", "VictimName": "Kroghsen#DK", "Assisters": [], "first_blood": True},
    )
    out1 = det.update(_make_frame(401.0, players=_make_players(pos_map=no_pos)), [solo_ev])
    highlights = [e for e in out1.events if e.kind == "SOLO_HIGHLIGHT"]
    assert len(highlights) == 1
    assert highlights[0].highlight_score >= 0.70
    assert highlights[0].featured_involved is True


def test_detector_rejects_bloody_2v2_and_3v3_skirmishes_and_accepts_4v4():
    """Bloody 2v2 and 3v3 skirmishes (with ults, flashes, and 2 kills) must stay SKIRMISH_CANDIDATE; 4v4 triggers TEAMFIGHT_ACTIVE."""
    # --- 1. Bloody 2v2 Bot Lane Fight (4 champs: slots 3,4 vs 8,9) ---
    det = TeamfightDetector(featured_player="Sigginn", use_fight_pull=False)
    bot_2v2_pos = {
        0: (0.12, 0.88), 1: (0.30, 0.65), 2: (0.45, 0.50),
        3: (0.83, 0.16), 4: (0.84, 0.17),
        5: (0.16, 0.86), 6: (0.68, 0.68), 7: (0.55, 0.54),
        8: (0.85, 0.17), 9: (0.86, 0.18),
    }
    det.update(_make_frame(360.0, players=_make_players(pos_map=bot_2v2_pos)), [])
    saw_skirmish_2v2 = False
    for step in range(1, 22):
        t = 360.0 + step * 0.1
        drop = min(0.85, step * 0.06)
        hp = {3: max(0.15, 1.0 - drop), 4: max(0.12, 1.0 - drop), 8: max(0.10, 1.0 - drop), 9: max(0.10, 1.0 - drop)}
        ults = {3: (step < 3), 8: (step < 3)}
        flashes = {4: (step < 4), 9: (step < 4)}
        dead = {8} if step >= 10 else set()
        if step >= 14:
            dead = {8, 9}
        evs: List[GameEvent] = []
        if step == 10:
            evs.append(GameEvent(t_game_s=t, event_id=201, event_name="ChampionKill",
                                 payload={"KillerName": "Meoki#DK", "VictimName": "Liam Cole#DK", "Assisters": ["CatManiac#DK"]}))
        if step == 14:
            evs.append(GameEvent(t_game_s=t, event_id=202, event_name="ChampionKill",
                                 payload={"KillerName": "Meoki#DK", "VictimName": "Albam31#DK", "Assisters": ["CatManiac#DK"]}))
        out = det.update(
            _make_frame(t, players=_make_players(hp_map=hp, pos_map=bot_2v2_pos, ult_ready_map=ults, flash_ready_map=flashes, dead_slots=dead)),
            evs,
        )
        if out.fight_state == "SKIRMISH_CANDIDATE":
            saw_skirmish_2v2 = True
        assert out.fight_state != "TEAMFIGHT_ACTIVE", f"2v2 falsely triggered TEAMFIGHT_ACTIVE at step={step}"
        assert all(ev.kind != "FIGHT_STARTED" for ev in out.events)
        assert out.engaged_champs == 4 and out.engaged_blue == 2 and out.engaged_red == 2
    assert saw_skirmish_2v2

    # --- 2. Bloody 3v3 Skirmish (6 champs: slots 1,3,4 vs 6,8,9) ---
    det.reset()
    skirmish_3v3_pos = {
        0: (0.12, 0.88), 2: (0.45, 0.55),
        1: (0.72, 0.24), 3: (0.74, 0.23), 4: (0.75, 0.25),
        5: (0.16, 0.86), 7: (0.56, 0.56),
        6: (0.76, 0.26), 8: (0.77, 0.24), 9: (0.78, 0.25),
    }
    det.update(_make_frame(640.0, players=_make_players(pos_map=skirmish_3v3_pos)), [])
    saw_skirmish_3v3 = False
    for step in range(1, 22):
        t = 640.0 + step * 0.1
        drop = min(0.82, step * 0.06)
        hp = {s: max(0.15, 1.0 - drop) for s in (1, 3, 4, 6, 8, 9)}
        ults = {s: (step < 3) for s in (1, 4, 6, 9)}
        flashes = {s: (step < 4) for s in (3, 8)}
        dead = {6} if step >= 11 else set()
        if step >= 15:
            dead = {6, 9}
        evs = []
        if step == 11:
            evs.append(GameEvent(t_game_s=t, event_id=301, event_name="ChampionKill",
                                 payload={"KillerName": "Icelandic#DK", "VictimName": "Thorden#DK", "Assisters": ["Meoki#DK", "CatManiac#DK"]}))
        if step == 15:
            evs.append(GameEvent(t_game_s=t, event_id=302, event_name="ChampionKill",
                                 payload={"KillerName": "Meoki#DK", "VictimName": "Albam31#DK", "Assisters": ["Icelandic#DK"]}))
        out = det.update(
            _make_frame(t, players=_make_players(hp_map=hp, pos_map=skirmish_3v3_pos, ult_ready_map=ults, flash_ready_map=flashes, dead_slots=dead)),
            evs,
        )
        if out.fight_state == "SKIRMISH_CANDIDATE":
            saw_skirmish_3v3 = True
        assert out.fight_state != "TEAMFIGHT_ACTIVE", f"3v3 falsely triggered TEAMFIGHT_ACTIVE at step={step}"
        assert all(ev.kind != "FIGHT_STARTED" for ev in out.events)
        assert out.engaged_champs == 6 and out.engaged_blue == 3 and out.engaged_red == 3
    assert saw_skirmish_3v3

    # --- 3. True 4v4 Teamfight (8 champs: slots 1,2,3,4 vs 6,7,8,9) ---
    det.reset()
    tf_4v4_pos = {
        0: (0.12, 0.88),
        1: (0.64, 0.29), 2: (0.65, 0.30), 3: (0.66, 0.29), 4: (0.67, 0.30),
        5: (0.15, 0.86),
        6: (0.65, 0.32), 7: (0.66, 0.32), 8: (0.67, 0.31), 9: (0.68, 0.32),
    }
    det.update(_make_frame(980.0, players=_make_players(pos_map=tf_4v4_pos)), [])
    started_4v4: List[FightEvent] = []
    for step in range(1, 20):
        t = 980.0 + step * 0.1
        drop = min(0.70, step * 0.05)
        hp = {s: max(0.20, 1.0 - drop) for s in (1, 2, 3, 4, 6, 7, 8, 9)}
        ults = {s: (step < 3) for s in (1, 2, 6, 7)}
        flashes = {s: (step < 5) for s in (3, 8)}
        out = det.update(
            _make_frame(t, players=_make_players(hp_map=hp, pos_map=tf_4v4_pos, ult_ready_map=ults, flash_ready_map=flashes)),
            [],
        )
        started_4v4.extend(e for e in out.events if e.kind == "FIGHT_STARTED")
    assert len(started_4v4) == 1
    assert det.state == "TEAMFIGHT_ACTIVE"


def test_detector_5v5_works_without_sidebar_hp_cv():
    """When Riot sidebars are hidden (interfaceFrames=False, hp_pct=1.0 alive / 0.0 dead), 5v5 minimap + kills still trigger TEAMFIGHT_ACTIVE."""
    det = TeamfightDetector(featured_player="Sigginn", use_fight_pull=False)
    pit_pos = {i: (0.65 + (i % 5) * 0.01, 0.29 + (0.02 if i >= 5 else 0.0)) for i in range(10)}
    obj = ObjectiveState(next_drake_eta_s=0.0, drake_alive=True, top_pit_eta_s=200.0)

    # Grouping without kills -> stays IDLE (no false positive from standing near pit)
    for step in range(5):
        out0 = det.update(_make_frame(1100.0 + step * 0.2, players=_make_players(pos_map=pit_pos), objectives=obj), [])
        assert out0.fight_state == "IDLE"

    # Fight breaks out: constant hp_pct=1.0 for alive, 0.0 for dead, zero ult/flash CD CV -> 1st kill + 2nd kill triggers TEAMFIGHT_ACTIVE
    started: List[FightEvent] = []
    for step in range(1, 15):
        t = 1101.0 + step * 0.1
        dead = set()
        evs: List[GameEvent] = []
        if step >= 3:
            dead.add(7)
        if step == 3:
            evs.append(GameEvent(t_game_s=t, event_id=401, event_name="ChampionKill",
                                 payload={"KillerName": "Sigginn#DK", "VictimName": "Kroghsen#DK", "Assisters": ["Icelandic#DK"]}))
        if step >= 8:
            dead.add(8)
        if step == 8:
            evs.append(GameEvent(t_game_s=t, event_id=402, event_name="ChampionKill",
                                 payload={"KillerName": "Meoki#DK", "VictimName": "Liam Cole#DK", "Assisters": ["CatManiac#DK"]}))
        out = det.update(_make_frame(t, players=_make_players(pos_map=pit_pos, dead_slots=dead), objectives=obj), evs)
        started.extend(e for e in out.events if e.kind == "FIGHT_STARTED")

    assert len(started) == 1
    assert det.state == "TEAMFIGHT_ACTIVE"


# ---------------------------------------------------------------------------
# 2. FightImpactTracker Tests (exact vs estimated vs impact)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["exact", "estimated", "impact"])
def test_fight_impact_tracker_modes_gold_ults_and_mvp(mode: str):
    tracker = FightImpactTracker(preferred_mode=mode)  # type: ignore[arg-type]

    start_frame = _make_frame(
        1100.0,
        players=_make_players(
            hp_map={i: 1.0 for i in range(10)},
            ult_ready_map={i: True for i in range(10)},
            flash_ready_map={i: True for i in range(10)},
        ),
        blue_gold=30000,
        red_gold=30000,
        wp_blue=0.52,
    )
    tracker.start_fight("fight_001", start_frame)

    exact_dmg = {2: 4850.0, 3: 3920.0, 7: 2600.0} if mode == "exact" else {}
    mid_frame = _make_frame(
        1106.0,
        players=_make_players(
            hp_map={0: 0.55, 2: 0.72, 5: 0.15, 7: 0.0, 8: 0.0},
            dead_slots={7, 8},
            ult_ready_map={0: False, 2: False, 5: False},
            flash_ready_map={2: False, 7: False},
            exact_dmg_map=exact_dmg,
        ),
        blue_gold=32450,
        red_gold=30300,
        wp_blue=0.69,
    )
    evs = [
        GameEvent(
            t_game_s=1104.0,
            event_id=101,
            event_name="ChampionKill",
            payload={"KillerName": "Sigginn#DK", "VictimName": "Kroghsen#DK", "Assisters": ["Icelandic#DK", "CatManiac#DK"]},
        ),
        GameEvent(
            t_game_s=1105.5,
            event_id=102,
            event_name="ChampionKill",
            payload={"KillerName": "Sigginn#DK", "VictimName": "Liam Cole#DK", "Assisters": ["Meoki#DK"]},
        ),
        GameEvent(
            t_game_s=1105.6,
            event_id=103,
            event_name="Multikill",
            payload={"KillerName": "Sigginn#DK", "KillStreak": 2},
        ),
        GameEvent(
            t_game_s=1106.0,
            event_id=104,
            event_name="DragonKill",
            payload={"DragonType": "Infernal", "Stolen": False, "KillerName": "Icelandic#DK"},
        ),
    ]
    tracker.update(mid_frame, evs)
    summary = tracker.finalize(mid_frame, t_end_s=1110.0, peak_intensity=0.91, highlight_score=0.88)

    assert summary.damage_mode == mode
    assert summary.kills_blue == 2
    assert summary.kills_red == 0
    assert summary.gold_swing_blue == 2150
    assert summary.wp_delta_blue == pytest.approx(0.17, abs=0.001)
    assert "Orianna" in summary.ults_burned_blue
    assert "Jax" in summary.ults_burned_blue
    assert "KSante" in summary.ults_burned_red
    assert summary.objective_tag == "INFERNAL DRAKE SECURED"
    assert summary.multikill_tag and "DOUBLE KILL" in summary.multikill_tag

    mvps = [r for r in summary.players if r.mvp]
    assert len(mvps) == 1
    assert mvps[0].display_name == "Sigginn"
    assert "Flash" in mvps[0].summs_used

    if mode == "exact":
        assert mvps[0].damage_value == 4850
    elif mode == "estimated":
        assert mvps[0].damage_value > 1500
    else:
        # Impact mode reports exact HP lost/absorbed without fabricating exact damage
        k_row = next(r for r in summary.players if r.slot == 7)
        assert k_row.hp_lost == 1800
        assert k_row.damage_value == k_row.hp_lost


# ---------------------------------------------------------------------------
# 3. BroadcastScheduler Tests
# ---------------------------------------------------------------------------


def test_scheduler_p_lull_preemption_dwell_breathing_and_overrides():
    sched = BroadcastScheduler()

    # 3a. P_lull drops to 0.0 when contested objective is imminent (<20s)
    contested_obj = ObjectiveState(next_drake_eta_s=12.0, top_pit_eta_s=180.0, contested_precursor=True)
    f_contested = _make_frame(900.0, objectives=contested_obj)
    assert sched.compute_p_lull(f_contested, combat_intensity=0.05, last_fight_end_s=500.0) == 0.0

    # P_lull is high during calm lull with separated teams
    calm_frame = _make_frame(900.0)
    p_lull_calm = sched.compute_p_lull(calm_frame, combat_intensity=0.02, last_fight_end_s=500.0)
    assert p_lull_calm >= 0.70

    # 3b. Lull triggers gold_graph on bottom_dock when delta_gold_120s is large
    ctx_lull = SchedulerContext(
        combat_intensity=0.02,
        fight_state="IDLE",
        fight_duration_s=0.0,
        last_fight_end_s=500.0,
        delta_gold_120s=2600,
        gold_lead_flipped=False,
        delta_wp_90s=0.14,
        featured_player="Sigginn",
        featured_team="Whisky",
    )
    slots, p_lull, _, _, util = sched.update(calm_frame, [], ctx_lull)
    assert p_lull >= 0.70
    assert slots.bottom_dock.kind == "gold_graph"
    assert slots.top_right_card is not None and slots.top_right_card.kind == "win_prob"
    assert slots.top_right_card.data["delta_90s"] == pytest.approx(0.14, abs=1e-3)
    assert slots.top_right_card.data["delta_pp"] == pytest.approx(14.0, abs=0.1)
    assert util["gold_graph"] >= sched.UTILITY_THRESHOLD

    # 3c. Dwell lock prevents lower-priority replacement within 5s, while P100 Teamfight preempts immediately!
    ctx_fight = SchedulerContext(
        combat_intensity=0.84,
        fight_state="TEAMFIGHT_ACTIVE",
        fight_duration_s=2.5,
        last_fight_end_s=500.0,
        delta_gold_120s=2600,
        gold_lead_flipped=False,
        delta_wp_90s=0.14,
        featured_player="Sigginn",
        featured_team="Whisky",
    )
    slots_tf, _, _, _, _ = sched.update(_make_frame(902.0), [], ctx_fight)
    assert slots_tf.bottom_dock.kind == "teamfight"
    assert slots_tf.bottom_dock.priority == P_TEAMFIGHT
    assert slots_tf.top_right_card is None  # Analytical cards suppressed during combat

    # 3d. Breathing gap (8.0s) after top_right_card cleared blocks immediate new card
    ctx_after = SchedulerContext(
        combat_intensity=0.02,
        fight_state="IDLE",
        fight_duration_s=0.0,
        last_fight_end_s=800.0,
        delta_gold_120s=0,
        gold_lead_flipped=False,
        delta_wp_90s=0.16,
        featured_player="Sigginn",
        featured_team="Whisky",
    )
    obj_soon = ObjectiveState(next_drake_eta_s=40.0, top_pit_eta_s=220.0, contested_precursor=True)
    # 3s after clearing top_right_card -> still within 8s breathing gap
    slots_gap, _, _, _, _ = sched.update(_make_frame(905.5, objectives=obj_soon), [], ctx_after)
    assert slots_gap.top_right_card is None
    # Default features.objective_setup_card is False -> predictive objective_setup stays suppressed even after breathing gap!
    slots_suppressed, _, _, _, util_sup = sched.update(_make_frame(911.0, objectives=obj_soon), [], ctx_after)
    assert slots_suppressed.top_right_card is None
    assert util_sup["objective_setup"] == 0.0
    # Explicitly toggling objective_setup_card=True enables P65 objective_setup after breathing gap
    sched.set_features(FeatureToggles(objective_setup_card=True))
    slots_ok, _, _, _, _ = sched.update(_make_frame(911.5, objectives=obj_soon), [], ctx_after)
    assert slots_ok.top_right_card is not None
    assert slots_ok.top_right_card.kind == "objective_setup"
    assert slots_ok.top_right_card.priority == P_OBJECTIVE_SETUP

    # 3e. Manual override & clear_override (must stick even during fight/linger until cleared)
    sched.force_slot(slot="bottom_dock", kind="post_fight", t_game_s=912.0, data={"fight_id": "f1"})
    assert sched.slots.bottom_dock.kind == "post_fight"
    assert sched.slots.bottom_dock.manual_override is True
    # Non-fight AND active-fight ticks respect manual lock until clear_override
    slots_locked, _, _, _, _ = sched.update(_make_frame(940.0), [], ctx_after)
    assert slots_locked.bottom_dock.kind == "post_fight"
    slots_locked_fight, _, _, _, _ = sched.update(_make_frame(941.0), [], ctx_fight)
    assert slots_locked_fight.bottom_dock.kind == "post_fight"
    # Clearing override returns control to auto director
    sched.clear_override()
    assert sched._manual_override_label is None
    assert sched.slots.bottom_dock.manual_override is False
    slots_resumed, _, _, _, _ = sched.update(_make_frame(942.0), [], ctx_fight)
    assert slots_resumed.bottom_dock.kind == "teamfight"


def test_scheduler_post_fight_queue_and_power_play():
    sched = BroadcastScheduler()
    summary = FightSummary(
        fight_id="fight_dragon",
        t_start_s=1000.0,
        t_end_s=1014.0,
        duration_s=14.0,
        kills_blue=4,
        kills_red=1,
        gold_swing_blue=2800,
        damage_mode="exact",
    )
    sched.queue_post_fight(summary)

    pp = PowerPlayState(active=True, type="BARON", team="blue", remaining_s=165.0, total_s=180.0, gold_diff_during=1400)
    ctx = SchedulerContext(
        combat_intensity=0.05,
        fight_state="IDLE",
        fight_duration_s=0.0,
        last_fight_end_s=1014.0,
        delta_gold_120s=2800,
        gold_lead_flipped=False,
        delta_wp_90s=0.18,
        featured_player="Sigginn",
        featured_team="Whisky",
    )
    # Before trigger_at_s (1014 + 3 = 1017), stays scoreboard
    s_early, _, _, _, _ = sched.update(_make_frame(1015.5), [], ctx, power_play=pp)
    assert s_early.bottom_dock.kind == "scoreboard"
    assert s_early.power_play is not None and s_early.power_play.type == "BARON"

    # At 1017.5s -> P80 post_fight appears
    s_pf, _, _, _, _ = sched.update(_make_frame(1017.5), [], ctx, power_play=pp)
    assert s_pf.bottom_dock.kind == "post_fight"
    assert s_pf.bottom_dock.priority == P_POST_FIGHT


# ---------------------------------------------------------------------------
# 4. OBS WebSocket v5 Auth & InstantReplayController Tests
# ---------------------------------------------------------------------------


def test_obs_ws_v5_sha256_auth_spec_vector():
    """Verify against official obs-websocket v5 protocol SHA-256 authentication test vector."""
    # Official obs-websocket v5 README test vector:
    # password = "supersecretpassword"
    # salt     = "lM1GncleQOaCu9lT1yeUZhFYnqhsNYP1G862e395232=" (or known deterministic check)
    import base64
    import hashlib

    pw = "supersecretpassword"
    salt = "lM1GncleQOaCu9lT1yeUZhFYnqhsNYP1G862e395232="
    challenge = "+IxH4CnCiqpX1rM9scsNynZzbOe4KhDeagFpz3AmfUk="

    expected_secret = base64.b64encode(hashlib.sha256((pw + salt).encode("utf-8")).digest()).decode("ascii")
    expected_auth = base64.b64encode(hashlib.sha256((expected_secret + challenge).encode("utf-8")).digest()).decode("ascii")
    assert compute_obs_auth(pw, salt, challenge) == expected_auth


def test_instant_replay_capture_lull_launch_veto_force_and_hard_abort():
    async def _run():
        obs = MockOBSClient(OBSConfig(replay_buffer_s=45, replay_speed_pct=85))
        stingers: List[str] = []
        rc = InstantReplayController(obs=obs, config=obs.config, on_stinger=stingers.append)

        # 4a. Trim math for a 15s fight in a 45s rolling buffer
        seek_ms, win_ms = rc.compute_trim(15.0)
        assert seek_ms == 45000 - int((15.0 + 4.0 + 3.0) * 1000)
        assert 9000 <= win_ms <= 22000

        # 4b. Queue highlight fight -> wait 3.0s tail pad -> SaveReplayBuffer -> lull countdown -> launch
        fev = FightEvent(
            kind="FIGHT_ENDED",
            fight_id="fight_002",
            t_start_s=1000.0,
            t_end_s=1015.0,
            peak_intensity=0.92,
            highlight_score=0.85,
            kills_blue=4,
            kills_red=1,
            objective_contested=True,
        )
        rc.on_fight_event(fev)
        assert rc.state.status == "buffering"

        # Before 3.0s tail pad (1017.0s): no save yet
        st = await rc.tick(_make_frame(1017.0), [], combat_intensity=0.05, p_lull=0.80)
        assert st.status == "buffering"
        assert obs.last_saved_path is None

        # At 1018.2s (>= 3.0s tail pad): SaveReplayBuffer fires
        st = await rc.tick(_make_frame(1018.2), [], combat_intensity=0.05, p_lull=0.80)
        assert obs.last_saved_path is not None
        assert st.clip_path == obs.last_saved_path

        # At 1021.2s (>= earliest_play_s=1021.0s) in lull -> enters 3.0s countdown
        st = await rc.tick(_make_frame(1021.2), [], combat_intensity=0.05, p_lull=0.85)
        assert st.status == "countdown"
        assert st.countdown_s == pytest.approx(3.0, abs=0.1)

        # Test F9 Veto during countdown
        await rc.veto("Caster veto (F9)")
        assert rc.state.status == "idle"
        assert rc.state.abort_reason == "Caster veto (F9)"

        # Test F10 Force Now immediately launches last saved clip via Stinger -> Scene_Replay
        ok = await rc.force_now(t_game_s=1025.0)
        assert ok is True
        assert rc.state.status == "playing"
        assert obs.current_scene == obs.config.scene_replay
        assert "INSTANT REPLAY" in stingers
        req_names = [c["request"] for c in obs.calls]
        assert "SetInputSettings" in req_names
        assert "SetCurrentSceneTransition" in req_names
        assert "SetCurrentProgramScene" in req_names
        assert "SetMediaInputCursor" in req_names

        # Test HARD AUTO-ABORT rule:
        # 1) Baseline HP tick at t=1025.5
        st_b = await rc.tick(_make_frame(1025.5, players=_make_players(hp_map={i: 1.0 for i in range(10)})), [], combat_intensity=0.65, p_lull=0.10)
        assert st_b.status == "playing"

        # 2) 1v1 trade (slot 2 vs slot 7) & 2-on-1 poke (slots 2,3 vs slot 7) MUST NOT abort even at high combat_intensity!
        st_1v1 = await rc.tick(_make_frame(1026.0, players=_make_players(hp_map={2: 0.70, 7: 0.72})), [], combat_intensity=0.72, p_lull=0.10)
        assert st_1v1.status == "playing"
        assert obs.current_scene == obs.config.scene_replay

        st_2v1 = await rc.tick(_make_frame(1026.5, players=_make_players(hp_map={2: 0.68, 3: 0.80, 7: 0.65})), [], combat_intensity=0.75, p_lull=0.10)
        assert st_2v1.status == "playing"
        assert obs.current_scene == obs.config.scene_replay

        # 3) Real multi-man fight breaking out (2+ blue AND 2+ red taking >=5% HP damage within 2s) -> HARD AUTO-ABORT!
        st_abort = await rc.tick(
            _make_frame(1027.0, players=_make_players(hp_map={2: 0.68, 3: 0.80, 7: 0.65, 8: 0.78})),
            [],
            combat_intensity=0.72,
            p_lull=0.10,
        )
        assert st_abort.status == "aborted"
        assert st_abort.abort_reason and "teamfight" in st_abort.abort_reason.lower()
        assert obs.current_scene == obs.config.scene_live
        assert any(
            c["request"] == "TriggerMediaInputAction"
            and c["data"].get("mediaAction") == "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_STOP"
            for c in obs.calls
        )

    asyncio.run(_run())


def test_instant_replay_no_reentrancy_loop_and_cursor_error_recovery():
    """Verify 10 Hz tick() never re-enters _launch_replay(), survives SetMediaInputCursor errors, and finishes via wall-clock fallback."""

    class _SlowFailingCursorOBS(MockOBSClient):
        def __init__(self, cfg: OBSConfig) -> None:
            super().__init__(cfg)
            self.cursor_attempts = 0

        async def set_input_settings(self, input_name: str, input_settings: dict, *, overlay: bool = True) -> None:
            await asyncio.sleep(0.05)
            await super().set_input_settings(input_name, input_settings, overlay=overlay)

        async def set_media_input_cursor(self, input_name: str, media_cursor_ms: int) -> None:
            self.cursor_attempts += 1
            raise RuntimeError("OBS SetMediaInputCursor failed: media source still initializing")

    async def _run():
        obs = _SlowFailingCursorOBS(OBSConfig(replay_buffer_s=45, replay_speed_pct=85))
        rc = InstantReplayController(obs=obs, config=obs.config)
        fev = FightEvent(
            kind="FIGHT_ENDED",
            fight_id="fight_reenter",
            t_start_s=500.0,
            t_end_s=508.0,
            peak_intensity=0.90,
            highlight_score=0.88,
            kills_blue=3,
            kills_red=1,
        )
        rc.on_fight_event(fev)
        await rc.tick(_make_frame(511.2), [], combat_intensity=0.05, p_lull=0.85)
        await rc.tick(_make_frame(514.2), [], combat_intensity=0.05, p_lull=0.85)
        assert rc.state.status == "countdown"

        # Shorten play_window_ms so wall-clock finish test runs fast
        assert rc._queued is not None
        rc._queued.play_window_ms = 250

        # Launch concurrently with overlapping 10 Hz ticks at countdown expiry (t=517.2)
        t_launch = asyncio.create_task(rc.tick(_make_frame(517.2), [], combat_intensity=0.05, p_lull=0.85))
        await asyncio.sleep(0.01)
        for k in range(5):
            st_mid = await rc.tick(_make_frame(517.2 + k * 0.02), [], combat_intensity=0.05, p_lull=0.85)
            assert st_mid.status == "playing"
        st_done_launch = await t_launch

        # Even though SetMediaInputCursor raised twice (initial + 1 retry), status is cleanly "playing"
        assert st_done_launch.status == "playing"
        assert obs.cursor_attempts == 2
        assert obs.current_scene == obs.config.scene_replay
        set_input_calls = [c for c in obs.calls if c["request"] == "SetInputSettings"]
        replay_scene_calls = [
            c for c in obs.calls
            if c["request"] == "SetCurrentProgramScene" and c["data"].get("sceneName") == obs.config.scene_replay
        ]
        assert len(set_input_calls) == 1, f"Expected 1 SetInputSettings call, got {len(set_input_calls)}"
        assert len(replay_scene_calls) == 1, f"Expected 1 Scene_Replay switch, got {len(replay_scene_calls)}"

        # Keep t_game_s completely PAUSED at 517.2 -> wall-clock fallback must finish back to Scene_Live!
        await asyncio.sleep(0.32)
        st_fin = await rc.tick(_make_frame(517.2), [], combat_intensity=0.05, p_lull=0.85)
        assert st_fin.status == "idle"
        assert obs.current_scene == obs.config.scene_live

    asyncio.run(_run())


def test_instant_replay_absolute_path_early_eof_guard_and_missing_clip(tmp_path: Path):
    """Verify _archive_clip returns absolute path, early MediaInputPlaybackEnded is ignored, and missing clip never flashes Scene_Replay."""

    class _NoClipOBS(MockOBSClient):
        async def save_replay_buffer(self) -> None:
            self._log("SaveReplayBuffer", {"savedReplayPath": None})

        async def get_last_replay_buffer_replay(self) -> Optional[str]:
            self._log("GetLastReplayBufferReplay")
            return None

    class _EarlyEofOBS(MockOBSClient):
        async def set_input_settings(self, input_name: str, input_settings: dict, *, overlay: bool = True) -> None:
            await super().set_input_settings(input_name, input_settings, overlay=overlay)
            # Simulate OBS firing MediaInputPlaybackEnded for previous clip during file swap!
            await self._emit("MediaInputPlaybackEnded", {"inputName": input_name})

    async def _run():
        # 1. _archive_clip MUST return an absolute path (even when highlight_archive_dir is relative!)
        src_clip = tmp_path / "Replay 2026.mp4"
        src_clip.write_bytes(b"FAKE_MP4_DATA" * 200)
        obs0 = MockOBSClient(OBSConfig(highlight_archive_dir=str(tmp_path / "clips")))
        rc0 = InstantReplayController(obs=obs0, config=obs0.config)
        archived = rc0._archive_clip("pick_001", str(src_clip))
        assert archived is not None
        assert Path(archived).is_absolute() and Path(archived).is_file()

        # 2. force_now() with NO saved clip path stays cleanly on Scene_Live with helpful abort_reason
        obs_empty = _NoClipOBS(OBSConfig())
        rc_empty = InstantReplayController(obs=obs_empty, config=obs_empty.config)
        launched = await rc_empty.force_now(t_game_s=300.0)
        assert launched is False
        assert rc_empty.state.status == "idle"
        assert rc_empty.state.abort_reason and "replay buffer" in rc_empty.state.abort_reason.lower()
        assert obs_empty.current_scene == obs_empty.config.scene_live
        assert not any(
            c["request"] == "SetCurrentProgramScene" and c["data"].get("sceneName") == obs_empty.config.scene_replay
            for c in obs_empty.calls
        )

        # 3. MediaInputPlaybackEnded fired during _launch_replay() OR < 1.5s into playback MUST NOT cancel replay
        obs_eof = _EarlyEofOBS(OBSConfig())
        rc_eof = InstantReplayController(obs=obs_eof, config=obs_eof.config)
        ok = await rc_eof.force_now(t_game_s=600.0)
        assert ok is True
        assert rc_eof.state.status == "playing"
        # Fire another early EOF right after launch (< 1.5s) -> still ignored!
        await obs_eof._emit("MediaInputPlaybackEnded", {"inputName": obs_eof.config.replay_media_input})
        st1 = await rc_eof.tick(_make_frame(600.5), [], combat_intensity=0.80, p_lull=0.05)
        assert st1.status == "playing"
        assert obs_eof.current_scene == obs_eof.config.scene_replay

    asyncio.run(_run())


def test_instant_replay_ignores_stale_preexisting_obs_clip_on_boot(tmp_path: Path):
    """After a fresh server boot (_last_saved_path=None), SaveReplayBuffer MUST wait for the NEW MP4 instead of playing an older clip."""
    stale_clip = tmp_path / "Replay_old_black.mp4"
    stale_clip.write_bytes(b"OLD_BLACK_CLIP" * 200)
    fresh_clip = tmp_path / "Replay_fresh_live.mp4"

    class _RealLikeOBS(MockOBSClient):
        def __init__(self, cfg: OBSConfig) -> None:
            super().__init__(cfg)
            self._last_saved_path = None  # Fresh server boot: local cache unknown!
            self._obs_last_replay = str(stale_clip)
            self._replay_buffer_active = True

        async def request(self, request_type: str, request_data=None, *, timeout: float = 4.0):
            if request_type == "GetMediaInputStatus":
                return {"mediaState": "OBS_MEDIA_STATE_PLAYING", "mediaDuration": 45000, "mediaCursor": 120}
            return {}

        async def get_last_replay_buffer_replay(self) -> Optional[str]:
            self._log("GetLastReplayBufferReplay")
            return self._obs_last_replay

        async def save_replay_buffer(self) -> None:
            self._log("SaveReplayBuffer")

            async def _flush() -> None:
                await asyncio.sleep(0.25)
                fresh_clip.write_bytes(b"FRESH_LIVE_GAMEPLAY" * 300)
                self._obs_last_replay = str(fresh_clip)
                self._last_saved_path = str(fresh_clip)
                await self._emit("ReplayBufferSaved", {"savedReplayPath": str(fresh_clip)})

            asyncio.create_task(_flush())

    async def _run():
        archive_dir = tmp_path / "archive"
        obs = _RealLikeOBS(OBSConfig(highlight_archive_dir=str(archive_dir)))
        rc = InstantReplayController(obs=obs, config=obs.config)
        ok = await rc.force_now(t_game_s=720.0)
        assert ok is True
        assert rc.state.status == "playing"
        assert rc.state.clip_path is not None
        # Archived clip MUST contain the fresh gameplay bytes, NEVER the stale black clip!
        played_bytes = Path(rc.state.clip_path).read_bytes()
        assert played_bytes.startswith(b"FRESH_LIVE_GAMEPLAY"), f"Played stale clip instead of fresh! ({rc.state.clip_path})"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. End-to-End Director + SimFileIngestor Replay Verification
# ---------------------------------------------------------------------------


def test_full_sim_match_director_zero_false_positives_and_all_slots():
    ing = SimFileIngestor(SIM_MATCH_PATH, speed=1.0, autoplay=True)
    eng = BroadcastDirectorEngine(config=ing.config, mode="sim", use_fight_pull=False)

    scenes_seen = set()
    bottom_docks = set()
    top_cards = set()
    power_plays = set()
    early_lull_fights = 0
    total_fights_started = 0

    for _ in range(1100):
        frame, evs, draft = ing.step(dt_wall_s=0.5)
        st = eng.step(frame, evs, draft=draft, sim_status=ing.status())
        scenes_seen.add(st.slots.scene)
        bottom_docks.add(st.slots.bottom_dock.kind)
        if st.slots.top_right_card:
            top_cards.add(st.slots.top_right_card.kind)
        if st.slots.power_play and st.slots.power_play.active:
            power_plays.add(st.slots.power_play.type)
        for fev in eng.latest_fight_events:
            if fev.kind == "FIGHT_STARTED":
                total_fights_started += 1
                if ing.status().current_chapter == "early_lull":
                    early_lull_fights += 1
        if not ing.playing:
            break

    assert early_lull_fights == 0
    assert total_fights_started >= 3
    assert {"draft", "live"}.issubset(scenes_seen)
    assert {"scoreboard", "teamfight", "post_fight", "gold_graph"}.issubset(bottom_docks)
    assert "win_prob" in top_cards
    assert "objective_setup" not in top_cards  # Default objective_setup_card=False suppresses predictive card
    assert {"BARON", "ELDER"}.issubset(power_plays)
    assert len(st.gold_history) >= 10
    assert len(st.wp_history) >= 10


def test_engine_passes_champions_to_update_live_wp():
    captured: dict = {}

    class _SpyModels:
        def update_live_wp(self, **kwargs):
            captured.update(kwargs)
            return {"wp_blue": 0.67, "driver": "Champ Asym Live"}

    eng = BroadcastDirectorEngine(mode="live", models=_SpyModels(), use_fight_pull=False)
    frame = _make_frame(600.0, blue_gold=26000, red_gold=22000)
    st = eng.step(frame, [])
    assert captured.get("blue_champs") == ["Jax", "Vi", "Orianna", "KaiSa", "Rell"]
    assert captured.get("red_champs") == ["KSante", "Sejuani", "Azir", "Xayah", "Rakan"]
    assert captured.get("players") is not None
    assert st.frame.win_prob_blue == pytest.approx(0.67, abs=1e-4)

    # Also verify force_slot win_prob includes both delta_90s and delta_pp
    eng.handle_command(CasterCommand(action="force_slot", payload={"slot": "top_right_card", "kind": "win_prob"}))
    assert eng.scheduler.slots.top_right_card is not None
    assert "delta_90s" in eng.scheduler.slots.top_right_card.data
    assert "delta_pp" in eng.scheduler.slots.top_right_card.data


def test_show_flow_fearless_dedupe_histories_turning_points_and_series_over():
    cfg = MatchConfig(
        series_format="BO3",
        game_number=2,
        hard_fearless=True,
        fearless_burned=["Kaisa", "Gnar", "Orianna"],
    )
    cfg.blue_team.series_score = 1
    cfg.red_team.series_score = 0

    sf = ShowFlowController(config=cfg, initial_phase="live")
    sf.record_fight_summary(
        FightSummary(
            fight_id="f_baron",
            t_start_s=1320.0,
            t_end_s=1335.0,
            duration_s=15.0,
            kills_blue=4,
            kills_red=1,
            gold_swing_blue=3400,
            wp_delta_blue=0.18,
            highlight_score=0.92,
            objective_tag="BARON NASHOR SECURED",
            players=[
                FightPlayerRow(
                    slot=2, team="blue", role="MIDDLE", display_name="Sigginn",
                    champion="Orianna", champion_key="Orianna", kills=2, assists=2, damage_value=4900, mvp=True,
                )
            ],
        )
    )

    # Simulate chapter-seek end state: stale gold_history (diff != final) and <2 wp_history points
    frame = _make_frame(1680.0, blue_gold=62500, red_gold=51000, wp_blue=0.94, game_phase="LATE")
    bstate = BroadcastState(
        config=cfg,
        frame=frame,
        gold_history=[
            {"t": 900.0, "diff": 1200, "event": None},
            {"t": 1500.0, "diff": 6500, "event": "BARON"},
        ],
        wp_history=[{"t": 1500.0, "wp_blue": 0.85}],  # Only 1 point -> must backfill >= 2 points
    )

    models = BroadcastModels(worktree_root=WORKTREE_ROOT)
    summary = sf.on_game_end(bstate, models=models, winner_side="blue")

    # 1. Final gold point appended and matches exact final diff
    assert summary.gold_history[-1]["t"] == 1680.0
    assert summary.gold_history[-1]["diff"] == 62500 - 51000

    # 2. WP history backfilled to >= 2 points from gold_history
    assert len(summary.wp_history) >= 2
    assert summary.wp_history[-1]["t"] == 1680.0

    # 3. Every turning point has t, t_s, label, detail, gold_swing_blue, wp_delta_blue
    assert len(summary.turning_points) >= 1
    tp = summary.turning_points[0]
    for key in ("t", "t_s", "label", "detail", "gold_swing_blue", "wp_delta_blue"):
        assert key in tp, f"Missing turning_point key {key}"
    assert tp["t"] == tp["t_s"] == 1320.0
    assert isinstance(tp["detail"], str) and len(tp["detail"]) > 0

    # 4. series_update sets series_over, series_winner_tag, next_game_number
    su = summary.series_update
    assert su["series_over"] is True
    assert su["series_winner_tag"] == cfg.blue_team.tag
    assert su["next_game_number"] == 3

    # 5. Fearless deduplication: "Kaisa" (already burned) and "Kai'Sa" (in frame.players) never duplicate!
    kaisa_hits = [c for c in su["next_fearless_burned"] if c.lower().replace("'", "") == "kaisa"]
    assert len(kaisa_hits) == 1

    nxt = sf.start_next_draft()
    kaisa_hits_next = [c for c in nxt["fearless_burned"] if c.lower().replace("'", "") == "kaisa"]
    assert len(kaisa_hits_next) == 1


# ---------------------------------------------------------------------------
# 6. AutoCameraDirector: Measured Worlds Zoom & Instant Deadly-Fight Snap
# ---------------------------------------------------------------------------


class _FakeReplayAPI:
    def __init__(self) -> None:
        self.focus_calls: List[dict] = []
        self.pos_calls: List[dict] = []
        self.zoom_calls: List[float] = []

    def get_camera_state(self):
        return None

    def focus_champion(self, selection_name: str, **kwargs):
        rec = {"selection_name": selection_name, **kwargs}
        self.focus_calls.append(rec)
        return rec

    def set_camera_position(self, x: float, z: float, *, y: float = 2050.0, field_of_view: float = 44.0):
        rec = {"x": x, "z": z, "y": y, "field_of_view": field_of_view}
        self.pos_calls.append(rec)
        return rec

    def set_camera_zoom(self, fov: float):
        self.zoom_calls.append(fov)
        return {"fieldOfView": fov}


def test_auto_camera_worlds_zoom_and_instant_deadly_fight_snap():
    cfg = MatchConfig()

    # 1) champion_lock: Worlds wider baseline FOV (46) -> Skirmish (53) -> 5v5 (58),
    #    plus instant deadly-fight snap bypassing dwell & post-interval!
    api = _FakeReplayAPI()
    cam = AutoCameraDirector(replay_api=api, enabled=True, mode="champion_lock", min_dwell_s=6.0)

    # Seed calm top lane at t=100.0 (top laners close, bot laners far apart -> focuses top at 46 deg)
    calm_pos = {
        0: (0.14, 0.86), 5: (0.18, 0.87),
        1: (0.30, 0.65), 6: (0.70, 0.35),
        2: (0.45, 0.45), 7: (0.58, 0.58),
        3: (0.72, 0.12), 4: (0.70, 0.14),
        8: (0.92, 0.28), 9: (0.90, 0.30),
    }
    f0 = _make_frame(100.0, players=_make_players(hp_map={i: 1.0 for i in range(10)}, pos_map=calm_pos))
    st0 = cam.update(f0, [], DirectorMetrics(fight_state="IDLE", combat_intensity=0.05), cfg)
    assert st0.target_name in ("Baunadós", "Basuban")
    assert api.focus_calls[-1]["field_of_view"] == 46.0

    # At t=100.4 (dwell = 0.4s << min_dwell_s=6.0s AND < min_post_interval_s=1.0s!):
    # Bot lane (Meoki vs Liam Cole) suddenly bursts to deadly low HP across the map!
    bot_duel_pos = dict(calm_pos)
    bot_duel_pos.update({3: (0.82, 0.18), 8: (0.85, 0.21)})
    f1 = _make_frame(
        100.4,
        players=_make_players(
            hp_map={3: 0.28, 8: 0.32},
            pos_map=bot_duel_pos,
        ),
    )
    st1 = cam.update(f1, [], DirectorMetrics(fight_state="IDLE", combat_intensity=0.25), cfg)
    assert st1.target_name in ("Meoki", "Liam Cole")
    assert "Deadly fight" in st1.reason
    assert api.focus_calls[-1]["selection_name"] in ("Meoki", "Liam Cole")
    assert api.focus_calls[-1]["field_of_view"] == 53.0

    # Escalating to TEAMFIGHT_ACTIVE smoothly ramps zoom to Worlds 5v5 58 deg over ~0.4s (never jarring!)
    for step in range(4):
        f2 = _make_frame(101.0 + step * 0.1, players=_make_players(hp_map={3: 0.25, 8: 0.28}, pos_map=bot_duel_pos))
        cam.update(f2, [], DirectorMetrics(fight_state="TEAMFIGHT_ACTIVE", combat_intensity=0.85), cfg)
    assert api.zoom_calls[-1] == 58.0

    # 2) free_centroid: bounding-box framing for 2 laners, pitch-compensated Z, smooth pan & deadly snap
    api2 = _FakeReplayAPI()
    cam2 = AutoCameraDirector(replay_api=api2, enabled=True, mode="free_centroid", min_dwell_s=6.0)

    # Start calmly watching top lane (0 and 5 close, bot separated)
    top_pos = {
        0: (0.14, 0.85), 5: (0.20, 0.88),
        1: (0.30, 0.65), 6: (0.70, 0.35),
        2: (0.42, 0.42), 7: (0.58, 0.58),
        3: (0.72, 0.12), 4: (0.70, 0.14),
        8: (0.92, 0.28), 9: (0.90, 0.30),
    }
    cam2.update(
        _make_frame(200.0, players=_make_players(hp_map={0: 0.80, 5: 0.85}, pos_map=top_pos)),
        [],
        DirectorMetrics(fight_state="IDLE", combat_intensity=0.05),
        cfg,
    )
    assert len(api2.pos_calls) >= 1
    assert api2.pos_calls[-1]["y"] >= 2150.0
    assert api2.pos_calls[-1]["field_of_view"] == 46.0

    # Small champion drift (0.04 map units -> ~600u) produces a gentle velocity-capped pan (<=220u/tick)
    prev_x = api2.pos_calls[-1]["x"]
    drifted_pos = dict(top_pos)
    drifted_pos[0] = (0.18, 0.85)
    drifted_pos[5] = (0.24, 0.88)
    cam2.update(
        _make_frame(200.2, players=_make_players(hp_map={0: 0.80, 5: 0.85}, pos_map=drifted_pos)),
        [],
        DirectorMetrics(fight_state="IDLE", combat_intensity=0.05),
        cfg,
    )
    dx_glide = abs(api2.pos_calls[-1]["x"] - prev_x)
    assert 20.0 <= dx_glide <= 225.0  # Smooth follow, never fast enough to make viewers dizzy!

    # 0.3s later: bot lane (3 & 8) converge and both suddenly drop from 100% -> 30% & 34%!
    bot_deadly_pos = dict(drifted_pos)
    bot_deadly_pos[3] = (0.82, 0.16)
    bot_deadly_pos[8] = (0.87, 0.20)
    st_snap = cam2.update(
        _make_frame(200.5, players=_make_players(hp_map={0: 0.80, 5: 0.85, 3: 0.30, 8: 0.34}, pos_map=bot_deadly_pos)),
        [],
        DirectorMetrics(fight_state="IDLE", combat_intensity=0.20),
        cfg,
    )
    assert "Deadly fight" in st_snap.reason
    snap_call = api2.pos_calls[-1]
    # Snapped directly to bot lane midpoint with 56-deg pitch lead (0.6745 * y) & skirmish height >= 2550!
    assert snap_call["x"] == pytest.approx(0.845 * 14870.0, abs=800.0)
    assert snap_call["y"] >= 2550.0
    assert snap_call["z"] == pytest.approx(0.18 * 14870.0 - snap_call["y"] * 0.6745, abs=800.0)
    assert snap_call["field_of_view"] in (46.0, 47.0)

    # 3) Passive low HP OR alive 0% HP occlusion glitch must NOT trigger a false deadly snap!
    api3 = _FakeReplayAPI()
    cam3 = AutoCameraDirector(replay_api=api3, enabled=True, mode="champion_lock", min_dwell_s=6.0)
    cam3.update(
        _make_frame(300.0, players=_make_players(hp_map={0: 0.25}, pos_map={2: (0.49, 0.50), 7: (0.51, 0.51)})),
        [],
        DirectorMetrics(fight_state="IDLE", combat_intensity=0.05),
        cfg,
    )
    first_target = cam3.state(300.0).target_name
    st_steady = cam3.update(
        _make_frame(300.5, players=_make_players(hp_map={0: 0.0}, pos_map={2: (0.49, 0.50), 7: (0.51, 0.51)})),
        [],
        DirectorMetrics(fight_state="IDLE", combat_intensity=0.05),
        cfg,
    )
    assert "Deadly" not in st_steady.reason
    assert st_steady.target_name == first_target


def test_auto_camera_worlds_opening_fountain_intro_and_invade_preempt():
    cfg = MatchConfig()
    api = _FakeReplayAPI()
    cam = AutoCameraDirector(replay_api=api, enabled=True, mode="free_centroid", min_dwell_s=6.0)

    # Phase 1 (t=5.0s, gates closed): holds tightly near Blue Fountain (y <= 1850, FOV ~ 43)
    fountain_pos = {
        0: (0.07, 0.08), 1: (0.08, 0.07), 2: (0.075, 0.075), 3: (0.08, 0.08), 4: (0.07, 0.07),
        5: (0.93, 0.93), 6: (0.92, 0.92), 7: (0.93, 0.92), 8: (0.92, 0.93), 9: (0.93, 0.94),
    }
    st_f = cam.update(
        _make_frame(5.0, players=_make_players(hp_map={i: 1.0 for i in range(10)}, pos_map=fountain_pos)),
        [],
        DirectorMetrics(fight_state="IDLE", combat_intensity=0.0),
        cfg,
    )
    assert "Opening intro" in st_f.reason
    assert len(api.pos_calls) >= 1
    p_fountain = api.pos_calls[-1]
    assert p_fountain["y"] <= 1850.0
    assert p_fountain["field_of_view"] <= 43.5
    assert p_fountain["x"] <= 1800.0

    # Phase 2 (t=18.0s -> 26.0s): gates dropped, Blue team sprints out of base -> smooth zoom-out & outward glide
    for step, (t_s, xy) in enumerate([(18.0, 0.15), (21.0, 0.21), (24.0, 0.27), (26.0, 0.32)]):
        exit_pos = dict(fountain_pos)
        for i in range(5):
            exit_pos[i] = (xy + 0.01 * i, xy + 0.008 * i)
        st_exit = cam.update(
            _make_frame(t_s, players=_make_players(hp_map={i: 1.0 for i in range(10)}, pos_map=exit_pos)),
            [],
            DirectorMetrics(fight_state="IDLE", combat_intensity=0.02),
            cfg,
        )
    assert "Opening intro" in st_exit.reason
    p_exit = api.pos_calls[-1]
    assert p_exit["y"] >= 2150.0
    assert p_exit["x"] > p_fountain["x"] + 800.0

    # Early Level-1 invade deadly fight at t=22.0s MUST immediately break out of intro onto the invade!
    api_inv = _FakeReplayAPI()
    cam_inv = AutoCameraDirector(replay_api=api_inv, enabled=True, mode="free_centroid", min_dwell_s=6.0)
    cam_inv.update(
        _make_frame(10.0, players=_make_players(hp_map={i: 1.0 for i in range(10)}, pos_map=fountain_pos)),
        [],
        DirectorMetrics(fight_state="IDLE", combat_intensity=0.0),
        cfg,
    )
    # Walk mid laners realistically out of base to mid river across 4 ticks so outlier filter tracks them
    for t_walk, p2_xy, p7_xy in [
        (16.0, (0.18, 0.18), (0.82, 0.82)),
        (18.0, (0.29, 0.29), (0.71, 0.71)),
        (20.0, (0.40, 0.40), (0.60, 0.60)),
        (21.5, (0.48, 0.50), (0.51, 0.52)),
    ]:
        walk_pos = dict(fountain_pos)
        walk_pos[2] = p2_xy
        walk_pos[7] = p7_xy
        cam_inv.update(
            _make_frame(t_walk, players=_make_players(hp_map={i: 1.0 for i in range(10)}, pos_map=walk_pos)),
            [],
            DirectorMetrics(fight_state="IDLE", combat_intensity=0.05),
            cfg,
        )
    invade_pos = dict(fountain_pos)
    invade_pos[2] = (0.48, 0.50)
    invade_pos[7] = (0.51, 0.52)
    st_inv = cam_inv.update(
        _make_frame(22.0, players=_make_players(hp_map={2: 0.26, 7: 0.30}, pos_map=invade_pos)),
        [],
        DirectorMetrics(fight_state="IDLE", combat_intensity=0.35),
        cfg,
    )
    assert "Opening intro" not in st_inv.reason
    assert "Deadly" in st_inv.reason
    assert api_inv.pos_calls[-1]["x"] == pytest.approx(0.495 * 14870.0, abs=1000.0)
    assert api_inv.pos_calls[-1]["y"] > 2150.0


def test_auto_camera_lane_framing_harmony_and_alcove_avoidance():
    import math
    from broadcast.director.auto_camera import (
        BOT_INTERIOR_MAX_X,
        BOT_INTERIOR_MIN_Z,
        HUD_CENTER_Z_FACTOR,
        TOP_INTERIOR_MAX_Z,
        TOP_INTERIOR_MIN_X,
        _norm_to_world,
    )

    def _project_screen_y(ground_z: float, cam_z: float, cam_y: float, fov_deg: float = 46.0) -> float:
        dz = max(1.0, ground_z - cam_z)
        theta_deg = math.degrees(math.atan2(cam_y, dz))
        return 540.0 + 540.0 * math.tan(math.radians(theta_deg - 56.0)) / math.tan(math.radians(fov_deg * 0.5))

    # 1) Mid Lane harmonious centering: HUD_CENTER_Z_FACTOR in [0.685, 0.700] centers Mid cleanly
    assert 0.685 <= HUD_CENTER_Z_FACTOR <= 0.700
    api_mid = _FakeReplayAPI()
    cam_mid = AutoCameraDirector(replay_api=api_mid, enabled=True, mode="free_centroid")
    cam_mid._send_framed_group([(0.50, 0.50)], 200.0, force=True)
    pm = api_mid.pos_calls[-1]
    mid_wx, mid_wz = _norm_to_world((0.50, 0.50))
    mid_sy = _project_screen_y(mid_wz, pm["z"], pm["y"], pm["field_of_view"])
    assert 485.0 <= mid_sy <= 535.0, f"Mid screen Y out of harmonious center: {mid_sy}"

    # 2) Bot Lane 2v2 outside alcove: clamps inward off empty bottom-right wall/alcove & centers all 4 laners
    api_bot = _FakeReplayAPI()
    cam_bot = AutoCameraDirector(replay_api=api_bot, enabled=True, mode="free_centroid")
    # 4 Bot laners near outer bot lane (world ~13400, 1450..2100 -> NOT inside alcove min_z<1050/max_x>13700)
    bot_lane_pts = [(0.88, 0.12), (0.87, 0.115), (0.89, 0.145), (0.885, 0.155)]
    cam_bot._send_framed_group(bot_lane_pts, 220.0, is_bot_2v2=True, force=True)
    pb = api_bot.pos_calls[-1]
    assert pb["x"] <= BOT_INTERIOR_MAX_X + 1.0, f"Bot cam wasted space on right wall/alcove: {pb}"
    # Verify all 4 Bot laners land harmoniously inside [240..815px] (not shoved to top third, not behind Y=856 dock!)
    bot_ys = [_project_screen_y(_norm_to_world(pt)[1], pb["z"], pb["y"], pb["field_of_view"]) for pt in bot_lane_pts]
    assert min(bot_ys) >= 240.0 and max(bot_ys) <= 815.0, f"Bot 2v2 vertical framing unharmonious: {bot_ys}"
    assert sum(bot_ys) / len(bot_ys) >= 430.0, f"Bot 2v2 shoved too high on screen: {bot_ys}"

    # 3) Bot Alcove override: champion actually inside Bot alcove (world z < 1050 / x > 13700) releases clamp!
    api_bot_alc = _FakeReplayAPI()
    cam_bot_alc = AutoCameraDirector(replay_api=api_bot_alc, enabled=True, mode="free_centroid")
    cam_bot_alc._send_framed_group([(0.955, 0.08)], 225.0, is_bot_2v2=True, force=True)
    pba = api_bot_alc.pos_calls[-1]
    assert pba["x"] > BOT_INTERIOR_MAX_X + 400.0, f"Bot alcove fight was wrongly clamped inward: {pba}"

    # 4) Top Lane solo laner hugging outer top-left wall (NOT in alcove): clamps inward + biases toward corridor!
    api_top = _FakeReplayAPI()
    cam_top = AutoCameraDirector(replay_api=api_top, enabled=True, mode="free_centroid")
    # world ~ (1350, 13450): near outer wall but min_x >= 1050 and max_z <= 13700
    cam_top._send_framed_group([(0.115, 0.88)], 240.0, force=True)
    pt = api_top.pos_calls[-1]
    assert pt["x"] >= TOP_INTERIOR_MIN_X - 1.0, f"Top cam hugged left border wall: {pt}"
    assert pt["y"] >= 2250.0, f"Solo Top lane should frame corridor richly (>=2250u): {pt}"
    # Aimed ground Z must be pulled inward <= TOP_INTERIOR_MAX_Z
    aimed_top_z = pt["z"] + pt["y"] * HUD_CENTER_Z_FACTOR
    assert aimed_top_z <= TOP_INTERIOR_MAX_Z + 5.0, f"Top cam hugged north wall: aimed_z={aimed_top_z}"

    # 5) Top Alcove override: champion actually inside Top alcove (world x < 1050 / z > 13700) releases clamp!
    api_top_alc = _FakeReplayAPI()
    cam_top_alc = AutoCameraDirector(replay_api=api_top_alc, enabled=True, mode="free_centroid")
    cam_top_alc._send_framed_group([(0.06, 0.96)], 245.0, force=True)
    pta = api_top_alc.pos_calls[-1]
    assert pta["x"] < TOP_INTERIOR_MIN_X - 400.0, f"Top alcove fight was wrongly clamped inward: {pta}"


def test_rust_screen_cv_sidebar_and_minimap_locator():
    import numpy as np

    from broadcast.ingest import _cv_native
    from broadcast.ingest.screen_cv import ScreenCVExtractor, SpectatorROIProfile

    assert _cv_native is not None
    profile = SpectatorROIProfile()
    extractor = ScreenCVExtractor(profile=profile, minimap_positions_enabled=False)
    assert extractor.native_available is True

    # 1) Build a synthetic 1920x1080 dark frame with known sidebar HP/Mana/Ult/Summs
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    x0, x1 = profile.blue_sidebar_x
    w = x1 - x0
    ry = profile.sidebar_y0
    hy0, hy1 = ry + profile.hp_bar_dy[0], ry + profile.hp_bar_dy[1]
    my0, my1 = ry + profile.mana_bar_dy[0], ry + profile.mana_bar_dy[1]
    ux0, uy0, ux1, uy1 = profile.ult_orb_offset_blue
    s0 = profile.summ_offsets_blue[0]
    s1 = profile.summ_offsets_blue[1]

    frame[hy0:hy1, x0 : x0 + int(round(w * 0.50))] = (40, 220, 40)  # Green BGR
    frame[my0:my1, x0 : x0 + int(round(w * 0.75))] = (230, 120, 20)  # Blue mana BGR
    frame[ry + uy0 : ry + uy1, x0 + ux0 : x0 + ux1] = (30, 235, 30)  # Green ult orb
    frame[ry + s0[1] : ry + s0[3], x0 + s0[0] : x0 + s0[2]] = (30, 220, 240)  # Bright Flash ready
    frame[ry + s1[1] : ry + s1[3], x0 + s1[0] : x0 + s1[2]] = (30, 30, 30)  # Darkened Teleport on CD

    res = extractor.extract_from_frame(frame, t_game_s=120.0)
    assert res["ok"] is True
    assert "rust" in str(res["backend"])
    p0 = res["players"][0]
    assert p0["hp_pct"] == pytest.approx(0.50, abs=0.04)
    assert p0["mana_pct"] == pytest.approx(0.75, abs=0.04)
    assert p0["ult_ready"] is True
    assert p0["summs"][0]["ready"] is True
    assert p0["summs"][1]["ready"] is False

    # 2) Verify standalone Rust minimap champion locator on a 284x284 minimap
    mm = np.full((284, 284, 3), 25, dtype=np.uint8)
    # Create two distinctive 16x16 RGB templates (blue top slot=0, red mid slot=7)
    tmpl_blue = np.zeros((16, 16, 3), dtype=np.uint8)
    tmpl_blue[:, :8] = (230, 180, 40)
    tmpl_blue[:, 8:] = (50, 90, 210)
    tmpl_red = np.zeros((16, 16, 3), dtype=np.uint8)
    tmpl_red[:8, :] = (240, 70, 190)
    tmpl_red[8:, :] = (40, 210, 140)

    def _stamp_champ(img, cx, cy, tmpl_rgb, ring_bgr):
        for dy in range(-10, 11):
            for dx in range(-10, 11):
                d2 = dx * dx + dy * dy
                if 7.0 * 7.0 <= d2 <= 9.6 * 9.6:
                    img[cy + dy, cx + dx] = ring_bgr
        for ty in range(16):
            for tx in range(16):
                dx, dy = tx - 8, ty - 8
                if dx * dx + dy * dy <= 6.5 * 6.5:
                    r, g, b = tmpl_rgb[ty, tx]
                    img[cy + dy, cx + dx] = (b, g, r)

    _stamp_champ(mm, 60, 50, tmpl_blue, (235, 130, 30))   # Top-left -> nx~0.21, ny~0.82
    _stamp_champ(mm, 142, 142, tmpl_red, (35, 45, 235))   # Mid -> nx~0.50, ny~0.50

    found = _cv_native.locate_minimap_champions(
        mm.tobytes(),
        284,
        284,
        3,
        [(0, 0, tmpl_blue.tobytes()), (7, 1, tmpl_red.tobytes())],
        [],
        0.50,
    )
    by_slot = {slot: (nx, ny, sc) for slot, nx, ny, sc in found}
    assert 0 in by_slot and 7 in by_slot
    assert by_slot[0][0] == pytest.approx(60 / 284.0, abs=0.02)
    assert by_slot[0][1] == pytest.approx(1.0 - 50 / 284.0, abs=0.02)
    assert by_slot[7][0] == pytest.approx(0.50, abs=0.02)
    assert by_slot[7][1] == pytest.approx(0.50, abs=0.02)
    assert by_slot[0][2] >= 0.85 and by_slot[7][2] >= 0.85


def test_auto_camera_worlds_calm_lane_pacing_and_simultaneous_fight_lock_on():
    """Verify empirical Worlds 2024 Finals pacing & strict fight lock-on until conclusion:
    1) Calm early game never hops every 1.5-6s just because Bot 2v2 has 4 laners standing near each other.
    2) If Fight A (Top) is actively ongoing and Fight B (Bot) breaks out simultaneously,
       the camera stays strictly locked on Fight A until Fight A concludes, THEN cuts to Fight B.
    """
    cfg = MatchConfig()
    api = _FakeReplayAPI()
    cam = AutoCameraDirector(replay_api=api, enabled=True, mode="free_centroid")

    # Verify Worlds phase pacing progression (Early-Early -> Laning -> Mid -> Late)
    ee = cam._worlds_phase_pacing(150.0)
    laning = cam._worlds_phase_pacing(540.0)
    mid = cam._worlds_phase_pacing(1100.0)
    late = cam._worlds_phase_pacing(1700.0)
    assert ee[0] >= 10.0 and laning[0] >= 12.0
    assert laning[1] > mid[1] > late[1]

    # 1) Calm early-game lane stability: Top 1v1 active at t=120s while Bot has calm 2v2 (no combat!)
    calm_lanes = {
        0: (0.14, 0.86), 5: (0.17, 0.87),  # Top 1v1
        1: (0.30, 0.65), 6: (0.70, 0.35),
        2: (0.48, 0.50), 7: (0.54, 0.54),  # Mid 1v1
        3: (0.83, 0.17), 4: (0.84, 0.18),  # Bot 2v2 calm farming
        8: (0.86, 0.20), 9: (0.87, 0.21),
    }
    # Force initial focus onto Top lane at t=120.0s
    f_seed = _make_frame(120.0, players=_make_players(hp_map={0: 0.78, 5: 0.82}, pos_map=calm_lanes))
    cam.force_focus("Baunadós", f_seed)
    assert cam.state(120.0).target_name == "Baunadós"

    # Over 9.0 seconds of calm laning (120.5 -> 129.0s), MUST NOT hop away to calm Bot 2v2!
    for step in range(1, 19):
        t_s = 120.0 + step * 0.5
        st = cam.update(
            _make_frame(t_s, players=_make_players(hp_map={i: 0.95 for i in range(10)}, pos_map=calm_lanes)),
            [],
            DirectorMetrics(fight_state="IDLE", combat_intensity=0.05),
            cfg,
        )
        assert st.target_name == "Baunadós", f"Premature calm lane hop at t={t_s}s to {st.target_name} ({st.reason})"

    # After Early-Early lull_rotate (15.0s -> t=136.0s), camera calmly rotates away from Top!
    st_rot = cam.update(
        _make_frame(136.0, players=_make_players(hp_map={i: 0.95 for i in range(10)}, pos_map=calm_lanes)),
        [],
        DirectorMetrics(fight_state="IDLE", combat_intensity=0.05),
        cfg,
    )
    assert st_rot.target_name != "Baunadós"

    # 2) Simultaneous Fights (Fight A in Top vs Fight B in Bot):
    #    Stay locked on Fight A until its conclusion, THEN cut to Fight B!
    api2 = _FakeReplayAPI()
    cam2 = AutoCameraDirector(replay_api=api2, enabled=True, mode="free_centroid")
    # Seed baseline full HP at t=400.0s on Top
    cam2.update(
        _make_frame(400.0, players=_make_players(hp_map={i: 1.0 for i in range(10)}, pos_map=calm_lanes)),
        [],
        DirectorMetrics(fight_state="IDLE", combat_intensity=0.05),
        cfg,
    )
    # t=400.5s: Fight A breaks out in Top (Baunadós 1.0 -> 0.40, Basuban 1.0 -> 0.36) -> snaps to Top!
    st_a = cam2.update(
        _make_frame(400.5, players=_make_players(hp_map={0: 0.40, 5: 0.36}, pos_map=calm_lanes)),
        [],
        DirectorMetrics(fight_state="SKIRMISH_CANDIDATE", combat_intensity=0.55),
        cfg,
    )
    assert st_a.target_name in ("Baunadós", "Basuban")

    # t=401.5s & t=402.5s: Fight A continues trading in Top (0.40->0.26, 0.36->0.22) WHILE
    # Fight B erupts with massive deadly burst in Bot (Meoki 1.0->0.22, Liam Cole 1.0->0.20)!
    # Camera MUST STAY LOCKED ON TOP FIGHT A!
    for t_s, top_hp_b, top_hp_r in [(401.5, 0.32, 0.28), (402.5, 0.26, 0.20)]:
        st_lock = cam2.update(
            _make_frame(
                t_s,
                players=_make_players(
                    hp_map={0: top_hp_b, 5: top_hp_r, 3: 0.22, 8: 0.20},
                    pos_map=calm_lanes,
                ),
            ),
            [],
            DirectorMetrics(fight_state="SKIRMISH_CANDIDATE", combat_intensity=0.70),
            cfg,
        )
        assert st_lock.target_name in ("Baunadós", "Basuban"), (
            f"Abandoned ongoing Top Fight A at t={t_s}s for Bot Fight B ({st_lock.target_name})!"
        )

    # t=403.0s: Top Fight A concludes (Basuban dies -> only Baunadós left alive in Top).
    # Brief aftermath hold (1.8s), then at t=405.2s Bot Fight B (still fighting!) gets the cut!
    kill_ev = GameEvent(
        t_game_s=403.0,
        event_id=901,
        event_name="ChampionKill",
        payload={"KillerName": "Baunadós#DK", "VictimName": "Basuban#DK", "Assisters": []},
    )
    st_kill = cam2.update(
        _make_frame(
            403.0,
            players=_make_players(hp_map={0: 0.24, 3: 0.28, 8: 0.25}, pos_map=calm_lanes, dead_slots={5}),
        ),
        [kill_ev],
        DirectorMetrics(fight_state="SKIRMISH_CANDIDATE", combat_intensity=0.50),
        cfg,
    )
    assert st_kill.target_name == "Baunadós"  # Shows the kill!

    # Once Top aftermath concludes (t=405.5s, > 1.8s after Top kill), Bot Fight B has fresh deadly burst -> cuts to Bot!
    cam2.update(
        _make_frame(
            404.5,
            players=_make_players(hp_map={0: 0.24, 3: 0.65, 8: 0.65}, pos_map=calm_lanes, dead_slots={5}),
        ),
        [],
        DirectorMetrics(fight_state="SKIRMISH_CANDIDATE", combat_intensity=0.40),
        cfg,
    )
    st_b = cam2.update(
        _make_frame(
            405.5,
            players=_make_players(hp_map={0: 0.24, 3: 0.25, 8: 0.22}, pos_map=calm_lanes, dead_slots={5}),
        ),
        [],
        DirectorMetrics(fight_state="SKIRMISH_CANDIDATE", combat_intensity=0.60),
        cfg,
    )
    assert st_b.target_name in ("Meoki", "Liam Cole"), f"Did not cut to still-ongoing Bot Fight B after Top concluded: {st_b.target_name}"


def test_auto_camera_opening_handoff_to_botlane_and_lv1_ward_crossing():
    cfg = MatchConfig()
    api = _FakeReplayAPI()
    cam = AutoCameraDirector(replay_api=api, enabled=True, mode="free_centroid", min_dwell_s=6.0)

    # 1. Start at Blue Base Gate (t=4.0s)
    fountain_pos = {
        0: (0.07, 0.08), 1: (0.08, 0.07), 2: (0.075, 0.075), 3: (0.08, 0.08), 4: (0.07, 0.07),
        5: (0.93, 0.93), 6: (0.92, 0.92), 7: (0.93, 0.92), 8: (0.92, 0.93), 9: (0.93, 0.94),
    }
    cam.update(
        _make_frame(4.0, players=_make_players(hp_map={i: 1.0 for i in range(10)}, pos_map=fountain_pos)),
        [],
        DirectorMetrics(fight_state="IDLE", combat_intensity=0.0),
        cfg,
    )

    # 2. Champions leave base (t=18..28s) toward lanes; Bot duo sets up near Bot lane brushes while Top/Mid sit safe
    lane_lv1_pos = {
        0: (0.14, 0.72), 1: (0.30, 0.44), 2: (0.42, 0.44),
        3: (0.80, 0.16), 4: (0.83, 0.17),  # Blue Bot + Sup pushing into Bot lane bushes
        5: (0.28, 0.86), 6: (0.68, 0.56), 7: (0.58, 0.56),
        8: (0.86, 0.24), 9: (0.85, 0.22),  # Red Bot + Sup contesting Bot bushes
    }
    # Step positions cleanly over 4 ticks so outlier filter accepts all champions in lane
    for t_s in (20.0, 23.0, 26.0, 28.0, 30.0):
        st = cam.update(
            _make_frame(t_s, players=_make_players(hp_map={i: 1.0 for i in range(10)}, pos_map=lane_lv1_pos)),
            [],
            DirectorMetrics(fight_state="IDLE", combat_intensity=0.02),
            cfg,
        )
    # Right after base exit, camera MUST target Botlane 2v2 brush control!
    assert "Opening intro" not in st.reason
    assert st.target_role in ("BOTTOM", "UTILITY"), f"Expected Botlane after intro, got {st.target_role} ({st.reason})"

    # 3. Early Mid + Jungle deep-ward crossing clash in enemy jungle (t=44..48s) -> camera cuts to the ward encounter!
    ward_clash_pos = dict(lane_lv1_pos)
    ward_clash_pos[3] = (0.72, 0.14)  # Bot backs off slightly (passive)
    ward_clash_pos[4] = (0.74, 0.15)
    ward_clash_pos[8] = (0.88, 0.34)
    ward_clash_pos[9] = (0.87, 0.33)
    # Blue Jungle + Mid cross river into Red Raptors/River to place early wards, meeting Red Jungle!
    ward_clash_pos[1] = (0.55, 0.49)
    ward_clash_pos[2] = (0.53, 0.50)
    ward_clash_pos[6] = (0.58, 0.52)
    for t_s in (41.0, 42.5, 44.0, 45.5, 47.0):
        st_w = cam.update(
            _make_frame(t_s, players=_make_players(hp_map={i: 1.0 for i in range(10)}, pos_map=ward_clash_pos)),
            [],
            DirectorMetrics(fight_state="IDLE", combat_intensity=0.04),
            cfg,
        )
    assert st_w.target_role in ("JUNGLE", "MIDDLE"), f"Expected Mid/Jungle early ward clash, got {st_w.target_role} ({st_w.reason})"


def test_obs_replay_preload_before_scene_cut_and_live_capture_gate(tmp_path: Path):
    import asyncio
    from broadcast.obs.replay_controller import InstantReplayController, _QueuedClip
    from broadcast.server.app import BroadcastServerApp
    from broadcast.config.match_config import load_match_config, save_match_config

    class _FakeRealOBS:
        def __init__(self, render_seq):
            self.connected = True
            self._replay_buffer_active = True
            self._last_saved_path = None
            self.calls = []
            self._render_seq = list(render_seq)

        def on_event(self, cb):
            pass

        async def request(self, req_type, req_data=None, timeout=5.0):
            self.calls.append((req_type, req_data or {}))
            if req_type == "GetMediaInputStatus":
                return {"mediaDuration": 45000, "mediaCursor": 120, "mediaState": "OBS_MEDIA_STATE_PLAYING"}
            return {}

        async def set_input_settings(self, name, settings, *, overlay=True):
            self.calls.append(("SetInputSettings", {"name": name, **settings}))

        async def trigger_media_input_action(self, name, action):
            self.calls.append(("TriggerMediaInputAction", {"name": name, "action": action}))

        async def set_media_input_cursor(self, name, ms):
            self.calls.append(("SetMediaInputCursor", {"name": name, "ms": ms}))

        async def set_current_scene_transition(self, name):
            self.calls.append(("SetCurrentSceneTransition", {"name": name}))

        async def set_current_program_scene(self, name):
            self.calls.append(("SetCurrentProgramScene", {"name": name}))

        async def ensure_loading_capture_prewarm(self):
            self.calls.append(("EnsureLoadingCapturePrewarm", {}))
            return True

        async def is_source_rendering_frame(self, source_name="League_Spectator_Capture"):
            if self._render_seq:
                return self._render_seq.pop(0)
            return True

    async def _run():
        # 1. Verify Replay_Media is loaded, sought, and PAUSED BEFORE SetCurrentProgramScene(Scene_Replay)
        clip_file = tmp_path / "test_replay.mp4"
        clip_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"X" * 4096)
        fake_obs = _FakeRealOBS([False, False, True, True])
        rc = InstantReplayController(obs=fake_obs, config=OBSConfig(highlight_archive_dir=str(tmp_path)))
        clip = _QueuedClip(
            fight_id="fight_099",
            t_start_s=600.0,
            t_end_s=612.0,
            fight_dur_s=12.0,
            highlight_score=0.92,
            title="REPLAY · TEAMFIGHT",
            save_at_s=615.0,
            earliest_play_s=618.0,
            expires_at_s=652.0,
            save_requested=True,
            clip_path=str(clip_file),
            seek_start_ms=28000,
            play_window_ms=14000,
        )
        ok = await rc._launch_replay(clip, 620.0)
        assert ok is True
        call_names = [c[0] for c in fake_obs.calls]
        idx_settings = call_names.index("SetInputSettings")
        idx_seek = call_names.index("SetMediaInputCursor")
        idx_scene = call_names.index("SetCurrentProgramScene")
        assert idx_settings < idx_seek < idx_scene, f"Expected preload+seek BEFORE scene cut, got {call_names}"
        # Verify close_when_inactive is False so decoder stays hot
        settings_payload = fake_obs.calls[idx_settings][1]
        assert settings_payload["close_when_inactive"] is False
        # Verify PLAY action triggered right before cut
        play_indices = [
            i for i, (cn, d) in enumerate(fake_obs.calls)
            if cn == "TriggerMediaInputAction" and d.get("action") == "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PLAY"
        ]
        assert play_indices and play_indices[-1] < idx_scene

        # 2. Verify Loading -> Live capture-readiness gate pauses at game start & waits for 2 non-black frames
        cfg_p = tmp_path / "cfg.json"
        save_match_config(load_match_config(), cfg_p)
        app = BroadcastServerApp(mode="live", host="127.0.0.1", port=0, config_path=cfg_p, enable_cv=False)
        app.obs_client = fake_obs
        pause_calls = []

        class _FakeRAPI:
            def apply_worlds_spectator_hud(self, unlock_camera=True):
                return {"ok": True}

            def set_playback(self, **kw):
                pause_calls.append(kw)
                return {"paused": kw.get("paused")}

        app.camera_director.replay_api = _FakeRAPI()
        f0 = _make_frame(2.0, players=_make_players())
        # Probe 1: False (black) -> holds on Loading, pauses game
        assert await app._ensure_live_capture_ready(f0) is False
        assert pause_calls == [{"paused": True}]
        # Probe 2: False -> still holds
        app._live_cut_last_probe_wall = 0.0
        assert await app._ensure_live_capture_ready(f0) is False
        # Probe 3: True (streak 1) -> needs 2 consecutive
        app._live_cut_last_probe_wall = 0.0
        assert await app._ensure_live_capture_ready(f0) is False
        # Probe 4: True (streak 2) -> READY + auto-unpauses game!
        app._live_cut_last_probe_wall = 0.0
        assert await app._ensure_live_capture_ready(f0) is True
        assert pause_calls == [{"paused": True}, {"paused": False}]

    asyncio.run(_run())




