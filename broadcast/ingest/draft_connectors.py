"""3-tier Vanguard-safe Draft Ingestion Waterfall for Danish League / ERL casts.

Tier 1: External Web Draft Connector (``drafter.lol`` real RSC + Socket.IO ``/guest``
        live stream, plus ``draftlol.dawe.gg`` / direct JSON URL fallback)
Tier 2: Local League Client Update (LCU) lockfile HTTPS poller + ``get_gameflow_phase()``
Tier 3: Companion Quick-Draft manual entry + role-swap + auto-reconcile on game load

Active drafts keep picks ordered top-to-bottom by pick order (``slot 0`` = Pick 1 ..
``slot 4`` = Pick 5, ``pick_order=1..5``, ``roles_confirmed=False``), then reorder into
canonical ``TOP / JUNGLE / MIDDLE / BOTTOM / UTILITY`` once roles are confirmed in
``drafter.lol`` (``roleConfirmation.phase == "revealed"`` / ``roleAssignments``) or via
Hungarian role inference (``pricing/roles.py``) upon draft completion.
"""
from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import uuid
import warnings
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlparse

import requests
import urllib3

from broadcast.config.match_config import best_of_int, extract_lineup
from broadcast.models.adapters import BroadcastModels, norm_role
from broadcast.schema import (
    ActiveDraftSlot,
    DraftPick,
    DraftSourceConfig,
    DraftState,
    MatchConfig,
    PlayerFrame,
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

ROLES_UPPER: Tuple[Literal["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"], ...] = (
    "TOP",
    "JUNGLE",
    "MIDDLE",
    "BOTTOM",
    "UTILITY",
)

ROLE_LOWER_TO_UPPER: Dict[str, Literal["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]] = {
    "top": "TOP",
    "jungle": "JUNGLE",
    "mid": "MIDDLE",
    "bot": "BOTTOM",
    "support": "UTILITY",
}

# Friendly display names for Riot internal champion keys (prevents "MonkeyKing" on Draft/Loading!)
CHAMP_DISPLAY_OVERRIDES: Dict[str, str] = {
    "MonkeyKing": "Wukong",
    "AurelionSol": "Aurelion Sol",
    "Belveth": "Bel'Veth",
    "Chogath": "Cho'Gath",
    "DrMundo": "Dr. Mundo",
    "JarvanIV": "Jarvan IV",
    "Kaisa": "Kai'Sa",
    "Khazix": "Kha'Zix",
    "KogMaw": "Kog'Maw",
    "KSante": "K'Sante",
    "LeeSin": "Lee Sin",
    "MasterYi": "Master Yi",
    "MissFortune": "Miss Fortune",
    "Nunu": "Nunu & Willump",
    "RekSai": "Rek'Sai",
    "Renata": "Renata Glasc",
    "TahmKench": "Tahm Kench",
    "TwistedFate": "Twisted Fate",
    "Velkoz": "Vel'Koz",
    "XinZhao": "Xin Zhao",
}


def _display_champ_name(raw: str, cid: str) -> str:
    """Convert internal DDragon champion keys (e.g. MonkeyKing) into clean broadcast names (Wukong)."""
    if cid in CHAMP_DISPLAY_OVERRIDES:
        return CHAMP_DISPLAY_OVERRIDES[cid]
    txt = str(raw or "").strip()
    if txt in CHAMP_DISPLAY_OVERRIDES:
        return CHAMP_DISPLAY_OVERRIDES[txt]
    return txt or cid

DraftSourceMode = Literal["auto", "drafter_lol", "in_game_lcu", "manual"]

# Standard Pro / Tournament Draft 20-step sequence (side relative to first_pick_side)
# Each tuple: (phase, action_type, is_first_pick_side, slot_idx)
DRAFT_ORDER_TEMPLATE: List[Tuple[str, Literal["ban", "pick"], bool, int]] = [
    ("BAN_PHASE_1", "ban", True, 0),
    ("BAN_PHASE_1", "ban", False, 0),
    ("BAN_PHASE_1", "ban", True, 1),
    ("BAN_PHASE_1", "ban", False, 1),
    ("BAN_PHASE_1", "ban", True, 2),
    ("BAN_PHASE_1", "ban", False, 2),
    ("PICK_PHASE_1", "pick", True, 0),
    ("PICK_PHASE_1", "pick", False, 0),
    ("PICK_PHASE_1", "pick", False, 1),
    ("PICK_PHASE_1", "pick", True, 1),
    ("PICK_PHASE_1", "pick", True, 2),
    ("PICK_PHASE_1", "pick", False, 2),
    ("BAN_PHASE_2", "ban", False, 3),
    ("BAN_PHASE_2", "ban", True, 3),
    ("BAN_PHASE_2", "ban", False, 4),
    ("BAN_PHASE_2", "ban", True, 4),
    ("PICK_PHASE_2", "pick", False, 3),
    ("PICK_PHASE_2", "pick", True, 3),
    ("PICK_PHASE_2", "pick", True, 4),
    ("PICK_PHASE_2", "pick", False, 4),
]

DEFAULT_LOCKFILE_PATHS = (
    Path(r"C:\Riot Games\League of Legends\lockfile"),
    Path(r"D:\Riot Games\League of Legends\lockfile"),
    Path(os.path.expandvars(r"%LOCALAPPDATA%\Riot Games\League of Legends\lockfile")),
)

DRAFTER_SOCKET_HTTP_URL = "https://socket.drafter.lol/socket.io/"
DRAFTER_SOCKET_WS_URL = "wss://socket.drafter.lol/socket.io/?EIO=4&transport=websocket"


def _blank_picks(roster: Sequence[str]) -> List[DraftPick]:
    names = list(roster) + [""] * max(0, 5 - len(roster))
    return [
        DraftPick(slot_idx=i, pick_order=i + 1, player_name=names[i], role=ROLES_UPPER[i])
        for i in range(5)
    ]


def _reorder_picks_by_roles(
    picks: Sequence[DraftPick],
    role_to_champ: Dict[str, str],
    roster: Sequence[str],
    models: BroadcastModels,
) -> List[DraftPick]:
    """Reorder 5 DraftPick entries into canonical TOP/JUNGLE/MIDDLE/BOTTOM/UTILITY order.

    Preserves each pick's original ``pick_order`` (1..5), display name, lock state, and
    maps ``player_name`` to ``roster[role_idx]``.
    """
    names = list(roster) + [""] * max(0, 5 - len(roster))
    norm_role_map: Dict[str, str] = {}
    for rk, cv in (role_to_champ or {}).items():
        ru = ROLE_LOWER_TO_UPPER.get(norm_role(rk))
        cid = models.canonical_champion_id(str(cv or "").strip())
        if ru and cid:
            norm_role_map[ru] = cid

    by_cid: Dict[str, DraftPick] = {}
    unmatched: List[DraftPick] = []
    for idx, pk in enumerate(list(picks)[:5]):
        cid = pk.champion_key or (models.canonical_champion_id(pk.champion) if pk.champion else "")
        if cid and cid not in by_cid:
            by_cid[cid] = pk
        else:
            unmatched.append(pk)

    used_cids: set[str] = set()
    assigned: Dict[str, DraftPick] = {}
    for role_u in ROLES_UPPER:
        cid = norm_role_map.get(role_u)
        if cid and cid in by_cid and cid not in used_cids:
            assigned[role_u] = by_cid[cid]
            used_cids.add(cid)

    leftover = [pk for cid, pk in by_cid.items() if cid not in used_cids] + unmatched
    out: List[DraftPick] = []
    for i, role_u in enumerate(ROLES_UPPER):
        src = assigned.get(role_u)
        if src is None and leftover:
            src = leftover.pop(0)
        if src is not None:
            out.append(
                DraftPick(
                    slot_idx=i,
                    pick_order=src.pick_order or (src.slot_idx + 1),
                    player_name=names[i] or src.player_name,
                    role=role_u,
                    champion=src.champion,
                    champion_key=src.champion_key,
                    locked=src.locked,
                    hovering=src.hovering,
                )
            )
        else:
            out.append(DraftPick(slot_idx=i, pick_order=i + 1, player_name=names[i], role=role_u))
    return out


def _extract_source_mode_and_url(config: MatchConfig) -> Tuple[DraftSourceMode, str]:
    ds = config.draft_source
    if isinstance(ds, DraftSourceConfig):
        mode = ds.mode
        url = (ds.drafter_lol_url or config.draft_url or "").strip()
        return mode, url
    # Legacy string compatibility
    legacy = str(ds or "auto").lower().strip()
    mapped: Dict[str, DraftSourceMode] = {
        "auto": "auto",
        "drafter_lol": "drafter_lol",
        "lcu": "in_game_lcu",
        "in_game_lcu": "in_game_lcu",
        "companion": "manual",
        "manual": "manual",
    }
    return mapped.get(legacy, "auto"), (config.draft_url or "").strip()


def _extract_rsc_drafts(text: str) -> Optional[List[Dict[str, Any]]]:
    """Extract the ``"drafts":[...]`` JSON array from a drafter.lol Next.js RSC response."""
    marker = '"drafts":['
    pos = text.find(marker)
    if pos < 0:
        return None
    start = pos + len('"drafts":')
    depth = 0
    in_str = False
    i = start
    n = len(text)
    while i < n:
        c = text[i]
        if in_str:
            if c == "\\":
                i += 2
                continue
            if c == '"':
                in_str = False
        else:
            if c == '"':
                in_str = True
            elif c in "[{":
                depth += 1
            elif c in "]}":
                depth -= 1
                if depth == 0:
                    try:
                        parsed = json.loads(text[start : i + 1])
                        return parsed if isinstance(parsed, list) else None
                    except Exception:
                        return None
        i += 1
    return None


def _collect_fearless_burned(
    data: Dict[str, Any],
    config: MatchConfig,
    models: BroadcastModels,
) -> List[str]:
    """Collect deduplicated canonical champion keys from drafter.lol fearless fields + config."""
    raw_items: List[str] = []
    for key in ("fearlessPickHistory", "fearlessUsedChampions"):
        val = data.get(key)
        if isinstance(val, dict):
            for champs in val.values():
                if isinstance(champs, list):
                    raw_items.extend(str(c) for c in champs if c)
        elif isinstance(val, list):
            raw_items.extend(str(c) for c in val if c)
    for key in ("fearlessBurned", "burned", "disabledChampions"):
        val = data.get(key)
        if isinstance(val, list):
            raw_items.extend(str(c) for c in val if c)
    raw_items.extend(str(c) for c in (config.fearless_burned or []) if c)

    seen: set[str] = set()
    out: List[str] = []
    for c in raw_items:
        txt = str(c).strip()
        if not txt or txt.lower() == "none":
            continue
        cid = models.canonical_champion_id(txt) or txt
        if cid and cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


# ---------------------------------------------------------------------------
# Tier 1: External Web Draft Connector (drafter.lol / draftlol.dawe.gg)
# ---------------------------------------------------------------------------


class DrafterLolConnector:
    """Live & snapshot connector for ``drafter.lol`` and ``draftlol.dawe.gg`` rooms.

    Real ``drafter.lol`` protocol (verified live on ``Ss202XK0``, ``A-b2Qah1``, ``2jvsG39C``):
      1. ``GET https://drafter.lol/draft/<slug>`` with header ``RSC: 1`` returns the series'
         ``drafts[]`` array (including each game's ``draftId``, ``done``, ``fearless``,
         ``patch``, and ``finishedDataHidden``).
      2. For active/live games (``done: false``), ``https://socket.drafter.lol/guest``
         (Engine.IO v4 / Socket.IO ``/guest`` namespace, ``auth: {draftSession: uuid}``,
         ``emit("join-room", draftId)``) streams real-time ``update-state`` payloads with
         picks, bans, hovers, countdown timer (``currentTime``), ``step``,
         ``fearlessPickHistory``, ``drafter.{blue,red}.pickOrder``, and
         ``roleConfirmation`` (``phase: waiting|active|revealed`` + ``assignments``).
      3. Already-finished archived drafts on ``drafter.lol`` have ``finishedDataHidden: true``
         in RSC and emit ``manual-disconnect`` on Socket.IO (their archive endpoint
         ``/api/draft-view/<slug>`` returns HTTP 428 anti-bot retry, which we NEVER bypass).
         When a live draft finishes while connected, its final state is preserved in memory.
    """

    def __init__(self, room_url: Optional[str] = None, timeout_s: float = 2.0) -> None:
        self.room_url = (room_url or "").strip()
        self.timeout_s = float(timeout_s)
        self.connected: bool = False
        self.last_error: Optional[str] = None

        self.series_slug: Optional[str] = None
        self.requested_game: Optional[int] = None
        self.active_draft_id: Optional[str] = None
        self.active_game_index: Optional[int] = None
        self.total_games: int = 0
        self.series_games: List[Dict[str, Any]] = []
        self.series_team1_name: Optional[str] = None
        self.series_team2_name: Optional[str] = None
        self.detected_blue_name: Optional[str] = None
        self.detected_red_name: Optional[str] = None

        self._lock = threading.Lock()
        self._live_payload: Optional[Dict[str, Any]] = None
        self._live_payload_seq: int = 0
        self._room_closed: bool = False
        self._ws_connected: bool = False
        self._last_ws_msg_ts: float = 0.0
        self._last_http_poll_ts: float = 0.0
        self._last_discovery_ts: float = 0.0
        self._stop_event = threading.Event()
        self._ws_thread: Optional[threading.Thread] = None
        self._ws_draft_id: Optional[str] = None
        self._lock_seq: int = 0
        self._prev_committed_sig: Tuple[Tuple[str, ...], Tuple[str, ...], Tuple[str, ...], Tuple[str, ...]] = ((), (), (), ())
        self._last_lock_in: Optional[ActiveDraftSlot] = None

    def close(self) -> None:
        """Stop any background Socket.IO reader thread cleanly."""
        self._stop_event.set()
        thr = self._ws_thread
        if thr is not None and thr.is_alive():
            thr.join(timeout=1.0)
        self._ws_thread = None
        self._ws_draft_id = None

    def set_url(self, room_url: Optional[str]) -> None:
        new_url = (room_url or "").strip()
        if new_url == self.room_url:
            return
        self.close()
        self.room_url = new_url
        self.connected = False
        self.last_error = None
        self.series_slug = None
        self.requested_game = None
        self.active_draft_id = None
        self.active_game_index = None
        self.total_games = 0
        self.series_games = []
        self.series_team1_name = None
        self.series_team2_name = None
        self.detected_blue_name = None
        self.detected_red_name = None
        with self._lock:
            self._live_payload = None
            self._live_payload_seq = 0
            self._room_closed = False
            self._ws_connected = False
            self._last_ws_msg_ts = 0.0
            self._last_http_poll_ts = 0.0
        self._last_discovery_ts = 0.0
        self._prev_committed_sig = ((), (), (), ())
        self._last_lock_in = None

    def advance_to_game(self, game_number: Optional[int] = None) -> None:
        """Clear cached previous-game draft state and advance discovery to Game N (Bo3/Bo5)."""
        self.close()
        if game_number is not None and int(game_number) >= 1:
            self.requested_game = int(game_number)
        self.active_draft_id = None
        self.detected_blue_name = None
        self.detected_red_name = None
        with self._lock:
            self._live_payload = None
            self._live_payload_seq = 0
            self._room_closed = False
            self._ws_connected = False
            self._last_ws_msg_ts = 0.0
            self._last_http_poll_ts = 0.0
        self._last_discovery_ts = 0.0
        self._prev_committed_sig = ((), (), (), ())
        self._last_lock_in = None

    def status(self) -> Dict[str, Any]:
        """Structured connection & series status for Companion Deck / server health."""
        with self._lock:
            ws_ok = self._ws_connected
            room_done = self._room_closed or bool((self._live_payload or {}).get("done"))
        return {
            "connected": bool(self.connected),
            "series_slug": self.series_slug,
            "active_draft_id": self.active_draft_id,
            "active_game_index": self.active_game_index,
            "total_games": self.total_games,
            "ws_connected": ws_ok,
            "room_done": room_done,
            "blue_name": self.detected_blue_name,
            "red_name": self.detected_red_name,
            "team1_name": self.series_team1_name,
            "team2_name": self.series_team2_name,
            "last_error": self.last_error,
        }

    def detect_side_swap(self, config: MatchConfig) -> bool:
        """Return True when drafter.lol's live blueName/redName are swapped relative to config."""
        bn = (self.detected_blue_name or "").strip().lower()
        rn = (self.detected_red_name or "").strip().lower()
        if not bn and not rn:
            return False

        def _matches_team(raw: str, name: str, tag: str) -> bool:
            if not raw:
                return False
            n = (name or "").strip().lower()
            t = (tag or "").strip().lower()
            return bool(
                (n and (raw == n or raw in n or n in raw))
                or (t and len(t) >= 2 and (raw == t or re.search(rf"\b{re.escape(t)}\b", raw)))
            )

        b_is_cfg_red = _matches_team(bn, config.red_team.name, config.red_team.tag)
        r_is_cfg_blue = _matches_team(rn, config.blue_team.name, config.blue_team.tag)
        b_is_cfg_blue = _matches_team(bn, config.blue_team.name, config.blue_team.tag)
        r_is_cfg_red = _matches_team(rn, config.red_team.name, config.red_team.tag)
        if b_is_cfg_blue or r_is_cfg_red:
            return False
        return bool((b_is_cfg_red and r_is_cfg_blue) or (b_is_cfg_red and not rn) or (r_is_cfg_blue and not bn))

    @staticmethod
    def _parse_drafter_lol_url(url: str) -> Optional[Tuple[str, Optional[int]]]:
        raw = (url or "").strip()
        if not raw:
            return None
        # Support bare slug (e.g., "u-jcPjza" or "u-jcPjza?game=2")
        m_bare = re.fullmatch(r"([A-Za-z0-9_-]{5,24})(?:\?game=(\d+))?/?", raw)
        if m_bare and "." not in raw and "/" not in raw.rstrip("/"):
            req_g = int(m_bare.group(2)) if m_bare.group(2) and int(m_bare.group(2)) >= 1 else None
            return m_bare.group(1), req_g

        m = re.search(r"(?:https?://)?(?:www\.)?drafter\.lol/(?:(?:draft|room|series)/)?([A-Za-z0-9_-]+)", raw, flags=re.IGNORECASE)
        if not m:
            return None
        slug = m.group(1)
        req_game: Optional[int] = None
        try:
            parse_target = raw if "://" in raw else f"https://{raw}"
            qs = parse_qs(urlparse(parse_target).query)
            if "game" in qs and qs["game"]:
                g = int(qs["game"][0])
                if g >= 1:
                    req_game = g
        except Exception:
            req_game = None
        return slug, req_game

    def _resolve_api_url(self) -> Optional[str]:
        """Resolve non-drafter.lol direct JSON or draftlol.dawe.gg endpoints."""
        if not self.room_url:
            return None
        if self.room_url.endswith(".json") or "/api/" in self.room_url:
            return self.room_url
        m2 = re.search(r"draftlol\.dawe\.gg/([A-Za-z0-9_-]+)", self.room_url)
        if m2:
            return f"https://draftlol.dawe.gg/api/room/{m2.group(1)}"
        if self._parse_drafter_lol_url(self.room_url) is not None:
            return self.room_url
        return self.room_url

    def _discover_drafter_lol_series(
        self,
        slug: str,
        requested_game: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Fetch series game list from drafter.lol Next.js RSC stream and pick active game.

        Critical Bo3/Bo5 behavior: if the caster pasted ``?game=1`` (or requested_game=1),
        once Game 1 has ``done=True`` and Game 2+ has ``done=False``, automatically advance
        to the first unfinished game instead of staying stuck on archived Game 1!
        """
        url = f"https://drafter.lol/draft/{slug}"
        resp = requests.get(
            url,
            headers={"RSC": "1", "User-Agent": "Mozilla/5.0"},
            timeout=max(self.timeout_s, 3.0),
        )
        if resp.status_code != 200:
            self.last_error = f"drafter.lol RSC HTTP {resp.status_code}"
            return None
        drafts = _extract_rsc_drafts(resp.text)
        if not drafts:
            self.last_error = "drafter.lol RSC payload did not contain drafts[]"
            return None
        self.series_games = drafts
        self.total_games = len(drafts)
        self._last_discovery_ts = time.monotonic()

        # Extract series-level team1Name / team2Name if present in RSC stream
        m_t1 = re.search(r'"team1Name":"([^"]+)"', resp.text)
        m_t2 = re.search(r'"team2Name":"([^"]+)"', resp.text)
        if m_t1:
            self.series_team1_name = m_t1.group(1).strip()
        if m_t2:
            self.series_team2_name = m_t2.group(1).strip()

        # 1. If explicitly requested game is still live (done=False), use it
        if requested_game is not None and 1 <= requested_game <= len(drafts):
            cand = drafts[requested_game - 1]
            if not cand.get("done"):
                self.active_game_index = requested_game
                return cand
        # 2. Otherwise auto-advance to the first live unfinished game in the Bo3/Bo5!
        for idx, g in enumerate(drafts, start=1):
            if not g.get("done"):
                self.active_game_index = idx
                return g
        # 3. All games finished: return requested game (if valid) or latest game
        if requested_game is not None and 1 <= requested_game <= len(drafts):
            self.active_game_index = requested_game
            return drafts[requested_game - 1]
        self.active_game_index = len(drafts)
        return drafts[-1]

    def _fetch_socketio_polling_snapshot(self, draft_id: str) -> Optional[Dict[str, Any]]:
        """Perform one-shot Engine.IO v4 HTTP polling handshake + join-room for instant sync."""
        headers = {"User-Agent": "Mozilla/5.0", "Origin": "https://drafter.lol"}
        t_out = max(self.timeout_s, 2.5)
        r1 = requests.get(
            f"{DRAFTER_SOCKET_HTTP_URL}?EIO=4&transport=polling",
            headers=headers,
            timeout=t_out,
        )
        if r1.status_code != 200 or not r1.text.startswith("0"):
            self.last_error = f"drafter.lol socket open HTTP {r1.status_code}"
            return None
        meta = json.loads(r1.text[1:])
        sid = meta.get("sid")
        if not sid:
            return None

        # Connect /guest namespace
        auth_pkt = "40/guest," + json.dumps({"draftSession": str(uuid.uuid4())})
        requests.post(
            f"{DRAFTER_SOCKET_HTTP_URL}?EIO=4&transport=polling&sid={sid}",
            headers=headers,
            data=auth_pkt,
            timeout=t_out,
        )
        requests.get(
            f"{DRAFTER_SOCKET_HTTP_URL}?EIO=4&transport=polling&sid={sid}",
            headers=headers,
            timeout=t_out,
        )
        # Emit join-room
        join_pkt = "42/guest," + json.dumps(["join-room", draft_id])
        requests.post(
            f"{DRAFTER_SOCKET_HTTP_URL}?EIO=4&transport=polling&sid={sid}",
            headers=headers,
            data=join_pkt,
            timeout=t_out,
        )
        r_state = requests.get(
            f"{DRAFTER_SOCKET_HTTP_URL}?EIO=4&transport=polling&sid={sid}",
            headers=headers,
            timeout=t_out,
        )
        if r_state.status_code != 200:
            return None
        for pkt in r_state.text.split("\x1e"):
            payload = self._decode_socketio_guest_packet(pkt)
            if payload is not None:
                return payload
            if "manual-disconnect" in pkt:
                with self._lock:
                    self._room_closed = True
                return None
        return None

    @staticmethod
    def _decode_socketio_guest_packet(pkt: str) -> Optional[Dict[str, Any]]:
        """Decode ``42/guest,["update-state", {...}]`` Engine.IO packet."""
        if not pkt or not pkt.startswith("42/guest,"):
            return None
        try:
            ev = json.loads(pkt[len("42/guest,") :])
            if isinstance(ev, list) and len(ev) >= 2 and ev[0] == "update-state" and isinstance(ev[1], dict):
                return ev[1]
        except Exception:
            return None
        return None

    def _ensure_ws_stream(self, draft_id: str) -> None:
        """Start background WebSocket listener on ``socket.drafter.lol/guest`` for ``draft_id``."""
        if self._ws_draft_id == draft_id and self._ws_thread is not None and self._ws_thread.is_alive():
            return
        self.close()
        self._stop_event = threading.Event()
        self._ws_draft_id = draft_id

        def _worker() -> None:
            try:
                import websocket as ws_lib
            except ImportError:
                return

            while not self._stop_event.is_set():
                ws = None
                try:
                    ws = ws_lib.create_connection(
                        DRAFTER_SOCKET_WS_URL,
                        origin="https://drafter.lol",
                        header=["User-Agent: Mozilla/5.0"],
                        timeout=5.0,
                    )
                    # Receive EIO open frame "0{...}"
                    ws.recv()
                    ws.send("40/guest," + json.dumps({"draftSession": str(uuid.uuid4())}))
                    joined = False
                    while not self._stop_event.is_set():
                        ws.settimeout(2.0)
                        try:
                            msg = ws.recv()
                        except ws_lib.WebSocketTimeoutException:
                            continue
                        if not msg:
                            break
                        if msg == "2":
                            ws.send("3")
                            with self._lock:
                                self._ws_connected = True
                                self._last_ws_msg_ts = time.monotonic()
                            continue
                        if msg.startswith("40/guest") and not joined:
                            ws.send("42/guest," + json.dumps(["join-room", draft_id]))
                            joined = True
                            with self._lock:
                                self._ws_connected = True
                                self._last_ws_msg_ts = time.monotonic()
                            continue
                        if msg.startswith("42/guest,"):
                            if "manual-disconnect" in msg:
                                with self._lock:
                                    self._room_closed = True
                                    self._ws_connected = False
                                return
                            payload = self._decode_socketio_guest_packet(msg)
                            if payload is not None:
                                with self._lock:
                                    self._live_payload = payload
                                    self._live_payload_seq += 1
                                    self._ws_connected = True
                                    self._last_ws_msg_ts = time.monotonic()
                                    self.connected = True
                                    self.last_error = None
                                if payload.get("done"):
                                    with self._lock:
                                        self._room_closed = True
                                        self._ws_connected = False
                                    return
                except Exception as exc:
                    with self._lock:
                        self._ws_connected = False
                    self.last_error = f"drafter.lol socket: {type(exc).__name__}"
                finally:
                    if ws is not None:
                        try:
                            ws.close()
                        except Exception:
                            pass
                if not self._stop_event.is_set():
                    self._stop_event.wait(2.0)

        self._ws_thread = threading.Thread(
            target=_worker,
            name=f"drafter-lol-{draft_id}",
            daemon=True,
        )
        self._ws_thread.start()

    def poll(self, config: MatchConfig, models: BroadcastModels) -> Optional[DraftState]:
        """Poll drafter.lol (RSC + Socket.IO /guest) or direct JSON endpoint."""
        if not self.room_url:
            self.connected = False
            return None

        parsed_dl = self._parse_drafter_lol_url(self.room_url)
        if parsed_dl is not None:
            return self._poll_drafter_lol(parsed_dl[0], parsed_dl[1], config, models)

        api_url = self._resolve_api_url()
        if not api_url:
            self.connected = False
            return None
        try:
            resp = requests.get(api_url, timeout=self.timeout_s)
            if resp.status_code != 200:
                self.connected = False
                self.last_error = f"HTTP {resp.status_code}"
                return None
            data = resp.json()
            self.connected = True
            self.last_error = None
            return self.parse_payload(data, config, models)
        except Exception as exc:
            self.connected = False
            self.last_error = f"{type(exc).__name__}: {exc}"
            return None

    def _poll_drafter_lol(
        self,
        slug: str,
        requested_game: Optional[int],
        config: MatchConfig,
        models: BroadcastModels,
    ) -> Optional[DraftState]:
        self.series_slug = slug
        # Prefer explicit advance_to_game() override if already set higher than URL ?game=1
        eff_requested_game = self.requested_game if (self.requested_game and (requested_game is None or self.requested_game > requested_game)) else requested_game
        self.requested_game = eff_requested_game
        now = time.monotonic()

        with self._lock:
            cached = self._live_payload
            room_closed = self._room_closed
            ws_ok = self._ws_connected
            last_ws_ts = self._last_ws_msg_ts

        # Fast path: live WS stream is active and receiving updates
        if cached is not None and not room_closed and self.active_draft_id:
            # Resilient fallback: if WS isn't connected or hasn't heard from server in >=4s,
            # refresh via HTTP Engine.IO polling every 2.0s so draft updates NEVER freeze!
            if (not ws_ok or (now - last_ws_ts) >= 4.0) and (now - self._last_http_poll_ts) >= 2.0:
                self._last_http_poll_ts = now
                try:
                    snap = self._fetch_socketio_polling_snapshot(self.active_draft_id)
                    if snap is not None:
                        with self._lock:
                            self._live_payload = snap
                            self._live_payload_seq += 1
                            if snap.get("done"):
                                self._room_closed = True
                        cached = snap
                except Exception:
                    pass
                if self._ws_thread is None or not self._ws_thread.is_alive():
                    self._ensure_ws_stream(self.active_draft_id)
            self.connected = True
            self.last_error = None
            return self.parse_payload(cached, config, models)

        # Discover (or re-discover if room finished and next Bo3/Bo5 game may have opened)
        should_discover = (
            self.active_draft_id is None
            or (room_closed and (now - self._last_discovery_ts) >= 4.0)
        )
        target_game: Optional[Dict[str, Any]] = None
        if should_discover:
            try:
                target_game = self._discover_drafter_lol_series(slug, eff_requested_game)
            except Exception as exc:
                self.last_error = f"drafter.lol RSC error: {type(exc).__name__}: {exc}"
                target_game = None

        if target_game is not None:
            new_draft_id = str(target_game.get("draftId") or "").strip()
            is_done = bool(target_game.get("done"))
            is_hidden = bool(target_game.get("finishedDataHidden"))

            if not is_done and new_draft_id:
                if new_draft_id != self.active_draft_id:
                    self.active_draft_id = new_draft_id
                    with self._lock:
                        self._live_payload = None
                        self._room_closed = False
                    # Instant initial snapshot via EIO v4 polling + persistent WS listener
                    try:
                        snap = self._fetch_socketio_polling_snapshot(new_draft_id)
                        if snap is not None:
                            with self._lock:
                                self._live_payload = snap
                                self._live_payload_seq += 1
                    except Exception:
                        pass
                    self._ensure_ws_stream(new_draft_id)
                elif self._ws_thread is None or not self._ws_thread.is_alive():
                    self._ensure_ws_stream(new_draft_id)
            elif is_done and not is_hidden and any(target_game.get(f"bluePick{i}") for i in range(1, 6)):
                self.active_draft_id = new_draft_id or self.active_draft_id
                self.connected = True
                self.last_error = None
                return self.parse_payload(target_game, config, models)
            elif is_done and is_hidden and cached is None:
                self.connected = False
                self.last_error = (
                    f"drafter.lol series {slug} has only archived completed drafts "
                    "(finishedDataHidden=true; live Socket.IO streams active drafts)"
                )
                return None

        with self._lock:
            cached = self._live_payload
        if cached is not None:
            self.connected = True
            self.last_error = None
            return self.parse_payload(cached, config, models)
        self.connected = False
        return None

    def parse_payload(
        self,
        data: Dict[str, Any],
        config: MatchConfig,
        models: BroadcastModels,
    ) -> DraftState:
        """Normalize drafter.lol (Socket.IO / RSC) or draftlol JSON payload into DraftState."""
        # Flavor A: Real drafter.lol Socket.IO update-state payload
        if isinstance(data.get("draft"), dict) and (
            "pick" in data["draft"] or "ban" in data["draft"]
        ):
            return self._parse_drafter_lol_socket_state(data, config, models)

        # Flavor B: Real drafter.lol RSC single-game dict (bluePick1..5 / blueBan1..5)
        if any(k in data for k in ("bluePick1", "blueBan1", "redPick1", "redBan1")):
            return self._parse_drafter_lol_rsc_game(data, config, models)

        # Flavor C: Legacy / draftlol.dawe.gg flat payload
        return self._parse_legacy_payload(data, config, models)

    def _parse_drafter_lol_socket_state(
        self,
        data: Dict[str, Any],
        config: MatchConfig,
        models: BroadcastModels,
    ) -> DraftState:
        """Parse live ``socket.drafter.lol/guest`` ``update-state`` payload."""
        draft_obj = data.get("draft") or {}
        ban_obj = draft_obj.get("ban") or {}
        pick_obj = draft_obj.get("pick") or {}

        drafter_meta = data.get("drafter") or {}
        blue_meta = drafter_meta.get("blue") if isinstance(drafter_meta.get("blue"), dict) else {}
        red_meta = drafter_meta.get("red") if isinstance(drafter_meta.get("red"), dict) else {}
        red_po = str(red_meta.get("pickOrder") or "").lower()
        blue_po = str(blue_meta.get("pickOrder") or "").lower()
        if red_po == "first":
            first_pick_side: Literal["blue", "red"] = "red"
        elif blue_po == "first":
            first_pick_side = "blue"
        else:
            first_pick_side = config.first_pick_side

        # Track live blueName / redName for Bo3/Bo5 side-swap detection
        b_name = str(data.get("blueName") or blue_meta.get("team") or "").strip()
        r_name = str(data.get("redName") or red_meta.get("team") or "").strip()
        if b_name and b_name.lower() != "blue":
            self.detected_blue_name = b_name
        if r_name and r_name.lower() != "red":
            self.detected_red_name = r_name
        if data.get("team1Name"):
            self.series_team1_name = str(data["team1Name"]).strip()
        if data.get("team2Name"):
            self.series_team2_name = str(data["team2Name"]).strip()

        step = str(data.get("step") or "").strip()
        step_low = step.lower()
        done = bool(data.get("done"))
        timer_s = float(data.get("currentTime") or 0.0)

        # Determine active step ("draft.ban.blue.2" | "ban.blue.2" | "draft.pick.red.3" | "roleConfirm" | "end" | "")
        active_kind: Optional[Literal["ban", "pick"]] = None
        active_side: Optional[Literal["blue", "red"]] = None
        active_num: Optional[int] = None
        m_step = re.match(r"^(?:draft\.)?(ban|pick)\.(blue|red)\.(\d+)$", step_low)
        if m_step:
            active_kind = m_step.group(1)  # type: ignore[assignment]
            active_side = m_step.group(2)  # type: ignore[assignment]
            active_num = int(m_step.group(3))

        def _slot_val(mapping: Any, num: int) -> str:
            if isinstance(mapping, dict):
                v = mapping.get(str(num)) or mapping.get(num) or ""
            elif isinstance(mapping, list) and 0 <= num - 1 < len(mapping):
                v = mapping[num - 1] or ""
            else:
                v = ""
            txt = str(v).strip()
            return "" if txt.lower() == "none" else txt

        # Bans (exclude currently-hovered un-locked ban from committed bans list)
        bans_b: List[str] = []
        bans_r: List[str] = []
        hovered_champ: Optional[str] = None
        for side_name, target in (("blue", bans_b), ("red", bans_r)):
            side_map = ban_obj.get(side_name) or {}
            for num in range(1, 6):
                raw_c = _slot_val(side_map, num)
                if not raw_c:
                    continue
                if active_kind == "ban" and active_side == side_name and active_num == num and not done:
                    hovered_champ = raw_c
                    continue
                target.append(models.canonical_champion_id(raw_c) or raw_c)

        # Picks in top-to-bottom pick order (slot 0 = Pick 1 .. slot 4 = Pick 5)
        picks_b = _blank_picks(config.blue_team.roster)
        picks_r = _blank_picks(config.red_team.roster)
        for side_name, plist in (("blue", picks_b), ("red", picks_r)):
            side_map = pick_obj.get(side_name) or {}
            for num in range(1, 6):
                idx = num - 1
                plist[idx].pick_order = num
                raw_c = _slot_val(side_map, num)
                if not raw_c:
                    continue
                cid = models.canonical_champion_id(raw_c) or raw_c
                disp_c = _display_champ_name(raw_c, cid)
                is_hover = (
                    active_kind == "pick"
                    and active_side == side_name
                    and active_num == num
                    and not done
                )
                plist[idx].champion = disp_c
                plist[idx].champion_key = cid
                plist[idx].hovering = is_hover
                plist[idx].locked = not is_hover
                if is_hover:
                    hovered_champ = disp_c

        active_slot: Optional[ActiveDraftSlot] = None
        if active_kind and active_side and active_num and not done:
            roster = config.blue_team.roster if active_side == "blue" else config.red_team.roster
            idx = max(0, min(4, active_num - 1))
            active_slot = ActiveDraftSlot(
                side=active_side,
                action_type=active_kind,
                index=idx,
                champion=hovered_champ,
                champion_key=models.canonical_champion_id(hovered_champ) if hovered_champ else None,
                player_name=roster[idx] if (active_kind == "pick" and idx < len(roster)) else "",
                lock_seq=self._lock_seq,
            )

        # Track new ban/pick lock-ins so Draft overlay fires lock-in animations smoothly
        cur_sig = (
            tuple(bans_b),
            tuple(bans_r),
            tuple(p.champion_key or "" for p in picks_b if p.locked),
            tuple(p.champion_key or "" for p in picks_r if p.locked),
        )
        if cur_sig != self._prev_committed_sig:
            prev_bb, prev_br, prev_pb, prev_pr = self._prev_committed_sig
            if len(cur_sig[0]) > len(prev_bb):
                self._lock_seq += 1
                ck = cur_sig[0][-1]
                self._last_lock_in = ActiveDraftSlot(side="blue", action_type="ban", index=len(cur_sig[0]) - 1, champion=ck, champion_key=ck, lock_seq=self._lock_seq)
            elif len(cur_sig[1]) > len(prev_br):
                self._lock_seq += 1
                ck = cur_sig[1][-1]
                self._last_lock_in = ActiveDraftSlot(side="red", action_type="ban", index=len(cur_sig[1]) - 1, champion=ck, champion_key=ck, lock_seq=self._lock_seq)
            elif len(cur_sig[2]) > len(prev_pb):
                self._lock_seq += 1
                idx_l = len(cur_sig[2]) - 1
                pk = next((p for p in reversed(picks_b) if p.locked), None)
                if pk:
                    self._last_lock_in = ActiveDraftSlot(side="blue", action_type="pick", index=pk.slot_idx, champion=pk.champion, champion_key=pk.champion_key, player_name=pk.player_name, lock_seq=self._lock_seq)
            elif len(cur_sig[3]) > len(prev_pr):
                self._lock_seq += 1
                pk = next((p for p in reversed(picks_r) if p.locked), None)
                if pk:
                    self._last_lock_in = ActiveDraftSlot(side="red", action_type="pick", index=pk.slot_idx, champion=pk.champion, champion_key=pk.champion_key, player_name=pk.player_name, lock_seq=self._lock_seq)
            self._prev_committed_sig = cur_sig

        # Phase mapping from real drafter.lol step
        n_locked = sum(1 for p in picks_b + picks_r if p.locked)
        n_bans = len(bans_b) + len(bans_r)
        if done or step_low == "end":
            phase: Any = "COMPLETE"
        elif step_low in ("roleconfirm", "roleconfirmation"):
            phase = "FINALIZATION"
        elif active_kind == "ban":
            phase = "BAN_PHASE_1" if (active_num or 1) <= 3 else "BAN_PHASE_2"
        elif active_kind == "pick":
            phase = "PICK_PHASE_1" if (active_num or 1) <= 3 else "PICK_PHASE_2"
        elif n_locked >= 10:
            phase = "FINALIZATION"
        elif n_bans == 0 and n_locked == 0:
            phase = "IDLE"
        elif n_bans < 6:
            phase = "BAN_PHASE_1"
        elif n_locked < 6:
            phase = "PICK_PHASE_1"
        elif n_bans < 10:
            phase = "BAN_PHASE_2"
        else:
            phase = "PICK_PHASE_2"

        # Role confirmation & role-swap reordering
        roles_confirmed = False
        rc = data.get("roleConfirmation")
        if isinstance(rc, dict):
            rc_phase = str(rc.get("phase") or "").lower()
            assigns = rc.get("assignments")
            if isinstance(assigns, dict) and (rc_phase == "revealed" or done):
                b_map = assigns.get("blue") if isinstance(assigns.get("blue"), dict) else {}
                r_map = assigns.get("red") if isinstance(assigns.get("red"), dict) else {}
                if len(b_map) >= 5 and len(r_map) >= 5:
                    picks_b = _reorder_picks_by_roles(picks_b, b_map, config.blue_team.roster, models)
                    picks_r = _reorder_picks_by_roles(picks_r, r_map, config.red_team.roster, models)
                    roles_confirmed = True
                if rc_phase == "revealed":
                    phase = "COMPLETE"

        # Fallback: once draft is COMPLETE with 10 locked picks, infer roles via pricing/roles.py
        if phase == "COMPLETE" and not roles_confirmed and n_locked >= 10:
            b_champs = [p.champion_key or p.champion or "" for p in picks_b if p.champion_key or p.champion]
            r_champs = [p.champion_key or p.champion or "" for p in picks_r if p.champion_key or p.champion]
            if len(b_champs) == 5 and len(r_champs) == 5:
                picks_b = _reorder_picks_by_roles(
                    picks_b,
                    models.infer_roles(config.blue_team.name, b_champs),
                    config.blue_team.roster,
                    models,
                )
                picks_r = _reorder_picks_by_roles(
                    picks_r,
                    models.infer_roles(config.red_team.name, r_champs),
                    config.red_team.roster,
                    models,
                )
                roles_confirmed = True

        burned = _collect_fearless_burned(data, config, models)
        return DraftState(
            phase=phase,
            first_pick_side=first_pick_side,
            timer_s=timer_s,
            fearless_burned=burned,
            bans_blue=bans_b,
            bans_red=bans_r,
            picks_blue=picks_b,
            picks_red=picks_r,
            active_slot=active_slot,
            last_lock_in=self._last_lock_in,
            roles_confirmed=roles_confirmed,
        )

    def _parse_drafter_lol_rsc_game(
        self,
        data: Dict[str, Any],
        config: MatchConfig,
        models: BroadcastModels,
    ) -> DraftState:
        """Parse a single game dict from drafter.lol's RSC ``drafts[]`` array."""
        bans_b = [
            models.canonical_champion_id(str(data[f"blueBan{i}"]))
            for i in range(1, 6)
            if data.get(f"blueBan{i}") and str(data[f"blueBan{i}"]).lower() != "none"
        ]
        bans_r = [
            models.canonical_champion_id(str(data[f"redBan{i}"]))
            for i in range(1, 6)
            if data.get(f"redBan{i}") and str(data[f"redBan{i}"]).lower() != "none"
        ]
        picks_b = _blank_picks(config.blue_team.roster)
        picks_r = _blank_picks(config.red_team.roster)
        for i in range(1, 6):
            cb = str(data.get(f"bluePick{i}") or "").strip()
            if cb and cb.lower() != "none":
                cid_b = models.canonical_champion_id(cb) or cb
                picks_b[i - 1].pick_order = i
                picks_b[i - 1].champion = _display_champ_name(cb, cid_b)
                picks_b[i - 1].champion_key = cid_b
                picks_b[i - 1].locked = True
            cr = str(data.get(f"redPick{i}") or "").strip()
            if cr and cr.lower() != "none":
                cid_r = models.canonical_champion_id(cr) or cr
                picks_r[i - 1].pick_order = i
                picks_r[i - 1].champion = _display_champ_name(cr, cid_r)
                picks_r[i - 1].champion_key = cid_r
                picks_r[i - 1].locked = True

        n_locked = sum(1 for p in picks_b + picks_r if p.locked)
        done = bool(data.get("done")) or n_locked >= 10
        phase: Any = "COMPLETE" if done else ("IDLE" if (n_locked == 0 and not bans_b and not bans_r) else "PICK_PHASE_1")
        fp_raw = str(data.get("firstPick") or "").lower()
        first_pick_side: Literal["blue", "red"] = "red" if fp_raw == "red" else ("blue" if fp_raw == "blue" else config.first_pick_side)

        roles_confirmed = False
        ra = data.get("roleAssignments")
        if isinstance(ra, dict) and isinstance(ra.get("blue"), dict) and isinstance(ra.get("red"), dict):
            picks_b = _reorder_picks_by_roles(picks_b, ra["blue"], config.blue_team.roster, models)
            picks_r = _reorder_picks_by_roles(picks_r, ra["red"], config.red_team.roster, models)
            roles_confirmed = True
        elif done and n_locked >= 10:
            b_champs = [p.champion_key or "" for p in picks_b if p.champion_key]
            r_champs = [p.champion_key or "" for p in picks_r if p.champion_key]
            if len(b_champs) == 5 and len(r_champs) == 5:
                picks_b = _reorder_picks_by_roles(
                    picks_b, models.infer_roles(config.blue_team.name, b_champs), config.blue_team.roster, models
                )
                picks_r = _reorder_picks_by_roles(
                    picks_r, models.infer_roles(config.red_team.name, r_champs), config.red_team.roster, models
                )
                roles_confirmed = True

        return DraftState(
            phase=phase,
            first_pick_side=first_pick_side,
            timer_s=0.0 if done else 30.0,
            fearless_burned=_collect_fearless_burned(data, config, models),
            bans_blue=bans_b,
            bans_red=bans_r,
            picks_blue=picks_b,
            picks_red=picks_r,
            roles_confirmed=roles_confirmed,
        )

    def _parse_legacy_payload(
        self,
        data: Dict[str, Any],
        config: MatchConfig,
        models: BroadcastModels,
    ) -> DraftState:
        """Normalize legacy / draftlol.dawe.gg flat JSON payloads into DraftState."""
        bans_b = [models.canonical_champion_id(c) for c in (data.get("blueBans") or data.get("bans_blue") or []) if c]
        bans_r = [models.canonical_champion_id(c) for c in (data.get("redBans") or data.get("bans_red") or []) if c]
        raw_pb = data.get("bluePicks") or data.get("picks_blue") or []
        raw_pr = data.get("redPicks") or data.get("picks_red") or []
        burned = _collect_fearless_burned(data, config, models)

        picks_b = _blank_picks(config.blue_team.roster)
        picks_r = _blank_picks(config.red_team.roster)
        for i, entry in enumerate(raw_pb[:5]):
            ch = entry.get("champion") if isinstance(entry, dict) else entry
            picks_b[i].pick_order = int(entry.get("pick_order", i + 1)) if isinstance(entry, dict) else (i + 1)
            if ch:
                cid = models.canonical_champion_id(str(ch))
                picks_b[i].champion = str(ch)
                picks_b[i].champion_key = cid
                picks_b[i].locked = bool(entry.get("locked", True)) if isinstance(entry, dict) else True
                picks_b[i].hovering = bool(entry.get("hovering", False)) if isinstance(entry, dict) else False
        for i, entry in enumerate(raw_pr[:5]):
            ch = entry.get("champion") if isinstance(entry, dict) else entry
            picks_r[i].pick_order = int(entry.get("pick_order", i + 1)) if isinstance(entry, dict) else (i + 1)
            if ch:
                cid = models.canonical_champion_id(str(ch))
                picks_r[i].champion = str(ch)
                picks_r[i].champion_key = cid
                picks_r[i].locked = bool(entry.get("locked", True)) if isinstance(entry, dict) else True
                picks_r[i].hovering = bool(entry.get("hovering", False)) if isinstance(entry, dict) else False

        n_locked = sum(1 for p in picks_b + picks_r if p.locked)
        n_bans = len(bans_b) + len(bans_r)
        if n_locked >= 10:
            phase: Any = "COMPLETE"
        elif n_bans == 0 and n_locked == 0 and str(data.get("status") or "").lower() in ("waiting", "idle"):
            phase = "IDLE"
        elif n_bans < 6:
            phase = "BAN_PHASE_1"
        elif n_locked < 6:
            phase = "PICK_PHASE_1"
        elif n_bans < 10:
            phase = "BAN_PHASE_2"
        else:
            phase = "PICK_PHASE_2"

        roles_confirmed = bool(data.get("rolesConfirmed") or data.get("roles_confirmed"))
        ra = data.get("roleAssignments") or data.get("role_assignments")
        if isinstance(ra, dict) and isinstance(ra.get("blue"), dict) and isinstance(ra.get("red"), dict):
            picks_b = _reorder_picks_by_roles(picks_b, ra["blue"], config.blue_team.roster, models)
            picks_r = _reorder_picks_by_roles(picks_r, ra["red"], config.red_team.roster, models)
            roles_confirmed = True
        elif phase == "COMPLETE" and not roles_confirmed:
            b_champs = [p.champion_key or "" for p in picks_b if p.champion_key]
            r_champs = [p.champion_key or "" for p in picks_r if p.champion_key]
            if len(b_champs) == 5 and len(r_champs) == 5:
                picks_b = _reorder_picks_by_roles(
                    picks_b, models.infer_roles(config.blue_team.name, b_champs), config.blue_team.roster, models
                )
                picks_r = _reorder_picks_by_roles(
                    picks_r, models.infer_roles(config.red_team.name, r_champs), config.red_team.roster, models
                )
                roles_confirmed = True

        return DraftState(
            phase=phase,
            first_pick_side=config.first_pick_side,
            timer_s=float(data.get("timer", 30.0) or 0.0),
            fearless_burned=burned,
            bans_blue=bans_b,
            bans_red=bans_r,
            picks_blue=picks_b,
            picks_red=picks_r,
            roles_confirmed=roles_confirmed,
        )


# ---------------------------------------------------------------------------
# Tier 2: Local LCU Lockfile Connector
# ---------------------------------------------------------------------------


class LCUDraftConnector:
    """Reads Riot's local LCU lockfile to poll champ select & gameflow state.

    Gracefully tolerates HTTP 404 on `/lol-champ-select/v1/session` (expected
    for standard custom-lobby spectator clients) and exposes :meth:`get_gameflow_phase`
    for automatic ``InProgress`` spectator-delay countdown tracking.
    """

    def __init__(
        self,
        lockfile_path: Optional[str | os.PathLike[str]] = None,
        timeout_s: float = 0.5,
    ) -> None:
        self.lockfile_path = Path(lockfile_path) if lockfile_path else None
        self.timeout_s = float(timeout_s)
        self.connected: bool = False
        self.gameflow_phase: Optional[str] = None
        self.last_error: Optional[str] = None
        self._port: Optional[int] = None
        self._auth_header: Optional[str] = None
        self._champ_id_to_key: Dict[int, str] = {}

    def _discover_lockfile(self) -> Optional[Tuple[int, str]]:
        candidates = [self.lockfile_path] if self.lockfile_path else list(DEFAULT_LOCKFILE_PATHS)
        for p in candidates:
            if p and p.is_file():
                try:
                    parts = p.read_text(encoding="utf-8").strip().split(":")
                    if len(parts) >= 4:
                        port = int(parts[2])
                        password = parts[3]
                        token = base64.b64encode(f"riot:{password}".encode("utf-8")).decode("ascii")
                        return port, f"Basic {token}"
                except Exception:
                    continue
        return None

    def _get(self, path: str) -> Optional[Any]:
        creds = self._discover_lockfile()
        if not creds:
            self.connected = False
            self.last_error = "LCU lockfile not found"
            return None
        port, auth = creds
        self._port, self._auth_header = port, auth
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                resp = requests.get(
                    f"https://127.0.0.1:{port}{path}",
                    headers={"Authorization": auth},
                    verify=False,
                    timeout=self.timeout_s,
                )
            if resp.status_code == 200:
                self.connected = True
                self.last_error = None
                return resp.json()
            self.last_error = f"HTTP {resp.status_code} on {path}"
            return None
        except requests.RequestException as exc:
            self.connected = False
            self.last_error = f"{type(exc).__name__}: {exc}"
            return None

    def get_gameflow_phase(self) -> Optional[str]:
        """Poll LCU ``/lol-gameflow/v1/session`` (with ``/gameflow-phase`` fallback).

        Returns the normalized phase string (e.g., ``"ChampSelect"``, ``"GameStart"``,
        ``"InProgress"``, ``"WaitingForStats"``, ``"EndOfGame"``) or ``None`` if LCU
        is unavailable. Used by the Loading screen to start the spectator-delay timer
        automatically the moment the match transitions to ``InProgress``.
        """
        gf = self._get("/lol-gameflow/v1/session")
        if isinstance(gf, dict) and gf.get("phase"):
            self.gameflow_phase = str(gf["phase"]).strip()
            return self.gameflow_phase
        raw_phase = self._get("/lol-gameflow/v1/gameflow-phase")
        if isinstance(raw_phase, str) and raw_phase.strip():
            self.gameflow_phase = raw_phase.strip()
            return self.gameflow_phase
        return None

    def _load_champ_numeric_map(self, models: BroadcastModels) -> None:
        if self._champ_id_to_key:
            return
        cj = models.assets_dir / "champion.json"
        if cj.exists():
            try:
                data = json.loads(cj.read_text(encoding="utf-8")).get("data", {})
                for cid, entry in data.items():
                    key_num = int(entry.get("key") or 0)
                    if key_num:
                        self._champ_id_to_key[key_num] = cid
            except Exception:
                pass

    def poll(self, config: MatchConfig, models: BroadcastModels) -> Optional[DraftState]:
        """Poll LCU gameflow + champ-select endpoints; return DraftState if active."""
        self.get_gameflow_phase()
        session = self._get("/lol-champ-select/v1/session")
        if session is None:
            session = self._get("/lol-champ-select-legacy/v1/session")
        if not isinstance(session, dict):
            return None
        self._load_champ_numeric_map(models)
        return self.parse_session(session, config, models)

    def parse_session(self, session: Dict[str, Any], config: MatchConfig, models: BroadcastModels) -> DraftState:
        """Convert LCU champ-select session payload into DraftState."""
        bans_b: List[str] = []
        bans_r: List[str] = []
        picks_b = _blank_picks(config.blue_team.roster)
        picks_r = _blank_picks(config.red_team.roster)

        my_team = session.get("myTeam") or []
        their_team = session.get("theirTeam") or []

        # Track assigned positions if LCU provides them
        pos_map_b: Dict[str, str] = {}
        pos_map_r: Dict[str, str] = {}

        for idx, slot in enumerate(my_team[:5]):
            picks_b[idx].pick_order = idx + 1
            cid_num = int(slot.get("championId") or 0)
            if cid_num:
                ck = self._champ_id_to_key.get(cid_num, str(cid_num))
                picks_b[idx].champion = ck
                picks_b[idx].champion_key = ck
                picks_b[idx].locked = True
                pos = str(slot.get("assignedPosition") or "").strip().lower()
                if pos:
                    pos_map_b[pos] = ck
        for idx, slot in enumerate(their_team[:5]):
            picks_r[idx].pick_order = idx + 1
            cid_num = int(slot.get("championId") or 0)
            if cid_num:
                ck = self._champ_id_to_key.get(cid_num, str(cid_num))
                picks_r[idx].champion = ck
                picks_r[idx].champion_key = ck
                picks_r[idx].locked = True
                pos = str(slot.get("assignedPosition") or "").strip().lower()
                if pos:
                    pos_map_r[pos] = ck

        bans_obj = session.get("bans") or {}
        for cid_num in bans_obj.get("myTeamBans") or []:
            if int(cid_num or 0):
                bans_b.append(self._champ_id_to_key.get(int(cid_num), str(cid_num)))
        for cid_num in bans_obj.get("theirTeamBans") or []:
            if int(cid_num or 0):
                bans_r.append(self._champ_id_to_key.get(int(cid_num), str(cid_num)))

        timer_ms = float((session.get("timer") or {}).get("adjustedTimeLeftInPhase") or 0.0)
        lcu_phase = str((session.get("timer") or {}).get("phase") or "BAN_PICK")
        n_locked = sum(1 for p in picks_b + picks_r if p.locked)
        phase: Any = "FINALIZATION" if lcu_phase == "FINALIZATION" else "PICK_PHASE_1"
        if n_locked >= 10:
            phase = "COMPLETE"

        roles_confirmed = False
        if len(pos_map_b) == 5 and len(pos_map_r) == 5:
            picks_b = _reorder_picks_by_roles(picks_b, pos_map_b, config.blue_team.roster, models)
            picks_r = _reorder_picks_by_roles(picks_r, pos_map_r, config.red_team.roster, models)
            roles_confirmed = True
        elif phase == "COMPLETE" and n_locked >= 10:
            b_champs = [p.champion_key or "" for p in picks_b if p.champion_key]
            r_champs = [p.champion_key or "" for p in picks_r if p.champion_key]
            if len(b_champs) == 5 and len(r_champs) == 5:
                picks_b = _reorder_picks_by_roles(
                    picks_b, models.infer_roles(config.blue_team.name, b_champs), config.blue_team.roster, models
                )
                picks_r = _reorder_picks_by_roles(
                    picks_r, models.infer_roles(config.red_team.name, r_champs), config.red_team.roster, models
                )
                roles_confirmed = True

        return DraftState(
            phase=phase,
            first_pick_side=config.first_pick_side,
            timer_s=round(timer_ms / 1000.0, 1),
            fearless_burned=list(config.fearless_burned),
            bans_blue=bans_b,
            bans_red=bans_r,
            picks_blue=picks_b,
            picks_red=picks_r,
            roles_confirmed=roles_confirmed,
        )


# ---------------------------------------------------------------------------
# Tier 3: Companion Quick-Draft Manager + Role Swaps + Auto-Reconcile
# ---------------------------------------------------------------------------


class CompanionDraftManager:
    """Keyboard/UI-driven manual draft manager with undo, Fearless pool, role swaps, and live reconcile."""

    def __init__(self, config: MatchConfig, models: BroadcastModels) -> None:
        self.models = models
        self._lock_seq: int = 0
        self._step_idx: int = 0
        self._history: List[Dict[str, Any]] = []
        self.state = self._new_state(config)

    def _new_state(self, config: MatchConfig) -> DraftState:
        st = DraftState(
            phase="BAN_PHASE_1",
            skin="frame",
            first_pick_side=config.first_pick_side,
            timer_s=30.0,
            fearless_burned=list(config.fearless_burned),
            bans_blue=[],
            bans_red=[],
            picks_blue=_blank_picks(config.blue_team.roster),
            picks_red=_blank_picks(config.red_team.roster),
            roles_confirmed=False,
        )
        self._update_active_slot(st, config)
        return st

    def reset(self, config: MatchConfig) -> DraftState:
        self._step_idx = 0
        self._history.clear()
        self.state = self._new_state(config)
        return self.state

    def _confirm_and_reorder_roles(
        self,
        st: DraftState,
        config: MatchConfig,
        assignments: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> None:
        """Reorder both sides into TOP/JUNGLE/MIDDLE/BOTTOM/UTILITY and set roles_confirmed=True."""
        b_champs = [p.champion_key or p.champion or "" for p in st.picks_blue if p.champion_key or p.champion]
        r_champs = [p.champion_key or p.champion or "" for p in st.picks_red if p.champion_key or p.champion]
        b_map = (assignments or {}).get("blue") or (
            self.models.infer_roles(config.blue_team.name, b_champs) if len(b_champs) == 5 else {}
        )
        r_map = (assignments or {}).get("red") or (
            self.models.infer_roles(config.red_team.name, r_champs) if len(r_champs) == 5 else {}
        )
        if b_map:
            st.picks_blue = _reorder_picks_by_roles(st.picks_blue, b_map, config.blue_team.roster, self.models)
        if r_map:
            st.picks_red = _reorder_picks_by_roles(st.picks_red, r_map, config.red_team.roster, self.models)
        st.roles_confirmed = True

    def _update_active_slot(self, st: DraftState, config: MatchConfig) -> None:
        if self._step_idx >= len(DRAFT_ORDER_TEMPLATE):
            st.phase = "COMPLETE"
            st.active_slot = None
            if not st.roles_confirmed:
                self._confirm_and_reorder_roles(st, config)
            return
        phase_str, act_type, is_fp, slot_idx = DRAFT_ORDER_TEMPLATE[self._step_idx]
        side: Literal["blue", "red"] = (
            st.first_pick_side if is_fp else ("red" if st.first_pick_side == "blue" else "blue")
        )
        st.phase = phase_str  # type: ignore[assignment]
        roster = config.blue_team.roster if side == "blue" else config.red_team.roster
        pname = roster[slot_idx] if (act_type == "pick" and slot_idx < len(roster)) else ""
        st.active_slot = ActiveDraftSlot(
            side=side,
            action_type=act_type,
            index=slot_idx,
            player_name=pname,
            lock_seq=self._lock_seq,
        )

    def apply_action(self, payload: Dict[str, Any], config: MatchConfig) -> DraftState:
        """Apply a Companion `draft_action` command."""
        op = str(payload.get("op") or payload.get("type") or "lock").lower()
        if op == "reset":
            return self.reset(config)
        if op == "set_skin":
            skin = str(payload.get("skin") or "frame").lower()
            if skin in ("frame", "bottom"):
                self.state.skin = skin  # type: ignore[assignment]
            return self.state
        if op == "set_first_pick":
            fp = str(payload.get("side") or "blue").lower()
            if fp in ("blue", "red"):
                self.state.first_pick_side = fp  # type: ignore[assignment]
                self._update_active_slot(self.state, config)
            return self.state
        if op == "swap_roles":
            side_s = str(payload.get("side") or "blue").lower()
            i = int(payload.get("from_idx", 0))
            j = int(payload.get("to_idx", 1))
            picks = self.state.picks_blue if side_s == "blue" else self.state.picks_red
            roster = config.blue_team.roster if side_s == "blue" else config.red_team.roster
            if 0 <= i < len(picks) and 0 <= j < len(picks) and i != j:
                self._history.append({"step_idx": self._step_idx, "state": self.state.model_dump()})
                a, b = picks[i], picks[j]
                a.champion, b.champion = b.champion, a.champion
                a.champion_key, b.champion_key = b.champion_key, a.champion_key
                a.pick_order, b.pick_order = b.pick_order, a.pick_order
                a.locked, b.locked = b.locked, a.locked
                a.hovering, b.hovering = b.hovering, a.hovering
                if i < len(roster):
                    a.player_name = roster[i]
                if j < len(roster):
                    b.player_name = roster[j]
            return self.state
        if op == "confirm_roles":
            self._history.append({"step_idx": self._step_idx, "state": self.state.model_dump()})
            assigns = payload.get("assignments") if isinstance(payload.get("assignments"), dict) else None
            self._confirm_and_reorder_roles(self.state, config, assignments=assigns)
            return self.state
        if op == "complete":
            self.state.phase = "COMPLETE"
            self.state.active_slot = None
            if not self.state.roles_confirmed:
                self._confirm_and_reorder_roles(self.state, config)
            return self.state
        if op == "undo":
            if self._history:
                prev = self._history.pop()
                self._step_idx = prev["step_idx"]
                self.state = DraftState.model_validate(prev["state"])
            return self.state

        champ_raw = str(payload.get("champion") or "").strip()
        if not champ_raw:
            return self.state
        cid = self.models.canonical_champion_id(champ_raw) or champ_raw

        if op == "hover":
            if self.state.active_slot is not None:
                self.state.active_slot.champion = champ_raw
                self.state.active_slot.champion_key = cid
                if self.state.active_slot.action_type == "pick":
                    picks = (
                        self.state.picks_blue
                        if self.state.active_slot.side == "blue"
                        else self.state.picks_red
                    )
                    slot_i = max(0, min(4, self.state.active_slot.index))
                    if not picks[slot_i].locked:
                        picks[slot_i].champion = champ_raw
                        picks[slot_i].champion_key = cid
                        picks[slot_i].hovering = True
            return self.state

        self._history.append({"step_idx": self._step_idx, "state": self.state.model_dump()})

        explicit_side = payload.get("side")
        explicit_idx = payload.get("slot_idx")
        act = self.state.active_slot
        side: Literal["blue", "red"] = (
            explicit_side if explicit_side in ("blue", "red") else (act.side if act else "blue")
        )
        act_type: Literal["ban", "pick"] = (
            "ban" if op == "ban" else ("pick" if op == "pick" else (act.action_type if act else "pick"))
        )
        idx = int(explicit_idx) if explicit_idx is not None else (act.index if act else 0)

        self._lock_seq += 1
        if act_type == "ban":
            target = self.state.bans_blue if side == "blue" else self.state.bans_red
            if len(target) < 5:
                target.append(cid)
            pname = ""
        else:
            picks = self.state.picks_blue if side == "blue" else self.state.picks_red
            slot_i = max(0, min(4, idx))
            picks[slot_i].pick_order = slot_i + 1
            picks[slot_i].champion = champ_raw
            picks[slot_i].champion_key = cid
            picks[slot_i].locked = True
            picks[slot_i].hovering = False
            pname = picks[slot_i].player_name

        self.state.last_lock_in = ActiveDraftSlot(
            side=side,
            action_type=act_type,
            index=idx,
            champion=champ_raw,
            champion_key=cid,
            player_name=pname,
            lock_seq=self._lock_seq,
        )
        if explicit_side is None and explicit_idx is None:
            self._step_idx = min(len(DRAFT_ORDER_TEMPLATE), self._step_idx + 1)
        self._update_active_slot(self.state, config)
        return self.state

    def reconcile_from_players(self, players: Sequence[PlayerFrame]) -> DraftState:
        """Auto-reconcile draft picks & player names once LiveClient playerlist arrives."""
        if len(players) < 10:
            return self.state
        for p in players:
            picks = self.state.picks_blue if p.team == "blue" else self.state.picks_red
            idx = p.slot if p.team == "blue" else (p.slot - 5)
            if 0 <= idx < 5:
                picks[idx].player_name = p.display_name
                picks[idx].role = p.role
                picks[idx].champion = p.champion
                picks[idx].champion_key = p.champion_key
                picks[idx].locked = True
                picks[idx].hovering = False
        self.state.phase = "COMPLETE"
        self.state.active_slot = None
        self.state.roles_confirmed = True
        return self.state


# ---------------------------------------------------------------------------
# Orchestrator: DraftWaterfall
# ---------------------------------------------------------------------------


class DraftWaterfall:
    """Orchestrates Tier 1 (drafter.lol) -> Tier 2 (LCU) -> Tier 3 (Companion) + model previews.

    Supports dynamic inter-game source mode switching (``auto`` | ``drafter_lol`` |
    ``in_game_lcu`` | ``manual``), Hard-Fearless game-to-game resets, automatic
    next-draft detection (``poll_next_draft_started``), post-draft role confirmation,
    and automatic ``draft_verdict`` + ``game_plan_preview`` enrichment.
    """

    def __init__(
        self,
        config: MatchConfig,
        models: Optional[BroadcastModels] = None,
        lockfile_path: Optional[str | os.PathLike[str]] = None,
    ) -> None:
        self.models = models or BroadcastModels()
        self.config = config
        self.source_mode, initial_url = _extract_source_mode_and_url(config)
        self.tier1 = DrafterLolConnector(room_url=initial_url)
        self.tier2 = LCUDraftConnector(lockfile_path=lockfile_path)
        self.tier3 = CompanionDraftManager(config=config, models=self.models)
        self.active_tier: Literal["drafter_lol", "lcu", "companion"] = "companion"
        self._cached_xelo: Optional[Dict[str, Any]] = None
        self._cached_plan: Optional[Dict[str, Any]] = None
        self._cached_verdict: Dict[str, Any] = {}
        self._last_plan_sig: Optional[Tuple[str, ...]] = None
        self._last_polled_state: Optional[DraftState] = None

    def set_source_mode(
        self,
        mode: DraftSourceMode,
        drafter_lol_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Switch active draft ingestion source live (e.g., between games in a Bo3/Bo5)."""
        valid: Tuple[DraftSourceMode, ...] = ("auto", "drafter_lol", "in_game_lcu", "manual")
        clean_mode: DraftSourceMode = mode if mode in valid else "auto"
        self.source_mode = clean_mode
        if isinstance(self.config.draft_source, DraftSourceConfig):
            self.config.draft_source.mode = clean_mode
        if drafter_lol_url is not None:
            url = drafter_lol_url.strip()
            self.tier1.set_url(url)
            self.config.draft_url = url or None
            if isinstance(self.config.draft_source, DraftSourceConfig):
                self.config.draft_source.drafter_lol_url = url
        return {
            "mode": self.source_mode,
            "drafter_lol_url": self.tier1.room_url,
            "active_tier": self.active_tier,
        }

    def reset_for_next_game(
        self,
        game_number: int,
        burned_champions: Optional[Sequence[str]] = None,
    ) -> DraftState:
        """Reset draft state for the next game in a series, advancing drafter.lol & preserving Fearless pool."""
        self.config.game_number = int(game_number)
        if burned_champions is not None:
            seen: set[str] = set()
            merged: List[str] = []
            for ch in list(self.config.fearless_burned) + list(burned_champions):
                cid = self.models.canonical_champion_id(ch) or str(ch).strip()
                if cid and cid not in seen:
                    seen.add(cid)
                    merged.append(cid)
            self.config.fearless_burned = merged
        # Advance drafter.lol connector to Game N (never stay stuck on archived Game 1!)
        if self.tier1.room_url:
            self.tier1.advance_to_game(int(game_number))
        self._last_plan_sig = None
        self._cached_plan = None
        self._cached_verdict = {}
        self._last_polled_state = None
        st = self.tier3.reset(self.config)
        return self._enrich(st)

    def status(self) -> Dict[str, Any]:
        """Unified draft auto-sync status for Companion Deck & BroadcastState.draft_status."""
        t1 = self.tier1.status()
        return {
            "connected": bool(t1["connected"] if self.source_mode in ("auto", "drafter_lol") and self.tier1.room_url else (self.tier2.connected if self.active_tier == "lcu" else False)),
            "active_tier": self.active_tier,
            "source_mode": self.source_mode,
            "room_url": self.tier1.room_url,
            "series_slug": t1["series_slug"],
            "active_draft_id": t1["active_draft_id"],
            "active_game_index": t1["active_game_index"],
            "total_games": t1["total_games"],
            "ws_connected": t1["ws_connected"],
            "room_done": t1["room_done"],
            "blue_name": t1["blue_name"],
            "red_name": t1["red_name"],
            "team1_name": t1["team1_name"],
            "team2_name": t1["team2_name"],
            "side_swap_detected": self.tier1.detect_side_swap(self.config),
            "last_error": t1["last_error"] or (self.tier2.last_error if self.source_mode == "in_game_lcu" else None),
        }

    def poll_next_draft_started(self) -> bool:
        """Return True when the configured next-game draft source shows an active champ select."""
        mode = self.source_mode
        if mode in ("auto", "drafter_lol") and self.tier1.room_url:
            st1 = self.tier1.poll(self.config, self.models)
            if st1 is not None and st1.phase != "IDLE":
                self.active_tier = "drafter_lol"
                self._last_polled_state = self._enrich(st1)
                return True
        if mode in ("auto", "in_game_lcu"):
            st2 = self.tier2.poll(self.config, self.models)
            if st2 is not None and st2.phase != "IDLE":
                self.active_tier = "lcu"
                self._last_polled_state = self._enrich(st2)
                return True
            if self.tier2.gameflow_phase == "ChampSelect":
                self.active_tier = "lcu"
                return True
        if mode == "manual":
            t3 = self.tier3.state
            has_actions = bool(t3.bans_blue or t3.bans_red or any(p.locked for p in t3.picks_blue + t3.picks_red))
            if has_actions and t3.phase not in ("IDLE", "COMPLETE"):
                self.active_tier = "companion"
                return True
        return False

    def get_lcu_gameflow_phase(self) -> Optional[str]:
        """Convenience pass-through to Tier 2 LCU gameflow phase for loading-screen delay sync."""
        return self.tier2.get_gameflow_phase()

    def update_config(self, config: MatchConfig) -> None:
        self.config = config
        self.source_mode, url = _extract_source_mode_and_url(config)
        self.tier1.set_url(url)
        self._cached_xelo = None
        self._cached_plan = None
        self._cached_verdict = {}
        self._last_plan_sig = None
        self.tier3.state.fearless_burned = list(config.fearless_burned)
        self.tier3.state.first_pick_side = config.first_pick_side

    def apply_companion_action(self, payload: Dict[str, Any]) -> DraftState:
        st = self.tier3.apply_action(payload, self.config)
        self.active_tier = "companion"
        return self._enrich(st)

    def poll(self) -> DraftState:
        """Poll external draft connectors respecting `source_mode`, falling back to Companion."""
        state: Optional[DraftState] = None
        mode = self.source_mode

        if mode in ("auto", "drafter_lol") and self.tier1.room_url:
            state = self.tier1.poll(self.config, self.models)
            if state is not None:
                self.active_tier = "drafter_lol"

        if state is None and mode in ("auto", "in_game_lcu"):
            state = self.tier2.poll(self.config, self.models)
            if state is not None:
                self.active_tier = "lcu"

        if state is None:
            state = self.tier3.state
            self.active_tier = "companion"

        self._last_polled_state = self._enrich(state)
        return self._last_polled_state

    def reconcile_from_live(self, players: Sequence[PlayerFrame]) -> DraftState:
        st = self.tier3.reconcile_from_players(players)
        return self._enrich(st)

    def _enrich(self, st: DraftState) -> DraftState:
        """Attach pre-match odds, post-draft game plan, and viewer-clean draft_verdict."""
        if self._cached_xelo is None:
            self._cached_xelo = self.models.pregame_xelo(
                self.config.blue_team.name,
                self.config.red_team.name,
                bo=best_of_int(self.config),
                lineup_blue=extract_lineup(self.config.blue_team),
                lineup_red=extract_lineup(self.config.red_team),
            )
        st.xelo_preview = self._cached_xelo

        # Ensure roles are confirmed once all 10 picks are locked (both FINALIZATION & COMPLETE)
        b_locked = [p.champion_key for p in st.picks_blue if p.locked and p.champion_key]
        r_locked = [p.champion_key for p in st.picks_red if p.locked and p.champion_key]
        if st.phase in ("COMPLETE", "FINALIZATION") and not st.roles_confirmed and len(b_locked) == 5 and len(r_locked) == 5:
            st.picks_blue = _reorder_picks_by_roles(
                st.picks_blue,
                self.models.infer_roles(self.config.blue_team.name, b_locked),
                self.config.blue_team.roster,
                self.models,
            )
            st.picks_red = _reorder_picks_by_roles(
                st.picks_red,
                self.models.infer_roles(self.config.red_team.name, r_locked),
                self.config.red_team.roster,
                self.models,
            )
            if st.phase == "COMPLETE":
                st.roles_confirmed = True

        bp = {norm_role(p.role): p.champion_key for p in st.picks_blue if p.champion_key}
        rp = {norm_role(p.role): p.champion_key for p in st.picks_red if p.champion_key}
        sig = tuple(sorted(bp.items())) + ("|",) + tuple(sorted(rp.items()))
        if len(bp) == 5 and len(rp) == 5:
            if sig != self._last_plan_sig:
                self._cached_plan = self.models.build_game_plan(
                    self.config.blue_team.name,
                    self.config.red_team.name,
                    bp,
                    rp,
                    game_number=self.config.game_number,
                )
                self._cached_verdict = self.models.build_draft_verdict(
                    bp,
                    rp,
                    blue_tag=self.config.blue_team.tag,
                    red_tag=self.config.red_team.tag,
                    xelo_preview=self._cached_xelo,
                )
                self._last_plan_sig = sig
            st.game_plan_preview = self._cached_plan
            st.draft_verdict = dict(self._cached_verdict)
        return st
