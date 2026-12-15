"""Vanguard-safe Riot Live Client Data API poller for Spectator Mode.

Polls official local loopback endpoints ONLY:
  - ``GET https://127.0.0.1:2999/liveclientdata/gamestats``
  - ``GET https://127.0.0.1:2999/liveclientdata/playerlist``
  - ``GET https://127.0.0.1:2999/liveclientdata/eventdata?eventID=<last>``

Never calls ``/activeplayer`` (returns 400 in Spectator mode) and never touches
process memory. Handles 2026 Patch 26.22 Role Quest item quirks (Top L20 cap,
Jungle Primal Smite, Mid T3 boots, Bot 7th-slot boots, Support ward upgrade)
and provides a Reconciled Gold Ledger Estimator constrained to OCR team gold.
"""
from __future__ import annotations

import logging
import time
import unicodedata
import warnings
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

import requests
import urllib3

from broadcast.models.adapters import BroadcastModels, OBJECTIVE_TIMERS_2026
from broadcast.schema import (
    GameEvent,
    InhibitorTimer,
    KillfeedEntry,
    MatchConfig,
    ObjectiveState,
    PlayerFrame,
    PortraitPopup,
    SummonerSpellState,
    TeamFrame,
    TelemetryFrame,
)
from broadcast.server.ddragon_cache import get_runes_map

# Suppress TLS warning for Riot's self-signed localhost cert on 127.0.0.1:2999
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

