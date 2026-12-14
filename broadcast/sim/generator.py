"""Deterministic generator for ``whisky_danish_match.jsonl`` (sim_v1.jsonl).

Creates a complete Shark Gaming-Ligaen S10 2. Division Bo3 Game 2 Hard-Fearless
match featuring **AaB CDEFG (AaB, Blue)** vs **Whisky (WHSK, Red)** with:
- Authentic 20-step Riot Pro Captain's Mode draft, strictly 1 ban / 1 pick at a
  time, 3.0 seconds per turn (2.0s active hover + 1.0s locked settle, timer
  counting 3 → 2 → 1, Red bans & picks first in Phase 2), followed by a clean
  FINALIZATION role-swap reorder into TOP/JUNGLE/MIDDLE/BOTTOM/UTILITY and
  COMPLETE reveal.
- 9 named chapters (`draft`, `loading`, `early_lull`, `first_blood`,
  `grubs_fight`, `dragon_teamfight`, `instant_replay`, `baron_powerplay`,
  `elder_finale`) exercising every Worlds overlay, 2026 Patch 26.22 Role Quests,
  Baron & Elder Power Plays, Instant Replay + Mid-Replay Auto-Abort, FunnyComms,
  and GameEnd.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

from broadcast.schema import (
    ActiveDraftSlot,
    DraftPick,
    DraftState,
    GameEvent,
    MatchConfig,
    ObjectiveState,
    PlayerFrame,
    SummonerSpellState,
    TeamFrame,
    TeamIdentity,
    TelemetryFrame,
)

DEFAULT_SIM_PATH = Path(__file__).resolve().parent / "whisky_danish_match.jsonl"

CHAPTERS: List[Dict[str, Any]] = [
    {"id": "draft", "label": "Draft (20-Step Hard-Fearless)", "t_game_s": 0.0, "t_start_s": 0.0, "t_end_s": 68.0},
    {"id": "loading", "label": "Loading (Spectator Delay)", "t_game_s": 68.5, "t_start_s": 68.5, "t_end_s": 74.5},
    {"id": "early_lull", "label": "Early Lull & Poke Test", "t_game_s": 80.0, "t_start_s": 80.0, "t_end_s": 148.0},
    {"id": "first_blood", "label": "First Blood (Mid Gank)", "t_game_s": 210.0, "t_start_s": 210.0, "t_end_s": 248.0},
    {"id": "grubs_fight", "label": "Voidgrubs 4v4 Fight", "t_game_s": 450.0, "t_start_s": 450.0, "t_end_s": 515.0},
    {"id": "dragon_teamfight", "label": "Infernal Drake 5v5", "t_game_s": 920.0, "t_start_s": 920.0, "t_end_s": 970.5},
    {"id": "instant_replay", "label": "Instant Replay + Auto-Abort", "t_game_s": 971.0, "t_start_s": 971.0, "t_end_s": 1014.0},
    {"id": "baron_powerplay", "label": "Baron Power Play", "t_game_s": 1220.0, "t_start_s": 1220.0, "t_end_s": 1308.0},
    {"id": "elder_finale", "label": "Elder Ace Finale", "t_game_s": 1650.0, "t_start_s": 1650.0, "t_end_s": 1728.0},
]

FEARLESS_BURNED = [
    "Gnar", "Sejuani", "Ahri", "Xayah", "Rakan",
    "Renekton", "Maokai", "Syndra", "Varus", "Alistar",
]

# Native Shark Gaming-Ligaen S10 Div 2 Matchup: Blue = AaB CDEFG, Red = Whisky
ROSTER_SPEC: List[Dict[str, Any]] = [
    # Blue (slots 0..4) — AaB CDEFG (AaB)
    {"slot": 0, "team": "blue", "role": "TOP", "name": "Marc1305", "riot": "Marc1305#EUW", "champ": "K'Sante", "key": "KSante", "summs": [("Flash", "SummonerFlash"), ("Teleport", "SummonerTeleport")], "keystone": "Grasp of the Undying", "pos": (0.20, 0.80)},
    {"slot": 1, "team": "blue", "role": "JUNGLE", "name": "De Lasson", "riot": "De Lasson#EUW", "champ": "Viego", "key": "Viego", "summs": [("Flash", "SummonerFlash"), ("Smite", "SummonerSmite")], "keystone": "Conqueror", "pos": (0.34, 0.56)},
    {"slot": 2, "team": "blue", "role": "MIDDLE", "name": "Magneficents", "riot": "Magneficents#EUW", "champ": "Azir", "key": "Azir", "summs": [("Flash", "SummonerFlash"), ("Teleport", "SummonerTeleport")], "keystone": "Conqueror", "pos": (0.48, 0.50)},
    {"slot": 3, "team": "blue", "role": "BOTTOM", "name": "Underhylermanden", "riot": "Underhylermanden#EUW", "champ": "Kai'Sa", "key": "Kaisa", "summs": [("Flash", "SummonerFlash"), ("Barrier", "SummonerBarrier")], "keystone": "Lethal Tempo", "pos": (0.76, 0.22)},
    {"slot": 4, "team": "blue", "role": "UTILITY", "name": "Enimicus", "riot": "Enimicus#EUW", "champ": "Nautilus", "key": "Nautilus", "summs": [("Flash", "SummonerFlash"), ("Ignite", "SummonerDot")], "keystone": "Aftershock", "pos": (0.73, 0.25)},
    # Red (slots 5..9) — Whisky (WHSK)
    {"slot": 5, "team": "red", "role": "TOP", "name": "Baunadós", "riot": "Baunadós#EUW", "champ": "Jax", "key": "Jax", "summs": [("Flash", "SummonerFlash"), ("Teleport", "SummonerTeleport")], "keystone": "Grasp of the Undying", "pos": (0.25, 0.84)},
    {"slot": 6, "team": "red", "role": "JUNGLE", "name": "Icelandic Hero", "riot": "Icelandic Hero#EUW", "champ": "Vi", "key": "Vi", "summs": [("Flash", "SummonerFlash"), ("Smite", "SummonerSmite")], "keystone": "Hail of Blades", "pos": (0.64, 0.44)},
    {"slot": 7, "team": "red", "role": "MIDDLE", "name": "SigginnV2", "riot": "SigginnV2#EUW", "champ": "Orianna", "key": "Orianna", "summs": [("Flash", "SummonerFlash"), ("Teleport", "SummonerTeleport")], "keystone": "Phase Rush", "pos": (0.53, 0.54)},
    {"slot": 8, "team": "red", "role": "BOTTOM", "name": "Meoki", "riot": "Meoki#EUW", "champ": "Jinx", "key": "Jinx", "summs": [("Flash", "SummonerFlash"), ("Barrier", "SummonerBarrier")], "keystone": "Lethal Tempo", "pos": (0.81, 0.26)},
    {"slot": 9, "team": "red", "role": "UTILITY", "name": "CatManiac", "riot": "CatManiac#EUW", "champ": "Rell", "key": "Rell", "summs": [("Flash", "SummonerFlash"), ("Ignite", "SummonerDot")], "keystone": "Glacial Augment", "pos": (0.79, 0.29)},
]


def _default_config() -> MatchConfig:
    return MatchConfig(
        league_name="SHARK GAMING-LIGAEN",
        league_logo_url="/assets/teams/shark_crest.png",
        league_wordmark_url="/assets/teams/shark_ligaen_white.png",
        match_label="2. DIVISION · RUNDE 2 · BO3",
        patch="26.22",
        series_format="BO3",
        game_number=2,
        hard_fearless=True,
        featured_team="Whisky",
        featured_player="SigginnV2",
        blue_team=TeamIdentity(
            tag="AaB",
            name="AaB CDEFG",
            logo_url="/assets/teams/aab_square.png",
            series_score=0,
            roster=[r["name"] for r in ROSTER_SPEC[:5]],
            color="#2B7FFF",
        ),
        red_team=TeamIdentity(
            tag="WHSK",
            name="Whisky",
            logo_url="/assets/teams/whsk.png",
            series_score=1,
            roster=[r["name"] for r in ROSTER_SPEC[5:]],
            color="#EE3E54",
        ),
        first_pick_side="blue",
        fearless_burned=list(FEARLESS_BURNED),
    )


# Exact 20-step Riot Pro Captain's Mode draft sequence, 3.0s per turn (2.0s hover + 1.0s lock)
# Tuple: (step_idx, start_s, phase_name, side, action_type, order_idx, champ_or_role_idx, champ_key)
_DRAFT_STEPS: List[Tuple[int, float, str, Literal["blue", "red"], Literal["ban", "pick"], int, Any, str]] = [
    # BAN_PHASE_1 (0-18s, 3s each: B1 -> R1 -> B2 -> R2 -> B3 -> R3)
    (0, 0.0, "BAN_PHASE_1", "blue", "ban", 0, "Rumble", "Rumble"),
    (1, 3.0, "BAN_PHASE_1", "red", "ban", 0, "Skarner", "Skarner"),
    (2, 6.0, "BAN_PHASE_1", "blue", "ban", 1, "Aurora", "Aurora"),
    (3, 9.0, "BAN_PHASE_1", "red", "ban", 1, "Yone", "Yone"),
    (4, 12.0, "BAN_PHASE_1", "blue", "ban", 2, "Nocturne", "Nocturne"),
    (5, 15.0, "BAN_PHASE_1", "red", "ban", 2, "Kalista", "Kalista"),
    # PICK_PHASE_1 (18-36s, 3s each, 1-2-2-1 snake, top-to-bottom slots 0..2)
    # payload = final_role_idx in ROSTER_SPEC (0..4 within team)
    (6, 18.0, "PICK_PHASE_1", "blue", "pick", 0, 2, "Azir"),      # B1 Azir (MID)
    (7, 21.0, "PICK_PHASE_1", "red", "pick", 0, 1, "Vi"),         # R1 Vi (JGL)
    (8, 24.0, "PICK_PHASE_1", "red", "pick", 1, 2, "Orianna"),    # R2 Orianna (MID)
    (9, 27.0, "PICK_PHASE_1", "blue", "pick", 1, 3, "Kaisa"),     # B2 Kai'Sa (BOT)
    (10, 30.0, "PICK_PHASE_1", "blue", "pick", 2, 4, "Nautilus"), # B3 Nautilus (SUP)
    (11, 33.0, "PICK_PHASE_1", "red", "pick", 2, 3, "Jinx"),      # R3 Jinx (BOT)
    # BAN_PHASE_2 (36-48s, 3s each — RED bans first: R4 -> B4 -> R5 -> B5)
    (12, 36.0, "BAN_PHASE_2", "red", "ban", 3, "Braum", "Braum"),
    (13, 39.0, "BAN_PHASE_2", "blue", "ban", 3, "Lulu", "Lulu"),
    (14, 42.0, "BAN_PHASE_2", "red", "ban", 4, "Poppy", "Poppy"),
    (15, 45.0, "BAN_PHASE_2", "blue", "ban", 4, "Corki", "Corki"),
    # PICK_PHASE_2 (48-60s, 3s each — RED picks first, 1-2-1 snake, slots 3..4)
    (16, 48.0, "PICK_PHASE_2", "red", "pick", 3, 4, "Rell"),      # R4 Rell (SUP)
    (17, 51.0, "PICK_PHASE_2", "blue", "pick", 3, 1, "Viego"),    # B4 Viego (JGL)
    (18, 54.0, "PICK_PHASE_2", "blue", "pick", 4, 0, "KSante"),   # B5 K'Sante (TOP)
    (19, 57.0, "PICK_PHASE_2", "red", "pick", 4, 0, "Jax"),       # R5 Jax (TOP)
]


def _make_draft_state(t: float) -> DraftState:
    """Progress through an authentic 20-step, 3.0s/turn Captain's Mode draft.

    - ``0..60s``: 20 sequential turns (2.0s active hover + 1.0s locked settle,
      ``timer_s`` ticking ``3 -> 2 -> 1``, ``active_slot`` set on every ban & pick).
      Picks occupy top-to-bottom slots ``0..4`` (``pick_order=1..5``, ``roles_confirmed=False``).
    - ``60..64s`` (``FINALIZATION``): Role swap completes (``roles_confirmed=True``),
      reordering all 10 picks into ``TOP, JUNGLE, MIDDLE, BOTTOM, UTILITY`` while
      preserving ``pick_order``.
    - ``64..68s`` (``COMPLETE``): 10-slice ``DRAFT COMPLETE`` showcase (``timer_s=0``).
    """
    role_names: Tuple[Literal["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"], ...] = (
        "TOP",
        "JUNGLE",
        "MIDDLE",
        "BOTTOM",
        "UTILITY",
    )

    roles_confirmed = t >= 60.0
    bans_b: List[str] = []
    bans_r: List[str] = []
    picks_b: List[DraftPick] = [
        DraftPick(slot_idx=i, pick_order=i + 1, player_name=f"Pick {i + 1}", role=role_names[i])
        for i in range(5)
    ]
    picks_r: List[DraftPick] = [
        DraftPick(slot_idx=i, pick_order=i + 1, player_name=f"Pick {i + 1}", role=role_names[i])
        for i in range(5)
    ]

    active_slot: Optional[ActiveDraftSlot] = None
    last_lock: Optional[ActiveDraftSlot] = None
    lock_seq = 0
    phase: str = "BAN_PHASE_1"
    timer_s: float = 3.0

    for step_idx, start_s, step_phase, side, action_type, order_idx, payload, ckey in _DRAFT_STEPS:
        lock_s = start_s + 2.0
        end_s = start_s + 3.0

        if t >= lock_s:
            # This step is locked in
            lock_seq += 1
            if action_type == "ban":
                if side == "blue":
                    bans_b.append(str(payload))
                else:
                    bans_r.append(str(payload))
                last_lock = ActiveDraftSlot(
                    side=side,
                    action_type="ban",
                    index=order_idx,
                    champion=str(payload),
                    champion_key=ckey,
                    player_name="AaB" if side == "blue" else "WHSK",
                    lock_seq=lock_seq,
                )
            else:
                role_idx = int(payload)
                spec = ROSTER_SPEC[role_idx if side == "blue" else 5 + role_idx]
                arr = picks_b if side == "blue" else picks_r
                arr[order_idx].player_name = spec["name"]
                arr[order_idx].role = spec["role"]
                arr[order_idx].champion = spec["champ"]
                arr[order_idx].champion_key = spec["key"]
                arr[order_idx].locked = True
                arr[order_idx].hovering = False
                last_lock = ActiveDraftSlot(
                    side=side,
                    action_type="pick",
                    index=order_idx,
                    champion=spec["champ"],
                    champion_key=spec["key"],
                    player_name=spec["name"],
                    lock_seq=lock_seq,
                )

            # During the 1.0s locked settle (lock_s <= t < end_s), keep phase & countdown=1
            if start_s <= t < end_s:
                phase = step_phase
                timer_s = max(1.0, float(math.ceil(end_s - t)))
                if action_type == "ban":
                    active_slot = ActiveDraftSlot(
                        side=side,
                        action_type="ban",
                        index=order_idx,
                        champion=str(payload),
                        champion_key=ckey,
                        player_name="AaB" if side == "blue" else "WHSK",
                        lock_seq=lock_seq,
                    )
                else:
                    role_idx = int(payload)
                    spec = ROSTER_SPEC[role_idx if side == "blue" else 5 + role_idx]
                    active_slot = ActiveDraftSlot(
                        side=side,
                        action_type="pick",
                        index=order_idx,
                        champion=spec["champ"],
                        champion_key=spec["key"],
                        player_name=spec["name"],
                        lock_seq=lock_seq,
                    )
        elif start_s <= t < lock_s:
            # Active hover window (2.0s): timer ticks 3 -> 2
            phase = step_phase
            timer_s = max(1.0, float(math.ceil(end_s - t)))
            if action_type == "ban":
                active_slot = ActiveDraftSlot(
                    side=side,
                    action_type="ban",
                    index=order_idx,
                    champion=str(payload),
                    champion_key=ckey,
                    player_name="AaB" if side == "blue" else "WHSK",
                    lock_seq=lock_seq,
                )
            else:
                role_idx = int(payload)
                spec = ROSTER_SPEC[role_idx if side == "blue" else 5 + role_idx]
                arr = picks_b if side == "blue" else picks_r
                arr[order_idx].player_name = spec["name"]
                arr[order_idx].role = spec["role"]
                arr[order_idx].champion = spec["champ"]
                arr[order_idx].champion_key = spec["key"]
                arr[order_idx].locked = False
                arr[order_idx].hovering = True
                active_slot = ActiveDraftSlot(
                    side=side,
                    action_type="pick",
                    index=order_idx,
                    champion=spec["champ"],
                    champion_key=spec["key"],
                    player_name=spec["name"],
                    lock_seq=lock_seq,
                )

    if roles_confirmed:
        # Role-swap reorder into final TOP, JUNGLE, MIDDLE, BOTTOM, UTILITY order
        blue_pick_order = {2: 1, 3: 2, 4: 3, 1: 4, 0: 5}
        red_pick_order = {1: 1, 2: 2, 3: 3, 4: 4, 0: 5}
        picks_b = [
            DraftPick(
                slot_idx=idx,
                pick_order=blue_pick_order[idx],
                player_name=r["name"],
                role=r["role"],
                champion=r["champ"],
                champion_key=r["key"],
                locked=True,
                hovering=False,
            )
            for idx, r in enumerate(ROSTER_SPEC[:5])
        ]
        picks_r = [
            DraftPick(
                slot_idx=idx,
                pick_order=red_pick_order[idx],
                player_name=r["name"],
                role=r["role"],
                champion=r["champ"],
                champion_key=r["key"],
                locked=True,
                hovering=False,
            )
            for idx, r in enumerate(ROSTER_SPEC[5:])
        ]
        active_slot = None
        phase = "FINALIZATION" if t < 64.0 else "COMPLETE"
        timer_s = 0.0

    return DraftState(
        phase=phase,  # type: ignore[arg-type]
        skin="frame",
        first_pick_side="blue",
        timer_s=timer_s,
        post_draft_countdown_s=round(max(0.0, 68.0 - t), 1) if phase == "COMPLETE" else None,
        fearless_burned=list(FEARLESS_BURNED),
        bans_blue=bans_b,
        bans_red=bans_r,
        picks_blue=picks_b,
        picks_red=picks_r,
        active_slot=active_slot,
        last_lock_in=last_lock,
        roles_confirmed=roles_confirmed,
        draft_verdict={
            "winner_side": "red",
            "edge_pp": 3.8,
            "headline": "WHSK DRAFT EDGE +3.8%",
            "blue_identity": "Skirmish Reset · Front-to-Back",
            "red_identity": "Wombo Engage · Hypercarry Reset",
            "damage_mix": {
                "blue": {"physical": 0.52, "magic": 0.40, "true": 0.08},
                "red": {"physical": 0.58, "magic": 0.34, "true": 0.08},
            },
        },
        xelo_preview={
            "p_blue": 0.432,
            "p_red": 0.568,
            "elo_gap": -48,
            "p_series_blue": 0.22,
            "note": "WHSK leads Bo3 1-0",
        },
        game_plan_preview={
            "curves": {
                "blue": {"early": 0.48, "mid": 0.54, "late": 0.62},
                "red": {"early": 0.52, "mid": 0.61, "late": 0.68},
            },
            "identities": {
                "blue": ["Skirmish Reset (Viego)", "Front-to-Back Azir + Kai'Sa"],
                "red": ["Wombo Engage (Vi + Rell + Orianna)", "Hypercarry Reset (Jinx)"],
            },
            "clash_notes": [
                "WHSK spikes hard at 2-item Orianna + Jinx teamfights",
                "Watch Icelandic Hero Vi R -> SigginnV2 Shockwave around Grubs & Drake",
            ],
        },
    )


def _base_players(t: float) -> List[PlayerFrame]:
    """Synthesize realistic level/CS/gold/item progression at game clock ``t``."""
    mins = max(0.0, t / 60.0)
    players: List[PlayerFrame] = []
    # (slot, [(t_buy, item_id), ...]) — Blue (AaB) 0..4, Red (WHSK) 5..9
    items_map = {
        0: [(0, 1054), (420, 3111), (700, 3068), (1180, 6665), (1560, 3075)],  # Marc1305 K'Sante
        1: [(0, 1101), (420, 3111), (680, 3153), (1160, 3078), (1540, 3053)],  # De Lasson Viego
        2: [(0, 1056), (410, 3020), (650, 3115), (1120, 3089), (1520, 3157)],  # Magneficents Azir
        3: [(0, 1055), (440, 3006), (720, 3124), (1150, 3085), (1500, 3031)],  # Underhylermanden Kai'Sa
        4: [(0, 3865), (460, 3111), (860, 3190), (1350, 3109)],                # Enimicus Nautilus
        5: [(0, 1055), (420, 3111), (660, 3078), (1100, 3161), (1500, 3053)],  # Baunadós Jax
        6: [(0, 1102), (420, 3111), (690, 3071), (1140, 3053), (1550, 3190)],  # Icelandic Hero Vi
        7: [(0, 1056), (400, 3020), (630, 6655), (1080, 3089), (1480, 3157)],  # SigginnV2 Orianna
        8: [(0, 1055), (430, 3006), (690, 3031), (930, 3085), (1440, 3036)],   # Meoki Jinx
        9: [(0, 3865), (450, 3111), (840, 3190), (1320, 3109)],                # CatManiac Rell
    }

    for r in ROSTER_SPEC:
        slot = r["slot"]
        is_sup = r["role"] == "UTILITY"
        is_jg = r["role"] == "JUNGLE"
        lvl_rate = 0.54 if not is_sup else 0.42
        level = max(1, min(18, int(1 + mins * lvl_rate)))
        # 2026 Top Role Quest level cap 20 after 26m
        if r["role"] == "TOP" and mins >= 26.0 and r["team"] == "red":
            level = 19
        cs_rate = 1.4 if is_sup else (6.5 if is_jg else 8.8)
        if r["team"] == "red" and mins > 10.0:
            cs_rate *= 1.05
        cs = int(max(0.0, (mins - 1.3) * cs_rate))
        gold_est = int(500 + mins * (240 if is_sup else 415) + (180 if r["team"] == "red" and mins > 15 else 0))
        items = [iid for tb, iid in items_map[slot] if t >= tb]
        role_quest_done = (mins >= 14.5 and r["team"] == "red") or (mins >= 15.8 and r["team"] == "blue")
        rq_labels = {"TOP": "L20", "JUNGLE": "SMITE 1400", "MIDDLE": "T3 BOOTS", "BOTTOM": "7TH SLOT", "UTILITY": "WARD+"}
        hx, hy = r["pos"]
        jitter_x = 0.015 * math.sin(t * 0.25 + slot)
        jitter_y = 0.015 * math.cos(t * 0.21 + slot * 1.3)

        players.append(
            PlayerFrame(
                slot=slot,
                team=r["team"],
                role=r["role"],
                riot_id=r["riot"],
                display_name=r["name"],
                champion=r["champ"],
                champion_key=r["key"],
                level=level,
                cs=cs,
                ward_score=round(mins * (1.8 if is_sup else 0.55), 1),
                items=items,
                trinket=3364 if is_sup or is_jg else 3340,
                role_quest_done=role_quest_done,
                role_quest_label=rq_labels[r["role"]] if role_quest_done else None,
                keystone=r["keystone"],
                gold_est=gold_est,
                hp_pct=0.96,
                max_hp_est=620.0 + 108.0 * (level - 1) + (280.0 if r["role"] in ("TOP", "UTILITY") else 90.0) * max(0, len(items) - 2),
                mana_pct=0.88,
                ult_ready=(level >= 6),
                summs=[
                    SummonerSpellState(name=sn, icon_key=sk, ready=True, cd_s=0.0, max_cd_s=300.0 if sn == "Flash" else 240.0)
                    for sn, sk in r["summs"]
                ],
                pos_norm=(round(max(0.05, min(0.95, hx + jitter_x)), 3), round(max(0.05, min(0.95, hy + jitter_y)), 3)),
            )
        )
    return players


def _move_toward(p: PlayerFrame, tx: float, ty: float, alpha: float) -> None:
    if p.pos_norm is None:
        p.pos_norm = (tx, ty)
        return
    x, y = p.pos_norm
    p.pos_norm = (round(x + (tx - x) * alpha, 3), round(y + (ty - y) * alpha, 3))


def generate_whisky_match(out_path: Path = DEFAULT_SIM_PATH) -> Path:
    """Generate the deterministic Shark Gaming-Ligaen simulation NDJSON file."""
    cfg = _default_config()
    lines: List[str] = []

    header = {
        "type": "meta",
        "schema": "1.0",
        "match_id": "shark_s10_div2_aab_vs_whisky_g2",
        "patch": "26.22",
        "seed": 20261213,
        "featured_player": cfg.featured_player,
        "config": cfg.model_dump(),
        "chapters": CHAPTERS,
    }
    lines.append(json.dumps(header, ensure_ascii=False))

    ev_id = 0

    def add_event(t: float, name: str, payload: Dict[str, Any], chapter: str) -> None:
        nonlocal ev_id
        ev_id += 1
        lines.append(
            json.dumps(
                {
                    "type": "event",
                    "chapter": chapter,
                    "event": GameEvent(t_game_s=round(t, 2), event_id=ev_id, event_name=name, payload=payload).model_dump(),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )

    def add_tick(frame: TelemetryFrame, chapter: str, draft: Optional[DraftState] = None) -> None:
        rec: Dict[str, Any] = {
            "type": "tick",
            "chapter": chapter,
            "frame": frame.model_dump(),
        }
        if draft is not None:
            rec["draft"] = draft.model_dump()
        lines.append(json.dumps(rec, ensure_ascii=False, separators=(",", ":")))

    # Running cumulative scoreboard tallies: Blue = AaB, Red = Whisky (WHSK)
    state_blue = {"kills": 0, "towers": 0, "inhibs": 0, "drakes": [], "grubs": 0, "heralds": 0, "barons": 0, "elders": 0, "bonus_gold": 0}
    state_red = {"kills": 0, "towers": 0, "inhibs": 0, "drakes": [], "grubs": 0, "heralds": 0, "barons": 0, "elders": 0, "bonus_gold": 0}
    player_kda: Dict[int, List[int]] = {i: [0, 0, 0] for i in range(10)}

    def build_frame(
        t: float,
        phase: str,
        wp_blue: float,
        wp_driver: str,
        objectives: ObjectiveState,
        *,
        baron_rem_r: float = 0.0,
        elder_rem_r: float = 0.0,
    ) -> TelemetryFrame:
        players = _base_players(t)
        for p in players:
            k, d, a = player_kda[p.slot]
            p.kills, p.deaths, p.assists = k, d, a
            p.gold_est += k * 300 + a * 120
        b_gold = sum(p.gold_est for p in players if p.team == "blue") + state_blue["bonus_gold"]
        r_gold = sum(p.gold_est for p in players if p.team == "red") + state_red["bonus_gold"]
        blue_tf = TeamFrame(
            side="blue",
            tag="AaB",
            name="AaB CDEFG",
            logo_url="/assets/teams/aab_square.png",
            series_score=0,
            gold=b_gold,
            kills=state_blue["kills"],
            towers=state_blue["towers"],
            inhibs=state_blue["inhibs"],
            drakes=list(state_blue["drakes"]),
            grubs=state_blue["grubs"],
            heralds=state_blue["heralds"],
            barons=state_blue["barons"],
            elders=state_blue["elders"],
            role_quests_done=[p.role for p in players if p.team == "blue" and p.role_quest_done],
        )
        red_tf = TeamFrame(
            side="red",
            tag="WHSK",
            name="Whisky",
            logo_url="/assets/teams/whsk.png",
            series_score=1,
            gold=r_gold,
            kills=state_red["kills"],
            towers=state_red["towers"],
            inhibs=state_red["inhibs"],
            drakes=list(state_red["drakes"]),
            soul_type="Infernal" if len(state_red["drakes"]) >= 4 else None,
            grubs=state_red["grubs"],
            heralds=state_red["heralds"],
            barons=state_red["barons"],
            elders=state_red["elders"],
            baron_buff_rem_s=baron_rem_r,
            elder_buff_rem_s=elder_rem_r,
            role_quests_done=[p.role for p in players if p.team == "red" and p.role_quest_done],
        )
        return TelemetryFrame(
            t_game_s=round(t, 2),
            t_wall_ms=int(t * 1000),
            game_phase=phase,  # type: ignore[arg-type]
            blue=blue_tf,
            red=red_tf,
            players=players,
            objectives=objectives,
            win_prob_blue=round(max(0.02, min(0.98, wp_blue)), 4),
            win_prob_driver=wp_driver,
            source_health={"liveclient": True, "cv_sidebar": True, "cv_minimap": True, "ocr_gold": True, "draft": True},
        )

    # ------------------------------------------------------------------
    # CHAPTER 1: DRAFT (0s .. 68s, 1.0s step — 20 turns x 3.0s + 4s FINALIZATION + 4s COMPLETE)
    # ------------------------------------------------------------------
    for sec in range(0, 69):
        t = float(sec)
        obj = ObjectiveState(next_drake_type="Infernal", next_drake_eta_s=300.0, top_pit_type="GRUBS", top_pit_eta_s=480.0)
        fr = build_frame(t, "DRAFT", 0.432, "WHSK Draft Edge · Wombo Engage", obj)
        add_tick(fr, "draft", draft=_make_draft_state(t))

    # ------------------------------------------------------------------
    # CHAPTER 1B: LOADING / SPECTATOR DELAY (68.5s .. 74.5s, 1.0s step)
    # ------------------------------------------------------------------
    final_draft = _make_draft_state(68.0)
    for step_idx in range(7):
        t = 68.5 + step_idx * 1.0
        obj = ObjectiveState(next_drake_type="Infernal", next_drake_eta_s=300.0, top_pit_type="GRUBS", top_pit_eta_s=480.0)
        fr = build_frame(t, "DRAFT", 0.432, "Spectator Delay · Loading Into Rift", obj)
        add_tick(fr, "loading", draft=final_draft)

    # ------------------------------------------------------------------
    # CHAPTER 2: EARLY LULL & LANE POKE NON-TRIGGER TEST (80s .. 148s, 1.0s step)
    # ------------------------------------------------------------------
    for sec in range(80, 149):
        t = float(sec)
        obj = ObjectiveState(next_drake_type="Infernal", next_drake_eta_s=max(0.0, 300.0 - t), top_pit_type="GRUBS", top_pit_eta_s=max(0.0, 480.0 - t))
        fr = build_frame(t, "EARLY", 0.44 + 0.01 * math.sin(t / 40.0), "WHSK Draft Edge · Early Mid Priority", obj)
        # 1v1 mid poke at 120..126s — MUST NOT trigger Teamfight Overlay!
        if 120 <= sec <= 126:
            fr.players[2].hp_pct = round(0.95 - 0.03 * (sec - 119), 2)
            fr.players[7].hp_pct = round(0.95 - 0.035 * (sec - 119), 2)
        if sec == 142:
            add_event(
                t,
                "FunnyComms",
                {
                    "title": "BLAST CONE BETRAYAL",
                    "label": "Icelandic Hero Blast Cones Baunadós into enemy tower",
                    "speakers": ["Icelandic Hero", "Baunadós", "SigginnV2", "Meoki"],
                    "transcript": "\"NOOO WHY DID YOU HIT THE PLANT?!\" — *entire Whisky voice channel loses it*",
                    "peak_db": 13.4,
                },
                "early_lull",
            )
        add_tick(fr, "early_lull")

    # ------------------------------------------------------------------
    # CHAPTER 3: FIRST BLOOD MID GANK (210s .. 248s, 0.5s step) — WHSK gets First Blood
    # ------------------------------------------------------------------
    for i in range(77):
        t = 210.0 + i * 0.5
        obj = ObjectiveState(next_drake_type="Infernal", next_drake_eta_s=max(0.0, 300.0 - t), top_pit_type="GRUBS", top_pit_eta_s=max(0.0, 480.0 - t))
        wp = 0.43 if t < 224.0 else 0.385
        fr = build_frame(t, "EARLY", wp, "First Blood Mid · WHSK Early Tempo", obj)
        if 216.0 <= t <= 226.0:
            _move_toward(fr.players[6], 0.51, 0.52, 0.85)  # Icelandic Hero (WHSK JGL)
            _move_toward(fr.players[7], 0.51, 0.52, 0.85)  # SigginnV2 (WHSK MID)
            _move_toward(fr.players[2], 0.52, 0.53, 0.85)  # Magneficents (AaB MID)
            prog = min(1.0, (t - 218.0) / 6.0) if t >= 218.0 else 0.0
            fr.players[2].hp_pct = round(max(0.0, 0.92 - prog * 0.92), 2)
            fr.players[7].hp_pct = round(max(0.58, 0.94 - prog * 0.30), 2)
            if t >= 221.0:
                fr.players[2].summs[0].ready = False
                fr.players[2].summs[0].cd_s = 295.0
        if t >= 224.0:
            fr.players[2].is_dead = True
            fr.players[2].hp_pct = 0.0
            fr.players[2].respawn_s = max(0.0, 14.0 - (t - 224.0))
        if abs(t - 224.0) < 0.01:
            state_red["kills"] += 1
            state_red["bonus_gold"] += 400
            player_kda[7][0] += 1  # SigginnV2 kill
            player_kda[6][2] += 1  # Icelandic Hero assist
            player_kda[2][1] += 1  # Magneficents death
            add_event(t, "FirstBlood", {"KillerName": "SigginnV2#EUW", "VictimName": "Magneficents#EUW"}, "first_blood")
            add_event(t, "ChampionKill", {"KillerName": "SigginnV2#EUW", "VictimName": "Magneficents#EUW", "Assisters": ["Icelandic Hero#EUW"], "first_blood": True}, "first_blood")
        add_tick(fr, "first_blood")

    # ------------------------------------------------------------------
    # CHAPTER 4: VOIDGRUBS 4v4 FIGHT (450s .. 515s, 0.5s step) — WHSK wins 2-for-1 + Grubs
    # ------------------------------------------------------------------
    state_blue["drakes"].append("Ocean")  # AaB traded Drake 1 around 6:00
    for i in range(131):
        t = 450.0 + i * 0.5
        grubs_eta = max(0.0, 480.0 - t)
        obj = ObjectiveState(
            next_drake_type="Infernal",
            next_drake_eta_s=max(0.0, 660.0 - t),
            top_pit_type="GRUBS",
            top_pit_eta_s=grubs_eta if t < 496.0 else 404.0,
            top_pit_alive=(480.0 <= t < 496.0),
            contested_precursor=(455.0 <= t <= 488.0),
            precursor_label="BOTH SIDES CONVERGING · GRUBS" if 455.0 <= t <= 488.0 else None,
        )
        wp = 0.40 if t < 492.0 else 0.325
        fr = build_frame(t, "EARLY", wp, "Voidgrubs Control · WHSK Topside Priority", obj)

        # Converge Top/Jg/Mid/Sup around Top Pit (0.34, 0.68)
        if 472.0 <= t <= 496.0:
            alpha = min(1.0, (t - 472.0) / 8.0)
            for s in (0, 1, 2, 4, 5, 6, 7, 9):
                _move_toward(fr.players[s], 0.34 + (0.02 if s >= 5 else -0.02), 0.68, alpha)

        # Intense 4v4 fight 481.0 .. 495.0s
        if 481.0 <= t <= 495.0:
            p_prog = min(1.0, (t - 481.0) / 10.0)
            fr.players[0].hp_pct = round(max(0.28, 0.96 - p_prog * 0.66), 2)
            fr.players[1].hp_pct = round(max(0.0, 0.95 - p_prog * 1.35), 2)   # De Lasson dies @ 488s
            fr.players[2].hp_pct = round(max(0.35, 0.95 - p_prog * 0.58), 2)
            fr.players[4].hp_pct = round(max(0.0, 0.94 - p_prog * 1.05), 2)   # Enimicus dies @ 491.5s
            fr.players[5].hp_pct = round(max(0.32, 0.96 - p_prog * 0.62), 2)
            fr.players[6].hp_pct = round(max(0.24, 0.95 - p_prog * 0.70), 2)
            fr.players[7].hp_pct = round(max(0.55, 0.96 - p_prog * 0.38), 2)
            fr.players[9].hp_pct = round(max(0.0, 0.94 - p_prog * 1.15), 2)   # CatManiac dies @ 489.5s

            if t >= 482.5:
                for s in (1, 2, 4, 6, 7, 9):
                    fr.players[s].ult_ready = False
                    fr.players[s].ult_cd_s = 85.0
                fr.players[1].summs[0].ready = False
                fr.players[6].summs[0].ready = False
            dmg_vals = {0: 1620, 1: 1480, 2: 2290, 4: 810, 5: 1850, 6: 2140, 7: 3120, 9: 920}
            for s, dv in dmg_vals.items():
                fr.players[s].dmg_fight_exact = round(dv * p_prog, 1)

        if t >= 488.0:
            fr.players[1].is_dead = True; fr.players[1].hp_pct = 0.0; fr.players[1].respawn_s = max(0.0, 22.0 - (t - 488.0))
        if t >= 489.5:
            fr.players[9].is_dead = True; fr.players[9].hp_pct = 0.0; fr.players[9].respawn_s = max(0.0, 20.0 - (t - 489.5))
        if t >= 491.5:
            fr.players[4].is_dead = True; fr.players[4].hp_pct = 0.0; fr.players[4].respawn_s = max(0.0, 20.0 - (t - 491.5))

        if abs(t - 488.0) < 0.01:
            state_red["kills"] += 1
            player_kda[6][0] += 1; player_kda[7][2] += 1; player_kda[5][2] += 1; player_kda[1][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "Icelandic Hero#EUW", "VictimName": "De Lasson#EUW", "Assisters": ["SigginnV2#EUW", "Baunadós#EUW"]}, "grubs_fight")
        if abs(t - 489.5) < 0.01:
            state_blue["kills"] += 1
            player_kda[2][0] += 1; player_kda[4][2] += 1; player_kda[9][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "Magneficents#EUW", "VictimName": "CatManiac#EUW", "Assisters": ["Enimicus#EUW"]}, "grubs_fight")
        if abs(t - 491.5) < 0.01:
            state_red["kills"] += 1
            state_red["bonus_gold"] += 1100
            player_kda[7][0] += 1; player_kda[5][2] += 1; player_kda[6][2] += 1; player_kda[4][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "SigginnV2#EUW", "VictimName": "Enimicus#EUW", "Assisters": ["Baunadós#EUW", "Icelandic Hero#EUW"]}, "grubs_fight")
        if abs(t - 495.5) < 0.01:
            state_red["grubs"] = 3
            add_event(t, "HordeKill", {"KillerName": "Icelandic Hero#EUW", "Count": 3}, "grubs_fight")

        add_tick(fr, "grubs_fight")

    # ------------------------------------------------------------------
    # CHAPTER 5 & 6: INFERNAL DRAKE 5v5 -> INSTANT REPLAY + MID-REPLAY AUTO-ABORT
    # (920s .. 1014s, 0.5s step)
    # ------------------------------------------------------------------
    state_red["drakes"] = ["Infernal", "Hextech"]
    state_red["towers"] = 2
    state_blue["towers"] = 1
    state_red["heralds"] = 1

    for i in range(189):
        t = 920.0 + i * 0.5
        chapter = "dragon_teamfight" if t <= 970.5 else "instant_replay"
        drake_eta = max(0.0, 945.0 - t) if t < 962.0 else max(0.0, 1262.0 - t)
        obj = ObjectiveState(
            next_drake_type="Infernal",
            next_drake_eta_s=drake_eta,
            drake_alive=(945.0 <= t < 962.0),
            soul_point_team="red" if t >= 962.0 else None,
            top_pit_type="BARON",
            top_pit_eta_s=max(0.0, 1200.0 - t),
            contested_precursor=(925.0 <= t <= 955.0),
            precursor_label="SOUL POINT SETUP · INFERNAL DRAGON" if 925.0 <= t <= 955.0 else None,
        )
        wp = 0.36 if t < 955.0 else (0.235 if t < 988.0 else 0.285)
        driver = (
            "WHSK Infernal Soul Point · 2-Item Jinx Spike"
            if t < 988.0
            else "AaB Mid Shutdown · Still WHSK Soul Point"
        )
        fr = build_frame(t, "MID", wp, driver, obj)

        if abs(t - 928.0) < 0.01:
            add_event(
                t,
                "ItemCompleted",
                {
                    "item_id": 3085,
                    "item_name": "Runaan's Hurricane",
                    "price": 2650,
                    "player_name": "Meoki#EUW",
                    "champion": "Jinx",
                    "champion_key": "Jinx",
                    "team": "red",
                    "impact_label": "+2.4% Win Prob",
                },
                chapter,
            )
        if abs(t - 934.0) < 0.01:
            add_event(
                t,
                "RoleQuestCompleted",
                {
                    "player_name": "SigginnV2#EUW",
                    "role": "MIDDLE",
                    "reward": "TIER-3 BOOTS (+8% AP)",
                    "team": "red",
                    "champion_key": "Orianna",
                },
                chapter,
            )

        # Full 5v5 Dragon Teamfight (946.0 .. 962.0s) around Dragon Pit (0.67, 0.31)
        if 940.0 <= t <= 964.0:
            alpha = min(1.0, (t - 940.0) / 7.0)
            for p in fr.players:
                _move_toward(p, 0.67 + (0.025 if p.team == "red" else -0.025), 0.31, alpha)

        if 946.0 <= t <= 962.0:
            p_prog = min(1.0, (t - 946.0) / 12.0)
            hp_drops = {0: 1.15, 1: 1.25, 2: 1.10, 3: 1.05, 4: 0.64, 5: 0.58, 6: 0.98, 7: 0.35, 8: 0.28, 9: 0.68}
            for s, dr in hp_drops.items():
                fr.players[s].hp_pct = round(max(0.0, 0.96 - p_prog * dr), 2)
            if t >= 947.5:
                for s in range(10):
                    fr.players[s].ult_ready = False
                    fr.players[s].ult_cd_s = 78.0
                for s in (1, 2, 3, 6, 7):
                    fr.players[s].summs[0].ready = False
                    fr.players[s].summs[0].cd_s = 280.0
            exact_dmg = {0: 2150, 1: 2420, 2: 3310, 3: 2890, 4: 980, 5: 2840, 6: 2390, 7: 4680, 8: 5410, 9: 1120}
            for s, dv in exact_dmg.items():
                fr.players[s].dmg_fight_exact = round(dv * p_prog, 1)

        # Deaths from Dragon fight (AaB loses 4, WHSK loses Icelandic Hero)
        death_times = [(1, 952.0), (6, 954.0), (0, 955.5), (2, 957.0), (3, 959.0)]
        for s, dt in death_times:
            if dt <= t < dt + 32.0:
                fr.players[s].is_dead = True
                fr.players[s].hp_pct = 0.0
                fr.players[s].respawn_s = round(max(0.0, 32.0 - (t - dt)), 1)

        if abs(t - 952.0) < 0.01:
            state_red["kills"] += 1
            player_kda[7][0] += 1; player_kda[6][2] += 1; player_kda[9][2] += 1; player_kda[1][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "SigginnV2#EUW", "VictimName": "De Lasson#EUW", "Assisters": ["Icelandic Hero#EUW", "CatManiac#EUW"]}, chapter)
        if abs(t - 954.0) < 0.01:
            state_blue["kills"] += 1
            player_kda[2][0] += 1; player_kda[0][2] += 1; player_kda[6][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "Magneficents#EUW", "VictimName": "Icelandic Hero#EUW", "Assisters": ["Marc1305#EUW"]}, chapter)
        if abs(t - 955.5) < 0.01:
            state_red["kills"] += 1
            player_kda[8][0] += 1; player_kda[7][2] += 1; player_kda[5][2] += 1; player_kda[0][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "Meoki#EUW", "VictimName": "Marc1305#EUW", "Assisters": ["SigginnV2#EUW", "Baunadós#EUW"]}, chapter)
        if abs(t - 957.0) < 0.01:
            state_red["kills"] += 1
            player_kda[8][0] += 1; player_kda[9][2] += 1; player_kda[2][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "Meoki#EUW", "VictimName": "Magneficents#EUW", "Assisters": ["CatManiac#EUW"]}, chapter)
        if abs(t - 959.0) < 0.01:
            state_red["kills"] += 1
            state_red["bonus_gold"] += 2250
            player_kda[8][0] += 1; player_kda[7][2] += 1; player_kda[3][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "Meoki#EUW", "VictimName": "Underhylermanden#EUW", "Assisters": ["SigginnV2#EUW"]}, chapter)
            add_event(t, "Multikill", {"KillerName": "Meoki#EUW", "KillStreak": 3}, chapter)
        if abs(t - 961.5) < 0.01:
            state_red["drakes"].append("Infernal")
            add_event(t, "DragonKill", {"KillerName": "Meoki#EUW", "DragonType": "Infernal", "Stolen": False}, chapter)

        # Clean lull 965..984.5s -> InstantReplayController saves buffer, counts down 3s, enters Scene_Replay @ ~976s!
        # At 985.5..995.5s (MID-REPLAY!): AaB re-engages mid -> HARD AUTO-ABORT back to Scene_Live + 500g Shutdown Toast!
        if 985.5 <= t <= 995.5:
            for s in (1, 2, 3, 4, 5, 7, 8, 9):
                _move_toward(fr.players[s], 0.50, 0.50, 0.90)
            r_prog = min(1.0, (t - 985.5) / 4.5)
            fr.players[8].hp_pct = round(max(0.0, 0.92 - r_prog * 1.15), 2)   # Meoki caught by AaB
            fr.players[9].hp_pct = round(max(0.35, 0.92 - r_prog * 0.55), 2)
            fr.players[2].hp_pct = round(max(0.30, 0.94 - r_prog * 0.62), 2)
            fr.players[3].hp_pct = round(max(0.45, 0.94 - r_prog * 0.45), 2)
            if t >= 986.5:
                fr.players[2].ult_ready = False
                fr.players[4].ult_ready = False
            if t >= 989.0:
                fr.players[8].is_dead = True
                fr.players[8].hp_pct = 0.0
                fr.players[8].respawn_s = round(max(0.0, 34.0 - (t - 989.0)), 1)
            if abs(t - 989.0) < 0.01:
                state_blue["kills"] += 1
                state_blue["bonus_gold"] += 600
                player_kda[2][0] += 1; player_kda[4][2] += 1; player_kda[8][1] += 1
                add_event(
                    t,
                    "ChampionKill",
                    {
                        "KillerName": "Magneficents#EUW",
                        "VictimName": "Meoki#EUW",
                        "Assisters": ["Enimicus#EUW"],
                        "bounty_gold": 500,
                    },
                    chapter,
                )

        add_tick(fr, chapter)

    # ------------------------------------------------------------------
    # CHAPTER 7: BARON POWER PLAY (1220s .. 1308s, 0.5s step) — WHSK takes Baron
    # ------------------------------------------------------------------
    state_red["towers"] = 5
    state_blue["towers"] = 2
    for i in range(177):
        t = 1220.0 + i * 0.5
        baron_taken = t >= 1254.0
        baron_rem = max(0.0, 180.0 - (t - 1254.0)) if baron_taken else 0.0
        obj = ObjectiveState(
            next_drake_type="Infernal",
            next_drake_eta_s=max(0.0, 1262.0 - t),
            soul_point_team="red",
            top_pit_type="BARON",
            top_pit_eta_s=0.0 if not baron_taken else max(0.0, 360.0 - (t - 1254.0)),
            top_pit_alive=not baron_taken,
            contested_precursor=(1225.0 <= t <= 1252.0),
            precursor_label="BARON NASHOR CONTEST" if 1225.0 <= t <= 1252.0 else None,
        )
        wp = 0.26 if t < 1254.0 else max(0.09, 0.16 - (t - 1254.0) * 0.0009)
        if baron_taken and int(t) % 10 == 0 and abs(t - int(t)) < 0.01:
            state_red["bonus_gold"] += 320
        fr = build_frame(
            t,
            "MID",
            wp,
            "WHSK Baron Power Play · Siege & Snowball" if baron_taken else "Baron Pit Vision Control",
            obj,
            baron_rem_r=round(baron_rem, 1),
        )

        # Quick Baron fight 1236..1250s -> WHSK 3-for-0 + BaronKill @ 1254s
        if 1234.0 <= t <= 1254.0:
            for p in fr.players:
                _move_toward(p, 0.34, 0.69, 0.90)
        if 1236.0 <= t <= 1250.0:
            bp = min(1.0, (t - 1236.0) / 11.0)
            for s in (0, 1, 4):
                fr.players[s].hp_pct = round(max(0.0, 0.96 - bp * 1.15), 2)
            for s in (5, 6, 9):
                fr.players[s].hp_pct = round(max(0.42, 0.96 - bp * 0.52), 2)
            if t >= 1238.0:
                for s in (0, 1, 5, 6, 7, 9):
                    fr.players[s].ult_ready = False
            dmg_b = {0: 1940, 1: 1810, 2: 2350, 3: 2110, 4: 840, 5: 2920, 6: 2450, 7: 3980, 8: 4820, 9: 1050}
            for s, dv in dmg_b.items():
                fr.players[s].dmg_fight_exact = round(dv * bp, 1)

        for s, dt in ((1, 1244.0), (0, 1246.5), (4, 1249.0)):
            if dt <= t < dt + 38.0:
                fr.players[s].is_dead = True
                fr.players[s].hp_pct = 0.0
                fr.players[s].respawn_s = round(max(0.0, 38.0 - (t - dt)), 1)

        if abs(t - 1244.0) < 0.01:
            state_red["kills"] += 1
            player_kda[5][0] += 1; player_kda[6][2] += 1; player_kda[1][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "Baunadós#EUW", "VictimName": "De Lasson#EUW", "Assisters": ["Icelandic Hero#EUW"]}, "baron_powerplay")
        if abs(t - 1246.5) < 0.01:
            state_red["kills"] += 1
            player_kda[8][0] += 1; player_kda[7][2] += 1; player_kda[0][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "Meoki#EUW", "VictimName": "Marc1305#EUW", "Assisters": ["SigginnV2#EUW"]}, "baron_powerplay")
        if abs(t - 1249.0) < 0.01:
            state_red["kills"] += 1
            player_kda[7][0] += 1; player_kda[9][2] += 1; player_kda[4][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "SigginnV2#EUW", "VictimName": "Enimicus#EUW", "Assisters": ["CatManiac#EUW"]}, "baron_powerplay")
        if abs(t - 1254.0) < 0.01:
            state_red["barons"] += 1
            state_red["bonus_gold"] += 1500
            add_event(t, "BaronKill", {"KillerName": "Icelandic Hero#EUW", "Stolen": False}, "baron_powerplay")
        if abs(t - 1276.0) < 0.01:
            add_event(
                t,
                "FunnyComms",
                {
                    "title": "FLASH FOR THE CANNON",
                    "label": "CatManiac flashes over wall to secure Baron cannon minion",
                    "speakers": ["CatManiac", "Meoki", "SigginnV2"],
                    "transcript": "\"WORTH IT FOR THE MONTAGE! DON'T PING MY FLASH!\"",
                    "peak_db": 12.1,
                },
                "baron_powerplay",
            )
        if abs(t - 1290.0) < 0.01:
            state_red["towers"] += 1
            state_red["bonus_gold"] += 650
            add_event(t, "TurretKilled", {"KillerName": "Meoki#EUW"}, "baron_powerplay")
        if abs(t - 1304.0) < 0.01:
            state_red["towers"] += 1
            state_red["inhibs"] += 1
            state_red["bonus_gold"] += 550
            add_event(t, "InhibKilled", {"KillerName": "Baunadós#EUW"}, "baron_powerplay")

        add_tick(fr, "baron_powerplay")

    # ------------------------------------------------------------------
    # CHAPTER 8: ELDER DRAGON ACE FINALE (1650s .. 1728s, 0.5s step) — WHSK Victory!
    # ------------------------------------------------------------------
    state_red["drakes"] = ["Infernal", "Hextech", "Infernal", "Infernal"]  # Infernal Soul!
    for i in range(157):
        t = 1650.0 + i * 0.5
        elder_taken = t >= 1692.0
        elder_rem = max(0.0, 150.0 - (t - 1692.0)) if elder_taken else 0.0
        obj = ObjectiveState(
            next_drake_type="Elder",
            next_drake_eta_s=max(0.0, 1672.0 - t) if not elder_taken else 360.0,
            drake_alive=(1672.0 <= t < 1692.0),
            soul_point_team=None,
            top_pit_type="BARON",
            top_pit_eta_s=max(0.0, 1800.0 - t),
            contested_precursor=(1658.0 <= t <= 1692.0),
            precursor_label="ELDER DRAGON DECIDER" if 1658.0 <= t <= 1692.0 else None,
        )
        wp = 0.14 if t < 1685.0 else max(0.015, 0.08 - (t - 1685.0) * 0.0012)
        fr = build_frame(
            t,
            "LATE",
            wp,
            "ELDER DRAGON + ACE · WHSK Closing Push" if elder_taken else "WHSK Infernal Soul · Elder Setup",
            obj,
            elder_rem_r=round(elder_rem, 1),
        )

        if 1672.0 <= t <= 1696.0:
            for p in fr.players:
                _move_toward(p, 0.67, 0.31, 0.92)
        if 1676.0 <= t <= 1693.0:
            ep = min(1.0, (t - 1676.0) / 14.0)
            for s in (0, 1, 2, 3, 4):
                fr.players[s].hp_pct = round(max(0.0, 0.98 - ep * 1.18), 2)
            fr.players[9].hp_pct = round(max(0.0, 0.95 - ep * 1.15), 2)
            for s in (5, 6, 7, 8):
                fr.players[s].hp_pct = round(max(0.38, 0.98 - ep * 0.56), 2)
            if t >= 1677.5:
                for p in fr.players:
                    p.ult_ready = False
                    p.summs[0].ready = False
            dmg_e = {0: 3020, 1: 2940, 2: 4410, 3: 3880, 4: 1320, 5: 4120, 6: 3180, 7: 6420, 8: 7890, 9: 1540}
            for s, dv in dmg_e.items():
                fr.players[s].dmg_fight_exact = round(dv * ep, 1)

        elder_deaths = [(1, 1683.0), (9, 1685.0), (0, 1686.5), (4, 1688.0), (2, 1690.0), (3, 1691.5)]
        for s, dt in elder_deaths:
            if dt <= t:
                fr.players[s].is_dead = True
                fr.players[s].hp_pct = 0.0
                fr.players[s].respawn_s = round(max(0.0, 50.0 - (t - dt)), 1)

        if abs(t - 1683.0) < 0.01:
            state_red["kills"] += 1; player_kda[7][0] += 1; player_kda[1][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "SigginnV2#EUW", "VictimName": "De Lasson#EUW", "Assisters": ["Icelandic Hero#EUW", "CatManiac#EUW"]}, "elder_finale")
        if abs(t - 1685.0) < 0.01:
            state_blue["kills"] += 1; player_kda[3][0] += 1; player_kda[9][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "Underhylermanden#EUW", "VictimName": "CatManiac#EUW", "Assisters": ["Magneficents#EUW"]}, "elder_finale")
        if abs(t - 1686.5) < 0.01:
            state_red["kills"] += 1; player_kda[5][0] += 1; player_kda[0][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "Baunadós#EUW", "VictimName": "Marc1305#EUW", "Assisters": ["SigginnV2#EUW"]}, "elder_finale")
        if abs(t - 1688.0) < 0.01:
            state_red["kills"] += 1; player_kda[8][0] += 1; player_kda[4][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "Meoki#EUW", "VictimName": "Enimicus#EUW", "Assisters": ["Baunadós#EUW"]}, "elder_finale")
        if abs(t - 1690.0) < 0.01:
            state_red["kills"] += 1; player_kda[8][0] += 1; player_kda[2][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "Meoki#EUW", "VictimName": "Magneficents#EUW", "Assisters": ["SigginnV2#EUW"]}, "elder_finale")
        if abs(t - 1691.5) < 0.01:
            state_red["kills"] += 1; state_red["bonus_gold"] += 2600; player_kda[8][0] += 1; player_kda[3][1] += 1
            add_event(t, "ChampionKill", {"KillerName": "Meoki#EUW", "VictimName": "Underhylermanden#EUW", "Assisters": ["SigginnV2#EUW", "Baunadós#EUW"]}, "elder_finale")
            add_event(t, "Multikill", {"KillerName": "Meoki#EUW", "KillStreak": 3}, "elder_finale")
            add_event(t, "Ace", {"Acer": "Meoki#EUW", "AcingTeam": "WHISKY"}, "elder_finale")
        if abs(t - 1692.0) < 0.01:
            state_red["elders"] += 1
            add_event(t, "DragonKill", {"KillerName": "Icelandic Hero#EUW", "DragonType": "Elder", "Stolen": False}, "elder_finale")
        if abs(t - 1727.0) < 0.01:
            add_event(
                t,
                "GameEnd",
                {
                    "winner_side": "red",
                    "winner_tag": "WHSK",
                    "reason": "Nexus Destroyed",
                },
                "elder_finale",
            )

        add_tick(fr, "elder_finale")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


if __name__ == "__main__":
    p = generate_whisky_match()
    print(f"Generated {p} ({p.stat().st_size:,} bytes)")