ROLE_ORDER: Tuple[Literal["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"], ...] = (
    "TOP",
    "JUNGLE",
    "MIDDLE",
    "BOTTOM",
    "UTILITY",
)
POS_MAP: Dict[str, Literal["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]] = {
    "TOP": "TOP",
    "JUNGLE": "JUNGLE",
    "MIDDLE": "MIDDLE",
    "MID": "MIDDLE",
    "BOTTOM": "BOTTOM",
    "BOT": "BOTTOM",
    "ADC": "BOTTOM",
    "UTILITY": "UTILITY",
    "SUPPORT": "UTILITY",
    "SUP": "UTILITY",
}

TRINKET_IDS = {3340, 3363, 3364, 3513}
BOOT_IDS = {1001, 3006, 3009, 3020, 3047, 3111, 3117, 3158, 3010, 3013}
T2_BOOT_IDS = {3006, 3009, 3020, 3047, 3111, 3117, 3158, 3010, 3013}
SUPPORT_UPGRADED_IDS = {3869, 3870, 3871, 3876, 3877}
JUNGLE_PET_IDS = {1101, 1102, 1103}
INHIB_RESPAWN_S = 300.0
LEVEL_POPUP_MILESTONES = (6, 11, 16)
POPUP_LIFETIME_S = 4.5
KILLFEED_WINDOW_S = 8.0

SUMMONER_DEFAULT_CD = {
    "Flash": 300.0,
    "Teleport": 300.0,
    "Unleashed Teleport": 240.0,
    "Ignite": 180.0,
    "Exhaust": 210.0,
    "Heal": 240.0,
    "Barrier": 180.0,
    "Ghost": 210.0,
    "Cleanse": 210.0,
    "Smite": 90.0,
}

DRAGON_TYPE_NORM = {
    "Fire": "Infernal",
    "Infernal": "Infernal",
    "Water": "Ocean",
    "Ocean": "Ocean",
    "Earth": "Mountain",
    "Mountain": "Mountain",
    "Air": "Cloud",
    "Cloud": "Cloud",
    "Hextech": "Hextech",
    "Chemtech": "Chemtech",
    "Elder": "Elder",
}
DRAGON_TYPE_NORM_LOWER = {k.lower(): v for k, v in DRAGON_TYPE_NORM.items()}


def _strip_riot_tag(name: str) -> str:
    return str(name or "").split("#", 1)[0].strip()


def _norm_player_key(name: str) -> str:
    """NFKC case-insensitive, whitespace-collapsed player lookup key (handles Nordic chars & #TAGs)."""
    txt = unicodedata.normalize("NFKC", str(name or ""))
    return " ".join(txt.strip().lower().split())


def _parse_inhib_spec(raw_name: Any) -> Optional[Tuple[Literal["blue", "red"], Literal["TOP", "MID", "BOT"]]]:
    """Parse Riot inhibitor identifier (e.g. ``Barracks_T1_L1`` -> ``('blue', 'TOP')``).

    Mapping: ``T1`` = Blue inhibitor, ``T2`` = Red inhibitor; ``L1`` = TOP, ``C1`` = MID, ``R1`` = BOT.
    """
    s = str(raw_name or "").strip().upper()
    if not s:
        return None
    team: Optional[Literal["blue", "red"]] = None
    if "_T1_" in s or "T1_" in s or "BLUE" in s or "ORDER" in s:
        team = "blue"
    elif "_T2_" in s or "T2_" in s or "RED" in s or "CHAOS" in s:
        team = "red"
    if team is None:
        return None
    lane: Optional[Literal["TOP", "MID", "BOT"]] = None
    if "_L" in s or "TOP" in s:
        lane = "TOP"
    elif "_C" in s or "MID" in s:
        lane = "MID"
    elif "_R" in s or "BOT" in s:
        lane = "BOT"
    if lane is None:
        return None
    return (team, lane)


def _extract_rune_name_and_id(val: Any) -> Tuple[str, str]:
    if isinstance(val, dict):
        name = str(val.get("displayName") or val.get("name") or "").strip()
        rid = str(val.get("id") or "").strip()
        return name, rid
    if isinstance(val, str):
        return val.strip(), ""
    return "", ""


def _lookup_rune_icon(runes_map: Dict[str, str], name: str, rid: str = "") -> str:
    if not runes_map:
        return ""
    for cand in (name.strip().lower(), "".join(c for c in name.lower() if c.isalnum()), rid.strip()):
        if cand and cand in runes_map:
            return runes_map[cand]
    return ""


def _game_phase(t_game_s: float) -> Literal["DRAFT", "EARLY", "MID", "LATE", "POST"]:
    if t_game_s < 840.0:
        return "EARLY"
    if t_game_s < 1500.0:
        return "MID"
    return "LATE"


class ReconciledGoldEstimator:
    """Estimates per-player gold from items + CS + KDA + passive income,
    then proportionally reconciles team totals to exact OCR team gold."""

    def __init__(self) -> None:
        self._last_gold: Dict[int, int] = {i: 500 for i in range(10)}
        self._had_boots: Dict[int, bool] = {i: False for i in range(10)}
        self._had_jungle_pet: Dict[int, bool] = {i: False for i in range(10)}
        self._role_quest_done: Dict[int, Optional[str]] = {i: None for i in range(10)}

    def reset(self) -> None:
        self._last_gold = {i: 500 for i in range(10)}
        self._had_boots = {i: False for i in range(10)}
        self._had_jungle_pet = {i: False for i in range(10)}
        self._role_quest_done = {i: None for i in range(10)}

    def detect_role_quest(
        self,
        slot: int,
        role: str,
        level: int,
        cs: int,
        item_ids: Sequence[int],
        t_game_s: float,
    ) -> Tuple[bool, Optional[str]]:
        """Detect 2026 Patch 26.22 Role Quest completions (and track boot/pet quirks)."""
        id_set = set(item_ids)
        if id_set & BOOT_IDS:
            self._had_boots[slot] = True
        if id_set & JUNGLE_PET_IDS:
            self._had_jungle_pet[slot] = True

        existing = self._role_quest_done.get(slot)
        if existing:
            return True, existing

        label: Optional[str] = None
        if role == "TOP" and (level >= 19 or (t_game_s >= 900.0 and level >= 15 and cs >= 140)):
            label = "TOP L20 + UNLEASHED TP"
        elif role == "JUNGLE" and self._had_jungle_pet[slot] and not (id_set & JUNGLE_PET_IDS) and t_game_s >= 420.0:
            label = "PRIMAL SMITE 1400"
        elif role == "MIDDLE" and self._had_boots[slot] and not (id_set & BOOT_IDS) and t_game_s >= 720.0:
            label = "MID T3 BOOTS"
        elif role == "BOTTOM" and self._had_boots[slot] and not (id_set & BOOT_IDS) and t_game_s >= 720.0:
            label = "BOT 7TH-SLOT BOOTS"
        elif role == "UTILITY" and bool(id_set & SUPPORT_UPGRADED_IDS):
            label = "SUPPORT WARD UPGRADE"

        if label:
            self._role_quest_done[slot] = label
            return True, label
        return False, None

    def estimate_players(
        self,
        t_game_s: float,
        raw_players: List[Dict[str, Any]],
        ocr_team_gold: Optional[Dict[str, int]] = None,
    ) -> Tuple[List[int], Dict[str, int]]:
        """Return (list of 10 player gold estimates, {'blue': total, 'red': total})."""
        passive_gold = 500.0 + max(0.0, t_game_s - 110.0) * 2.04
        raw_est: List[float] = []

        for rp in raw_players:
            slot = int(rp["slot"])
            role = rp["role"]
            items_gold = float(rp.get("items_gold", 0))
            # 2026 Role Quest quirk: Mid/Bot boots vanish from items[] once upgraded/7th-slot
            if role in ("MIDDLE", "BOTTOM") and self._role_quest_done.get(slot):
                items_gold += 1100.0
            cs = int(rp.get("cs", 0))
            kills = int(rp.get("kills", 0))
            assists = int(rp.get("assists", 0))
            earned_proxy = passive_gold + cs * 21.0 + kills * 300.0 + assists * 125.0
            # Never lower than carried inventory value + small unspent pocket
            est = max(items_gold + 150.0, earned_proxy, float(self._last_gold.get(slot, 500)))
            raw_est.append(est)

        team_totals: Dict[str, int] = {"blue": 0, "red": 0}
        final_gold: List[int] = [int(round(x)) for x in raw_est]

        for side, sl in (("blue", slice(0, 5)), ("red", slice(5, 10))):
            est_sum = sum(raw_est[sl]) or 1.0
            target = (ocr_team_gold or {}).get(side)
            if target and 500 <= target <= 250_000:
                scale = float(target) / est_sum
                scaled = [max(500, int(round(x * scale))) for x in raw_est[sl]]
                # Fix rounding drift on the highest-gold carry
                drift = int(target) - sum(scaled)
                if scaled:
                    idx_max = max(range(len(scaled)), key=lambda i: scaled[i])
                    scaled[idx_max] = max(500, scaled[idx_max] + drift)
                final_gold[sl] = scaled
                team_totals[side] = int(target)
            else:
                team_totals[side] = sum(final_gold[sl])

        for i, g in enumerate(final_gold):
            self._last_gold[i] = g
        return final_gold, team_totals


class LiveClientPoller:
    """Polls Riot Live Client Data API (127.0.0.1:2999) for Spectator telemetry."""

    def __init__(
        self,
        base_url: str = "https://127.0.0.1:2999",
        timeout_s: float = 1.2,
        models: Optional[BroadcastModels] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = float(timeout_s)
        self.models = models or BroadcastModels()
        self.session = requests.Session()
        self.session.verify = False
        self.session.trust_env = False

        self.connected: bool = False
        self.last_error: Optional[str] = None
        self._last_fail_wall_s: float = 0.0
        self._last_event_id: int = -1
        self._seen_event_ids: set[int] = set()
        self._synthetic_event_id: int = 900_000
        self._gold_est = ReconciledGoldEstimator()
        self._last_game_time_s: float = -1.0
        self._last_roster_sig: Optional[Tuple[str, ...]] = None
        self._was_disconnected_since_game: bool = False
        self.last_auto_reset_seq: int = 0

        # Stateful counters derived from incremental Riot events
        self._team_towers: Dict[str, int] = {"blue": 0, "red": 0}
        self._team_inhibs: Dict[str, int] = {"blue": 0, "red": 0}
        self._team_drakes: Dict[str, List[str]] = {"blue": [], "red": []}
        self._team_grubs: Dict[str, int] = {"blue": 0, "red": 0}
        self._team_heralds: Dict[str, int] = {"blue": 0, "red": 0}
        self._team_barons: Dict[str, int] = {"blue": 0, "red": 0}
        self._team_elders: Dict[str, int] = {"blue": 0, "red": 0}
        self._baron_buff_end: Dict[str, float] = {"blue": 0.0, "red": 0.0}
        self._elder_buff_end: Dict[str, float] = {"blue": 0.0, "red": 0.0}
        self._last_drake_kill_t: Optional[float] = None
        self._last_baron_kill_t: Optional[float] = None
        self._soul_type: Optional[str] = None
        self._next_drake_type: str = "Dragon"
        self._prev_items: Dict[int, set[int]] = {i: set() for i in range(10)}
        self._prev_levels: Dict[int, int] = {}
        self._emitted_item_popups: set[Tuple[int, int]] = set()
        self._prev_quests: Dict[int, bool] = {i: False for i in range(10)}
        self._player_team_by_name: Dict[str, Literal["blue", "red"]] = {}
        self._player_info_by_name: Dict[str, Dict[str, Any]] = {}
        self._down_inhibs: Dict[Tuple[Literal["blue", "red"], Literal["TOP", "MID", "BOT"]], Dict[str, Any]] = {}
        self._killfeed: List[KillfeedEntry] = []
        self._popups: List[PortraitPopup] = []
        self._runes_map_cache: Optional[Dict[str, str]] = None
        self.active_inhibitors: List[InhibitorTimer] = []
        self.recent_killfeed: List[KillfeedEntry] = []
        self.active_popups: List[PortraitPopup] = []

    def reset(self) -> None:
        self._last_event_id = -1
        self._seen_event_ids.clear()
        self._gold_est.reset()
        self._last_game_time_s = -1.0
        self._last_roster_sig = None
        self._was_disconnected_since_game = False
        self._team_towers = {"blue": 0, "red": 0}
        self._team_inhibs = {"blue": 0, "red": 0}
        self._team_drakes = {"blue": [], "red": []}
        self._team_grubs = {"blue": 0, "red": 0}
        self._team_heralds = {"blue": 0, "red": 0}
        self._team_barons = {"blue": 0, "red": 0}
        self._team_elders = {"blue": 0, "red": 0}
        self._baron_buff_end = {"blue": 0.0, "red": 0.0}
        self._elder_buff_end = {"blue": 0.0, "red": 0.0}
        self._last_drake_kill_t = None
        self._last_baron_kill_t = None
        self._soul_type = None
        self._next_drake_type = "Dragon"
        self._prev_items = {i: set() for i in range(10)}
        self._prev_levels = {}
        self._emitted_item_popups.clear()
        self._prev_quests = {i: False for i in range(10)}
        self._player_team_by_name = {}
        self._player_info_by_name = {}
        self._down_inhibs.clear()
        self._killfeed = []
        self._popups = []
        self.active_inhibitors = []
        self.recent_killfeed = []
        self.active_popups = []

    def reset_for_new_game(self) -> None:
        """Explicit multi-game Bo3/Bo5 reset clearing all previous-game gold, events & objectives."""
        self.reset()
        self.last_auto_reset_seq += 1

    def _get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Optional[Any]:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                resp = self.session.get(
                    f"{self.base_url}{path}",
                    params=params,
                    timeout=(0.5, self.timeout_s),
                )
            if resp.status_code == 200:
                return resp.json()
            self.last_error = f"HTTP {resp.status_code} on {path}"
            return None
        except requests.RequestException as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return None

    def poll(
        self,
        config: MatchConfig,
        *,
        ocr_team_gold: Optional[Dict[str, int]] = None,
        cv_players: Optional[Dict[int, Dict[str, Any]]] = None,
    ) -> Tuple[Optional[TelemetryFrame], List[GameEvent]]:
        """Fetch live spectator data via single-call /allgamedata (3x faster) with 3-endpoint fallback."""
        now_w = time.monotonic()
        if not self.connected and (now_w - self._last_fail_wall_s) < 0.6:
            return None, []

        gamestats: Optional[Dict[str, Any]] = None
        playerlist: Optional[List[Dict[str, Any]]] = None
        raw_events: List[Dict[str, Any]] = []

        self.last_error = None
        all_data = self._get_json("/liveclientdata/allgamedata")
        if isinstance(all_data, dict) and isinstance(all_data.get("allPlayers"), list) and isinstance(all_data.get("gameData"), dict):
            gamestats = all_data["gameData"]
            playerlist = all_data["allPlayers"]
            ev_block = all_data.get("events")
            if isinstance(ev_block, dict) and isinstance(ev_block.get("Events"), list):
                raw_events = ev_block["Events"]
        elif self.last_error and not self.last_error.startswith("HTTP "):
            # Connection refused / timeout -> game client not listening yet; skip fallback probes
            if self.connected or self._last_game_time_s > 0.0:
                self._was_disconnected_since_game = True
            self.connected = False
            self._last_fail_wall_s = now_w
            return None, []
        else:
            gamestats = self._get_json("/liveclientdata/gamestats")
            playerlist = self._get_json("/liveclientdata/playerlist")
            if gamestats is None or not isinstance(playerlist, list):
                if self.connected or self._last_game_time_s > 0.0:
                    self._was_disconnected_since_game = True
                self.connected = False
                self._last_fail_wall_s = now_w
                return None, []
            params = {"eventID": self._last_event_id + 1} if self._last_event_id >= 0 else None
            event_resp = self._get_json("/liveclientdata/eventdata", params=params)
            raw_events = (event_resp or {}).get("Events", []) if isinstance(event_resp, dict) else []

        self.connected = True
        self.last_error = None
        return self.build_frame(
            gamestats=gamestats,
            playerlist=playerlist,
            raw_events=raw_events,
            config=config,
            ocr_team_gold=ocr_team_gold,
            cv_players=cv_players,
        )

    def build_frame(
        self,
        *,
        gamestats: Dict[str, Any],
        playerlist: List[Dict[str, Any]],
        raw_events: List[Dict[str, Any]],
        config: MatchConfig,
        ocr_team_gold: Optional[Dict[str, int]] = None,
        cv_players: Optional[Dict[int, Dict[str, Any]]] = None,
    ) -> Tuple[TelemetryFrame, List[GameEvent]]:
        """Pure conversion from raw Riot Live Client payloads into TelemetryFrame + GameEvents."""
        t_game_s = float(gamestats.get("gameTime") or 0.0)

        # 0. Automatic Game 2/3/4/5 (Bo3/Bo5) New-Game Detection & Full State Reset:
        #    Never let Game 1's _last_gold (14k+), _last_event_id (48+), dragons/grubs,
        #    or pre-side-swap player_team_by_name bleed into Game 2!
        roster_sig: Optional[Tuple[str, ...]] = None
        if len(playerlist) >= 10:
            roster_sig = tuple(
                sorted(
                    f"{'B' if str(p.get('team', 'ORDER')).upper() in ('ORDER', 'BLUE') else 'R'}:"
                    f"{str(p.get('championName') or '').strip().lower()}"
                    for p in playerlist
                )
            )
        time_rewound = self._last_game_time_s > 30.0 and (t_game_s + 30.0) < self._last_game_time_s
        roster_changed = (
            roster_sig is not None
            and self._last_roster_sig is not None
            and roster_sig != self._last_roster_sig
        )
        reconnected_fresh = (
            self._was_disconnected_since_game
            and self._last_game_time_s > 0.0
            and (t_game_s < self._last_game_time_s or (raw_events and min(int(e.get("EventID", 9999)) for e in raw_events) == 0 and self._last_event_id > 5))
        )
        if time_rewound or roster_changed or reconnected_fresh:
            self.reset_for_new_game()

        self._last_game_time_s = t_game_s
        if roster_sig is not None:
            self._last_roster_sig = roster_sig
        self._was_disconnected_since_game = False

        terrain = str(gamestats.get("mapTerrain") or "").strip()
        terrain_norm = DRAGON_TYPE_NORM_LOWER.get(terrain.lower())
        soul_claimed_now = len(self._team_drakes["blue"]) >= 4 or len(self._team_drakes["red"]) >= 4
        if soul_claimed_now:
            self._next_drake_type = "Elder"
        elif terrain_norm and terrain_norm != "Elder":
            self._next_drake_type = terrain_norm
        elif not terrain or terrain.lower() in ("default", "none", "unknown"):
            self._next_drake_type = "Dragon"

        # 1. Organize 10 players by (side, role) -> slots 0..4 blue, 5..9 red
        # Rebuild player->team & player->info lookup fresh every tick (handles Game 2 side swaps & case/tag formats!)
        fresh_team_map: Dict[str, Literal["blue", "red"]] = {}
        fresh_info_map: Dict[str, Dict[str, Any]] = {}
        by_side: Dict[str, List[Dict[str, Any]]] = {"blue": [], "red": []}
        for p in playerlist:
            side: Literal["blue", "red"] = (
                "blue" if str(p.get("team", "ORDER")).upper() in ("ORDER", "BLUE") else "red"
            )
            by_side[side].append(p)
            champ_disp_p = str(p.get("championName") or "").strip()
            champ_key_p = self.models.canonical_champion_id(champ_disp_p) or champ_disp_p
            riot_id_p = str(p.get("riotId") or p.get("summonerName") or "").strip()
            disp_p = str(p.get("riotIdGameName") or _strip_riot_tag(riot_id_p) or "").strip()
            p_info = {
                "name": disp_p or riot_id_p,
                "champion": champ_disp_p,
                "champion_key": champ_key_p,
                "team": side,
            }
            for nm_key in ("riotId", "riotIdGameName", "summonerName"):
                nm = str(p.get(nm_key) or "").strip()
                if nm:
                    fresh_team_map[nm] = side
                    fresh_team_map[_norm_player_key(nm)] = side
                    fresh_info_map[nm] = p_info
                    fresh_info_map[_norm_player_key(nm)] = p_info
                    stripped = _strip_riot_tag(nm)
                    if stripped:
                        fresh_team_map[stripped] = side
                        fresh_team_map[_norm_player_key(stripped)] = side
                        fresh_info_map[stripped] = p_info
                        fresh_info_map[_norm_player_key(stripped)] = p_info
        if fresh_team_map:
            self._player_team_by_name = fresh_team_map
            self._player_info_by_name = fresh_info_map

        ordered_raw: List[Dict[str, Any]] = []
        for side_idx, side in enumerate(("blue", "red")):
            roster = by_side[side]
            assigned: Dict[str, Dict[str, Any]] = {}
            unassigned: List[Dict[str, Any]] = []
            for p in roster:
                pos = POS_MAP.get(str(p.get("position") or "").upper())
                if pos and pos not in assigned:
                    assigned[pos] = p
                else:
                    unassigned.append(p)
            for r_idx, role in enumerate(ROLE_ORDER):
                p = assigned.get(role) or (unassigned.pop(0) if unassigned else {})
                slot = side_idx * 5 + r_idx
                items_raw = p.get("items") or []
                item_ids: List[int] = []
                item_meta: Dict[int, Dict[str, Any]] = {}
                trinket: Optional[int] = None
                items_gold = 0
                for it in items_raw:
                    iid = int(it.get("itemID") or 0)
                    if not iid:
                        continue
                    price = int(it.get("price") or self.models.item_price(iid) or 0)
                    cnt = max(1, int(it.get("count") or 1))
                    items_gold += price * cnt
                    if iid in TRINKET_IDS or int(it.get("slot") or -1) == 6:
                        trinket = iid
                    else:
                        item_ids.append(iid)
                        item_meta[iid] = {
                            "price": price,
                            "name": str(it.get("displayName") or self.models.item_name(iid) or f"Item {iid}"),
                        }
                scores = p.get("scores") or {}
                ordered_raw.append(
                    {
                        "slot": slot,
                        "team": side,
                        "role": role,
                        "raw": p,
                        "item_ids": item_ids[:6],
                        "item_meta": item_meta,
                        "trinket": trinket,
                        "items_gold": items_gold,
                        "kills": int(scores.get("kills") or 0),
                        "deaths": int(scores.get("deaths") or 0),
                        "assists": int(scores.get("assists") or 0),
                        "cs": int(scores.get("creepScore") or 0),
                        "ward_score": float(scores.get("wardScore") or 0.0),
                        "level": max(1, int(p.get("level") or 1)),
                    }
                )

        # 2. Process incremental Riot events (sorted by EventID, deduplicated via _seen_event_ids)
        emitted_events: List[GameEvent] = []
        sorted_events = sorted(raw_events, key=lambda e: int(e.get("EventID", -1)))
        for ev in sorted_events:
            eid = int(ev.get("EventID", -1))
            if eid >= 0:
                if eid in self._seen_event_ids:
                    continue
                self._seen_event_ids.add(eid)
                if eid > self._last_event_id:
                    self._last_event_id = eid
            elif eid <= self._last_event_id:
                continue
            ev_name = str(ev.get("EventName") or "Unknown")
            ev_name_low = ev_name.lower()
            ev_t = float(ev.get("EventTime") or t_game_s)
            payload = dict(ev)
            killer = str(ev.get("KillerName") or "")
            side_of_killer = self._resolve_event_team(ev_name, ev)
            if side_of_killer:
                payload["team"] = side_of_killer

            if ev_name == "TurretKilled":
                # Turret name prefix Turret_T1 -> blue turret killed (red gets credit); T2 -> red turret killed (blue credit)
                t_name = str(ev.get("TurretKilled") or "")
                taker = "red" if "_T1_" in t_name else ("blue" if "_T2_" in t_name else side_of_killer)
                if taker in ("blue", "red"):
                    self._team_towers[taker] += 1
                    payload["team"] = taker
            elif ev_name == "InhibKilled":
                i_name = str(ev.get("InhibKilled") or "")
                taker = "red" if "_T1_" in i_name else ("blue" if "_T2_" in i_name else side_of_killer)
                if taker in ("blue", "red"):
                    self._team_inhibs[taker] += 1
                    payload["team"] = taker
                inhib_spec = _parse_inhib_spec(i_name)
                if inhib_spec is not None:
                    i_team, i_lane = inhib_spec
                    self._down_inhibs[(i_team, i_lane)] = {
                        "kill_t": ev_t,
                        "respawn_t": ev_t + INHIB_RESPAWN_S,
                        "respawning_soon": False,
                    }
                    payload["inhib_team"] = i_team
                    payload["lane"] = i_lane
            elif ev_name == "InhibRespawningSoon":
                i_name = str(ev.get("InhibRespawningSoon") or ev.get("InhibKilled") or ev.get("Inhib") or "")
                inhib_spec = _parse_inhib_spec(i_name)
                if inhib_spec is not None:
                    i_team, i_lane = inhib_spec
                    rec = self._down_inhibs.get((i_team, i_lane))
                    if rec is None:
                        self._down_inhibs[(i_team, i_lane)] = {
                            "kill_t": max(0.0, ev_t - (INHIB_RESPAWN_S - 15.0)),
                            "respawn_t": ev_t + 15.0,
                            "respawning_soon": True,
                        }
                    else:
                        rec["respawning_soon"] = True
                    payload["inhib_team"] = i_team
                    payload["lane"] = i_lane
            elif ev_name == "InhibRespawned":
                i_name = str(ev.get("InhibRespawned") or ev.get("InhibKilled") or ev.get("Inhib") or "")
                inhib_spec = _parse_inhib_spec(i_name)
                if inhib_spec is not None:
                    self._down_inhibs.pop(inhib_spec, None)
                    payload["inhib_team"] = inhib_spec[0]
                    payload["lane"] = inhib_spec[1]
            elif ev_name == "DragonKill":
                raw_dt = str(ev.get("DragonType") or "").strip()
                dtype = DRAGON_TYPE_NORM_LOWER.get(raw_dt.lower(), raw_dt.title() if raw_dt else "Infernal")
                payload["dragon_type"] = dtype
                if side_of_killer in ("blue", "red"):
                    if dtype == "Elder":
                        self._team_elders[side_of_killer] += 1
                        self._elder_buff_end[side_of_killer] = ev_t + 150.0
                    else:
                        self._team_drakes[side_of_killer].append(dtype)
                        if len(self._team_drakes[side_of_killer]) >= 4:
                            if not self._soul_type:
                                self._soul_type = dtype
                            self._next_drake_type = "Elder"
                else:
                    logger.warning("DragonKill could not resolve killer team: %s", ev)
                self._last_drake_kill_t = ev_t
            elif ev_name_low in ("hordekill", "voidgrubkill"):
                if side_of_killer in ("blue", "red"):
                    self._team_grubs[side_of_killer] += 1
                else:
                    logger.warning("HordeKill could not resolve killer team: %s", ev)
            elif ev_name_low in ("heraldkill", "riftheraldkill"):
                if side_of_killer in ("blue", "red"):
                    self._team_heralds[side_of_killer] += 1
                else:
                    logger.warning("HeraldKill could not resolve killer team: %s", ev)
            elif ev_name == "BaronKill":
                if side_of_killer in ("blue", "red"):
                    self._team_barons[side_of_killer] += 1
                    self._baron_buff_end[side_of_killer] = ev_t + 180.0
                else:
                    logger.warning("BaronKill could not resolve killer team: %s", ev)
                self._last_baron_kill_t = ev_t
            elif ev_name == "ChampionKill":
                k_info = self._lookup_player_info(killer)
                victim_raw = str(ev.get("VictimName") or "")
                v_info = self._lookup_player_info(victim_raw)
                k_team: Literal["blue", "red", "neutral"] = (
                    k_info["team"] if k_info else (side_of_killer if side_of_killer in ("blue", "red") else "neutral")
                )
                k_name = k_info["name"] if k_info else (_strip_riot_tag(killer) or "Executed")
                k_champ = k_info["champion_key"] if k_info else ""
                v_name = v_info["name"] if v_info else _strip_riot_tag(victim_raw)
                v_champ = v_info["champion_key"] if v_info else ""
                a_champs: List[str] = []
                for a_raw in ev.get("Assisters") or []:
                    a_info = self._lookup_player_info(a_raw)
                    if a_info and a_info.get("champion_key"):
                        a_champs.append(str(a_info["champion_key"]))
                payload["killer_team"] = k_team
                payload["killer_name"] = k_name
                payload["killer_champ"] = k_champ
                payload["victim_name"] = v_name
                payload["victim_champ"] = v_champ
                payload["assister_champs"] = a_champs
                payload["kill_streak"] = 1
                self._killfeed.append(
                    KillfeedEntry(
                        event_id=eid,
                        t_game_s=ev_t,
                        killer_name=k_name,
                        killer_champ=k_champ,
                        killer_team=k_team,
                        victim_name=v_name,
                        victim_champ=v_champ,
                        assister_champs=a_champs,
                        kill_streak=1,
                    )
                )
            elif ev_name == "Multikill":
                streak = max(2, min(5, int(ev.get("KillStreak") or 2)))
                k_info = self._lookup_player_info(killer)
                k_team_m: Literal["blue", "red", "neutral"] = (
                    k_info["team"] if k_info else (side_of_killer if side_of_killer in ("blue", "red") else "neutral")
                )
                k_name_m = k_info["name"] if k_info else _strip_riot_tag(killer)
                k_champ_m = k_info["champion_key"] if k_info else ""
                payload["kill_streak"] = streak
                payload["killer_name"] = k_name_m
                payload["killer_champ"] = k_champ_m
                payload["killer_team"] = k_team_m
                # Upgrade matching recent killfeed row with the multikill streak
                for kf in reversed(self._killfeed):
                    if kf.killer_name == k_name_m and abs(ev_t - kf.t_game_s) <= 2.5:
                        kf.kill_streak = max(kf.kill_streak, streak)
                        break

            emitted_events.append(GameEvent(t_game_s=ev_t, event_id=eid, event_name=ev_name, payload=payload))

        # 3. Role quests + Reconciled gold estimation
        quest_flags: Dict[int, Tuple[bool, Optional[str]]] = {}
        for rp in ordered_raw:
            slot = rp["slot"]
            done, label = self._gold_est.detect_role_quest(
                slot, rp["role"], rp["level"], rp["cs"], rp["item_ids"], t_game_s
            )
            quest_flags[slot] = (done, label)
            if done and not self._prev_quests.get(slot):
                self._prev_quests[slot] = True
                self._synthetic_event_id += 1
                emitted_events.append(
                    GameEvent(
                        t_game_s=t_game_s,
                        event_id=self._synthetic_event_id,
                        event_name="RoleQuestComplete",
                        payload={
                            "slot": slot,
                            "team": rp["team"],
                            "role": rp["role"],
                            "champion": str(rp["raw"].get("championName") or ""),
                            "label": label or f"{rp['role']} QUEST COMPLETE",
                        },
                    )
                )

        player_golds, team_golds = self._gold_est.estimate_players(
            t_game_s, ordered_raw, ocr_team_gold=ocr_team_gold
        )

        # 4. Build PlayerFrames + detect item completion spikes
        players_out: List[PlayerFrame] = []
        blue_quests_done: List[str] = []
        red_quests_done: List[str] = []

        for rp in ordered_raw:
            slot = rp["slot"]
            raw_p = rp["raw"]
            team: Literal["blue", "red"] = rp["team"]
            role: Literal["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"] = rp["role"]
            champ_disp = str(raw_p.get("championName") or f"Champ{slot}")
            champ_key = self.models.canonical_champion_id(champ_disp) or champ_disp
            riot_id = str(raw_p.get("riotId") or raw_p.get("summonerName") or f"Player{slot}")
            display_name = str(raw_p.get("riotIdGameName") or _strip_riot_tag(riot_id))

            cv_p = (cv_players or {}).get(slot) or {}
            is_dead = bool(raw_p.get("isDead", False))
            respawn_s = float(raw_p.get("respawnTimer") or 0.0)
            hp_pct = 0.0 if is_dead else float(cv_p.get("hp_pct", 1.0))
            mana_pct = float(cv_p.get("mana_pct", 1.0))
            max_hp_est = self.models.estimate_max_hp(champ_key, rp["level"], rp["item_ids"], clock_s=t_game_s, cs=rp["cs"])
            _, res_type_raw = self.models.estimate_max_mana(champ_key, rp["level"], rp["item_ids"], clock_s=t_game_s)
            res_type: Literal["mana", "energy", "fury", "none"] = (
                res_type_raw if res_type_raw in ("mana", "energy", "fury", "none") else "mana"
            )

            # Summoner spells
            summs_raw = raw_p.get("summonerSpells") or {}
            summs_list: List[SummonerSpellState] = []
            cv_summs = cv_p.get("summs") or []
            for s_idx, skey in enumerate(("summonerSpellOne", "summonerSpellTwo")):
                sdata = summs_raw.get(skey) or {}
                sname = str(sdata.get("displayName") or ("Flash" if s_idx == 0 else "Teleport"))
                cv_s = cv_summs[s_idx] if s_idx < len(cv_summs) else {}
                max_cd = float(SUMMONER_DEFAULT_CD.get(sname, 240.0))
                cd_s = float(cv_s.get("cd_s", 0.0))
                ready = bool(cv_s.get("ready", cd_s <= 0.1))
                icon_url = self.models.spell_icon_url(sname)
                icon_key = icon_url.rsplit("/", 1)[-1].replace(".png", "") if icon_url else "SummonerFlash"
                summs_list.append(
                    SummonerSpellState(
                        name=sname,
                        icon_key=icon_key,
                        ready=ready,
                        cd_s=cd_s,
                        max_cd_s=max_cd,
                    )
                )

            # Runes (keystone + primary/secondary trees + DDragon icon URLs)
            runes_raw = raw_p.get("runes") or {}
            ks_name, ks_id = _extract_rune_name_and_id(runes_raw.get("keystone"))
            pri_tree_name, pri_tree_id = _extract_rune_name_and_id(runes_raw.get("primaryRuneTree"))
            sec_tree_name, sec_tree_id = _extract_rune_name_and_id(runes_raw.get("secondaryRuneTree"))
            keystone = ks_name or None
            if self._runes_map_cache is None:
                try:
                    self._runes_map_cache = get_runes_map()
                except Exception:
                    self._runes_map_cache = {}
            keystone_icon = _lookup_rune_icon(self._runes_map_cache, ks_name, ks_id)
            secondary_rune_icon = _lookup_rune_icon(self._runes_map_cache, sec_tree_name, sec_tree_id)

            # Level 6 / 11 / 16 ultimate rank milestone popups
            cur_lvl = int(rp["level"])
            prev_lvl = self._prev_levels.get(slot)
            if prev_lvl is not None and cur_lvl > prev_lvl:
                for milestone in LEVEL_POPUP_MILESTONES:
                    if prev_lvl < milestone <= cur_lvl:
                        r_rank = 1 if milestone == 6 else (2 if milestone == 11 else 3)
                        popup = PortraitPopup(
                            popup_id=f"lvl_{slot}_{milestone}_{int(t_game_s)}",
                            slot=slot,
                            team=team,
                            kind="level",
                            title=f"LVL {milestone}",
                            subtitle=f"R RANK {r_rank}",
                            icon_url=f"/assets/ddragon/champion/{champ_key}.png",
                            level=milestone,
                            item_id=None,
                            t_game_s=t_game_s,
                            expires_at_s=t_game_s + POPUP_LIFETIME_S,
                        )
                        self._popups.append(popup)
                        self._synthetic_event_id += 1
                        emitted_events.append(
                            GameEvent(
                                t_game_s=t_game_s,
                                event_id=self._synthetic_event_id,
                                event_name="LevelMilestone",
                                payload={
                                    "slot": slot,
                                    "team": team,
                                    "role": role,
                                    "player": display_name,
                                    "champion": champ_disp,
                                    "champion_key": champ_key,
                                    "level": milestone,
                                    "popup": popup.model_dump(),
                                },
                            )
                        )
            self._prev_levels[slot] = cur_lvl

            # Item spike & completed item purchase popups (price >= 2400 or T2 boots >= 900, deduped per slot+item_id)
            cur_items = set(rp["item_ids"])
            new_items = cur_items - self._prev_items.get(slot, set())
            item_meta = rp.get("item_meta") or {}
            if self._prev_items.get(slot) or t_game_s > 60.0:
                for iid in sorted(new_items):
                    spike = self.models.item_spike_info(champ_key, role, iid)
                    if spike:
                        self._synthetic_event_id += 1
                        emitted_events.append(
                            GameEvent(
                                t_game_s=t_game_s,
                                event_id=self._synthetic_event_id,
                                event_name="ItemSpike",
                                payload={
                                    "slot": slot,
                                    "team": team,
                                    "role": role,
                                    "player": display_name,
                                    **spike,
                                },
                            )
                        )
                    meta_i = item_meta.get(iid) or {}
                    iprice = int(meta_i.get("price") or self.models.item_price(iid) or 0)
                    iname = str(meta_i.get("name") or self.models.item_name(iid) or f"Item {iid}")
                    is_completed = iprice >= 2400 or (iid in T2_BOOT_IDS and iprice >= 900)
                    if is_completed and (slot, iid) not in self._emitted_item_popups:
                        self._emitted_item_popups.add((slot, iid))
                        popup = PortraitPopup(
                            popup_id=f"item_{slot}_{iid}",
                            slot=slot,
                            team=team,
                            kind="item",
                            title=iname,
                            subtitle=f"{iprice}g" if iprice > 0 else "COMPLETED",
                            icon_url=f"/assets/ddragon/item/{iid}.png",
                            level=None,
                            item_id=iid,
                            t_game_s=t_game_s,
                            expires_at_s=t_game_s + POPUP_LIFETIME_S,
                        )
                        self._popups.append(popup)
                        self._synthetic_event_id += 1
                        emitted_events.append(
                            GameEvent(
                                t_game_s=t_game_s,
                                event_id=self._synthetic_event_id,
                                event_name="ItemPurchasePopup",
                                payload={
                                    "slot": slot,
                                    "team": team,
                                    "role": role,
                                    "player": display_name,
                                    "champion": champ_disp,
                                    "champion_key": champ_key,
                                    "item_id": iid,
                                    "item_name": iname,
                                    "price": iprice,
                                    "popup": popup.model_dump(),
                                },
                            )
                        )
            self._prev_items[slot] = cur_items

            q_done, q_label = quest_flags[slot]
            if q_done:
                (blue_quests_done if team == "blue" else red_quests_done).append(role)

            players_out.append(
                PlayerFrame(
                    slot=slot,
                    team=team,
                    role=role,
                    riot_id=riot_id,
                    display_name=display_name,
                    champion=champ_disp,
                    champion_key=champ_key,
                    level=rp["level"],
                    is_dead=is_dead,
                    respawn_s=respawn_s,
                    kills=rp["kills"],
                    deaths=rp["deaths"],
                    assists=rp["assists"],
                    cs=rp["cs"],
                    ward_score=rp["ward_score"],
                    items=rp["item_ids"],
                    trinket=rp["trinket"],
                    role_quest_done=q_done,
                    role_quest_label=q_label,
                    keystone=keystone,
                    primary_rune_tree=pri_tree_name,
                    secondary_rune_tree=sec_tree_name,
                    keystone_icon=keystone_icon,
                    secondary_rune_icon=secondary_rune_icon,
                    gold_est=player_golds[slot],
                    hp_pct=max(0.0, min(1.0, hp_pct)),
                    max_hp_est=max_hp_est,
                    mana_pct=max(0.0, min(1.0, mana_pct)),
                    resource_type=res_type,
                    ult_ready=bool(cv_p.get("ult_ready", rp["level"] >= 6)),
                    ult_cd_s=float(cv_p.get("ult_cd_s", 0.0)),
                    ult_max_cd_s=float(cv_p.get("ult_max_cd_s", 100.0)),
                    summs=summs_list,
                    pos_norm=cv_p.get("pos_norm"),
                )
            )

        # 5. TeamFrames & 2026 ObjectiveState (NO Atakhan)
        blue_kills = sum(p.kills for p in players_out if p.team == "blue")
        red_kills = sum(p.kills for p in players_out if p.team == "red")

        blue_team = TeamFrame(
            side="blue",
            tag=config.blue_team.tag,
            name=config.blue_team.name,
            logo_url=config.blue_team.logo_url,
            series_score=config.blue_team.series_score,
            gold=team_golds["blue"],
            kills=blue_kills,
            towers=self._team_towers["blue"],
            inhibs=self._team_inhibs["blue"],
            drakes=list(self._team_drakes["blue"]),
            soul_type=self._soul_type if len(self._team_drakes["blue"]) >= 4 else None,
            grubs=self._team_grubs["blue"],
            heralds=self._team_heralds["blue"],
            barons=self._team_barons["blue"],
            elders=self._team_elders["blue"],
            baron_buff_rem_s=max(0.0, self._baron_buff_end["blue"] - t_game_s),
            elder_buff_rem_s=max(0.0, self._elder_buff_end["blue"] - t_game_s),
            role_quests_done=blue_quests_done,
        )
        red_team = TeamFrame(
            side="red",
            tag=config.red_team.tag,
            name=config.red_team.name,
            logo_url=config.red_team.logo_url,
            series_score=config.red_team.series_score,
            gold=team_golds["red"],
            kills=red_kills,
            towers=self._team_towers["red"],
            inhibs=self._team_inhibs["red"],
            drakes=list(self._team_drakes["red"]),
            soul_type=self._soul_type if len(self._team_drakes["red"]) >= 4 else None,
            grubs=self._team_grubs["red"],
            heralds=self._team_heralds["red"],
            barons=self._team_barons["red"],
            elders=self._team_elders["red"],
            baron_buff_rem_s=max(0.0, self._baron_buff_end["red"] - t_game_s),
            elder_buff_rem_s=max(0.0, self._elder_buff_end["red"] - t_game_s),
            role_quests_done=red_quests_done,
        )

        objectives = self._compute_objectives_2026(t_game_s)
        inhibitors = self._compute_inhibitor_timers(t_game_s)
        self._killfeed = [kf for kf in self._killfeed if (t_game_s - kf.t_game_s) <= KILLFEED_WINDOW_S][-6:]
        self._popups = [pp for pp in self._popups if pp.expires_at_s > t_game_s][-10:]
        self.active_inhibitors = list(inhibitors)
        self.recent_killfeed = list(self._killfeed)
        self.active_popups = list(self._popups)

        frame = TelemetryFrame(
            t_game_s=t_game_s,
            t_wall_ms=int(time.time() * 1000),
            game_phase=_game_phase(t_game_s),
            blue=blue_team,
            red=red_team,
            players=players_out,
            objectives=objectives,
            inhibitors=inhibitors,
            killfeed=list(self._killfeed[-4:]),
            portrait_popups=list(self._popups),
            source_health={
                "liveclient": True,
                "cv_sidebar": bool(cv_players),
                "cv_minimap": any(p.pos_norm is not None for p in players_out),
                "ocr_gold": bool(ocr_team_gold),
                "draft": False,
            },
        )
        return frame, emitted_events

    def _compute_inhibitor_timers(self, t_game_s: float) -> List[InhibitorTimer]:
        lane_rank = {"TOP": 0, "MID": 1, "BOT": 2}
        out: List[InhibitorTimer] = []
        expired: List[Tuple[Literal["blue", "red"], Literal["TOP", "MID", "BOT"]]] = []
        for key, rec in self._down_inhibs.items():
            rem = float(rec["respawn_t"]) - float(t_game_s)
            if rem <= 0.0:
                expired.append(key)
                continue
            soon = bool(rec.get("respawning_soon")) or (rem <= 15.0)
            out.append(
                InhibitorTimer(
                    team=key[0],
                    lane=key[1],
                    remaining_s=round(rem, 1),
                    respawning_soon=soon,
                )
            )
        for key in expired:
            self._down_inhibs.pop(key, None)
        out.sort(key=lambda item: (0 if item.team == "blue" else 1, lane_rank.get(item.lane, 9)))
        return out

    def _lookup_player_info(self, raw_name: Any) -> Optional[Dict[str, Any]]:
        if not raw_name:
            return None
        s = str(raw_name).strip()
        if not s:
            return None
        for cand in (s, _norm_player_key(s), _strip_riot_tag(s), _norm_player_key(_strip_riot_tag(s))):
            if cand and cand in self._player_info_by_name:
                return self._player_info_by_name[cand]
        return None

    def _lookup_player_side(self, raw_name: Any) -> Optional[Literal["blue", "red"]]:
        if not raw_name:
            return None
        s = str(raw_name).strip()
        if not s:
            return None
        su = s.upper()
        if su in ("ORDER", "BLUE") or "MINION_T100" in su or "TURRET_T1" in su:
            return "blue"
        if su in ("CHAOS", "RED") or "MINION_T200" in su or "TURRET_T2" in su:
            return "red"
        for cand in (s, _norm_player_key(s), _strip_riot_tag(s), _norm_player_key(_strip_riot_tag(s))):
            if cand and cand in self._player_team_by_name:
                return self._player_team_by_name[cand]
        return None

    def _resolve_event_team(self, ev_name: str, ev: Dict[str, Any]) -> Optional[Literal["blue", "red"]]:
        for key in ("KillerName", "AcingTeam", "Winner"):
            found = self._lookup_player_side(ev.get(key))
            if found is not None:
                return found
        # Fallback to Assisters (critical when DragonKill/HordeKill KillerName is a pet/clone/unusual RiotID)
        assisters = ev.get("Assisters")
        if isinstance(assisters, list):
            for a_name in assisters:
                found = self._lookup_player_side(a_name)
                if found is not None:
                    return found
        # Fallback to inverse VictimName for ChampionKill (e.g. turret/minion execute credit)
        if ev_name == "ChampionKill":
            v_side = self._lookup_player_side(ev.get("VictimName"))
            if v_side == "blue":
                return "red"
            if v_side == "red":
                return "blue"
        return None

    def _compute_objectives_2026(self, t_game_s: float) -> ObjectiveState:
        """Compute 2026 Patch 26.22 Dragon/Elder + Grubs/Herald/Baron timers (NO Atakhan)."""
        b_drg = len(self._team_drakes["blue"])
        r_drg = len(self._team_drakes["red"])
        soul_claimed = b_drg >= 4 or r_drg >= 4
        soul_point: Optional[Literal["blue", "red"]] = None
        if not soul_claimed:
            if b_drg == 3 and r_drg < 3:
                soul_point = "blue"
            elif r_drg == 3 and b_drg < 3:
                soul_point = "red"

        if soul_claimed:
            drake_type = "Elder"
            respawn = OBJECTIVE_TIMERS_2026["elder"]["respawn_s"]
            next_drake_t = (self._last_drake_kill_t + respawn) if self._last_drake_kill_t is not None else t_game_s
        else:
            drake_type = self._next_drake_type
            if self._last_drake_kill_t is None:
                next_drake_t = OBJECTIVE_TIMERS_2026["dragon"]["first_spawn_s"]
            else:
                next_drake_t = self._last_drake_kill_t + OBJECTIVE_TIMERS_2026["dragon"]["respawn_s"]
        drake_eta = max(0.0, next_drake_t - t_game_s)
        drake_alive = drake_eta <= 0.1

        # Top Pit (mutually exclusive: Grubs 8:00-14:45 -> Herald 15:00-19:45 -> Baron 20:00+)
        if t_game_s < 885.0 and (self._team_grubs["blue"] + self._team_grubs["red"]) < 3:
            top_type: Literal["GRUBS", "HERALD", "BARON"] = "GRUBS"
            top_eta = max(0.0, 480.0 - t_game_s)
            top_alive = t_game_s >= 480.0
        elif t_game_s < 1185.0 and (self._team_heralds["blue"] + self._team_heralds["red"]) < 1:
            top_type = "HERALD"
            top_eta = max(0.0, 900.0 - t_game_s)
            top_alive = t_game_s >= 900.0
        else:
            top_type = "BARON"
            if self._last_baron_kill_t is None:
                baron_next = 1200.0
            else:
                baron_next = self._last_baron_kill_t + 360.0
            top_eta = max(0.0, baron_next - t_game_s)
            top_alive = top_eta <= 0.1

        return ObjectiveState(
            next_drake_type=drake_type,
            next_drake_eta_s=round(drake_eta, 1),
            drake_alive=drake_alive,
            soul_point_team=soul_point,
            top_pit_type=top_type,
            top_pit_eta_s=round(top_eta, 1),
            top_pit_alive=top_alive,
        )
