"""Unified single-port HTTP + WebSocket broadcast server for Demon Broadcast.

Serves OBS Browser Sources, 2nd-monitor Companion Deck, offline 16.22.1 PNG
assets, REST API endpoints (including JSON POST /api/command), and the 10Hz
WebSocket stream on ``ws://127.0.0.1:8789/ws/broadcast`` from a single port
using ``asyncio`` + ``websockets`` (no uvicorn/fastapi/aiohttp required).
"""

from __future__ import annotations

import asyncio
import http
import inspect
import json
import logging
import mimetypes
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, unquote, urlsplit

from websockets.asyncio.server import ServerConnection
from websockets.extensions.permessage_deflate import enable_server_permessage_deflate
from websockets.frames import CloseCode
from websockets.protocol import OPEN
from websockets.server import ServerProtocol

from broadcast.schema import (
    ActiveDraftSlot,
    BroadcastState,
    CasterCommand,
    DraftPick,
    DraftState,
    FeatureToggles,
    GameEvent,
    HighlightMoment,
    InhibitorTimer,
    KillfeedEntry,
    LoadingPlayerStat,
    LoadingScreenState,
    LowerThirdState,
    MatchConfig,
    MusicState,
    OBSConfig,
    OBSStatus,
    PortraitPopup,
    PostGameSummary,
    ReplayState,
    ShowFlowState,
    ShowPhase,
    SimStatus,
    SpectatorConfig,
    SponsorItem,
    TeamIdentity,
    TelemetryFrame,
)
from broadcast.integrations.twitch_predictions import TwitchPredictionsBridge
from broadcast.server.ddragon_cache import fetch_and_cache_icon, fetch_and_cache_splash
from broadcast.server.ws_hub import BroadcastWSHub

logger = logging.getLogger("broadcast.server")

WORKTREE_ROOT = Path(__file__).resolve().parents[2]
UI_DIR = WORKTREE_ROOT / "broadcast" / "ui"
ASSETS_BASE_DIR = WORKTREE_ROOT / "data" / "vision_assets"
DDRAGON_CACHE_DIR = WORKTREE_ROOT / "data" / "ddragon_cache"
MONTAGE_RUNTIME_DIR = WORKTREE_ROOT / "broadcast" / ".runtime" / "montage"
DEFAULT_CONFIG_PATH = WORKTREE_ROOT / "broadcast" / "config" / "whisky_danish_league.json"
DEFAULT_SIM_PATH = WORKTREE_ROOT / "broadcast" / "sim" / "whisky_danish_match.jsonl"

# Extra MIME types so Windows registries never mis-serve ES modules, audio, or fonts.
MIME_OVERRIDES: Dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".webm": "video/webm",
    ".mp4": "video/mp4",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
}

MUSIC_BUCKETS: Tuple[str, ...] = ("break", "draft", "postgame", "silver_scrapes")
MUSIC_EXTENSIONS: Tuple[str, ...] = (".mp3", ".wav", ".ogg", ".m4a", ".flac", ".webm")

ASSET_FOLDER_ALIASES: Dict[str, str] = {
    "champions": "champion",
    "items": "item",
    "spells": "spell",
    "ults": "ult",
    "summoners": "spell",
}

ROLE_ORDER: Tuple[str, ...] = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")


# ---------------------------------------------------------------------------
# Configuration Normalization Helpers
# ---------------------------------------------------------------------------


def _extract_roster_names(raw_roster: Any) -> List[str]:
    if not raw_roster:
        return []
    out: List[str] = []
    for entry in raw_roster:
        if isinstance(entry, str):
            if entry.strip():
                out.append(entry.strip())
        elif isinstance(entry, dict):
            nm = str(entry.get("name") or entry.get("riot_id") or "").strip()
            if nm:
                out.append(nm)
    return out


def _flatten_fearless(raw: Any) -> List[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    if isinstance(raw, dict):
        merged: List[str] = []
        for side in ("blue", "red"):
            vals = raw.get(side)
            if isinstance(vals, list):
                merged.extend(str(x) for x in vals if x)
        return merged
    return []


def coerce_match_config(raw: Dict[str, Any]) -> MatchConfig:
    """Normalize either whisky_danish_league.json or MatchConfig dicts cleanly."""
    if not isinstance(raw, dict):
        return MatchConfig()

    data: Dict[str, Any] = dict(raw)

    # Map rich config aliases from whisky_danish_league.json into schema.MatchConfig
    if "league_name" not in data and data.get("tournament_name"):
        data["league_name"] = str(data["tournament_name"])
    if "match_label" not in data:
        stage = str(data.get("stage_label") or "REGULAR SEASON")
        bo = data.get("best_of")
        if bo in (1, 3, 5):
            data["match_label"] = f"{stage} · BO{bo}"
        else:
            data["match_label"] = stage
    if "series_format" not in data and data.get("best_of") in (1, 3, 5):
        data["series_format"] = f"BO{data['best_of']}"
    if "hard_fearless" not in data and "fearless_mode" in data:
        data["hard_fearless"] = bool(data["fearless_mode"])

    if "fearless_burned" in data:
        data["fearless_burned"] = _flatten_fearless(data["fearless_burned"])

    series_score = data.get("series_score") if isinstance(data.get("series_score"), dict) else {}

    for side_key, score_key in (("blue_team", "blue"), ("red_team", "red")):
        team_raw = data.get(side_key)
        if isinstance(team_raw, dict):
            team_norm = dict(team_raw)
            if "roster" in team_norm:
                team_norm["roster"] = _extract_roster_names(team_norm["roster"])
            if "series_score" not in team_norm and score_key in series_score:
                team_norm["series_score"] = int(series_score[score_key] or 0)
            if team_norm.get("logo_url") == "":
                team_norm["logo_url"] = None
            data[side_key] = TeamIdentity.model_validate(team_norm)

    if isinstance(data.get("obs"), dict):
        obs_raw = dict(data["obs"])
        if "replay_media_input" not in obs_raw and obs_raw.get("replay_media_source"):
            obs_raw["replay_media_input"] = str(obs_raw["replay_media_source"])
        if "replay_buffer_s" not in obs_raw and obs_raw.get("replay_buffer_seconds") is not None:
            obs_raw["replay_buffer_s"] = int(round(float(obs_raw["replay_buffer_seconds"])))
        data["obs"] = OBSConfig.model_validate(obs_raw)

    if isinstance(data.get("spectator"), dict):
        spec_raw = dict(data["spectator"])
        if "enable_screen_cv" not in spec_raw and "cv_enabled" in spec_raw:
            spec_raw["enable_screen_cv"] = bool(spec_raw["cv_enabled"])
        if not data.get("draft_url") and spec_raw.get("draft_room_url"):
            data["draft_url"] = str(spec_raw["draft_room_url"])
        data["spectator"] = SpectatorConfig.model_validate(spec_raw)

    return MatchConfig.model_validate(data)


def merge_match_config(current: MatchConfig, patch: Dict[str, Any]) -> MatchConfig:
    """Apply a partial dict update (e.g. from Companion UI) onto MatchConfig."""
    base = current.model_dump()
    nested_keys = (
        "blue_team",
        "red_team",
        "obs",
        "spectator",
        "caster_setup",
        "postgame_timing",
        "draft_source",
        "comms",
        "features",
    )
    for key, val in (patch or {}).items():
        if key in nested_keys and isinstance(val, dict):
            sub = dict(base.get(key) or {})
            sub.update(val)
            base[key] = sub
        elif key == "series_score" and isinstance(val, dict):
            if "blue" in val:
                base["blue_team"]["series_score"] = int(val["blue"])
            if "red" in val:
                base["red_team"]["series_score"] = int(val["red"])
        else:
            base[key] = val
    return coerce_match_config(base)


# ---------------------------------------------------------------------------
# Lightweight Single-Port HTTP/1.1 + WebSocket (websockets 17.4) Transport
# ---------------------------------------------------------------------------


@dataclass
class HttpResponse:
    status: int = 200
    body: bytes = b""
    content_type: str = "application/octet-stream"
    headers: Dict[str, str] = field(default_factory=dict)

    def serialize(self, head_only: bool = False) -> bytes:
        try:
            reason = http.HTTPStatus(self.status).phrase
        except ValueError:
            reason = "OK"

        hdrs: Dict[str, str] = {
            "Content-Type": self.content_type,
            "Content-Length": str(len(self.body)),
            "Connection": "close",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization",
        }
        hdrs.update(self.headers)
        lines = [f"HTTP/1.1 {self.status} {reason}"]
        for k, v in hdrs.items():
            lines.append(f"{k}: {v}")
        head_bytes = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        return head_bytes if head_only else head_bytes + self.body


def json_response(data: Any, status: int = 200, *, no_store: bool = True) -> HttpResponse:
    if hasattr(data, "model_dump_json"):
        raw = data.model_dump_json().encode("utf-8")
    elif isinstance(data, bytes):
        raw = data
    elif isinstance(data, str):
        raw = data.encode("utf-8")
    else:
        try:
            import orjson as _oj
            raw = _oj.dumps(data, default=str, option=_oj.OPT_NON_STR_KEYS)
        except Exception:
            raw = json.dumps(data, separators=(",", ":"), default=str).encode("utf-8")
    hdrs = {"Cache-Control": "no-store"} if no_store else {}
    return HttpResponse(
        status=status,
        body=raw,
        content_type="application/json; charset=utf-8",
        headers=hdrs,
    )


def text_response(text: str, status: int = 200, content_type: str = "text/plain; charset=utf-8") -> HttpResponse:
    return HttpResponse(
        status=status,
        body=text.encode("utf-8"),
        content_type=content_type,
        headers={"Cache-Control": "no-store"},
    )


def redirect_response(location: str, status: int = 302) -> HttpResponse:
    return HttpResponse(
        status=status,
        body=b"",
        content_type="text/plain; charset=utf-8",
        headers={"Location": location, "Cache-Control": "no-store"},
    )


HttpHandler = Callable[[str, str, Dict[str, str], bytes], Awaitable[HttpResponse]]
WsHandler = Callable[[ServerConnection, str], Awaitable[None]]


class _WSServerShim:
    """Minimal Server facade expected by websockets.asyncio.server.ServerConnection."""

    def __init__(
        self,
        ws_handler: WsHandler,
        ws_paths: Tuple[str, ...] = ("/ws/broadcast",),
        open_timeout: float = 10.0,
    ) -> None:
        self._ws_handler = ws_handler
        self._ws_paths = ws_paths
        self._open_timeout = open_timeout
        self.all_connections: set[ServerConnection] = set()
        self.handler_tasks: set[asyncio.Task[Any]] = set()
        self._serving: bool = True

    def is_serving(self) -> bool:
        return self._serving

    def start_connection_handler(self, connection: ServerConnection) -> None:
        """Register & launch handler task (required by websockets >= 15 ServerConnection.connection_made)."""
        task = asyncio.get_running_loop().create_task(self.handler(connection))
        self.handler_tasks.add(task)

    async def handler(self, connection: ServerConnection) -> None:
        try:
            async with asyncio.timeout(self._open_timeout):
                await connection.handshake(
                    process_request=None,
                    process_response=None,
                    server_header="SharkBroadcast/1.0",
                )
            if connection.protocol.state is not OPEN:
                if connection.transport is not None:
                    connection.transport.abort()
                return

            self.all_connections.add(connection)
            connection.start_keepalive()
            req_path = connection.request.path if connection.request else "/ws/broadcast"
            try:
                async with connection:
                    await self._ws_handler(connection, req_path)
            except Exception:
                logger.debug("WebSocket handler error", exc_info=True)
            finally:
                self.all_connections.discard(connection)
        except Exception:
            if connection.transport is not None:
                connection.transport.abort()
        finally:
            self.handler_tasks.discard(asyncio.current_task())

    async def close_all(self) -> None:
        self._serving = False
        conns = [c for c in list(self.all_connections) if c.protocol.state is OPEN]
        if conns:
            await asyncio.gather(
                *(c.close(CloseCode.GOING_AWAY, "server shutting down") for c in conns),
                return_exceptions=True,
            )
        tasks = [t for t in list(self.handler_tasks) if not t.done()]
        if tasks:
            await asyncio.wait(tasks, timeout=2.0)


class _DualHttpWsProtocol(asyncio.Protocol):
    """Single-port TCP protocol demuxing HTTP/1.1 (GET/POST/OPTIONS) and RFC6455 WS."""

    MAX_HEADER_BYTES = 65_536
    MAX_BODY_BYTES = 4 * 1024 * 1024

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        http_handler: HttpHandler,
        ws_shim: _WSServerShim,
        ws_paths: Tuple[str, ...] = ("/ws/broadcast",),
    ) -> None:
        self._loop = loop
        self._http_handler = http_handler
        self._ws_shim = ws_shim
        self._ws_paths = ws_paths
        self._transport: Optional[asyncio.Transport] = None
        self._ws_conn: Optional[ServerConnection] = None
        self._buf = bytearray()
        self._headers_parsed = False
        self._method = ""
        self._target = ""
        self._headers: Dict[str, str] = {}
        self._content_length = 0
        self._body_offset = 0
        self._dispatched = False

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def pause_writing(self) -> None:
        if self._ws_conn is not None:
            self._ws_conn.pause_writing()

    def resume_writing(self) -> None:
        if self._ws_conn is not None:
            self._ws_conn.resume_writing()

    def eof_received(self) -> Optional[bool]:
        if self._ws_conn is not None:
            return self._ws_conn.eof_received()
        return False

    def connection_lost(self, exc: Optional[Exception]) -> None:
        if self._ws_conn is not None:
            self._ws_conn.connection_lost(exc)

    def data_received(self, data: bytes) -> None:
        if self._ws_conn is not None:
            self._ws_conn.data_received(data)
            return
        if self._dispatched:
            return

        self._buf.extend(data)

        if not self._headers_parsed:
            sep_idx = self._buf.find(b"\r\n\r\n")
            if sep_idx == -1:
                if len(self._buf) > self.MAX_HEADER_BYTES:
                    self._send_sync_error(431, "Request Header Fields Too Large")
                return

            head_raw = bytes(self._buf[:sep_idx])
            self._body_offset = sep_idx + 4
            if not self._parse_head(head_raw):
                self._send_sync_error(400, "Malformed HTTP request")
                return
            self._headers_parsed = True

            # Check for WebSocket Upgrade request on allowed path.
            upgrade_hdr = self._headers.get("upgrade", "").lower()
            path_only = urlsplit(self._target).path
            if self._method == "GET" and "websocket" in upgrade_hdr:
                if path_only in self._ws_paths:
                    self._upgrade_to_websocket()
                    return
                self._send_sync_error(404, f"WebSocket endpoint not found: {path_only}")
                return

            # Parse Content-Length for POST/PUT bodies.
            cl_raw = self._headers.get("content-length")
            if cl_raw is not None:
                try:
                    self._content_length = int(cl_raw.strip())
                except ValueError:
                    self._send_sync_error(400, "Invalid Content-Length")
                    return
                if self._content_length < 0 or self._content_length > self.MAX_BODY_BYTES:
                    self._send_sync_error(413, "Payload Too Large")
                    return

        # Wait until full body arrives.
        body_received = len(self._buf) - self._body_offset
        if body_received < self._content_length:
            return

        body = bytes(self._buf[self._body_offset : self._body_offset + self._content_length])
        self._dispatched = True
        self._loop.create_task(self._run_http(body))

    def _parse_head(self, head_raw: bytes) -> bool:
        try:
            lines = head_raw.decode("latin-1").split("\r\n")
            if not lines:
                return False
            parts = lines[0].split(" ")
            if len(parts) < 3:
                return False
            self._method = parts[0].upper()
            self._target = parts[1]
            hdrs: Dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()
            self._headers = hdrs
            return True
        except Exception:
            return False

    def _upgrade_to_websocket(self) -> None:
        assert self._transport is not None
        extensions = enable_server_permessage_deflate(None)
        protocol = ServerProtocol(
            extensions=extensions,
            max_size=2**20,
            logger=logging.getLogger("websockets.server"),
        )
        ws_conn = ServerConnection(
            protocol,
            self._ws_shim,  # type: ignore[arg-type]
            ping_interval=20,
            ping_timeout=20,
            close_timeout=5,
        )
        self._ws_conn = ws_conn
        raw_initial = bytes(self._buf)
        self._buf.clear()
        ws_conn.connection_made(self._transport)
        ws_conn.data_received(raw_initial)

    async def _run_http(self, body: bytes) -> None:
        try:
            resp = await self._http_handler(self._method, self._target, self._headers, body)
        except Exception as exc:
            logger.exception("Unhandled HTTP error for %s %s", self._method, self._target)
            resp = json_response({"ok": False, "error": str(exc)}, status=500)

        if self._transport is not None and not self._transport.is_closing():
            self._transport.write(resp.serialize(head_only=(self._method == "HEAD")))
            self._transport.close()

    def _send_sync_error(self, status: int, msg: str) -> None:
        self._dispatched = True
        resp = json_response({"ok": False, "error": msg}, status=status)
        if self._transport is not None and not self._transport.is_closing():
            self._transport.write(resp.serialize())
            self._transport.close()


class DualHttpWsServer:
    """Manages the asyncio TCP server accepting both HTTP and WebSocket traffic."""

    def __init__(
        self,
        host: str,
        port: int,
        http_handler: HttpHandler,
        ws_handler: WsHandler,
        ws_paths: Tuple[str, ...] = ("/ws/broadcast",),
    ) -> None:
        self.host = host
        self.port = port
        self._http_handler = http_handler
        self._ws_shim = _WSServerShim(ws_handler, ws_paths=ws_paths)
        self._ws_paths = ws_paths
        self._server: Optional[asyncio.Server] = None

    @property
    def bound_port(self) -> int:
        if self._server and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self.port

    async def start(self) -> None:
        loop = asyncio.get_running_loop()

        def factory() -> _DualHttpWsProtocol:
            return _DualHttpWsProtocol(
                loop=loop,
                http_handler=self._http_handler,
                ws_shim=self._ws_shim,
                ws_paths=self._ws_paths,
            )

        self._server = await loop.create_server(factory, self.host, self.port)

    async def stop(self) -> None:
        await self._ws_shim.close_all()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None


# ---------------------------------------------------------------------------
# Main Broadcast Server Application
# ---------------------------------------------------------------------------


class BroadcastServerApp:
    """Orchestrates HTTP/WS server, ingestor, models, director, show flow, comms & OBS replay."""

    HTML_ROUTES: Dict[str, str] = {
        "/pregame": "pregame.html",
        "/draft": "draft.html",
        "/loading": "loading.html",
        "/overlay": "overlay.html",
        "/replay-hud": "replay-hud.html",
        "/postgame": "postgame.html",
        "/break": "break.html",
        "/music": "music.html",
        "/sfx": "sfx.html",
        "/stage": "stage.html",
        "/companion": "companion.html",
    }

    def __init__(
        self,
        *,
        mode: str = "sim",
        host: str = "127.0.0.1",
        port: int = 8789,
        config_path: Optional[str | Path] = None,
        sim_file: Optional[str | Path] = None,
        obs_host: Optional[str] = None,
        obs_port: Optional[int] = None,
        obs_password: Optional[str] = None,
        speed: float = 1.0,
        enable_cv: bool = True,
        tick_hz: float = 10.0,
        ui_dir: Optional[Path] = None,
        assets_dir: Optional[Path] = None,
        montage_runtime_dir: Optional[Path] = None,
    ) -> None:
        self.mode: str = "live" if str(mode).lower() == "live" else "sim"
        self.host = host
        self.port = int(port)
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        self.sim_file = Path(sim_file) if sim_file else DEFAULT_SIM_PATH
        self.initial_speed = max(0.25, min(20.0, float(speed)))
        self.enable_cv = bool(enable_cv)
        self.tick_hz = max(1.0, float(tick_hz))
        self.ui_dir = Path(ui_dir) if ui_dir else UI_DIR
        self.worktree_root = WORKTREE_ROOT
        self.assets_base_dir = Path(assets_dir) if assets_dir else ASSETS_BASE_DIR
        self.montage_runtime_dir = (
            Path(montage_runtime_dir) if montage_runtime_dir else MONTAGE_RUNTIME_DIR
        )

        # Load and normalize MatchConfig
        self.raw_config: Dict[str, Any] = self._load_raw_config()
        self.config: MatchConfig = coerce_match_config(self.raw_config)
        self.config.spectator.enable_screen_cv = self.enable_cv and self.config.spectator.enable_screen_cv

        # Apply CLI OBS overrides
        if obs_host:
            self.config.obs.enabled = True
            self.config.obs.host = obs_host
        if obs_port is not None:
            self.config.obs.port = int(obs_port)
        if obs_password is not None:
            self.config.obs.password = obs_password

        self.ws_hub = BroadcastWSHub()
        self._http_server: Optional[DualHttpWsServer] = None
        self._loop_task: Optional[asyncio.Task[Any]] = None
        self._montage_task: Optional[asyncio.Task[Any]] = None
        self._eog_enrich_task: Optional[asyncio.Task[Any]] = None
        self._twitch_pred_task: Optional[asyncio.Task[Any]] = None
        self._stop_event = asyncio.Event()
        self._started_at: float = 0.0
        self._seq: int = 0
        self._draft_lock_seq: int = 0

        # Subsystems (initialized in _init_subsystems)
        self.models: Any = None
        self.director: Any = None
        self.show_flow: Any = None
        self.comms_recorder: Any = None
        self.montage_builder: Any = None
        self.obs_client: Any = None
        self.replay_controller: Any = None
        self.ingestor: Any = None
        self._replay_api: Any = None
        self.camera_director: Any = None

        # Runtime tracking for ShowFlow, Loading, Comms, External Draft & Montage lifecycle
        self._last_recorded_fight_id: Optional[str] = None
        self._comms_armed_for_game: Optional[int] = None
        self._hud_configured_for_game: Optional[int] = None
        self._hud_reverified_for_game: Optional[int] = None
        self._last_hud_verify_wall: float = 0.0
        self._last_live_t_game_s: float = -1.0
        self._game_ended_for_game: Optional[int] = None
        self._loading_entered_for_game: Optional[int] = None
        self._current_match_id: str = self._compute_match_id()
        self._latest_montage_dir: Optional[Path] = None
        self._last_next_draft_poll_wall: float = 0.0
        self._last_next_draft_wall: float = 0.0
        self._last_completed_draft_id: Optional[str] = None
        self._last_auto_swap_draft_id: Optional[str] = None
        self._last_external_draft_poll_wall: float = 0.0
        self._last_lcu_gameflow_poll_wall: float = 0.0
        self._last_obs_reconnect_wall: float = 0.0
        self._last_obs_camera_align_key: Optional[Tuple[Any, ...]] = None
        self._last_valid_live_frame: Optional[TelemetryFrame] = None
        self._full_gold_history: List[Dict[str, Any]] = []
        self._full_wp_history: List[Dict[str, Any]] = []
        self._last_history_sample_t: float = -999.0
        self._recorded_event_clip_ids: set[str] = set()
        self._current_game_started_wall: float = time.time()
        # Zero-black-frame Loading -> Live capture-readiness gate (real OBS live game starts)
        self._live_cut_gate_started_wall: Optional[float] = None
        self._live_cut_last_probe_wall: float = 0.0
        self._live_cut_nonblack_streak: int = 0
        self._live_cut_paused_game: bool = False
        self._live_cut_hud_prepped: bool = False
        self._last_seen_ingestor_reset_seq: int = 0
        self._replay_sel_client: Any = None
        self._last_replay_selection_name: Optional[str] = None
        self._last_replay_sel_poll_wall: float = 0.0
        self._camera_riot_directed: bool = False
        self._in_break_audio_muted: bool = False
        self._music_state: MusicState = MusicState()
        self._lower_third: LowerThirdState = LowerThirdState()
        self._panic_hide_hud: bool = False
        self._fog_of_war: str = "all"
        self._twitch_predictions: TwitchPredictionsBridge = TwitchPredictionsBridge(
            enabled=self.config.twitch_predictions_enabled
        )
        self._sfx_events: List[Dict[str, Any]] = []
        self._sfx_seq: int = 0
        self._sfx_volume: float = 0.75
        self._sfx_muted: bool = False
        self._obs_audio_status: Dict[str, Any] = {}
        self._music_import_thread: Optional[threading.Thread] = None
        self._last_sfx_draft_lock_seq: int = 0
        self._last_sfx_draft_phase: str = ""
        self._last_sfx_swap_notice: Optional[str] = None
        self._last_sfx_spawn_banner_key: Optional[Tuple[Any, ...]] = None
        self._last_sfx_inhib_soon_keys: set[Tuple[str, str]] = set()
        self._last_sfx_break_10s_fired: bool = False
        self._last_sfx_show_phase: str = ""
        self._last_sfx_replay_status: str = "idle"
        self._last_music_scan_wall: float = 0.0
        self._was_liveclient_active: bool = False
        self._manual_phase_lock: Optional[str] = None
        self._external_draft_wf: Any = None
        self._loading_state: LoadingScreenState = LoadingScreenState(
            spectator_delay_s=self.config.postgame_timing.spectator_delay_s,
            delay_remaining_s=float(self.config.postgame_timing.spectator_delay_s),
        )

        self._xelo_preview: Optional[Dict[str, Any]] = None
        self._game_plan_preview: Optional[Dict[str, Any]] = None
        self._draft_state: DraftState = self._build_initial_draft_state()
        init_frame = TelemetryFrame()
        init_frame.blue.tag = self.config.blue_team.tag
        init_frame.blue.name = self.config.blue_team.name
        init_frame.blue.logo_url = self.config.blue_team.logo_url
        init_frame.blue.series_score = self.config.blue_team.series_score
        init_frame.red.tag = self.config.red_team.tag
        init_frame.red.name = self.config.red_team.name
        init_frame.red.logo_url = self.config.red_team.logo_url
        init_frame.red.series_score = self.config.red_team.series_score
        self._state: BroadcastState = BroadcastState(
            mode="live" if self.mode == "live" else "sim",
            config=self.config,
            draft=self._draft_state,
            frame=init_frame,
        )

        # Case-insensitive asset filename index cache (folder -> {lower: Path})
        self._asset_index_cache: Dict[Path, Dict[str, Path]] = {}

        self._init_subsystems()
        self._scan_music_folders(force=True)
        self._update_music_state(self._state)

    @property
    def bound_port(self) -> int:
        return self._http_server.bound_port if self._http_server else self.port

    @property
    def state(self) -> BroadcastState:
        return self._state

    # ------------------------------------------------------------------ Config & Init
    def _load_raw_config(self) -> Dict[str, Any]:
        try:
            from broadcast.config.match_config import load_config_dict

            if self.config_path.exists():
                return load_config_dict(self.config_path)
            return load_config_dict(None)
        except Exception as exc:
            logger.warning("Could not load config from %s (%s); using defaults", self.config_path, exc)
            return {}

    def _build_initial_draft_state(self) -> DraftState:
        skin = str(self.raw_config.get("draft_skin") or "frame")
        if skin not in ("frame", "bottom"):
            skin = "frame"
        blue_picks = [
            DraftPick(
                slot_idx=i,
                player_name=(
                    self.config.blue_team.roster[i]
                    if i < len(self.config.blue_team.roster)
                    else f"Blue {i + 1}"
                ),
                role=ROLE_ORDER[i],  # type: ignore[arg-type]
            )
            for i in range(5)
        ]
        red_picks = [
            DraftPick(
                slot_idx=i,
                player_name=(
                    self.config.red_team.roster[i]
                    if i < len(self.config.red_team.roster)
                    else f"Red {i + 1}"
                ),
                role=ROLE_ORDER[i],  # type: ignore[arg-type]
            )
            for i in range(5)
        ]
        return DraftState(
            phase="IDLE",
            skin=skin,  # type: ignore[arg-type]
            first_pick_side=self.config.first_pick_side,
            fearless_burned=list(self.config.fearless_burned),
            picks_blue=blue_picks,
            picks_red=red_picks,
        )

    def _compute_match_id(self) -> str:
        blue = "".join(c for c in self.config.blue_team.tag if c.isalnum()) or "BLU"
        red = "".join(c for c in self.config.red_team.tag if c.isalnum()) or "RED"
        return f"dk_{blue.lower()}_vs_{red.lower()}_g{self.config.game_number}"

    def _init_subsystems(self) -> None:
        # 1. Demon_Drafter statistical & domain model facade
        try:
            from broadcast.models.adapters import BroadcastModels

            self.models = BroadcastModels(worktree_root=WORKTREE_ROOT)
            self._refresh_pregame_models()
        except Exception as exc:
            logger.warning("BroadcastModels unavailable (using fallback): %s", exc)
            self.models = None

        # 2. OBS Client + InstantReplayController
        self._init_obs_and_replay()

        # 3. Broadcast Director Engine
        self._init_director()

        # 4. ShowFlowController + DiscordCommsRecorder + MontageBuilder
        self._init_show_flow_and_comms()

        # 5. Ingestor (SimFileIngestor or HybridSpectatorIngestor)
        self._init_ingestor()

        # 6. Auto-Camera Director + Riot Replay API (virtual-only in sim mode)
        self._init_camera_director()

        # 7. Propagate initial FeatureToggles across all subsystems
        self._apply_features_to_subsystems(self.config.features)

        # Build initial state snapshot so /api/state is valid immediately on boot.
        self._refresh_state_snapshot(frame=self._state.frame, events=[])

    def _init_camera_director(self) -> None:
        try:
            from broadcast.director.auto_camera import AutoCameraDirector
            from broadcast.ingest.replay_api import ReplayAPIClient

            if self.mode == "live":
                existing_api = getattr(self.ingestor, "replay_api", None)
                self._replay_api = existing_api or ReplayAPIClient(
                    base_url=self.config.spectator.replay_api_url,
                    live_mode=True,
                )
            else:
                # Sim mode: pass replay_api=None so virtual camera decisions never hit port 2999
                self._replay_api = None

            cam_mode = "free_centroid" if (self.mode == "live" and self.config.spectator.enable_screen_cv) else "champion_lock"
            self.camera_director = AutoCameraDirector(
                replay_api=self._replay_api,
                enabled=self.config.features.auto_camera,
                mode=cam_mode,
            )
            self._state.camera = self.camera_director.state(0.0)
        except Exception as exc:
            logger.warning("AutoCameraDirector unavailable: %s", exc)
            self._replay_api = None
            self.camera_director = None

    def _apply_camera_mode(self, mode_val: str) -> None:
        """Switch AutoCameraDirector mode, including Emergency Riot Directed Camera fallback."""
        if self.camera_director is None:
            return
        t_now = float(self._state.frame.t_game_s)
        if mode_val == "riot_directed":
            self._camera_riot_directed = True
            if hasattr(self.camera_director, "activate_riot_directed"):
                try:
                    self.camera_director.activate_riot_directed(t_now)
                    return
                except Exception as exc:
                    logger.debug("activate_riot_directed warning: %s", exc)
            # Delegate to set_mode("riot_directed") if supported, else safe fallback
            try:
                self.camera_director.set_mode("riot_directed")
            except Exception:
                pass
            if getattr(self.camera_director, "mode", None) != "riot_directed":
                self.camera_director.set_enabled(False)
                if self._replay_api is not None:
                    try:
                        if hasattr(self._replay_api, "enable_riot_directed_camera"):
                            self._replay_api.enable_riot_directed_camera()
                        else:
                            self._replay_api.set_render(
                                cameraMode="top",
                                cameraAttached=False,
                                fieldOfView=40.0,
                            )
                    except Exception as exc:
                        logger.debug("enable_riot_directed_camera fallback warning: %s", exc)
        elif mode_val in ("champion_lock", "free_centroid"):
            self._camera_riot_directed = False
            self.config.features.auto_camera = True
            self._state.config = self.config
            self.camera_director.set_mode(mode_val)
            self.camera_director.set_enabled(True)

    def _snapshot_camera_state(self, t_game_s: float) -> Any:
        """Return CameraDirectorState preserving riot_directed mode even in fallback."""
        cam_st = self.camera_director.state(t_game_s)
        if self._camera_riot_directed and cam_st.mode != "riot_directed":
            return cam_st.model_copy(
                update={
                    "mode": "riot_directed",
                    "reason": "Riot Directed Camera (Emergency Fallback)",
                }
            )
        return cam_st

    def _apply_features_to_subsystems(self, features: FeatureToggles) -> None:
        """Propagate FeatureToggles across director, show flow, replay, comms & auto-camera."""
        self._apply_features_sync(features)

    def _apply_features_sync(self, features: FeatureToggles) -> None:
        """Synchronously propagate FeatureToggles to every subsystem."""
        self.config.features = features
        self._state.config = self.config

        if self.director is not None:
            self.director.config = self.config
            if hasattr(self.director, "set_features"):
                try:
                    self.director.set_features(features)
                except Exception as exc:
                    logger.debug("director.set_features warning: %s", exc)
            elif hasattr(self.director, "scheduler") and hasattr(self.director.scheduler, "set_features"):
                try:
                    self.director.scheduler.set_features(features)
                except Exception as exc:
                    logger.debug("scheduler.set_features warning: %s", exc)

        if self.show_flow is not None:
            self.show_flow.config = self.config
            if hasattr(self.show_flow, "apply_features"):
                try:
                    self.show_flow.apply_features(features)
                except Exception as exc:
                    logger.debug("show_flow.apply_features warning: %s", exc)

        if self.replay_controller is not None:
            if hasattr(self.replay_controller, "set_enabled"):
                try:
                    self.replay_controller.set_enabled(features.instant_replays)
                except Exception as exc:
                    logger.debug("replay_controller.set_enabled warning: %s", exc)
            elif hasattr(self.replay_controller, "enabled"):
                setattr(self.replay_controller, "enabled", bool(features.instant_replays))

        if self.camera_director is not None:
            try:
                if features.auto_camera and (
                    self._camera_riot_directed
                    or getattr(self.camera_director, "mode", None) == "riot_directed"
                ):
                    self._camera_riot_directed = False
                    self.camera_director.set_mode("free_centroid")
                self.camera_director.set_enabled(features.auto_camera)
                self._state.camera = self._snapshot_camera_state(self._state.frame.t_game_s)
            except Exception as exc:
                logger.debug("camera_director.set_enabled warning: %s", exc)

        if self.comms_recorder is not None:
            if hasattr(self.comms_recorder, "set_enabled"):
                try:
                    sig = inspect.signature(self.comms_recorder.set_enabled)
                    if "funny_enabled" in sig.parameters:
                        self.comms_recorder.set_enabled(
                            features.discord_comms,
                            funny_enabled=features.funny_moments,
                        )
                    else:
                        self.comms_recorder.set_enabled(features.discord_comms)
                        if hasattr(self.comms_recorder, "funny_enabled"):
                            setattr(self.comms_recorder, "funny_enabled", bool(features.funny_moments))
                except Exception as exc:
                    logger.debug("comms_recorder.set_enabled warning: %s", exc)
            if not features.discord_comms:
                try:
                    if getattr(self.comms_recorder, "active", False):
                        self.comms_recorder.stop_recording()
                except Exception:
                    pass
                if self.show_flow is not None:
                    self.show_flow.update_comms_telemetry(
                        recording_active=False,
                        level_db=-60.0,
                    )

    async def _apply_features_live(self, features: FeatureToggles) -> None:
        """Apply FeatureToggles live, also cancelling pending replays if toggled OFF."""
        self._apply_features_to_subsystems(features)
        if not features.instant_replays and self.replay_controller is not None:
            if self.replay_controller.state.status in ("buffering", "countdown"):
                try:
                    await self.replay_controller.veto(reason="Instant replays disabled")
                    self._state.replay = self.replay_controller.state
                except Exception:
                    pass
        if self.director is not None and hasattr(self.director, "scheduler"):
            sched = self.director.scheduler
            if not features.power_play_bar:
                self._state.slots.power_play = None
            if not features.win_prob_card and self._state.slots.top_right_card and self._state.slots.top_right_card.kind == "win_prob":
                self._state.slots.top_right_card = None
            if not features.objective_setup_card and self._state.slots.top_right_card and self._state.slots.top_right_card.kind == "objective_setup":
                self._state.slots.top_right_card = None
            if not features.player_matchup_card and self._state.slots.top_right_card and self._state.slots.top_right_card.kind == "player_matchup":
                self._state.slots.top_right_card = None
            if not features.teamfight_overlay and self._state.slots.bottom_dock.kind == "teamfight" and not self._state.slots.bottom_dock.manual_override:
                self._state.slots.bottom_dock.kind = "scoreboard"
            if not features.post_fight_damage and self._state.slots.bottom_dock.kind == "post_fight" and not self._state.slots.bottom_dock.manual_override:
                self._state.slots.bottom_dock.kind = "scoreboard"
            if not features.gold_graph and self._state.slots.bottom_dock.kind == "gold_graph" and not self._state.slots.bottom_dock.manual_override:
                self._state.slots.bottom_dock.kind = "scoreboard"
            _ = sched

    def _init_show_flow_and_comms(self) -> None:
        def _on_stinger(label: str) -> None:
            if self.director is not None and hasattr(self.director, "scheduler"):
                self.director.scheduler.trigger_stinger(label)
            else:
                self._state.slots.stinger_seq += 1
                self._state.slots.stinger_label = label

        try:
            from broadcast.director.show_flow import ShowFlowController

            init_phase: ShowPhase = "draft" if self.mode == "live" else "live"
            self.show_flow = ShowFlowController(
                config=self.config,
                initial_phase=init_phase,
                on_stinger=_on_stinger,
            )
            self._state.show_flow = self.show_flow.state
        except Exception as exc:
            logger.warning("ShowFlowController unavailable: %s", exc)
            self.show_flow = None

        try:
            from broadcast.comms.recorder import DiscordCommsRecorder

            comms_mode = "sim" if self.mode == "sim" else self.config.comms.mode
            rec_dir = (
                self.montage_runtime_dir.parent / "comms"
                if self.mode == "sim"
                else self.config.comms.recordings_dir
            )
            self.comms_recorder = DiscordCommsRecorder(
                mode=comms_mode,  # type: ignore[arg-type]
                recordings_dir=rec_dir,
                funny_threshold_db=self.config.comms.funny_threshold_db,
                worktree_root=WORKTREE_ROOT,
            )
        except Exception as exc:
            logger.warning("DiscordCommsRecorder unavailable: %s", exc)
            self.comms_recorder = None

        try:
            from broadcast.comms.montage import MontageBuilder

            if self.comms_recorder is not None:
                self.montage_builder = MontageBuilder(
                    recorder=self.comms_recorder,
                    runtime_root=self.montage_runtime_dir,
                    duck_game_db=self.config.comms.duck_game_db,
                    default_clip_duration_s=self.config.postgame_timing.montage_clip_duration_s,
                )
        except Exception as exc:
            logger.warning("MontageBuilder unavailable: %s", exc)
            self.montage_builder = None

    def _refresh_pregame_models(self) -> None:
        if self.models is None:
            return
        try:
            bo = int(self.config.series_format.replace("BO", ""))
        except Exception:
            bo = 3
        try:
            xelo = self.models.pregame_xelo(
                self.config.blue_team.name,
                self.config.red_team.name,
                bo=bo,
                lineup_blue=self.config.blue_team.roster or None,
                lineup_red=self.config.red_team.roster or None,
                league=self.config.league_name,
            )
            series = self.models.series_probabilities(
                xelo.get("p_series", 0.5),
                best_of=bo,
                blue_wins=self.config.blue_team.series_score,
                red_wins=self.config.red_team.series_score,
            )
            xelo["series"] = series
            self._xelo_preview = xelo
            self._draft_state.xelo_preview = xelo
            self.models.reset_game(
                xelo_logit=xelo.get("xelo_logit"),
                pre_game_wp_blue=xelo.get("p_game_blue", 0.5),
            )
        except Exception as exc:
            logger.warning("Pregame XElo refresh failed: %s", exc)

    def _init_obs_and_replay(self) -> None:
        try:
            from broadcast.obs.mock_obs import MockOBSClient
            from broadcast.obs.replay_controller import InstantReplayController

            if self.config.obs.enabled:
                try:
                    from broadcast.obs.client import OBSWebSocketClient

                    self.obs_client = OBSWebSocketClient(config=self.config.obs)
                except Exception as exc:
                    logger.warning("Falling back to MockOBSClient: %s", exc)
                    self.obs_client = MockOBSClient(config=self.config.obs)
            else:
                self.obs_client = MockOBSClient(config=self.config.obs)

            def _on_stinger(label: str) -> None:
                if self.director is not None and hasattr(self.director, "scheduler"):
                    self.director.scheduler.trigger_stinger(label)
                else:
                    self._state.slots.stinger_seq += 1
                    self._state.slots.stinger_label = label

            def _on_clip_archived(fight_id: str, clip_path: str) -> None:
                if self.show_flow is not None:
                    self.show_flow.attach_video_clip(fight_id, clip_path)

            self.replay_controller = InstantReplayController(
                obs=self.obs_client,
                config=self.config.obs,
                on_stinger=_on_stinger,
                on_clip_archived=_on_clip_archived,
            )
            # On live boot, purge stale replay clips from previous recording sessions (>120s old)
            if self.mode == "live":
                self.replay_controller.purge_stale_archive_files(min_age_s=120.0)
        except Exception as exc:
            logger.warning("OBS / InstantReplayController unavailable: %s", exc)
            self.obs_client = None
            self.replay_controller = None

    def _init_director(self) -> None:
        try:
            from broadcast.director.engine import BroadcastDirectorEngine

            max_hp_fn = None
            if self.models is not None:
                models_ref = self.models

                def _player_max_hp(player: Any) -> float:
                    return models_ref.estimate_max_hp(
                        getattr(player, "champion_key", None) or getattr(player, "champion", ""),
                        int(getattr(player, "level", 1) or 1),
                        items=getattr(player, "items", None),
                        cs=int(getattr(player, "cs", 0) or 0),
                    )

                max_hp_fn = _player_max_hp

            self.director = BroadcastDirectorEngine(
                config=self.config,
                mode="live" if self.mode == "live" else "sim",
                max_hp_fn=max_hp_fn,
            )
            self.director.draft = self._draft_state
        except Exception as exc:
            logger.warning("BroadcastDirectorEngine unavailable yet: %s", exc)
            self.director = None

    def _init_ingestor(self) -> None:
        try:
            from broadcast.ingest.hybrid import HybridSpectatorIngestor, SimFileIngestor

            if self.mode == "sim":
                if not self.sim_file.exists():
                    try:
                        from broadcast.sim.generator import generate_match_file

                        generate_match_file(self.sim_file)
                    except Exception:
                        pass
                if self.sim_file.exists():
                    self.ingestor = SimFileIngestor(
                        sim_path=self.sim_file,
                        config=self.config,
                        models=self.models,
                        speed=self.initial_speed,
                        autoplay=True,
                    )
                else:
                    logger.warning("Simulation file not found yet: %s", self.sim_file)
                    self.ingestor = None
            else:
                self.ingestor = HybridSpectatorIngestor(
                    config=self.config,
                    models=self.models,
                )
        except Exception as exc:
            logger.warning("Ingestor initialization fallback (%s mode): %s", self.mode, exc)
            self.ingestor = None

    # ------------------------------------------------------------------ Lifecycle
    async def start(self) -> None:
        self._started_at = time.monotonic()
        self._stop_event.clear()

        # Connect OBS if real client configured (never fail server startup if OBS is offline)
        if self.obs_client is not None and hasattr(self.obs_client, "connect"):
            try:
                res = self.obs_client.connect()
                if inspect.isawaitable(res):
                    await asyncio.wait_for(res, timeout=3.0)
                if getattr(self.obs_client, "connected", False):
                    await self._on_obs_connected()
                if (
                    getattr(self.obs_client, "connected", False)
                    and self.mode == "live"
                    and self._state.frame.source_health.get("liveclient", False)
                    and len(self._state.frame.players) >= 10
                ):
                    if (
                        self.show_flow is not None
                        and self.show_flow.state.phase in ("pregame", "draft", "loading")
                        and self._manual_phase_lock is None
                    ):
                        self.show_flow.set_phase("live")
                    await self._sync_obs_scene_for_phase("live")
            except Exception as exc:
                logger.warning("OBS connection deferred (server still starting): %s", exc)

        # Start ingestor if it exposes an async/sync start hook
        if self.ingestor is not None and hasattr(self.ingestor, "start"):
            try:
                res = self.ingestor.start()
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                logger.warning("Ingestor start warning: %s", exc)

        self._http_server = DualHttpWsServer(
            host=self.host,
            port=self.port,
            http_handler=self.handle_http_request,
            ws_handler=self._handle_ws_connection,
            ws_paths=("/ws/broadcast",),
        )
        await self._http_server.start()
        self._loop_task = asyncio.create_task(self._broadcast_loop(), name="broadcast-10hz-loop")
        logger.info(
            "Demon Broadcast server listening on http://%s:%d (ws://%s:%d/ws/broadcast) [mode=%s]",
            self.host,
            self.bound_port,
            self.host,
            self.bound_port,
            self.mode,
        )

    async def stop(self) -> None:
        self._stop_event.set()
        for bg_attr in ("_montage_task", "_eog_enrich_task", "_twitch_pred_task"):
            bg_task = getattr(self, bg_attr, None)
            if bg_task is not None:
                bg_task.cancel()
                try:
                    await bg_task
                except (asyncio.CancelledError, Exception):
                    pass
                setattr(self, bg_attr, None)

        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None

        if self.comms_recorder is not None and getattr(self.comms_recorder, "active", False):
            try:
                self.comms_recorder.stop_recording()
            except Exception:
                pass

        await self.ws_hub.close_all()
        if self._http_server is not None:
            await self._http_server.stop()
            self._http_server = None

        if self.ingestor is not None and hasattr(self.ingestor, "stop"):
            try:
                res = self.ingestor.stop()
                if inspect.isawaitable(res):
                    await res
            except Exception:
                pass

        if self.obs_client is not None:
            close_fn = getattr(self.obs_client, "close", None) or getattr(
                self.obs_client, "disconnect", None
            )
            if close_fn is not None:
                try:
                    res = close_fn()
                    if inspect.isawaitable(res):
                        await res
                except Exception:
                    pass

    async def serve_forever(self) -> None:
        await self.start()
        try:
            await self._stop_event.wait()
        finally:
            await self.stop()

    # ------------------------------------------------------------------ 10Hz Pipeline Loop
    async def _broadcast_loop(self) -> None:
        period = 1.0 / self.tick_hz
        last_wall = time.monotonic()
        while not self._stop_event.is_set():
            tick_start = time.monotonic()
            dt = max(0.01, min(0.5, tick_start - last_wall))
            last_wall = tick_start
            try:
                await self.step_once(dt=dt)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Broadcast tick error")

            elapsed = time.monotonic() - tick_start
            sleep_s = max(0.005, period - elapsed)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_s)
            except asyncio.TimeoutError:
                pass

    async def step_once(self, dt: float = 0.1) -> BroadcastState:
        """Advance ingestor → models → director → replay → show_flow/comms and push WS frame."""
        frame: Optional[TelemetryFrame] = None
        events: List[GameEvent] = []
        draft_update: Optional[DraftState] = None

        in_postgame_phase = (
            self.show_flow is not None
            and self.show_flow.state.phase
            in ("postgame_debrief", "postgame_montage", "postgame_breakdown", "awaiting_next_draft")
        )

        # 0. Auto-reconnect OBS WebSocket every 5s if OBS was opened after 2_START_LIVE.bat
        #    Defer scene sync until after ingestor poll & ShowFlow phase transitions so OBS
        #    NEVER gets pushed back to Scene_PreGame when a live game/replay is already active.
        obs_just_reconnected = False
        if (
            self.config.obs.enabled
            and self.obs_client is not None
            and not getattr(self.obs_client, "connected", False)
            and hasattr(self.obs_client, "connect")
        ):
            now_obs = time.monotonic()
            if now_obs - self._last_obs_reconnect_wall >= 5.0:
                self._last_obs_reconnect_wall = now_obs
                try:
                    res = self.obs_client.connect()
                    if inspect.isawaitable(res):
                        await asyncio.wait_for(res, timeout=1.5)
                    if getattr(self.obs_client, "connected", False):
                        obs_just_reconnected = True
                except Exception:
                    pass

        # 1. Poll ingestor (pause advancing sim ticks while in post-game phases, break, or manual loading lock)
        in_manual_loading_or_break = (
            self.show_flow is not None
            and (
                (self.show_flow.state.phase == "loading" and self._manual_phase_lock == "loading")
                or self.show_flow.state.phase == "break"
            )
        )
        if self.ingestor is not None and not (self.mode == "sim" and (in_postgame_phase or in_manual_loading_or_break)):
            polled = await self._poll_ingestor(dt)
            frame, events, draft_update = polled

        # 1b. If a live drafter.lol room URL is configured, sync side-swaps & next-game auto-advance
        #     at ~1Hz. In live mode, self.ingestor.step() ALREADY polls self.ingestor.draft (Tier 1)
        #     on every tick, so only invoke _poll_external_drafter_once() when ingestor has no .draft
        #     (e.g. sim mode) — avoiding concurrent two-thread tier1.poll() calls.
        if (
            self.config.draft_source.mode in ("auto", "drafter_lol")
            and bool(self.config.draft_source.drafter_lol_url)
            and self.show_flow is not None
            and self.show_flow.state.phase in ("pregame", "draft", "awaiting_next_draft", "break")
        ):
            now_w = time.monotonic()
            if now_w - self._last_external_draft_poll_wall >= 1.0:
                self._last_external_draft_poll_wall = now_w
                ext_draft = (
                    draft_update
                    if (getattr(self.ingestor, "draft", None) is not None and draft_update is not None)
                    else await self._poll_external_drafter_once()
                )
                if ext_draft is not None:
                    draft_update = ext_draft
                    await self._maybe_apply_drafter_side_swap()
                    if (
                        self.show_flow.state.phase == "awaiting_next_draft"
                        and self.config.features.auto_next_draft
                        and ext_draft.phase not in ("IDLE", "COMPLETE")
                    ):
                        await self._start_next_draft_flow()

        sim_empty_clobber = (
            self.mode == "sim"
            and not self.config.draft_source.drafter_lol_url
            and draft_update is not None
            and not any(
                p.champion or p.champion_key
                for p in (draft_update.picks_blue + draft_update.picks_red)
            )
            and any(
                p.champion or p.champion_key
                for p in (self._draft_state.picks_blue + self._draft_state.picks_red)
            )
        )
        if draft_update is not None and not sim_empty_clobber:
            # Preserve skin choice, carried-over Hard-Fearless pool & analytics enrichments
            skin = self._draft_state.skin
            merged_burned: List[str] = []
            seen_burned: set[str] = set()
            for ch in list(draft_update.fearless_burned) + list(self.config.fearless_burned):
                nk = re.sub(r"[^a-z0-9]", "", str(ch or "").lower())
                if nk and nk not in seen_burned:
                    merged_burned.append(str(ch))
                    seen_burned.add(nk)
            self._draft_state = draft_update
            self._draft_state.skin = skin
            self._draft_state.fearless_burned = merged_burned
            if self.mode == "sim" and not self.config.draft_source.drafter_lol_url:
                self._sync_sim_draft_rosters(self._draft_state)
            self._enrich_draft_state()
            self._check_draft_sfx_triggers(self._draft_state)
            if self._draft_state.phase == "COMPLETE":
                st_info = self._build_draft_status()
                if st_info.get("active_draft_id"):
                    self._last_completed_draft_id = str(st_info["active_draft_id"])

        # 2. Enrich frame with Demon_Drafter models (LiveV2 WP + max_hp_est + item spikes)
        if frame is not None:
            # Detect automatic live-client new-game reset (Game 2/3/4/5) BEFORE enriching
            if self.mode == "live" and len(frame.players) >= 10 and frame.source_health.get("liveclient", False):
                lc = getattr(self.ingestor, "live_client", None)
                lc_reset_seq = int(getattr(lc, "last_auto_reset_seq", 0) or 0) if lc is not None else 0
                clock_rewound_new_game = (
                    self._last_live_t_game_s > 60.0 and (frame.t_game_s + 30.0 < self._last_live_t_game_s)
                )
                if (lc_reset_seq and lc_reset_seq != self._last_seen_ingestor_reset_seq) or clock_rewound_new_game:
                    self._last_seen_ingestor_reset_seq = lc_reset_seq
                    self._reset_per_game_runtime_trackers()
            # Always keep team tags/names aligned with active MatchConfig (e.g. AaB vs WHSK)
            frame.blue.tag = self.config.blue_team.tag
            frame.blue.name = self.config.blue_team.name
            frame.blue.logo_url = self.config.blue_team.logo_url
            frame.blue.series_score = self.config.blue_team.series_score
            frame.red.tag = self.config.red_team.tag
            frame.red.name = self.config.red_team.name
            frame.red.logo_url = self.config.red_team.logo_url
            frame.red.series_score = self.config.red_team.series_score
            if self.mode == "sim":
                self._sync_sim_frame_rosters(frame, events)
            self._enrich_telemetry_frame(frame, events)
            # Record valid live match snapshot & full-match gold/WP history (0:00 -> Nexus)
            if len(frame.players) >= 10 and frame.t_game_s > 0.0 and (
                self.mode != "live" or frame.source_health.get("liveclient", False)
            ):
                self._record_full_match_snapshot(frame)
        else:
            frame = self._state.frame

        # 3. Advance BroadcastDirectorEngine + InstantReplayController
        if in_postgame_phase:
            self._seq += 1
            self._refresh_state_snapshot(frame=frame, events=[])
            state = self._state
        else:
            state = await self._advance_director_and_replay(frame, events, dt)
            if len(self._full_gold_history) > len(state.gold_history):
                state.gold_history = list(self._full_gold_history)
                state.wp_history = list(self._full_wp_history)

        # 4. Advance ShowFlowController, DiscordCommsRecorder, Montage & Next-Draft polling
        await self._step_show_flow_and_comms(state, events, dt)

        # 4a. If OBS just reconnected on this tick, auto-start Replay Buffer, align cameras,
        #     and sync OBS scene to the resolved phase (always preferring Scene_Live when active).
        if obs_just_reconnected:
            await self._on_obs_connected()
            if self.show_flow is not None:
                liveclient_up = (
                    self.mode == "live"
                    and state.frame.source_health.get("liveclient", False)
                    and len(state.frame.players) >= 10
                )
                target_phase: ShowPhase = (
                    "live"
                    if (liveclient_up and self._manual_phase_lock is None)
                    else self.show_flow.state.phase
                )
                if state.replay.status != "playing":
                    logger.info("OBS WebSocket reconnected — syncing scene for phase=%s", target_phase)
                    await self._sync_obs_scene_for_phase(target_phase)

        # 4b. Advance Auto-Camera Director during live gameplay phase
        if self.camera_director is not None:
            in_riot_directed = bool(
                self._camera_riot_directed
                or getattr(self.camera_director, "mode", None) == "riot_directed"
            )
            is_live_phase = (
                not in_postgame_phase
                and not in_riot_directed
                and (self.show_flow is None or self.show_flow.state.phase == "live")
                and state.frame.game_phase not in ("DRAFT", "POST")
            )
            try:
                if is_live_phase:
                    self._state.camera = self.camera_director.update(
                        state.frame,
                        events,
                        state.director_metrics,
                        self.config,
                    )
                else:
                    self._state.camera = self._snapshot_camera_state(state.frame.t_game_s)
                state.camera = self._state.camera
            except Exception as exc:
                logger.debug("AutoCameraDirector step warning: %s", exc)

        # 4c. Populate live Selected Champion Stats for bottom-left Worlds Champion Focus Panel
        await self._populate_selected_champion_stats(state)

        # 5. Broadcast 10Hz frame to all connected OBS & Companion WS clients
        await self.ws_hub.broadcast_state(state)
        return state

    async def _step_show_flow_and_comms(
        self,
        state: BroadcastState,
        events: List[GameEvent],
        dt: float,
    ) -> None:
        sf = self.show_flow
        if sf is None:
            return

        phase = sf.state.phase
        frame = state.frame
        game_num = self.config.game_number

        liveclient_active = bool(
            self.mode == "live"
            and frame.source_health.get("liveclient", False)
            and len(frame.players) >= 10
        )
        # Rising edge: a brand-new live game / replay just connected -> clear any stale pre-game/loading manual lock!
        if liveclient_active and not self._was_liveclient_active:
            if self._manual_phase_lock in ("pregame", "draft", "loading", "awaiting_next_draft"):
                self._manual_phase_lock = None
        self._was_liveclient_active = liveclient_active

        # Unconditional live-mode transition: whenever LiveClient is up with 10 players
        # (and no manual caster phase lock is set), ALWAYS move pregame/draft/loading/
        # awaiting_next_draft cleanly to "live" and sync OBS to Scene_Live (never gated
        # on _comms_armed_for_game so replays & Game 2+ always switch OBS cleanly!).
        if (
            liveclient_active
            and phase in ("pregame", "draft", "loading", "awaiting_next_draft")
            and self._manual_phase_lock is None
        ):
            capture_ready = await self._ensure_live_capture_ready(frame)
            if capture_ready:
                self._loading_state.live_client_ready = True
                self._loading_state.delay_source = "live_detected"
                self._loading_state.delay_remaining_s = 0.0
                self._loading_state.active = False
                if phase == "loading" and hasattr(sf, "on_live_game_detected"):
                    sf.on_live_game_detected()
                else:
                    sf.set_phase("live")
                phase = sf.state.phase
                await self._sync_obs_scene_for_phase("live")
            else:
                # Hold cleanly on Scene_Loading while OBS hooks League_Spectator_Capture
                self._loading_state.live_client_ready = True
                self._loading_state.delay_source = "capture_warming"
                self._loading_state.delay_remaining_s = 0.0
        elif (
            liveclient_active
            and phase == "live"
            and state.replay.status != "playing"
            and self.obs_client is not None
            and getattr(self.obs_client, "current_scene", None)
            in (
                self.config.obs.scene_pregame,
                self.config.obs.scene_draft,
                self.config.obs.scene_loading,
            )
        ):
            await self._sync_obs_scene_for_phase("live")

        # A. PreGame / Draft / Loading / Live automatic phase & Discord comms sync
        if phase in ("pregame", "draft", "loading", "live"):
            game_started_ev = any(ev.event_name == "GameStart" for ev in events)
            live_frame_active = (
                frame.game_phase in ("EARLY", "MID", "LATE")
                and frame.t_game_s >= 0.5
                and len(frame.players) >= 10
            )
            cur_sim_chapter = (
                str(getattr(self.ingestor, "_current_chapter", "") or "").lower()
                if self.mode == "sim" and self.ingestor is not None
                else ""
            )

            # A1. Draft Complete -> Loading (Spectator Delay) automatic transition
            draft_complete = (
                self._draft_state.phase == "COMPLETE"
                or (
                    len(self._draft_state.picks_blue) >= 5
                    and len(self._draft_state.picks_red) >= 5
                    and all(p.locked and p.champion for p in self._draft_state.picks_blue[:5])
                    and all(p.locked and p.champion for p in self._draft_state.picks_red[:5])
                )
            )
            sim_in_loading_chapter = self.mode == "sim" and cur_sim_chapter == "loading"
            if (
                phase == "draft"
                and self.config.features.loading_screen
                and self._manual_phase_lock != "draft"
                and self._loading_entered_for_game != game_num
                and (sim_in_loading_chapter or (self.mode == "live" and draft_complete))
            ):
                await self._enter_loading_flow(delay_source="configured")
                phase = sf.state.phase

            # A2. During Loading phase: poll LCU gameflow (InProgress -> lcu_auto) & detect LiveClient ready
            if phase == "loading":
                if self.mode == "live":
                    now_lcu = time.monotonic()
                    if now_lcu - self._last_lcu_gameflow_poll_wall >= 1.5:
                        self._last_lcu_gameflow_poll_wall = now_lcu
                        draft_wf = self._get_draft_waterfall(create=False)
                        tier2 = getattr(draft_wf, "tier2", None) if draft_wf is not None else None
                        if tier2 is not None and hasattr(tier2, "get_gameflow_phase"):
                            try:
                                gf = await asyncio.to_thread(tier2.get_gameflow_phase)
                                if str(gf or "") == "InProgress" and self._loading_state.delay_source == "configured":
                                    self._loading_state.delay_source = "lcu_auto"
                            except Exception:
                                pass
                    if live_frame_active and frame.source_health.get("liveclient", False):
                        if await self._ensure_live_capture_ready(frame):
                            self._loading_state.live_client_ready = True
                            self._loading_state.delay_source = "live_detected"
                            self._loading_state.delay_remaining_s = 0.0
                            self._loading_state.active = False
                            self._manual_phase_lock = None
                            if hasattr(sf, "on_live_game_detected"):
                                sf.on_live_game_detected()
                            else:
                                sf.set_phase("live")
                            await self._sync_obs_scene_for_phase("live")
                            phase = sf.state.phase
                elif self.mode == "sim":
                    if (
                        live_frame_active
                        and cur_sim_chapter != "loading"
                        and self._manual_phase_lock != "loading"
                    ):
                        self._loading_state.live_client_ready = True
                        self._loading_state.delay_source = "live_detected"
                        self._loading_state.active = False
                        if hasattr(sf, "on_live_game_detected"):
                            sf.on_live_game_detected()
                        else:
                            sf.set_phase("live")
                        await self._sync_obs_scene_for_phase("live")
                        phase = sf.state.phase

            if (game_started_ev or live_frame_active) and self._comms_armed_for_game != game_num and phase != "loading":
                self._comms_armed_for_game = game_num
                self._current_match_id = self._compute_match_id()
                if self.comms_recorder is not None and self.config.features.discord_comms:
                    try:
                        self.comms_recorder.start_match_recording(
                            self._current_match_id,
                            t_game_start_wall_ms=int(time.time() * 1000 - frame.t_game_s * 1000),
                        )
                    except Exception as exc:
                        logger.warning("Comms recorder arm failed: %s", exc)
                if phase == "draft" and self._manual_phase_lock is None:
                    sf.set_phase("live")
                    await self._sync_obs_scene_for_phase("live")

            # Auto-configure clean Worlds Spectator HUD + unlock camera via official /replay/render,
            # re-verify once at t >= 3.0s (after Riot HUD finishes init), and periodically ensure
            # Riot's native top-middle/bottom-left chrome never reappears (with unlock_camera=False
            # on re-applies so we never disturb the running camera).
            if (
                self.mode == "live"
                and self._replay_api is not None
                and frame.source_health.get("liveclient", False)
            ):
                now_hud = time.monotonic()
                rewound = self._last_live_t_game_s >= 0.0 and (frame.t_game_s + 5.0 < self._last_live_t_game_s)
                self._last_live_t_game_s = float(frame.t_game_s)
                if rewound:
                    self._hud_reverified_for_game = None
                    self._last_hud_verify_wall = 0.0

                def _hud_kwargs(*, unlock_camera: bool, baseline_fov: Optional[float] = None) -> Dict[str, Any]:
                    kw: Dict[str, Any] = {
                        "hide_native_scoreboard": True,
                        "hide_native_top_bar": False,
                        "unlock_camera": unlock_camera,
                    }
                    if baseline_fov is not None:
                        kw["baseline_fov"] = baseline_fov
                    try:
                        params = inspect.signature(self._replay_api.configure_broadcast_hud).parameters
                        if "hide_side_frames" in params or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                        ):
                            kw["hide_side_frames"] = False
                    except Exception:
                        pass
                    return kw

                if self._hud_configured_for_game != game_num:
                    try:
                        res = await asyncio.to_thread(
                            self._replay_api.configure_broadcast_hud,
                            **_hud_kwargs(unlock_camera=True, baseline_fov=46.0),
                        )
                        if res is not None:
                            self._hud_configured_for_game = game_num
                            self._last_hud_verify_wall = now_hud
                    except Exception as exc:
                        logger.debug("configure_broadcast_hud warning: %s", exc)
                elif self._hud_reverified_for_game != game_num and frame.t_game_s >= 3.0:
                    try:
                        res = await asyncio.to_thread(
                            self._replay_api.configure_broadcast_hud,
                            **_hud_kwargs(unlock_camera=False),
                        )
                        if res is not None:
                            self._hud_reverified_for_game = game_num
                            self._last_hud_verify_wall = now_hud
                    except Exception as exc:
                        logger.debug("configure_broadcast_hud t>=3s re-apply warning: %s", exc)
                elif (now_hud - self._last_hud_verify_wall) >= 8.0:
                    self._last_hud_verify_wall = now_hud
                    try:
                        render = await asyncio.to_thread(self._replay_api.get_render)
                        if isinstance(render, dict):
                            clutter_keys = (
                                "interfaceScoreboard",
                                "interfaceTarget",
                                "interfaceReplay",
                                "interfaceTimeline",
                                "interfaceChat",
                                "interfaceNeutralTimers",
                                "interfaceQuests",
                                "interfaceAnnounce",
                            )
                            if any(bool(render.get(k)) for k in clutter_keys):
                                await asyncio.to_thread(
                                    self._replay_api.configure_broadcast_hud,
                                    **_hud_kwargs(unlock_camera=False),
                                )
                    except Exception as exc:
                        logger.debug("configure_broadcast_hud watchdog warning: %s", exc)

            # Auto-switch live <-> draft <-> loading in sim when seeking chapters
            if self.mode == "sim" and self._manual_phase_lock is None:
                if cur_sim_chapter == "loading" and sf.state.phase != "loading" and self.config.features.loading_screen:
                    await self._enter_loading_flow(delay_source="configured")
                elif frame.game_phase == "DRAFT" and cur_sim_chapter != "loading" and sf.state.phase in ("live", "loading"):
                    sf.set_phase("draft")
                elif frame.game_phase in ("EARLY", "MID", "LATE") and cur_sim_chapter != "loading" and sf.state.phase == "draft":
                    sf.set_phase("live")

            # Live comms meter telemetry
            if self.comms_recorder is not None:
                if self.config.features.discord_comms:
                    lvl = self.comms_recorder.update_live_meter(
                        frame.t_game_s,
                        state.director_metrics.combat_intensity,
                    )
                    sf.update_comms_telemetry(
                        recording_active=self.comms_recorder.active,
                        level_db=lvl,
                        funny_peaks=self.comms_recorder.funny_peaks_count(),
                    )
                else:
                    sf.update_comms_telemetry(recording_active=False, level_db=-60.0)

            # Accumulate finalized fights into ShowFlow (normalizing ORDER/CHAOS -> team tags)
            if state.last_fight is not None and state.last_fight.fight_id != self._last_recorded_fight_id:
                self._last_recorded_fight_id = state.last_fight.fight_id
                if state.last_fight.objective_tag:
                    state.last_fight.objective_tag = self._normalize_riot_team_text(state.last_fight.objective_tag)
                if state.last_fight.multikill_tag:
                    state.last_fight.multikill_tag = self._normalize_riot_team_text(state.last_fight.multikill_tag)
                clip_path = self._lookup_archived_clip(state.last_fight.fight_id)
                sf.record_fight_summary(state.last_fight, video_clip_path=clip_path)
                # Ensure every major teamfight is archived for the post-game montage even if
                # InstantReplayController was on cooldown or disabled when the fight ended!
                rc = self.replay_controller
                total_k = int(state.last_fight.kills_blue or 0) + int(state.last_fight.kills_red or 0)
                if (
                    rc is not None
                    and not clip_path
                    and self.config.features.postgame_montage
                    and getattr(self.obs_client, "connected", False)
                    and hasattr(rc, "capture_highlight_clip")
                    and (total_k >= 2 or float(state.last_fight.highlight_score or 0.0) >= 0.60)
                    and (rc.state.fight_id != state.last_fight.fight_id)
                ):
                    try:
                        asyncio.get_running_loop().create_task(
                            self._archive_highlight_event_clip(
                                state.last_fight.fight_id,
                                meta={
                                    "t_start_s": float(state.last_fight.t_start_s),
                                    "t_end_s": float(state.last_fight.t_end_s),
                                    "fight_dur_s": float(state.last_fight.duration_s),
                                    "title": state.last_fight.objective_tag
                                    or state.last_fight.multikill_tag
                                    or f"TEAMFIGHT ({state.last_fight.kills_blue}-{state.last_fight.kills_red})",
                                    "highlight_score": float(state.last_fight.highlight_score or 0.75),
                                },
                            ),
                            name=f"archive-fight-{state.last_fight.fight_id}",
                        )
                    except RuntimeError:
                        pass

            # Accumulate SOLO_HIGHLIGHT FightEvents
            if self.director is not None and hasattr(self.director, "latest_fight_events"):
                for fev in self.director.latest_fight_events:
                    if fev.kind == "SOLO_HIGHLIGHT":
                        if fev.reason:
                            fev.reason = self._normalize_riot_team_text(fev.reason)
                        clip_path = self._lookup_archived_clip(fev.fight_id)
                        sf.record_fight_event(fev, video_clip_path=clip_path)

            # Forward FunnyComms, capture highlight clips on major live events & check for GameEnd
            game_end_ev: Optional[GameEvent] = None
            for ev in events:
                if ev.event_name == "FunnyComms":
                    if self.config.features.funny_moments:
                        sf.record_game_event(ev)
                        if self.comms_recorder is not None and self.config.features.discord_comms:
                            p = ev.payload or {}
                            self.comms_recorder.mark_funny_moment(
                                ev.t_game_s,
                                label=str(p.get("title") or p.get("label") or "Funny Comms Moment"),
                                speakers=p.get("speakers"),
                            )
                elif ev.event_name in ("GameEnd", "GameOver"):
                    game_end_ev = ev
                elif ev.event_name in ("BaronKill", "DragonKill", "Multikill", "Ace", "FirstBlood"):
                    self._capture_major_event_highlight(ev, sf)
                    self._emit_live_event_sfx(ev, frame)

            # Objective spawn alert (60s/30s) & Inhibitor respawning-soon SFX triggers
            sb = state.objective_spawn_banner
            if isinstance(sb, dict) and sb.get("objective"):
                sb_key = (sb.get("objective"), sb.get("threshold_s"))
                if sb_key != self._last_sfx_spawn_banner_key:
                    self._last_sfx_spawn_banner_key = sb_key
                    self._emit_sfx("objective_spawn_alert", label=str(sb.get("label") or ""))
            else:
                self._last_sfx_spawn_banner_key = None

            active_soon = {
                (inh.team, inh.lane)
                for inh in (state.inhibitors or [])
                if getattr(inh, "respawning_soon", False)
            }
            for new_soon in active_soon - self._last_sfx_inhib_soon_keys:
                self._emit_sfx(
                    "inhib_respawning_soon",
                    team=new_soon[0],
                    label=f"{new_soon[0].upper()} {new_soon[1]} INHIB RESPAWNING SOON",
                )
            self._last_sfx_inhib_soon_keys = active_soon

            if game_end_ev is not None and self._game_ended_for_game != game_num:
                winner = (game_end_ev.payload or {}).get("winner_side") or (
                    game_end_ev.payload or {}
                ).get("winner")
                if isinstance(winner, str):
                    w_low = winner.lower().strip()
                    winner = "blue" if w_low in ("blue", "order", "win", self.config.blue_team.tag.lower()) else (
                        "red" if w_low in ("red", "chaos", self.config.red_team.tag.lower()) else None
                    )
                else:
                    winner = None
                await self._trigger_game_end(winner_side=winner)

        # B. Tick ShowFlow timers & auto-advancement (debrief -> montage -> breakdown -> awaiting_next_draft)
        new_phase = sf.tick(dt)
        if new_phase is not None:
            await self._sync_obs_scene_for_phase(new_phase)
        if (
            sf.state.phase == "break"
            and 0.0 < float(sf.state.phase_remaining_s) <= 10.5
            and not self._last_sfx_break_10s_fired
        ):
            self._last_sfx_break_10s_fired = True
            self._emit_sfx("break_countdown_10s", label="BACK IN 10 SECONDS")

        # C. In awaiting_next_draft: poll DraftWaterfall.poll_next_draft_started() at ~1Hz
        #    ONLY when features.auto_next_draft is enabled!
        if sf.state.phase == "awaiting_next_draft" and self.config.features.auto_next_draft:
            now_wall = time.monotonic()
            if now_wall - self._last_next_draft_poll_wall >= 1.0:
                self._last_next_draft_poll_wall = now_wall
                draft_wf = self._get_draft_waterfall(create=bool(self.config.draft_source.drafter_lol_url))
                if draft_wf is not None and hasattr(draft_wf, "poll_next_draft_started"):
                    try:
                        started = await asyncio.to_thread(draft_wf.poll_next_draft_started)
                        if started:
                            # Guard against re-triggering on an already-finished previous game's COMPLETE draft
                            polled_st = getattr(draft_wf, "_last_polled_state", None)
                            st_meta = draft_wf.status() if hasattr(draft_wf, "status") else {}
                            polled_id = str(st_meta.get("active_draft_id") or "")
                            is_stale_completed = (
                                polled_st is not None
                                and getattr(polled_st, "phase", "") == "COMPLETE"
                                and polled_id
                                and polled_id == self._last_completed_draft_id
                            )
                            if not is_stale_completed:
                                await self._start_next_draft_flow(from_auto_poll=True)
                    except Exception as exc:
                        logger.debug("poll_next_draft_started warning: %s", exc)

        # D. Attach ShowFlow + Loading + PostGame onto BroadcastState & synchronize slots.scene
        self._sync_state_with_show_flow(state)

    def _get_draft_waterfall(self, *, create: bool = False) -> Any:
        draft_wf = getattr(self.ingestor, "draft", None)
        if draft_wf is not None:
            return draft_wf
        if self._external_draft_wf is None and create:
            try:
                from broadcast.ingest.draft_connectors import DraftWaterfall

                self._external_draft_wf = DraftWaterfall(
                    config=self.config,
                    models=self.models,
                )
            except Exception as exc:
                logger.debug("External DraftWaterfall init warning: %s", exc)
                return None
        return self._external_draft_wf

    async def _poll_external_drafter_once(self) -> Optional[DraftState]:
        draft_wf = self._get_draft_waterfall(create=True)
        if draft_wf is None:
            return None
        try:
            # Prefer Tier 1 direct poll when a drafter.lol URL is set so we don't clobber sim draft if offline
            tier1 = getattr(draft_wf, "tier1", None)
            if tier1 is not None and getattr(tier1, "room_url", ""):
                st = await asyncio.to_thread(tier1.poll, self.config, self.models)
                if st is not None:
                    if hasattr(draft_wf, "_enrich"):
                        st = draft_wf._enrich(st)
                    return st
        except Exception as exc:
            logger.debug("External drafter.lol poll warning: %s", exc)
        return None

    def _refresh_loading_state(
        self,
        *,
        delay_source: Optional[str] = None,
    ) -> LoadingScreenState:
        """Populate state.loading using active draft picks (or frame players fallback)."""
        draft_for_stats = self._draft_state.model_copy(deep=True)
        # Fallback to current frame players if draft picks are not filled yet (e.g. direct /loading preview)
        has_draft_picks = any(p.champion for p in draft_for_stats.picks_blue) and any(
            p.champion for p in draft_for_stats.picks_red
        )
        if not has_draft_picks and self._state.frame.players:
            blue_f = [p for p in self._state.frame.players if p.team == "blue"]
            red_f = [p for p in self._state.frame.players if p.team == "red"]
            if blue_f:
                draft_for_stats.picks_blue = [
                    DraftPick(
                        slot_idx=i,
                        pick_order=i + 1,
                        player_name=fp.display_name,
                        role=fp.role,
                        champion=fp.champion,
                        champion_key=fp.champion_key,
                        locked=True,
                    )
                    for i, fp in enumerate(blue_f[:5])
                ]
            if red_f:
                draft_for_stats.picks_red = [
                    DraftPick(
                        slot_idx=i,
                        pick_order=i + 1,
                        player_name=fp.display_name,
                        role=fp.role,
                        champion=fp.champion,
                        champion_key=fp.champion_key,
                        locked=True,
                    )
                    for i, fp in enumerate(red_f[:5])
                ]

        # Infer roles before loading stats if 5 champions are locked per side and roles weren't confirmed yet
        if (
            not draft_for_stats.roles_confirmed
            and self.models is not None
            and hasattr(self.models, "infer_roles")
        ):
            try:
                from broadcast.ingest.draft_connectors import _reorder_picks_by_roles

                b_champs = [p.champion_key or p.champion for p in draft_for_stats.picks_blue if (p.champion_key or p.champion)]
                r_champs = [p.champion_key or p.champion for p in draft_for_stats.picks_red if (p.champion_key or p.champion)]
                if len(b_champs) == 5 and len(r_champs) == 5:
                    draft_for_stats.picks_blue = _reorder_picks_by_roles(
                        draft_for_stats.picks_blue,
                        self.models.infer_roles(self.config.blue_team.name, b_champs),
                        self.config.blue_team.roster,
                        self.models,
                    )
                    draft_for_stats.picks_red = _reorder_picks_by_roles(
                        draft_for_stats.picks_red,
                        self.models.infer_roles(self.config.red_team.name, r_champs),
                        self.config.red_team.roster,
                        self.models,
                    )
                    draft_for_stats.roles_confirmed = True
            except Exception:
                pass

        league_teams = None
        try:
            from broadcast.config.match_config import load_league_teams

            league_teams = load_league_teams()
        except Exception:
            league_teams = None

        built: Optional[LoadingScreenState] = None
        if self.models is not None and hasattr(self.models, "build_loading_stats"):
            try:
                res = self.models.build_loading_stats(
                    draft_for_stats,
                    self.config,
                    league_teams=league_teams,
                )
                if isinstance(res, LoadingScreenState):
                    built = res
                elif isinstance(res, dict):
                    built = LoadingScreenState.model_validate(res)
            except Exception as exc:
                logger.debug("build_loading_stats fallback triggered: %s", exc)

        if built is None:
            built = self._fallback_loading_state(draft_for_stats)

        # Normalize Riot internal champion names for display (e.g. "MonkeyKing" -> "Wukong")
        # and hydrate keystone / secondary rune icons from live players + runes map when available.
        rmap = self._get_runes_map_safe()
        frame_by_role = {(p.team, p.role): p for p in (self._state.frame.players or [])}
        for lp in list(built.blue_players) + list(built.red_players):
            if str(lp.champion or "").strip().lower() == "monkeyking":
                lp.champion = "Wukong"
                if not lp.champion_key:
                    lp.champion_key = "MonkeyKing"
            fp = frame_by_role.get((lp.team, lp.role))
            if fp is not None:
                if not lp.keystone and fp.keystone:
                    lp.keystone = str(fp.keystone)
                if not lp.secondary_rune_tree and fp.secondary_rune_tree:
                    lp.secondary_rune_tree = str(fp.secondary_rune_tree)
                if not lp.keystone_icon and fp.keystone_icon:
                    lp.keystone_icon = str(fp.keystone_icon)
                if not lp.secondary_rune_icon and fp.secondary_rune_icon:
                    lp.secondary_rune_icon = str(fp.secondary_rune_icon)
            if lp.keystone and not lp.keystone_icon:
                lp.keystone_icon = rmap.get(lp.keystone.strip().lower(), "")
            if lp.secondary_rune_tree and not lp.secondary_rune_icon:
                lp.secondary_rune_icon = rmap.get(lp.secondary_rune_tree.strip().lower(), "")

        spec_delay = int(self.config.postgame_timing.spectator_delay_s)
        built.spectator_delay_s = spec_delay
        if self.show_flow is not None and self.show_flow.state.phase == "loading":
            built.active = True
            built.delay_remaining_s = round(float(self.show_flow.state.phase_remaining_s), 1)
        else:
            built.active = False
            built.delay_remaining_s = float(spec_delay)

        if delay_source in ("configured", "lcu_auto", "live_detected"):
            built.delay_source = delay_source  # type: ignore[assignment]
        elif self._loading_state.delay_source:
            built.delay_source = self._loading_state.delay_source

        self._loading_state = built
        self._state.loading = built
        return built

    def _fallback_loading_state(self, draft: DraftState) -> LoadingScreenState:
        def _side_rows(side: str, picks: List[DraftPick], roster: List[str]) -> List[LoadingPlayerStat]:
            rows: List[LoadingPlayerStat] = []
            for idx in range(5):
                role = ROLE_ORDER[idx]
                pk = next((p for p in picks if p.role == role), picks[idx] if idx < len(picks) else None)
                pname = (pk.player_name if pk and pk.player_name else (roster[idx] if idx < len(roster) else f"{side.title()} {idx + 1}"))
                champ = (pk.champion if pk and pk.champion else "")
                ckey = (pk.champion_key if pk and pk.champion_key else champ.replace(" ", "").replace("'", ""))
                rows.append(
                    LoadingPlayerStat(
                        role=role,  # type: ignore[arg-type]
                        team="blue" if side == "blue" else "red",
                        player_name=pname,
                        champion=champ,
                        champion_key=ckey,
                        games_played=8,
                        win_rate_pct=56.0 if side == "blue" else 54.0,
                        avg_kda="3.8",
                        key_stat_label="CS/M" if role != "UTILITY" else "VIS/M",
                        key_stat_value="8.4" if role != "UTILITY" else "2.4",
                        signature_note=f"Core {role.title()} pick for {self.config.blue_team.tag if side == 'blue' else self.config.red_team.tag}",
                    )
                )
            return rows

        b_tag = self.config.blue_team.tag
        r_tag = self.config.red_team.tag
        return LoadingScreenState(
            active=True,
            spectator_delay_s=int(self.config.postgame_timing.spectator_delay_s),
            delay_remaining_s=float(self.config.postgame_timing.spectator_delay_s),
            delay_source="configured",
            live_client_ready=False,
            blue_players=_side_rows("blue", draft.picks_blue, self.config.blue_team.roster),
            red_players=_side_rows("red", draft.picks_red, self.config.red_team.roster),
            headline_notes=[
                f"{b_tag} vs {r_tag} · {self.config.match_label}",
                f"Patch {self.config.patch} · Waiting for Spectator feed",
            ],
        )

    async def _enter_loading_flow(
        self, *, delay_source: str = "configured", force: bool = False
    ) -> LoadingScreenState:
        self._loading_entered_for_game = self.config.game_number
        delay_s = int(self.config.postgame_timing.spectator_delay_s)
        if self.show_flow is not None:
            if hasattr(self.show_flow, "enter_loading"):
                sig = inspect.signature(self.show_flow.enter_loading)
                kw: Dict[str, Any] = {}
                if "delay_s" in sig.parameters:
                    kw["delay_s"] = delay_s
                if "delay_source" in sig.parameters:
                    kw["delay_source"] = delay_source
                if "force" in sig.parameters:
                    kw["force"] = force
                self.show_flow.enter_loading(**kw)
            else:
                self.show_flow.set_phase("loading")
                self.show_flow.state.phase_duration_s = float(delay_s)
                self.show_flow.state.phase_remaining_s = float(delay_s)
        loading = self._refresh_loading_state(delay_source=delay_source)
        self._sync_state_with_show_flow(self._state)
        await self._sync_obs_scene_for_phase("loading")
        if self._twitch_predictions.is_ready() and not self._twitch_predictions.active_prediction_id:
            title = f"Game {self.config.game_number}: {self.config.blue_team.tag} vs {self.config.red_team.tag}"
            outcomes = [self.config.blue_team.name, self.config.red_team.name]
            self._twitch_pred_task = asyncio.create_task(
                self._twitch_predictions.create_prediction(title, outcomes),
                name=f"twitch-pred-create-g{self.config.game_number}",
            )
        return loading

    def _lookup_archived_clip(self, fight_id: str) -> Optional[str]:
        rc = self.replay_controller
        if rc is None:
            return None
        clips = getattr(rc, "archived_clips", None)
        if isinstance(clips, dict) and fight_id in clips:
            return str(clips[fight_id])
        return None

    def _sync_state_with_show_flow(self, state: BroadcastState) -> None:
        if self.show_flow is None:
            state.loading = self._loading_state
            return
        state.show_flow = self.show_flow.state
        state.postgame = self.show_flow.postgame
        ph = self.show_flow.state.phase
        if ph == "loading":
            self._loading_state.active = True
            self._loading_state.spectator_delay_s = int(self.config.postgame_timing.spectator_delay_s)
            self._loading_state.delay_remaining_s = round(float(self.show_flow.state.phase_remaining_s), 1)
            if not self._loading_state.blue_players and not self._loading_state.red_players:
                self._refresh_loading_state()
        else:
            self._loading_state.active = False
        state.loading = self._loading_state

        if ph == "pregame":
            state.slots.scene = "pregame"
        elif ph == "draft":
            state.slots.scene = "draft"
        elif ph == "loading":
            state.slots.scene = "loading"
        elif ph == "break":
            state.slots.scene = "break"
        elif ph == "postgame_montage":
            state.slots.scene = "montage"
        elif ph in ("postgame_debrief", "postgame_breakdown", "awaiting_next_draft"):
            state.slots.scene = "postgame"
        elif ph == "live" and state.slots.scene in ("pregame", "loading", "break", "postgame", "montage"):
            state.slots.scene = "replay" if state.replay.status == "playing" else "live"

    def _persist_match_config(self) -> None:
        """Persist MatchConfig to disk while NEVER writing obs.password into tracked config JSON."""
        from broadcast.config.match_config import save_match_config

        cfg_to_save = self.config.model_copy(deep=True)
        if cfg_to_save.obs.password:
            cfg_to_save.obs.password = ""
        save_match_config(cfg_to_save, self.config_path)

    async def _sync_obs_scene_for_phase(self, phase: ShowPhase) -> None:
        if self.obs_client is None:
            return
        scene_map: Dict[str, str] = {
            "pregame": self.config.obs.scene_pregame,
            "draft": self.config.obs.scene_draft,
            "loading": self.config.obs.scene_loading,
            "live": self.config.obs.scene_live,
            "postgame_debrief": self.config.obs.scene_postgame,
            "postgame_montage": self.config.obs.scene_montage,
            "postgame_breakdown": self.config.obs.scene_postgame,
            "awaiting_next_draft": self.config.obs.scene_postgame,
            "break": self.config.obs.scene_break,
        }
        target_scene = scene_map.get(phase)
        if not target_scene:
            return
        try:
            if hasattr(self.obs_client, "switch_to_phase"):
                await self.obs_client.switch_to_phase(phase)
            elif hasattr(self.obs_client, "set_current_program_scene"):
                await self.obs_client.set_current_program_scene(target_scene)
        except Exception as exc:
            logger.debug("OBS scene sync warning for %s: %s", phase, exc)

        # Automatic caster mic mute on Break and selective restore when leaving Break
        if phase == "break":
            if not self._in_break_audio_muted:
                if hasattr(self.obs_client, "mute_break_audio"):
                    try:
                        await self.obs_client.mute_break_audio()
                    except Exception as exc:
                        logger.debug("OBS mute_break_audio warning: %s", exc)
                self._in_break_audio_muted = True
            if self.show_flow is not None:
                self.show_flow.state.break_mics_muted = True
            self._state.show_flow.break_mics_muted = True
        elif self._in_break_audio_muted or (
            self.show_flow is not None and self.show_flow.state.break_mics_muted
        ):
            if hasattr(self.obs_client, "restore_break_audio"):
                try:
                    await self.obs_client.restore_break_audio()
                except Exception as exc:
                    logger.debug("OBS restore_break_audio warning: %s", exc)
            self._in_break_audio_muted = False
            if self.show_flow is not None:
                self.show_flow.state.break_mics_muted = False
            self._state.show_flow.break_mics_muted = False

        # Emit scene transition SFX & reset break countdown flag when phase changes
        if phase != self._last_sfx_show_phase:
            if self._last_sfx_show_phase:
                self._emit_sfx("scene_transition", label=phase.upper())
            self._last_sfx_show_phase = phase
            if phase == "break":
                self._last_sfx_break_10s_fired = False

        # Auto-position & size OBS caster cameras in background so scene transitions stay instant!
        try:
            asyncio.create_task(self._auto_align_obs_cameras())
        except RuntimeError:
            await self._auto_align_obs_cameras()

    async def _setup_obs_audio(self) -> Dict[str, Any]:
        """Auto-create & attach studio-tuned broadcast audio sources in OBS."""
        if self.obs_client is None or not hasattr(self.obs_client, "ensure_broadcast_audio_sources"):
            return {"ok": False, "ready": False, "reason": "obs_client_unavailable", "sources": {}}
        try:
            res = await self.obs_client.ensure_broadcast_audio_sources(
                server_port=self.bound_port or self.port,
            )
            if isinstance(res, dict):
                self._obs_audio_status = res
                return res
        except Exception as exc:
            logger.debug("OBS ensure_broadcast_audio_sources warning: %s", exc)
            self._obs_audio_status = {"ok": False, "ready": False, "error": str(exc), "sources": {}}
        return self._obs_audio_status

    def _emit_sfx(
        self,
        kind: str,
        *,
        team: str = "",
        label: str = "",
        champ_key: str = "",
        streak: int = 0,
    ) -> Dict[str, Any]:
        """Push a studio SFX event onto the 12-item monotonic ring buffer for /sfx."""
        self._sfx_seq += 1
        evt: Dict[str, Any] = {
            "seq": self._sfx_seq,
            "kind": str(kind),
            "team": str(team or ""),
            "label": str(label or ""),
            "champ_key": str(champ_key or ""),
            "streak": int(streak or 0),
            "t_wall": round(time.time(), 3),
        }
        self._sfx_events.append(evt)
        if len(self._sfx_events) > 12:
            self._sfx_events = self._sfx_events[-12:]
        return evt

    def _check_draft_sfx_triggers(self, draft: DraftState) -> None:
        """Emit draft_pick / draft_ban / draft_swap / draft_complete SFX on state transitions."""
        swap_notice = getattr(draft, "swap_notice", None)
        swap_fired = False
        if swap_notice and swap_notice != self._last_sfx_swap_notice:
            self._last_sfx_swap_notice = str(swap_notice)
            self._emit_sfx("draft_swap", label=str(swap_notice))
            swap_fired = True
        elif not swap_notice:
            self._last_sfx_swap_notice = None

        li = draft.last_lock_in
        if li is not None and int(li.lock_seq or 0) > self._last_sfx_draft_lock_seq:
            self._last_sfx_draft_lock_seq = int(li.lock_seq)
            if not swap_fired:
                kind = "draft_ban" if li.action_type == "ban" else "draft_pick"
                self._emit_sfx(
                    kind,
                    team=li.side,
                    label=str(li.champion or li.champion_key or ""),
                    champ_key=str(li.champion_key or li.champion or ""),
                )

        if draft.phase == "COMPLETE" and self._last_sfx_draft_phase != "COMPLETE":
            self._emit_sfx("draft_complete", label="DRAFT COMPLETE")
        self._last_sfx_draft_phase = str(draft.phase)

    def _emit_live_event_sfx(self, ev: GameEvent, frame: TelemetryFrame) -> None:
        en = str(ev.event_name or "")
        pl = ev.payload or {}
        team = str(pl.get("team") or pl.get("killer_team") or "").lower().strip()
        if team not in ("blue", "red"):
            raw_t = str(pl.get("AcingTeam") or pl.get("KillerTeam") or "").upper()
            team = "blue" if "ORDER" in raw_t else ("red" if "CHAOS" in raw_t else "")
        if en == "FirstBlood":
            self._emit_sfx("first_blood", team=team, label="FIRST BLOOD")
        elif en == "Multikill":
            streak = int(pl.get("KillStreak") or pl.get("kill_streak") or pl.get("multikill") or 0)
            if streak >= 2:
                self._emit_sfx(
                    "multikill",
                    team=team,
                    label=f"{streak}X KILL",
                    champ_key=str(pl.get("killer_champ") or pl.get("champion_key") or ""),
                    streak=min(5, streak),
                )
        elif en == "Ace":
            self._emit_sfx("ace", team=team, label="ACE")
        elif en in ("BaronKill", "DragonKill", "HeraldKill"):
            if pl.get("Stolen") or pl.get("stolen"):
                self._emit_sfx("objective_steal", team=team, label=f"{en.replace('Kill', '').upper()} STOLEN")
            elif en == "BaronKill":
                self._emit_sfx("baron_secured", team=team, label="BARON SECURED")
            elif en == "DragonKill":
                dtype = str(pl.get("DragonType") or pl.get("dragon_type") or "").lower()
                if "elder" in dtype:
                    self._emit_sfx("elder_secured", team=team, label="ELDER DRAGON SECURED")
                elif (
                    (team == "blue" and len(frame.blue.drakes) >= 4)
                    or (team == "red" and len(frame.red.drakes) >= 4)
                ):
                    self._emit_sfx("soul_secured", team=team, label="DRAGON SOUL SECURED")

    async def _on_obs_input_event(self, ev_type: str, ev_data: Dict[str, Any]) -> None:
        """Auto-align any newly added OBS camera input immediately across Pre-Game, Draft & Post-Game."""
        if ev_type != "InputCreated":
            return
        kind = str(ev_data.get("inputKind") or ev_data.get("unversionedInputKind") or "").lower()
        if kind in ("dshow_input", "av_capture_input", "v4l2_input", "ndi_source"):
            async def _delayed_align() -> None:
                await asyncio.sleep(0.6)
                await self._auto_align_obs_cameras(force=True)
            asyncio.create_task(_delayed_align())

    async def _on_obs_connected(self) -> None:
        """Auto-sync OBS scenes/sources, setup studio audio, start Replay Buffer & align cameras."""
        if self.obs_client is None:
            return
        if not getattr(self, "_obs_input_hooked", False) and hasattr(self.obs_client, "on_event"):
            self._obs_input_hooked = True
            self.obs_client.on_event(self._on_obs_input_event)
        if hasattr(self.obs_client, "sync_scenes_from_template"):
            tpl_path = Path(__file__).resolve().parents[2] / "obs" / "Shark_Gaming_Ligaen_OBS_Scenes.json"
            if tpl_path.is_file():
                try:
                    sync_res = await self.obs_client.sync_scenes_from_template(
                        tpl_path,
                        server_port=self.bound_port or self.port,
                    )
                    if sync_res.get("switched_collection") or sync_res.get("created_scenes") or sync_res.get("created_inputs"):
                        logger.info("OBS scenes auto-synced: %s", sync_res)
                except Exception as exc:
                    logger.debug("OBS scene auto-sync warning: %s", exc)
        await self._setup_obs_audio()
        if hasattr(self.obs_client, "ensure_loading_capture_prewarm"):
            try:
                await self.obs_client.ensure_loading_capture_prewarm()
            except Exception as exc:
                logger.debug("OBS loading capture prewarm warning: %s", exc)
        if self.mode == "live" or self.config.obs.enabled:
            if not getattr(self.obs_client, "replay_buffer_active", False) and hasattr(
                self.obs_client, "start_replay_buffer"
            ):
                try:
                    await self.obs_client.start_replay_buffer()
                    logger.info("OBS Replay Buffer auto-started")
                except Exception as exc:
                    logger.debug("Auto StartReplayBuffer warning: %s", exc)
        await self._auto_align_obs_cameras(force=True)

    async def _auto_align_obs_cameras(self, *, force: bool = False) -> Dict[str, Any]:
        """Automatically position, scale, layer, and toggle OBS caster cameras via OBS WebSocket v5."""
        if self.obs_client is None or not hasattr(self.obs_client, "align_cameras_for_layout"):
            return {"ok": False, "reason": "obs_client_unavailable"}
        if not getattr(self.obs_client, "connected", False):
            return {"ok": False, "reason": "obs_disconnected"}

        from broadcast.config.match_config import CAMERA_CUTOUT_LAYOUTS

        cs = self.config.caster_setup
        phase = self.show_flow.state.phase if self.show_flow is not None else "live"
        spotlight = (
            self.show_flow.state.pregame_spotlight if self.show_flow is not None else "desk"
        )
        vdo_payload = self._build_vdo_links_payload()
        vdo_casters = vdo_payload.get("casters") or []
        vdo_co_caster_url = (
            str(vdo_casters[1].get("obs_view_url") or "")
            if len(vdo_casters) >= 2 and isinstance(vdo_casters[1], dict)
            else None
        )

        align_key = (
            phase,
            spotlight,
            int(cs.camera_count),
            str(cs.caster1_obs_source or ""),
            str(cs.caster2_obs_source or ""),
            bool(cs.show_cams_in_draft),
            bool(cs.show_cams_in_breakdown),
            bool(self.config.features.caster_cameras),
            str(vdo_co_caster_url or ""),
        )
        if not force and align_key == self._last_obs_camera_align_key:
            return {"ok": True, "skipped": True}
        self._last_obs_camera_align_key = align_key

        try:
            res = await self.obs_client.align_cameras_for_layout(
                layouts=CAMERA_CUTOUT_LAYOUTS,
                camera_count=cs.camera_count,
                caster1_source=cs.caster1_obs_source or "",
                caster2_source=cs.caster2_obs_source or "VDO_CoCaster_Cam",
                show_cams_in_draft=cs.show_cams_in_draft,
                show_cams_in_breakdown=cs.show_cams_in_breakdown,
                caster_cameras_enabled=self.config.features.caster_cameras,
                pregame_spotlight=spotlight,
                active_phase=phase,
                vdo_co_caster_url=vdo_co_caster_url,
            )
            if isinstance(res, dict):
                disc_c1 = str(res.get("caster1_source") or "").strip()
                if disc_c1 and not cs.caster1_obs_source:
                    cs.caster1_obs_source = disc_c1
                return res
            return {"ok": True}
        except Exception as exc:
            logger.debug("OBS auto camera alignment warning: %s", exc)
            return {"ok": False, "error": str(exc)}

    def _release_live_cut_gate_sync(self) -> None:
        """Unpause League Replay API (if we paused for OBS capture hook) and clear gate state."""
        if self._live_cut_paused_game:
            self._live_cut_paused_game = False
            rapi = getattr(self.camera_director, "replay_api", None) if self.camera_director is not None else None
            if rapi is not None and hasattr(rapi, "set_playback"):
                try:
                    rapi.set_playback(paused=False)
                except Exception as exc:
                    logger.debug("Live cut gate unpause warning: %s", exc)
        self._live_cut_gate_started_wall = None
        self._live_cut_last_probe_wall = 0.0
        self._live_cut_nonblack_streak = 0
        self._live_cut_hud_prepped = False

    async def _ensure_live_capture_ready(self, frame: TelemetryFrame) -> bool:
        """Gate Loading -> Live on OBS League_Spectator_Capture rendering real non-black frames.

        While waiting (max 5.5s fail-open cap):
          1. Pre-hides Riot default HUD & unlocks camera via /replay/render while still on Scene_Loading.
          2. Briefly pauses League at game start (t <= 6.0s) so 0 opening seconds are missed while
             OBS game_capture hooks DirectX, then auto-unpauses the instant 2 non-black frames arrive.
          3. Immediately returns True on MockOBSClient, mid-game joins (t > 18s), or if OBS is offline.
        """
        obs = self.obs_client
        if (
            self.mode != "live"
            or obs is None
            or not getattr(obs, "connected", False)
            or not hasattr(obs, "is_source_rendering_frame")
            or float(frame.t_game_s or 0.0) > 18.0
        ):
            self._release_live_cut_gate_sync()
            return True

        now_w = time.monotonic()
        if self._live_cut_gate_started_wall is None:
            self._live_cut_gate_started_wall = now_w
            self._live_cut_nonblack_streak = 0
            self._live_cut_last_probe_wall = 0.0
            self._live_cut_hud_prepped = False
            if hasattr(obs, "ensure_loading_capture_prewarm"):
                try:
                    await obs.ensure_loading_capture_prewarm()
                except Exception:
                    pass

        # Pre-apply clean Worlds Spectator HUD + unlock camera behind Scene_Loading (zero HUD flash!)
        rapi = getattr(self.camera_director, "replay_api", None) if self.camera_director is not None else None
        if not self._live_cut_hud_prepped and rapi is not None:
            self._live_cut_hud_prepped = True
            try:
                if hasattr(rapi, "apply_worlds_spectator_hud"):
                    await asyncio.to_thread(rapi.apply_worlds_spectator_hud, unlock_camera=True)
                    self._hud_configured_for_game = self.config.game_number
                if float(frame.t_game_s or 0.0) <= 6.0 and hasattr(rapi, "set_playback"):
                    pb = await asyncio.to_thread(rapi.set_playback, paused=True)
                    if pb is not None:
                        self._live_cut_paused_game = True
                        logger.info("Live capture gate: paused League at t=%.1fs while OBS hooks game capture", frame.t_game_s)
            except Exception as exc:
                logger.debug("Live capture gate HUD/pause prep warning: %s", exc)

        elapsed = now_w - self._live_cut_gate_started_wall
        # Hard fail-open cap so we NEVER get stuck on Scene_Loading
        if elapsed >= 5.5:
            logger.info("Live capture gate reached 5.5s fail-open cap -> cutting to Scene_Live")
            self._release_live_cut_gate_sync()
            return True

        # Probe OBS League_Spectator_Capture every 0.25s (~3KB 160x90 JPEG, <40ms)
        if (now_w - self._live_cut_last_probe_wall) >= 0.25:
            self._live_cut_last_probe_wall = now_w
            rendered = await obs.is_source_rendering_frame("League_Spectator_Capture")
            if rendered is None:
                self._release_live_cut_gate_sync()
                return True
            if rendered:
                self._live_cut_nonblack_streak += 1
                if self._live_cut_nonblack_streak >= 2:
                    logger.info(
                        "Live capture gate READY in %.2fs (2 consecutive non-black frames) -> cutting to Scene_Live",
                        elapsed,
                    )
                    self._release_live_cut_gate_sync()
                    return True
            else:
                self._live_cut_nonblack_streak = 0

        return False

    def _reset_per_game_runtime_trackers(self) -> None:
        """Reset per-game accumulators cleanly when a new live game starts (Game 2/3/4/5)."""
        self._release_live_cut_gate_sync()
        self._last_valid_live_frame = None
        self._full_gold_history = []
        self._full_wp_history = []
        self._last_history_sample_t = -999.0
        self._recorded_event_clip_ids.clear()
        self._current_game_started_wall = time.time()
        self._last_recorded_fight_id = None
        self._comms_armed_for_game = None
        self._hud_configured_for_game = None
        self._hud_reverified_for_game = None
        self._last_hud_verify_wall = 0.0
        self._last_live_t_game_s = -1.0
        self._game_ended_for_game = None
        if self.show_flow is not None and hasattr(self.show_flow, "reset_live_highlights"):
            self.show_flow.reset_live_highlights()
        if self.director is not None:
            self.director.reset()
            self.director.config = self.config
        if self.replay_controller is not None:
            self.replay_controller.reset(clear_archive=True)
            if self.mode == "live":
                self.replay_controller.purge_stale_archive_files(min_age_s=5.0)
        if self.camera_director is not None:
            self.camera_director.reset()

    def _record_full_match_snapshot(self, frame: TelemetryFrame) -> None:
        """Snapshot the last valid live frame and full-match 0:00->Nexus gold/WP history."""
        self._last_valid_live_frame = frame.model_copy(deep=True)
        t_s = round(float(frame.t_game_s), 1)
        if t_s < self._last_history_sample_t - 10.0:
            # Backward seek in sim or new game -> reset full history
            self._full_gold_history = []
            self._full_wp_history = []
            self._last_history_sample_t = -999.0
        if not self._full_gold_history or (t_s - self._last_history_sample_t) >= 5.0:
            self._last_history_sample_t = t_s
            diff = int(frame.blue.gold - frame.red.gold)
            wp = round(max(0.01, min(0.99, float(frame.win_prob_blue))), 4)
            if not self._full_gold_history and t_s > 5.0:
                self._full_gold_history.append({"t": 0.0, "diff": 0, "event": None})
                self._full_wp_history.append({"t": 0.0, "wp_blue": 0.5})
            self._full_gold_history.append({"t": t_s, "diff": diff, "event": None})
            self._full_wp_history.append({"t": t_s, "wp_blue": wp})
            # Cap at 600 points via even thinning (keeps full 0:00 -> Nexus span without ever chopping 0-22m)
            if len(self._full_gold_history) > 600:
                self._full_gold_history = self._full_gold_history[::2] + [self._full_gold_history[-1]]
                self._full_wp_history = self._full_wp_history[::2] + [self._full_wp_history[-1]]

    def _normalize_riot_team_text(self, text: str) -> str:
        """Replace raw Riot ORDER/CHAOS strings with configured Blue/Red team tags."""
        out = str(text or "")
        if not out:
            return out
        b_tag = self.config.blue_team.tag or "BLUE"
        r_tag = self.config.red_team.tag or "RED"
        out = re.sub(r"\bORDER\b", b_tag, out, flags=re.IGNORECASE)
        out = re.sub(r"\bCHAOS\b", r_tag, out, flags=re.IGNORECASE)
        return out

    def _capture_major_event_highlight(self, ev: GameEvent, sf: Any) -> None:
        """Record highlight moments & archive OBS replay clips on major live events (Baron/Dragon/Ace/Multikill)."""
        ev_name = str(ev.event_name or "")
        pl = ev.payload or {}
        if ev_name == "Multikill":
            streak = int(pl.get("KillStreak") or pl.get("kill_streak") or pl.get("multikill") or 0)
            if streak < 3:
                return
        t_s = float(ev.t_game_s or 0.0)
        bucket = int(t_s // 10)
        ev_id = f"ev_{ev_name.lower()}_{bucket}"
        if ev_id in self._recorded_event_clip_ids:
            return
        self._recorded_event_clip_ids.add(ev_id)

        team_raw = str(pl.get("team") or pl.get("AcingTeam") or pl.get("KillerTeam") or "").strip()
        team_label = self._normalize_riot_team_text(team_raw) if team_raw else ""
        stolen = bool(pl.get("Stolen") or pl.get("stolen"))
        if ev_name == "BaronKill":
            reason = "BARON STEAL" if stolen else f"{team_label} BARON NASHOR".strip()
            score = 0.94 if stolen else 0.84
        elif ev_name == "DragonKill":
            dtype = str(pl.get("DragonType") or pl.get("dragon_type") or "DRAGON").upper()
            reason = f"{dtype} STEAL" if stolen else f"{team_label} {dtype} DRAKE".strip()
            score = 0.90 if stolen else 0.72
        elif ev_name == "Ace":
            reason = f"ACE · {team_label}".strip(" ·") if team_label else "CLEAN TEAM ACE"
            score = 0.93
        elif ev_name == "Multikill":
            streak = int(pl.get("KillStreak") or pl.get("kill_streak") or 3)
            label = {3: "TRIPLE KILL", 4: "QUADRA KILL", 5: "PENTAKILL"}.get(streak, "MULTIKILL")
            killer = str(pl.get("KillerName") or pl.get("killer") or "").split("#", 1)[0].strip()
            reason = f"{killer} {label}".strip() if killer else label
            score = 0.96 if streak >= 5 else (0.90 if streak == 4 else 0.82)
        else:
            reason = "FIRST BLOOD"
            score = 0.70

        reason = self._normalize_riot_team_text(reason)
        try:
            from broadcast.director.teamfight import FightEvent

            fev = FightEvent(
                kind="SOLO_HIGHLIGHT",
                fight_id=ev_id,
                t_start_s=max(0.0, t_s - 6.0),
                t_end_s=t_s + 2.0,
                highlight_score=score,
                objective_contested=stolen or ev_name in ("BaronKill", "DragonKill"),
                reason=reason,
            )
            clip_path = self._lookup_archived_clip(ev_id)
            sf.record_fight_event(fev, video_clip_path=clip_path)

            rc = self.replay_controller
            if rc is not None:
                if (
                    rc.enabled
                    and rc.state.status == "idle"
                    and score >= 0.82
                ):
                    rc.on_fight_event(fev)
                elif (
                    self.config.features.postgame_montage
                    and getattr(self.obs_client, "connected", False)
                    and hasattr(rc, "capture_highlight_clip")
                ):
                    try:
                        asyncio.get_running_loop().create_task(
                            self._archive_highlight_event_clip(ev_id),
                            name=f"archive-clip-{ev_id}",
                        )
                    except RuntimeError:
                        pass
        except Exception as exc:
            logger.debug("Major event highlight capture warning: %s", exc)

    async def _archive_highlight_event_clip(
        self, fight_id: str, *, meta: Optional[Dict[str, Any]] = None
    ) -> None:
        if self.replay_controller is None or not hasattr(self.replay_controller, "capture_highlight_clip"):
            return
        try:
            await asyncio.sleep(2.5)
            path = await self.replay_controller.capture_highlight_clip(fight_id, meta=meta)
            if path and self.show_flow is not None:
                self.show_flow.attach_video_clip(fight_id, path)
        except Exception as exc:
            logger.debug("Background highlight clip archive warning (%s): %s", fight_id, exc)

    def _build_draft_status(self) -> Dict[str, Any]:
        """Return live drafter.lol / LCU auto-sync status for Companion Deck & state.draft_status."""
        draft_wf = self._get_draft_waterfall(create=False)
        if draft_wf is not None and hasattr(draft_wf, "status"):
            try:
                st = draft_wf.status()
                if isinstance(st, dict):
                    return st
            except Exception:
                pass
        return {
            "connected": False,
            "active_tier": "companion",
            "source_mode": self.config.draft_source.mode,
            "room_url": self.config.draft_source.drafter_lol_url,
            "series_slug": None,
            "active_draft_id": None,
            "active_game_index": 0,
            "total_games": 0,
            "ws_connected": False,
            "room_done": False,
            "blue_name": self.config.blue_team.name,
            "red_name": self.config.red_team.name,
            "side_swap_detected": False,
            "last_error": None,
        }

    async def _maybe_apply_drafter_side_swap(self) -> bool:
        """Auto-swap Blue/Red TeamIdentity when drafter.lol shows teams swapped sides for Game N."""
        st = self._build_draft_status()
        if not st.get("side_swap_detected"):
            return False
        draft_id = str(st.get("active_draft_id") or f"g{self.config.game_number}")
        if draft_id == self._last_auto_swap_draft_id:
            return False
        self._last_auto_swap_draft_id = draft_id

        old_blue = self.config.blue_team.model_copy(deep=True)
        old_red = self.config.red_team.model_copy(deep=True)
        old_blue.color = "#EE3E54"
        old_red.color = "#2B7FFF"
        self.config.blue_team = old_red
        self.config.red_team = old_blue
        self._state.config = self.config

        if self.show_flow is not None:
            self.show_flow.config = self.config
        if self.director is not None:
            self.director.config = self.config
        if self.ingestor is not None and hasattr(self.ingestor, "update_config"):
            try:
                self.ingestor.update_config(self.config)
            except Exception:
                pass
        if self._external_draft_wf is not None and hasattr(self._external_draft_wf, "update_config"):
            try:
                self._external_draft_wf.update_config(self.config)
            except Exception:
                pass

        self._refresh_pregame_models()
        logger.info(
            "Auto-detected Blue/Red side swap from drafter.lol (%s): Blue=%s (%d) vs Red=%s (%d)",
            draft_id,
            self.config.blue_team.tag,
            self.config.blue_team.series_score,
            self.config.red_team.tag,
            self.config.red_team.series_score,
        )
        return True

    async def _trigger_game_end(
        self,
        *,
        winner_side: Optional[str] = None,
    ) -> Optional[PostGameSummary]:
        if self.show_flow is None:
            return None

        self._game_ended_for_game = self.config.game_number
        self._manual_phase_lock = None
        if self.comms_recorder is not None and getattr(self.comms_recorder, "active", False):
            try:
                self.comms_recorder.stop_recording()
            except Exception:
                pass

        # Pause sim playback during post-game so game clock & frame stay anchored
        if self.mode == "sim" and self.ingestor is not None and hasattr(self.ingestor, "pause"):
            try:
                self.ingestor.pause()
            except Exception:
                pass

        # In live mode, Riot disconnects :2999 immediately on Nexus explosion — always preserve
        # the last valid live TelemetryFrame & full-match gold/WP history so post-game stats are 100% real!
        if self.mode == "live" and self._last_valid_live_frame is not None:
            if len(self._state.frame.players) < 10 or self._state.frame.t_game_s <= 0.0:
                self._state.frame = self._last_valid_live_frame.model_copy(deep=True)
        if len(self._full_gold_history) > len(self._state.gold_history):
            self._state.gold_history = list(self._full_gold_history)
            self._state.wp_history = list(self._full_wp_history)
        self._state.frame.blue.tag = self.config.blue_team.tag
        self._state.frame.blue.name = self.config.blue_team.name
        self._state.frame.red.tag = self.config.red_team.tag
        self._state.frame.red.name = self.config.red_team.name

        w_side = winner_side if winner_side in ("blue", "red") else None
        summary = self.show_flow.on_game_end(
            self._state,
            models=self.models,
            winner_side=w_side,  # type: ignore[arg-type]
        )
        self._sync_state_with_show_flow(self._state)
        self._emit_sfx(
            "game_victory",
            team=summary.winner_side,
            label=f"{summary.winner_tag} VICTORY",
        )
        await self._sync_obs_scene_for_phase(self.show_flow.state.phase)

        # Launch non-blocking MontageBuilder in background thread ONLY when postgame_montage is enabled
        if self._montage_task is not None and not self._montage_task.done():
            self._montage_task.cancel()
            self._montage_task = None
        if self.config.features.postgame_montage:
            self._montage_task = asyncio.create_task(
                self._build_montage_async(summary),
                name=f"montage-build-g{summary.game_number}",
            )
        else:
            self.show_flow.state.montage_status = "idle"

        # Non-blocking LCU EOG / optional Riot Match-V5 exact stats enrichment (live mode)
        if self.mode == "live":
            if self._eog_enrich_task is not None and not self._eog_enrich_task.done():
                self._eog_enrich_task.cancel()
            self._eog_enrich_task = asyncio.create_task(
                self._enrich_postgame_eog_async(summary),
                name=f"eog-enrich-g{summary.game_number}",
            )

        # Optional Twitch Helix prediction auto-resolve on GameEnd
        if (
            self._twitch_predictions.is_ready()
            and self._twitch_predictions.active_prediction_id
            and summary.winner_side in ("blue", "red")
        ):
            self._twitch_pred_task = asyncio.create_task(
                self._twitch_predictions.resolve_prediction(winner_side=summary.winner_side),
                name=f"twitch-pred-resolve-g{summary.game_number}",
            )
        return summary

    async def _enrich_postgame_eog_async(self, summary: PostGameSummary) -> None:
        """Fetch exact LCU EOG / optional Match-V5 post-game damage & vision asynchronously."""
        try:
            from broadcast.ingest.eog_enricher import fetch_postgame_exact_stats
        except Exception:
            return
        player_names = [
            p.riot_id or p.display_name for p in summary.players if (p.riot_id or p.display_name)
        ]
        if not player_names:
            return
        try:
            # Brief 1.5s grace window for Riot client to populate local LCU EOG block
            await asyncio.sleep(1.5)
            exact = await asyncio.to_thread(fetch_postgame_exact_stats, player_names)
            if exact and self.show_flow is not None:
                if self.show_flow.enrich_postgame_exact_stats(exact):
                    self._sync_state_with_show_flow(self._state)
                    await self.ws_hub.broadcast_state(self._state)
                    logger.info("Post-game exact stats enriched via LCU/Match-V5 for Game %d", summary.game_number)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Post-game EOG enrichment warning: %s", exc)

    async def _build_montage_async(self, summary: PostGameSummary) -> None:
        if not self.config.features.postgame_montage:
            if self.show_flow is not None:
                self.show_flow.state.montage_status = "idle"
            return

        match_id = self._current_match_id or self._compute_match_id()
        fights = list(self.show_flow.completed_fights) if self.show_flow else []
        # Include ALL tracked highlights from the current game (not just the pre-truncated 5)
        # so real titles, timestamps & scores stay matched to their archived video clips!
        hl_by_id: Dict[str, HighlightMoment] = {}
        if self.show_flow is not None and hasattr(self.show_flow, "all_highlights"):
            for h in self.show_flow.all_highlights:
                hl_by_id[h.moment_id] = h.model_copy(deep=True)
        for h in summary.highlights:
            if h.moment_id not in hl_by_id:
                hl_by_id[h.moment_id] = h.model_copy(deep=True)
            elif h.video_clip_path and not hl_by_id[h.moment_id].video_clip_path:
                hl_by_id[h.moment_id].video_clip_path = h.video_clip_path
        extra_hl = list(hl_by_id.values())
        clip_dur = float(self.config.postgame_timing.montage_clip_duration_s)
        include_comms = bool(self.config.features.discord_comms)
        include_funny = bool(self.config.features.funny_moments)

        # Only accept archived OBS clips recorded during THIS game session (never prior sessions!)
        archived_map: Dict[str, str] = {}
        archived_meta: Dict[str, Dict[str, Any]] = {}
        if self.replay_controller is not None:
            raw_arch = getattr(self.replay_controller, "archived_clips", None)
            raw_meta = getattr(self.replay_controller, "archived_clip_meta", None)
            if isinstance(raw_meta, dict):
                archived_meta = {str(k): dict(v) for k, v in raw_meta.items() if isinstance(v, dict)}
            if isinstance(raw_arch, dict):
                for k, v in raw_arch.items():
                    if not v:
                        continue
                    fid_s = str(k)
                    m_info = archived_meta.get(fid_s)
                    # Reject stale clips saved before the current live game started
                    if (
                        m_info
                        and m_info.get("saved_wall_ts")
                        and float(m_info["saved_wall_ts"]) < (self._current_game_started_wall - 5.0)
                    ):
                        continue
                    archived_map[fid_s] = str(v)

        existing_ids = {h.moment_id for h in extra_hl}
        matched_video_count = 0
        for h in extra_hl:
            if not h.video_clip_path and h.moment_id in archived_map:
                h.video_clip_path = archived_map[h.moment_id]
            if h.video_clip_path:
                try:
                    cp = Path(str(h.video_clip_path))
                    if cp.is_file() and cp.stat().st_size > 1024:
                        matched_video_count += 1
                        if not h.video_url:
                            h.video_url = f"/api/clips/{quote(cp.name, safe='')}"
                except OSError:
                    pass

        # Only synthesize fallback HighlightMoments from unmatched current-session clips when
        # fewer than 2 real tracked highlights have video, and score them LOW (0.45) so they
        # NEVER outrank real teamfights, aces, or objective plays!
        if matched_video_count < 2:
            for idx_a, (fid, fpath) in enumerate(archived_map.items()):
                if fid in existing_ids or fid == "manual_replay":
                    continue
                try:
                    cp = Path(str(fpath))
                    if not (cp.is_file() and cp.stat().st_size > 1024):
                        continue
                    m_info = archived_meta.get(fid) or {}
                    t0 = float(m_info.get("t_start_s", idx_a * 30.0))
                    dur = max(8.0, min(clip_dur, float(m_info.get("fight_dur_s", clip_dur)) + 4.0))
                    raw_title = str(m_info.get("title") or fid.replace("_", " ").upper())
                    extra_hl.append(
                        HighlightMoment(
                            moment_id=fid,
                            t_start_s=t0,
                            t_end_s=t0 + dur,
                            kind="teamfight",
                            title=self._normalize_riot_team_text(raw_title),
                            subtitle="Game Highlight Clip",
                            score=0.45,
                            duration_s=round(dur, 1),
                            video_clip_path=cp.resolve().as_posix(),
                            video_url=f"/api/clips/{quote(cp.name, safe='')}",
                        )
                    )
                    existing_ids.add(fid)
                except OSError:
                    continue

        try:
            if self.montage_builder is not None:
                build_kwargs: Dict[str, Any] = {
                    "match_id": match_id,
                    "game_number": summary.game_number,
                    "fights": fights,
                    "extra_highlights": extra_hl,
                    "clip_duration_s": clip_dur,
                }
                sig = inspect.signature(self.montage_builder.build)
                if "archived_clips" in sig.parameters:
                    build_kwargs["archived_clips"] = archived_map
                if "include_comms" in sig.parameters:
                    build_kwargs["include_comms"] = include_comms
                if "include_funny" in sig.parameters:
                    build_kwargs["include_funny"] = include_funny

                res = await asyncio.to_thread(
                    self.montage_builder.build,
                    **build_kwargs,
                )
                self._latest_montage_dir = res.output_dir
                valid_mp4_url = res.montage_video_url
                if res.montage_video_path is not None:
                    if not (
                        res.montage_video_path.is_file()
                        and res.montage_video_path.stat().st_size > 1024
                    ):
                        valid_mp4_url = None

                # Build browser-playable sequential HTTP clip list (works even when ffmpeg is missing!)
                final_highlights = list(res.highlights)
                for h in final_highlights:
                    if h.title:
                        h.title = self._normalize_riot_team_text(h.title)
                    if not h.video_url and h.video_clip_path:
                        try:
                            cp = Path(str(h.video_clip_path))
                            if cp.is_file() and cp.stat().st_size > 1024:
                                h.video_url = f"/api/clips/{quote(cp.name, safe='')}"
                        except OSError:
                            pass

                montage_clips: List[Dict[str, Any]] = list(getattr(res, "montage_clips", []) or [])
                if not montage_clips:
                    montage_clips = [
                        {
                            "moment_id": h.moment_id,
                            "url": h.video_url,
                            "title": h.title,
                            "subtitle": h.subtitle,
                            "t_start_s": h.t_start_s,
                            "duration_s": h.duration_s,
                            "kind": h.kind,
                            "comms_audio_url": h.comms_audio_url,
                        }
                        for h in final_highlights
                        if h.video_url
                    ]

                # In live mode, if no valid stitched MP4, HTTP clip playlist, or comms WAV exists,
                # skip montage cleanly so OBS is NEVER stranded on an empty Scene_Montage.
                if self.mode == "live" and not valid_mp4_url and not montage_clips:
                    has_playable_media = any(bool(h.comms_audio_url) for h in final_highlights)
                    if not has_playable_media:
                        final_highlights = []

                if self.show_flow is not None:
                    new_ph = self.show_flow.set_montage_ready(
                        final_highlights,
                        montage_video_url=valid_mp4_url,
                        montage_clips=montage_clips,
                    )
                    if new_ph is not None:
                        await self._sync_obs_scene_for_phase(new_ph)
                    self._sync_state_with_show_flow(self._state)
                    await self.ws_hub.broadcast_state(self._state)
                logger.info(
                    "Montage ready for %s: %d clips (%d video URLs) in %s (comms=%s, funny=%s, mp4=%s)",
                    match_id,
                    len(final_highlights),
                    len(montage_clips),
                    res.output_dir,
                    include_comms,
                    include_funny,
                    valid_mp4_url or ("sequential-mp4" if montage_clips else "browser-reel"),
                )
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background MontageBuilder failed; using fallback reel")

        # Fallback: mark existing highlights ready even if builder threw
        if self.show_flow is not None:
            fb_clips = [
                {
                    "moment_id": h.moment_id,
                    "url": h.video_url,
                    "title": h.title,
                    "subtitle": h.subtitle,
                    "t_start_s": h.t_start_s,
                    "duration_s": h.duration_s,
                    "kind": h.kind,
                    "comms_audio_url": h.comms_audio_url,
                }
                for h in extra_hl
                if h.video_url
            ]
            self.show_flow.set_montage_ready(extra_hl, montage_clips=fb_clips)
            self._sync_state_with_show_flow(self._state)
            await self.ws_hub.broadcast_state(self._state)

    async def _start_next_draft_flow(self, *, from_auto_poll: bool = False) -> Dict[str, Any]:
        now_w = time.monotonic()
        if from_auto_poll and (now_w - self._last_next_draft_wall) < 5.0:
            return {"game_number": self.config.game_number, "debounced": True}
        self._last_next_draft_wall = now_w

        info: Dict[str, Any] = {}
        self._manual_phase_lock = None
        self._last_recorded_fight_id = None
        self._comms_armed_for_game = None
        self._hud_configured_for_game = None
        self._hud_reverified_for_game = None
        self._last_hud_verify_wall = 0.0
        self._last_live_t_game_s = -1.0
        self._game_ended_for_game = None
        self._loading_entered_for_game = None
        self._last_valid_live_frame = None
        self._full_gold_history = []
        self._full_wp_history = []
        self._last_history_sample_t = -999.0
        self._recorded_event_clip_ids.clear()
        self._last_auto_swap_draft_id = None
        self._loading_state = LoadingScreenState(
            spectator_delay_s=self.config.postgame_timing.spectator_delay_s,
            delay_remaining_s=float(self.config.postgame_timing.spectator_delay_s),
        )

        if self.show_flow is not None:
            info = self.show_flow.start_next_draft()
            self.config = self.show_flow.config
            self._state.config = self.config

        # Reset full live ingestor (LiveClient gold/towers/event_id + CV + WP + DraftWaterfall) for Game N+1
        if self.ingestor is not None and hasattr(self.ingestor, "reset_for_new_game"):
            try:
                self.ingestor.reset_for_new_game(
                    game_number=self.config.game_number,
                    burned_champions=self.config.fearless_burned,
                )
            except Exception as exc:
                logger.debug("ingestor.reset_for_new_game warning: %s", exc)
        elif self.ingestor is not None:
            lc = getattr(self.ingestor, "live_client", None)
            if lc is not None and hasattr(lc, "reset_for_new_game"):
                try:
                    lc.reset_for_new_game()
                except Exception:
                    pass

        # Reset DraftWaterfall / DraftState for Game N+1 with updated Hard-Fearless pool
        draft_wf = self._get_draft_waterfall(create=False)
        if draft_wf is not None and hasattr(draft_wf, "reset_for_next_game"):
            try:
                self._draft_state = draft_wf.reset_for_next_game(
                    self.config.game_number,
                    burned_champions=self.config.fearless_burned,
                )
            except Exception:
                self._draft_state = self._build_initial_draft_state()
        else:
            self._draft_state = self._build_initial_draft_state()

        if (
            self._external_draft_wf is not None
            and self._external_draft_wf is not draft_wf
            and hasattr(self._external_draft_wf, "reset_for_next_game")
        ):
            try:
                self._external_draft_wf.reset_for_next_game(
                    self.config.game_number,
                    burned_champions=self.config.fearless_burned,
                )
            except Exception:
                pass

        self._draft_state.phase = "BAN_PHASE_1"
        self._draft_state.fearless_burned = list(self.config.fearless_burned)
        self._refresh_pregame_models()
        self._enrich_draft_state()
        self._state.draft = self._draft_state

        # Rewind sim ingestor back to draft chapter & reset frame to DRAFT so next 10Hz tick
        # does not see the previous game's LATE frame and bounce back into "live".
        if self.mode == "sim" and self.ingestor is not None:
            if hasattr(self.ingestor, "seek_chapter"):
                try:
                    self.ingestor.seek_chapter("draft")
                except Exception:
                    pass
            if hasattr(self.ingestor, "pause"):
                try:
                    self.ingestor.pause()
                except Exception:
                    pass

        self._state.frame = TelemetryFrame(
            t_game_s=0.0,
            t_wall_ms=int(time.time() * 1000),
            game_phase="DRAFT",
            blue=self._state.frame.blue.model_copy(
                update={
                    "tag": self.config.blue_team.tag,
                    "name": self.config.blue_team.name,
                    "series_score": self.config.blue_team.series_score,
                    "gold": 2500,
                    "kills": 0,
                    "towers": 0,
                    "inhibs": 0,
                    "drakes": [],
                    "grubs": 0,
                    "heralds": 0,
                    "barons": 0,
                    "elders": 0,
                    "baron_buff_rem_s": 0.0,
                    "elder_buff_rem_s": 0.0,
                }
            ),
            red=self._state.frame.red.model_copy(
                update={
                    "tag": self.config.red_team.tag,
                    "name": self.config.red_team.name,
                    "series_score": self.config.red_team.series_score,
                    "gold": 2500,
                    "kills": 0,
                    "towers": 0,
                    "inhibs": 0,
                    "drakes": [],
                    "grubs": 0,
                    "heralds": 0,
                    "barons": 0,
                    "elders": 0,
                    "baron_buff_rem_s": 0.0,
                    "elder_buff_rem_s": 0.0,
                }
            ),
            players=[],
        )
        self._state.gold_history = []
        self._state.wp_history = []

        if self.director is not None:
            self.director.reset()
            self.director.config = self.config
            self.director.draft = self._draft_state
        if self.replay_controller is not None:
            self.replay_controller.reset(clear_archive=True)
            if self.mode == "live":
                self.replay_controller.purge_stale_archive_files(min_age_s=5.0)
        self._current_game_started_wall = time.time()
        self._release_live_cut_gate_sync()
        if self.camera_director is not None:
            self.camera_director.reset()
            self._state.camera = self.camera_director.state(0.0)

        self._current_match_id = self._compute_match_id()
        self._sync_state_with_show_flow(self._state)
        await self._sync_obs_scene_for_phase("draft")
        return info

    async def _poll_ingestor(
        self, dt: float
    ) -> Tuple[Optional[TelemetryFrame], List[GameEvent], Optional[DraftState]]:
        ing = self.ingestor
        if ing is None:
            return None, [], None

        raw_out: Any = None
        try:
            if hasattr(ing, "step"):
                sig = inspect.signature(ing.step)
                raw_out = ing.step(dt) if len(sig.parameters) >= 1 else ing.step()
            elif hasattr(ing, "poll"):
                raw_out = ing.poll()
            elif hasattr(ing, "next_tick"):
                raw_out = ing.next_tick(dt)
            if inspect.isawaitable(raw_out):
                raw_out = await raw_out
        except Exception as exc:
            logger.warning("Ingestor poll error: %s: %s", type(exc).__name__, exc)
            return None, [], None

        frame: Optional[TelemetryFrame] = None
        events: List[GameEvent] = []
        draft: Optional[DraftState] = None

        if isinstance(raw_out, tuple):
            for item in raw_out:
                if isinstance(item, TelemetryFrame):
                    frame = item
                elif isinstance(item, DraftState):
                    draft = item
                elif isinstance(item, list):
                    for ev in item:
                        if isinstance(ev, GameEvent):
                            events.append(ev)
                        elif isinstance(ev, dict):
                            try:
                                events.append(GameEvent.model_validate(ev))
                            except Exception:
                                pass
                elif isinstance(item, dict) and frame is None and "t_game_s" in item:
                    try:
                        frame = TelemetryFrame.model_validate(item)
                    except Exception:
                        pass
        elif isinstance(raw_out, TelemetryFrame):
            frame = raw_out
        elif isinstance(raw_out, dict):
            if "frame" in raw_out and raw_out["frame"] is not None:
                f_obj = raw_out["frame"]
                frame = f_obj if isinstance(f_obj, TelemetryFrame) else TelemetryFrame.model_validate(f_obj)
            if "events" in raw_out and isinstance(raw_out["events"], list):
                for ev in raw_out["events"]:
                    events.append(ev if isinstance(ev, GameEvent) else GameEvent.model_validate(ev))
            if "draft" in raw_out and raw_out["draft"] is not None:
                d_obj = raw_out["draft"]
                draft = d_obj if isinstance(d_obj, DraftState) else DraftState.model_validate(d_obj)

        # Also check ingestor.draft_state attribute if exposed
        if draft is None and hasattr(ing, "draft_state"):
            d_attr = getattr(ing, "draft_state")
            if isinstance(d_attr, DraftState):
                draft = d_attr

        # Mirror LiveClientPoller / HybridSpectatorIngestor structured inhibitors, killfeed & popups
        if frame is not None:
            raw_inhibs = getattr(ing, "active_inhibitors", None)
            if not raw_inhibs and hasattr(ing, "live_client"):
                raw_inhibs = getattr(ing.live_client, "active_inhibitors", None)
            if raw_inhibs and not frame.inhibitors:
                for item in raw_inhibs:
                    try:
                        frame.inhibitors.append(
                            item if isinstance(item, InhibitorTimer) else InhibitorTimer.model_validate(item)
                        )
                    except Exception:
                        pass

            raw_kf = getattr(ing, "recent_killfeed", None)
            if not raw_kf and hasattr(ing, "live_client"):
                raw_kf = getattr(ing.live_client, "recent_killfeed", None)
            if raw_kf and not frame.killfeed:
                for item in raw_kf:
                    try:
                        frame.killfeed.append(
                            item if isinstance(item, KillfeedEntry) else KillfeedEntry.model_validate(item)
                        )
                    except Exception:
                        pass

            raw_pops = getattr(ing, "active_popups", None)
            if not raw_pops and hasattr(ing, "live_client"):
                raw_pops = getattr(ing.live_client, "active_popups", None)
            if raw_pops and not frame.portrait_popups:
                for item in raw_pops:
                    try:
                        frame.portrait_popups.append(
                            item if isinstance(item, PortraitPopup) else PortraitPopup.model_validate(item)
                        )
                    except Exception:
                        pass

        return frame, events, draft

    def _sync_sim_draft_rosters(self, draft: DraftState) -> None:
        """Align sim draft player labels with active MatchConfig blue/red rosters."""
        b_ros = list(self.config.blue_team.roster or [])
        r_ros = list(self.config.red_team.roster or [])
        role_to_idx = {r: i for i, r in enumerate(ROLE_ORDER)}
        use_role_map = bool(
            draft.roles_confirmed or draft.phase in ("FINALIZATION", "COMPLETE")
        )
        name_map: Dict[str, str] = {}
        for idx, slot in enumerate(draft.picks_blue):
            r_idx = (
                role_to_idx.get(slot.role, idx)
                if (use_role_map or slot.role in role_to_idx)
                else idx
            )
            if r_idx < len(b_ros) and b_ros[r_idx]:
                if slot.player_name:
                    name_map[slot.player_name.lower()] = b_ros[r_idx]
                slot.player_name = b_ros[r_idx]
        for idx, slot in enumerate(draft.picks_red):
            r_idx = (
                role_to_idx.get(slot.role, idx)
                if (use_role_map or slot.role in role_to_idx)
                else idx
            )
            if r_idx < len(r_ros) and r_ros[r_idx]:
                if slot.player_name:
                    name_map[slot.player_name.lower()] = r_ros[r_idx]
                slot.player_name = r_ros[r_idx]

        def _remap_slot_actor(actor: Optional[ActiveDraftSlot]) -> None:
            if actor is None:
                return
            if actor.player_name:
                low = actor.player_name.lower()
                if low in name_map:
                    actor.player_name = name_map[low]
                    return
            # Fallback: match active/locked pick slot by champion_key or index
            if actor.action_type == "pick":
                picks = draft.picks_blue if actor.side == "blue" else draft.picks_red
                if actor.champion_key:
                    for pk in picks:
                        if pk.champion_key == actor.champion_key and pk.player_name:
                            actor.player_name = pk.player_name
                            return
                if 0 <= actor.index < len(picks) and picks[actor.index].player_name:
                    actor.player_name = picks[actor.index].player_name

        _remap_slot_actor(draft.active_slot)
        _remap_slot_actor(draft.last_lock_in)

        # Keep game_number/fearless/first_pick aligned with active config
        draft.first_pick_side = self.config.first_pick_side
        if not self.config.fearless_burned and self.config.game_number == 1:
            draft.fearless_burned = []

    def _sync_sim_frame_rosters(self, frame: TelemetryFrame, events: List[GameEvent]) -> None:
        """Align sim player names, Riot IDs, and event payloads with active MatchConfig rosters."""
        b_ros = list(self.config.blue_team.roster or [])
        r_ros = list(self.config.red_team.roster or [])
        b_tag = self.config.blue_team.tag or "BLUE"
        r_tag = self.config.red_team.tag or "RED"

        name_map: Dict[str, str] = {}
        b_idx = 0
        r_idx = 0
        for p in frame.players:
            old_disp = (p.display_name or "").strip()
            old_riot = (p.riot_id or "").strip()
            if p.team == "blue":
                target = b_ros[b_idx] if b_idx < len(b_ros) and b_ros[b_idx] else old_disp
                new_riot = target if "#" in target else f"{target}#{b_tag}"
                b_idx += 1
            else:
                target = r_ros[r_idx] if r_idx < len(r_ros) and r_ros[r_idx] else old_disp
                new_riot = target if "#" in target else f"{target}#{r_tag}"
                r_idx += 1
            if old_disp:
                name_map[old_disp.lower()] = target
            if old_riot:
                name_map[old_riot.lower()] = new_riot
                name_map[old_riot.split("#", 1)[0].lower()] = target
            p.display_name = target
            p.riot_id = new_riot

        if not events or not name_map:
            return

        def _remap(val: Any) -> Any:
            if not isinstance(val, str) or not val:
                return val
            low = val.strip().lower()
            if low in name_map:
                return name_map[low]
            base = low.split("#", 1)[0]
            if base in name_map:
                return name_map[base]
            return val

        for ev in events:
            pl = ev.payload
            if not isinstance(pl, dict):
                continue
            for key in ("KillerName", "VictimName", "player", "display_name"):
                if key in pl:
                    pl[key] = _remap(pl[key])
            if isinstance(pl.get("Assisters"), list):
                pl["Assisters"] = [_remap(a) for a in pl["Assisters"]]

    def _enrich_draft_state(self) -> None:
        if self._xelo_preview is not None:
            # Always prefer live MatchConfig win-probability preview with clean broadcast prose
            xelo = dict(self._xelo_preview)
            b_tag = self.config.blue_team.tag
            r_tag = self.config.red_team.tag
            b_sc = self.config.blue_team.series_score
            r_sc = self.config.red_team.series_score
            if b_sc == r_sc:
                score_note = f"{self.config.series_format} tied {b_sc}-{r_sc}"
            elif b_sc > r_sc:
                score_note = f"{b_tag} leads {self.config.series_format} {b_sc}-{r_sc}"
            else:
                score_note = f"{r_tag} leads {self.config.series_format} {r_sc}-{b_sc}"
            xelo["summary"] = f"{score_note} · {b_tag} vs {r_tag}"
            xelo["note"] = xelo["summary"]
            self._draft_state.xelo_preview = xelo
        if self.models is None:
            return
        blue_picks = {p.role.lower(): p.champion for p in self._draft_state.picks_blue if p.champion}
        red_picks = {p.role.lower(): p.champion for p in self._draft_state.picks_red if p.champion}
        if len(blue_picks) >= 3 and len(red_picks) >= 3:
            try:
                plan = self.models.build_game_plan(
                    self.config.blue_team.name,
                    self.config.red_team.name,
                    blue_picks,
                    red_picks,
                    game_number=self.config.game_number,
                )
                self._game_plan_preview = plan
                self._draft_state.game_plan_preview = plan
            except Exception:
                pass
        if (len(blue_picks) >= 3 or len(red_picks) >= 3) and hasattr(self.models, "build_draft_verdict"):
            try:
                verdict = self.models.build_draft_verdict(
                    blue_picks,
                    red_picks,
                    self.config.blue_team.tag,
                    self.config.red_team.tag,
                    xelo_preview=self._draft_state.xelo_preview,
                )
                if isinstance(verdict, dict):
                    self._draft_state.draft_verdict = verdict
            except Exception:
                pass

    def _enrich_telemetry_frame(self, frame: TelemetryFrame, events: List[GameEvent]) -> None:
        if self.models is None:
            return
        # Update max_hp_est for each player using pricing/resources.py when needed
        for p in frame.players:
            if p.max_hp_est <= 650.0 and p.level > 1:
                try:
                    p.max_hp_est = self.models.estimate_max_hp(
                        p.champion_key or p.champion,
                        p.level,
                        items=p.items,
                        clock_s=frame.t_game_s,
                        cs=p.cs,
                    )
                except Exception:
                    pass

        # Enrich live win probability if frame still at default or live mode
        if self.mode == "live" or (frame.t_game_s > 10.0 and not frame.win_prob_driver):
            try:
                blue_players = [p for p in frame.players if p.team == "blue"]
                red_players = [p for p in frame.players if p.team == "red"]
                blue_champs = [
                    p.champion_key or p.champion
                    for p in blue_players
                    if (p.champion_key or p.champion)
                ]
                red_champs = [
                    p.champion_key or p.champion
                    for p in red_players
                    if (p.champion_key or p.champion)
                ]
                players_mat = None
                if len(blue_players) == 5 and len(red_players) == 5:
                    def _pack_wp(side_list: List[Any]) -> List[List[Any]]:
                        by_r = {p.role: p for p in side_list}
                        ordered = [by_r.get(r, side_list[i]) for i, r in enumerate(ROLE_ORDER)]
                        return [
                            [
                                p.level,
                                p.kills,
                                p.deaths,
                                p.assists,
                                p.gold_est,
                                p.cs,
                                0.0 if p.is_dead else round(p.hp_pct * p.max_hp_est, 1),
                                round(p.max_hp_est, 1),
                            ]
                            for p in ordered
                        ]

                    players_mat = {"blue": _pack_wp(blue_players), "red": _pack_wp(red_players)}

                wp_res = self.models.update_live_wp(
                    clock_s=frame.t_game_s,
                    blue_team={
                        "gold": frame.blue.gold,
                        "kills": frame.blue.kills,
                        "towers": frame.blue.towers,
                        "inhib": frame.blue.inhibs,
                        "barons": frame.blue.barons,
                        "dragons": list(frame.blue.drakes) + (["elder"] * frame.blue.elders),
                    },
                    red_team={
                        "gold": frame.red.gold,
                        "kills": frame.red.kills,
                        "towers": frame.red.towers,
                        "inhib": frame.red.inhibs,
                        "barons": frame.red.barons,
                        "dragons": list(frame.red.drakes) + (["elder"] * frame.red.elders),
                    },
                    players=players_mat,
                    blue_champs=blue_champs or None,
                    red_champs=red_champs or None,
                )
                if self.mode == "live":
                    frame.win_prob_blue = float(wp_res["wp_blue"])
                if not frame.win_prob_driver:
                    frame.win_prob_driver = str(wp_res.get("driver") or "")
            except Exception:
                pass

        # Enrich item completion events with win-probability impact if missing
        for ev in events:
            if ev.event_name in ("ItemCompleted", "ItemSpike") and "wpa_pp" not in ev.payload:
                try:
                    info = self.models.item_spike_info(
                        str(ev.payload.get("champion") or ""),
                        str(ev.payload.get("role") or "mid"),
                        int(ev.payload.get("item_id") or 0),
                    )
                    if info:
                        ev.payload.update(info)
                except Exception:
                    pass
            if ev.event_name in ("ItemCompleted", "ItemSpike") and "wpa_pp" in ev.payload and "impact_label" not in ev.payload:
                try:
                    val = float(ev.payload["wpa_pp"])
                    ev.payload["impact_label"] = f"{val:+.1f}% Win Prob"
                except Exception:
                    pass

        self._populate_selected_champion_stats_sync(frame)

    @staticmethod
    def _match_player_by_name(players: List[Any], candidate: Optional[str]) -> Optional[Any]:
        if not candidate or not players:
            return None
        needle = str(candidate).strip().lower()
        if not needle:
            return None
        needle_base = needle.split("#", 1)[0].strip()
        # Pass 1: exact match on display_name, riot_id, riot_id base, champion, or champion_key
        for p in players:
            disp = str(getattr(p, "display_name", "") or "").strip().lower()
            rid = str(getattr(p, "riot_id", "") or "").strip().lower()
            rid_base = rid.split("#", 1)[0].strip()
            champ = str(getattr(p, "champion", "") or "").strip().lower()
            ckey = str(getattr(p, "champion_key", "") or "").strip().lower()
            if needle in (disp, rid, rid_base, champ, ckey) or (
                needle_base and needle_base in (disp, rid_base, champ, ckey)
            ):
                return p
        # Pass 2: substring fallback (e.g. featured_player='Sigginn' matches 'SigginnV2')
        for p in players:
            disp = str(getattr(p, "display_name", "") or "").strip().lower()
            rid_base = str(getattr(p, "riot_id", "") or "").split("#", 1)[0].strip().lower()
            if needle_base and (needle_base in disp or needle_base in rid_base):
                return p
        return None

    def _select_focused_player(
        self, frame: TelemetryFrame, live_selection_name: Optional[str] = None
    ) -> Optional[Any]:
        players = list(frame.players or [])
        if not players:
            return None
        cam = self._state.camera
        cam_target = cam.target_name if cam is not None else None
        cam_yielded = bool(
            cam is not None
            and (not cam.enabled or cam.mode == "manual_yield" or not cam_target)
        )

        # Build prioritized name candidates:
        # - In live mode when caster has manual control (or AutoCamera is disabled/yielded),
        #   prefer Riot /replay/render selectionName first; otherwise prefer camera.target_name.
        candidates: List[Optional[str]] = []
        if self.mode == "live" and live_selection_name and cam_yielded:
            candidates.append(live_selection_name)
            candidates.append(cam_target)
        else:
            candidates.append(cam_target)
            candidates.append(live_selection_name)

        # Also check AutoCameraDirector's last known Riot selectionName if present
        if self.camera_director is not None:
            last_sel = getattr(self.camera_director, "_last_sent_selection", None)
            if last_sel:
                candidates.append(str(last_sel))

        candidates.extend(
            [
                self.config.featured_player,
                self.config.featured_player_blue,
                self.config.featured_player_red,
            ]
        )

        for cand in candidates:
            matched = self._match_player_by_name(players, cand)
            if matched is not None:
                return matched

        for p in players:
            if not getattr(p, "is_dead", False):
                return p
        return players[0]

    def _populate_selected_champion_stats_sync(
        self, frame: TelemetryFrame, live_selection_name: Optional[str] = None
    ) -> None:
        if not frame.players:
            frame.selected_champion_stats = None
            return
        p = self._select_focused_player(frame, live_selection_name=live_selection_name)
        if p is None:
            frame.selected_champion_stats = None
            return

        eff_hp_pct = 0.0 if p.is_dead else float(p.hp_pct)
        eff_mana_pct = float(p.mana_pct)
        ckey = p.champion_key or p.champion

        combat_stats: Dict[str, Any]
        if self.models is not None and hasattr(self.models, "estimate_champion_combat_stats"):
            try:
                combat_stats = self.models.estimate_champion_combat_stats(
                    ckey,
                    p.level,
                    p.items,
                    hp_pct=eff_hp_pct,
                    mana_pct=eff_mana_pct,
                )
            except Exception:
                combat_stats = {}
        else:
            combat_stats = {}

        if not combat_stats:
            hp_max = max(1, int(round(float(p.max_hp_est or 650.0))))
            mana_max = 0 if p.resource_type == "none" else int(round(340.0 + (max(1, p.level) - 1) * 45.0))
            combat_stats = {
                "ad": int(round(62 + (max(1, p.level) - 1) * 3.2)),
                "ap": 0,
                "armor": int(round(34 + (max(1, p.level) - 1) * 4.5)),
                "mr": int(round(31 + (max(1, p.level) - 1) * 1.8)),
                "attack_speed": round(0.65 * (1.0 + (max(1, p.level) - 1) * 0.022), 2),
                "ability_haste": 0,
                "crit_pct": 0,
                "move_speed": 335,
                "hp_cur": int(round(hp_max * max(0.0, min(1.0, eff_hp_pct)))),
                "hp_max": hp_max,
                "mana_cur": int(round(mana_max * max(0.0, min(1.0, eff_mana_pct)))) if mana_max > 0 else 0,
                "mana_max": mana_max,
                "resource_type": str(p.resource_type or "mana"),
            }

        team_tag = frame.blue.tag if p.team == "blue" else frame.red.tag
        frame.selected_champion_stats = {
            "display_name": p.display_name,
            "champion": p.champion,
            "champion_key": p.champion_key or ckey,
            "team": p.team,
            "team_tag": team_tag,
            "role": p.role,
            "level": int(p.level),
            "kills": int(p.kills),
            "deaths": int(p.deaths),
            "assists": int(p.assists),
            "cs": int(p.cs),
            "is_dead": bool(p.is_dead),
            "respawn_s": round(float(p.respawn_s or 0.0), 1),
            "hp_pct": round(max(0.0, min(1.0, eff_hp_pct)), 4),
            "mana_pct": round(max(0.0, min(1.0, eff_mana_pct)), 4),
            "keystone": p.keystone,
            "items": [int(i) for i in (p.items or []) if i],
            "summs": [
                s.model_dump() if hasattr(s, "model_dump") else dict(s)
                for s in (p.summs or [])
            ],
            **combat_stats,
        }

    async def _poll_live_replay_selection_name(self, frame: TelemetryFrame) -> Optional[str]:
        """Poll Riot /replay/render selectionName in live mode via an isolated client (no Session contention)."""
        if (
            self.mode != "live"
            or self._replay_api is None
            or not frame.source_health.get("liveclient", False)
        ):
            return None
        now_w = time.monotonic()
        if (now_w - self._last_replay_sel_poll_wall) < 1.0:
            return self._last_replay_selection_name
        self._last_replay_sel_poll_wall = now_w
        if self._replay_sel_client is None:
            try:
                from broadcast.ingest.replay_api import ReplayAPIClient

                self._replay_sel_client = ReplayAPIClient(
                    base_url=self.config.spectator.replay_api_url,
                    timeout_s=0.35,
                    live_mode=True,
                )
            except Exception:
                return self._last_replay_selection_name
        try:
            cam = await asyncio.to_thread(self._replay_sel_client.get_camera_state)
            if isinstance(cam, dict):
                sel = str(cam.get("selectionName") or "").strip()
                self._last_replay_selection_name = sel or None
        except Exception:
            pass
        return self._last_replay_selection_name

    async def _populate_selected_champion_stats(self, state: BroadcastState) -> None:
        live_sel = await self._poll_live_replay_selection_name(state.frame)
        self._populate_selected_champion_stats_sync(state.frame, live_selection_name=live_sel)

    async def _advance_director_and_replay(
        self, frame: TelemetryFrame, events: List[GameEvent], dt: float
    ) -> BroadcastState:
        self._seq += 1
        ts_ms = int(time.time() * 1000)

        if self.director is not None:
            try:
                state = self.director.step(
                    frame,
                    events,
                    draft=self._draft_state,
                    replay_state=self._get_replay_state(),
                    obs_status=self._get_obs_status(),
                    sim_status=self._get_sim_status(),
                    models_loaded=(self.models is not None),
                )
                if isinstance(state, BroadcastState):
                    self._state = state
                    self._state.seq = self._seq
                    self._state.ts_ms = ts_ms
                    self._state.mode = "live" if self.mode == "live" else "sim"
                    self._state.config = self.config
                    self._state.draft = self._draft_state
                    await self._tick_replay_controller(self._state, events)
                    self._attach_runtime_statuses(self._state)
                    return self._state
            except Exception:
                logger.exception("Director step error; falling back to snapshot update")

        self._refresh_state_snapshot(frame=frame, events=events)
        await self._tick_replay_controller(self._state, events)
        self._attach_runtime_statuses(self._state)
        return self._state

    async def _tick_replay_controller(
        self, state: BroadcastState, events: List[GameEvent]
    ) -> None:
        rc = self.replay_controller
        if rc is None:
            return
        try:
            # Forward freshly emitted FightEvents (FIGHT_ENDED / SOLO_HIGHLIGHT)
            if self.director is not None and hasattr(self.director, "latest_fight_events"):
                for fev in self.director.latest_fight_events:
                    rc.on_fight_event(fev)

            replay_state = await rc.tick(
                state.frame,
                events,
                combat_intensity=state.director_metrics.combat_intensity,
                p_lull=state.director_metrics.p_lull,
            )
            if isinstance(replay_state, ReplayState):
                state.replay = replay_state
            elif isinstance(getattr(rc, "state", None), ReplayState):
                state.replay = rc.state

            # Synchronize scene slot & emit stinger SFX if replay is actively playing / just finished
            if state.replay.status == "playing" and self._last_sfx_replay_status != "playing":
                self._emit_sfx("stinger_in", label="INSTANT REPLAY")
            elif self._last_sfx_replay_status == "playing" and state.replay.status != "playing":
                self._emit_sfx("stinger_out", label="BACK TO LIVE")
            self._last_sfx_replay_status = str(state.replay.status)

            if state.replay.status == "playing" and state.slots.scene != "replay":
                state.slots.scene = "replay"
            elif state.replay.status in ("idle", "aborted") and state.slots.scene == "replay":
                state.slots.scene = "live"
        except Exception as exc:
            logger.debug("Replay controller tick warning: %s", exc)

        state.obs_status = self._get_obs_status()

    def _refresh_state_snapshot(self, frame: TelemetryFrame, events: List[GameEvent]) -> None:
        self._state.seq = self._seq
        self._state.ts_ms = int(time.time() * 1000)
        self._state.mode = "live" if self.mode == "live" else "sim"
        self._state.config = self.config
        self._state.draft = self._draft_state
        self._state.frame = frame
        self._attach_runtime_statuses(self._state)

    def _attach_runtime_statuses(self, state: BroadcastState) -> None:
        if (
            self._lower_third.active
            and self._lower_third.expires_at_wall > 0.0
            and time.time() >= self._lower_third.expires_at_wall
        ):
            self._lower_third.active = False
        state.obs_status = self._get_obs_status()
        state.sim_status = self._get_sim_status()
        state.draft_status = self._build_draft_status()
        state.lower_third = self._lower_third
        state.panic_hide_hud = self._panic_hide_hud
        state.fog_of_war = self._fog_of_war  # type: ignore[assignment]
        state.twitch_prediction = self._twitch_predictions.status()
        state.sfx_events = list(self._sfx_events)
        state.sfx_volume = self._sfx_volume
        state.sfx_muted = self._sfx_muted
        state.obs_audio_status = dict(self._obs_audio_status)
        if not self.config.features.inhibitor_timers:
            state.inhibitors = []
        if not self.config.features.killfeed:
            state.killfeed = []
        if not self.config.features.objective_spawn_banners:
            state.objective_spawn_banner = None
        self._sync_state_with_show_flow(state)
        self._update_music_state(state)
        state.health = self._build_health_dict()

    def _scan_music_folders(self, *, force: bool = False) -> Dict[str, List[str]]:
        """Scan drop-in music/<bucket>/ folders for creator-safe audio tracks."""
        now_w = time.monotonic()
        if not force and (now_w - self._last_music_scan_wall) < 10.0:
            return self._music_state.tracks
        self._last_music_scan_wall = now_w

        music_root = self.worktree_root / "music"
        scanned: Dict[str, List[str]] = {b: [] for b in MUSIC_BUCKETS}
        for bucket in MUSIC_BUCKETS:
            bdir = music_root / bucket
            if not bdir.is_dir():
                continue
            try:
                files = sorted(
                    (
                        p
                        for p in bdir.iterdir()
                        if p.is_file() and p.suffix.lower() in MUSIC_EXTENSIONS
                    ),
                    key=lambda p: p.name.lower(),
                )
                scanned[bucket] = [
                    f"/music-files/{bucket}/{quote(p.name, safe='')}" for p in files
                ]
            except Exception as exc:
                logger.debug("Music folder scan warning (%s): %s", bucket, exc)
        self._music_state.tracks = scanned
        return scanned

    def _bucket_has_audio(self, bucket: str) -> bool:
        return bool(self._music_state.tracks.get(bucket)) or bool(
            (self._music_state.fallback_urls.get(bucket) or "").strip()
        )

    def _update_music_state(self, state: BroadcastState) -> MusicState:
        """Auto-select active music bucket + Bo5 Game 5 Silver Scrapes state."""
        self._scan_music_folders(force=False)
        ms = self._music_state
        phase = (
            self.show_flow.state.phase
            if self.show_flow is not None
            else ("draft" if state.slots.scene == "draft" else "live")
        )
        is_bo5_game5 = (self.config.series_format == "BO5") and (
            int(self.config.game_number) >= 5
            or (
                int(self.config.blue_team.series_score) == 2
                and int(self.config.red_team.series_score) == 2
            )
        )

        if (
            not ms.enabled
            or phase in ("live", "postgame_montage")
            or state.replay.status == "playing"
        ):
            ms.active_bucket = "none"
            ms.silver_scrapes_active = False
        elif ms.silver_scrapes_forced or is_bo5_game5:
            ms.silver_scrapes_active = True
            if self._bucket_has_audio("silver_scrapes"):
                ms.active_bucket = "silver_scrapes"
            elif self._bucket_has_audio("break"):
                ms.active_bucket = "break"
            else:
                ms.active_bucket = "silver_scrapes"
        elif phase == "draft":
            ms.silver_scrapes_active = False
            ms.active_bucket = "draft" if self._bucket_has_audio("draft") else "break"
        elif phase in ("postgame_debrief", "postgame_breakdown", "awaiting_next_draft"):
            ms.silver_scrapes_active = False
            ms.active_bucket = "postgame" if self._bucket_has_audio("postgame") else "break"
        else:
            # pregame, loading, break
            ms.silver_scrapes_active = False
            ms.active_bucket = "break"

        state.music = ms
        return ms

    def _get_replay_state(self) -> ReplayState:
        if self.replay_controller is not None and hasattr(self.replay_controller, "state"):
            st = getattr(self.replay_controller, "state")
            if isinstance(st, ReplayState):
                return st
        return self._state.replay

    def _get_obs_status(self) -> OBSStatus:
        if self.obs_client is None:
            return OBSStatus(connected=False, mock=True)
        if hasattr(self.obs_client, "status"):
            try:
                st = self.obs_client.status()
                if isinstance(st, OBSStatus):
                    return st
                if isinstance(st, dict):
                    return OBSStatus.model_validate(st)
            except Exception:
                pass
        calls = getattr(self.obs_client, "calls", None) or getattr(self.obs_client, "call_log", None) or []
        recent = [
            f"{c.get('request', c.get('method', c))}" if isinstance(c, dict) else str(c)
            for c in list(calls)[-10:]
        ]
        return OBSStatus(
            connected=bool(getattr(self.obs_client, "connected", False)),
            mock=not self.config.obs.enabled or "Mock" in type(self.obs_client).__name__,
            current_scene=str(getattr(self.obs_client, "current_scene", self.config.obs.scene_live)),
            replay_buffer_active=bool(getattr(self.obs_client, "replay_buffer_active", False)),
            last_saved_path=getattr(self.obs_client, "last_saved_path", None),
            recent_calls=recent,
        )

    def _get_sim_status(self) -> SimStatus:
        if self.mode != "sim" or self.ingestor is None:
            return SimStatus(active=False)
        if hasattr(self.ingestor, "status"):
            try:
                st = self.ingestor.status()
                if isinstance(st, SimStatus):
                    return st
                if isinstance(st, dict):
                    return SimStatus.model_validate(st)
            except Exception:
                pass
        chapters = self._get_chapters_list()
        return SimStatus(
            active=True,
            playing=bool(getattr(self.ingestor, "playing", True)),
            speed=float(getattr(self.ingestor, "speed", self.initial_speed)),
            current_chapter=str(getattr(self.ingestor, "current_chapter", "draft")),
            chapters=chapters,
            t_game_s=float(getattr(self.ingestor, "t_game_s", self._state.frame.t_game_s)),
            total_duration_s=float(getattr(self.ingestor, "total_duration_s", 0.0)),
        )

    def _get_chapters_list(self) -> List[Dict[str, Any]]:
        if self.ingestor is not None:
            if hasattr(self.ingestor, "get_chapters"):
                try:
                    return list(self.ingestor.get_chapters())
                except Exception:
                    pass
            if hasattr(self.ingestor, "chapters"):
                raw = getattr(self.ingestor, "chapters")
                if callable(raw):
                    try:
                        raw = raw()
                    except Exception:
                        raw = []
                if isinstance(raw, list):
                    return raw
                if isinstance(raw, dict):
                    return [
                        {"id": k, **v} if isinstance(v, dict) else {"id": k, "t_game_s": v}
                        for k, v in raw.items()
                    ]
        return []

    def _build_health_dict(self) -> Dict[str, Any]:
        uptime_s = round(time.monotonic() - self._started_at, 1) if self._started_at else 0.0
        ing_health: Dict[str, Any] = {"mode": self.mode, "active": self.ingestor is not None}
        if self.ingestor is not None and hasattr(self.ingestor, "health"):
            try:
                h = self.ingestor.health()
                if isinstance(h, dict):
                    ing_health.update(h)
            except Exception:
                pass
        return {
            "status": "ok",
            "mode": self.mode,
            "uptime_s": uptime_s,
            "port": self.bound_port,
            "seq": self._seq,
            "ws": self.ws_hub.client_summary(),
            "ingest": ing_health,
            "director": {"active": self.director is not None},
            "camera": self._state.camera.model_dump(),
            "show_flow": (
                self.show_flow.state.model_dump() if self.show_flow is not None else {"active": False}
            ),
            "comms": (
                self.comms_recorder.status_dict()
                if self.comms_recorder is not None
                else {"active": False}
            ),
            "obs": self._get_obs_status().model_dump(),
            "drafter": self._build_draft_status(),
            "models": self.models.health() if self.models is not None else {"available": False},
        }

    # ------------------------------------------------------------------ Command Dispatcher
    async def execute_command(self, raw_cmd: Dict[str, Any]) -> Dict[str, Any]:
        """Validate and execute a CasterCommand from POST /api/command or WebSocket."""
        cmd = CasterCommand.model_validate(raw_cmd)
        action = cmd.action
        payload = cmd.payload or {}
        result: Dict[str, Any] = {"ok": True, "action": action}

        if action == "veto_replay":
            if self.replay_controller is not None:
                await self.replay_controller.veto(
                    reason=str(payload.get("reason") or "Caster veto (F9)")
                )
                self._state.replay = self.replay_controller.state
            else:
                self._state.replay.status = "aborted"
                self._state.replay.abort_reason = "Caster veto (F9)"
            if self._state.slots.scene == "replay":
                self._state.slots.scene = "live"
            result["replay_status"] = self._state.replay.status

        elif action == "force_replay":
            if self.replay_controller is not None:
                await self.replay_controller.force_now(t_game_s=self._state.frame.t_game_s)
                self._state.replay = self.replay_controller.state
            else:
                self._state.replay.status = "playing"
            self._state.slots.scene = "replay"
            if self.director is not None:
                self._state.slots.stinger_seq = self.director.scheduler.slots.stinger_seq
                self._state.slots.stinger_label = self.director.scheduler.slots.stinger_label
            result["replay_status"] = self._state.replay.status

        elif action == "force_slot":
            slot_name = str(payload.get("slot") or "bottom_dock")
            kind = payload.get("kind")
            if self.director is not None:
                dir_res = self.director.handle_command(cmd)
                result.update(dir_res)
            # Reflect immediately in current BroadcastState snapshot
            if slot_name == "scene" and kind in ("draft", "live", "replay"):
                self._state.slots.scene = kind  # type: ignore[assignment]
            elif slot_name == "bottom_dock" and kind:
                self._state.slots.bottom_dock.kind = str(kind)
                self._state.slots.bottom_dock.manual_override = True
                self._state.slots.bottom_dock.reason = "Manual caster override"
                if isinstance(payload.get("data"), dict):
                    self._state.slots.bottom_dock.data = payload["data"]
            elif slot_name == "top_right_card":
                if not kind:
                    self._state.slots.top_right_card = None
                else:
                    from broadcast.schema import SlotPayload

                    self._state.slots.top_right_card = SlotPayload(
                        kind=str(kind),
                        priority=95,
                        reason="Manual caster override",
                        shown_at_s=self._state.frame.t_game_s,
                        manual_override=True,
                        data=payload.get("data") if isinstance(payload.get("data"), dict) else {},
                    )
            self._state.director_metrics.manual_override = f"{slot_name}:{kind}"
            result["slot"] = slot_name
            result["kind"] = kind

        elif action == "clear_override":
            slot_name = payload.get("slot")
            if self.director is not None:
                self.director.handle_command(cmd)
            self._state.slots.bottom_dock.manual_override = False
            if self._state.slots.top_right_card is not None:
                self._state.slots.top_right_card.manual_override = False
            self._state.director_metrics.manual_override = None
            result["cleared"] = slot_name or "all"

        elif action == "set_draft_skin":
            skin = str(payload.get("skin") or "").lower()
            if skin not in ("frame", "bottom"):
                skin = "bottom" if self._draft_state.skin == "frame" else "frame"
            self._draft_state.skin = skin  # type: ignore[assignment]
            self._state.draft.skin = skin  # type: ignore[assignment]
            if self.director is not None:
                self.director.handle_command(
                    CasterCommand(action="set_draft_skin", payload={"skin": skin})
                )
            result["skin"] = skin

        elif action == "trigger_stinger":
            label = str(payload.get("label") or self.config.league_name or "SHARK GAMING-LIGAEN")
            if not self.config.features.stinger_transitions:
                result["ignored"] = True
                result["reason"] = "stinger_transitions_disabled"
                result["stinger_seq"] = self._state.slots.stinger_seq
            else:
                if self.director is not None:
                    dir_res = self.director.handle_command(
                        CasterCommand(action="trigger_stinger", payload={"label": label})
                    )
                    self._state.slots.stinger_seq = int(dir_res.get("stinger_seq", self._state.slots.stinger_seq + 1))
                else:
                    self._state.slots.stinger_seq += 1
                self._state.slots.stinger_label = label
                self._emit_sfx("stinger_in", label=label)
                result["stinger_seq"] = self._state.slots.stinger_seq

        elif action == "sim_control":
            result.update(await self._handle_sim_control(payload))

        elif action == "draft_action":
            if self.ingestor is not None and hasattr(self.ingestor, "apply_draft_action"):
                try:
                    updated_draft = self.ingestor.apply_draft_action(payload)
                    if isinstance(updated_draft, DraftState):
                        skin = self._draft_state.skin
                        self._draft_state = updated_draft
                        self._draft_state.skin = skin
                        self._enrich_draft_state()
                        self._state.draft = self._draft_state
                        result["draft"] = self._draft_state.model_dump()
                except Exception:
                    result.update(self._handle_draft_action(payload))
            else:
                result.update(self._handle_draft_action(payload))
            self._check_draft_sfx_triggers(self._draft_state)

            # If draft just completed via Companion and loading_screen is ON, auto-enter Loading phase
            if (
                self._draft_state.phase == "COMPLETE"
                and self.show_flow is not None
                and self.show_flow.state.phase == "draft"
                and self.config.features.loading_screen
                and self._loading_entered_for_game != self.config.game_number
            ):
                await self._enter_loading_flow(delay_source="configured")
                result["show_flow"] = self.show_flow.state.model_dump()
                result["loading"] = self._loading_state.model_dump()

        elif action == "update_config":
            patch = payload.get("config") if isinstance(payload.get("config"), dict) else payload
            self.config = merge_match_config(self.config, patch)
            self.enable_cv = bool(self.config.spectator.enable_screen_cv)
            self._state.config = self.config
            if self.director is not None:
                self.director.config = self.config
                self.director.detector.featured_player = self.config.featured_player.lower().strip()
                self.director.impact_tracker.preferred_mode = self.config.spectator.damage_mode
            if self.ingestor is not None and hasattr(self.ingestor, "update_config"):
                try:
                    self.ingestor.update_config(self.config)
                except Exception:
                    pass
            if self._external_draft_wf is not None and hasattr(self._external_draft_wf, "update_config"):
                try:
                    self._external_draft_wf.update_config(self.config)
                except Exception:
                    pass
            self._loading_state.spectator_delay_s = int(self.config.postgame_timing.spectator_delay_s)
            self._draft_state.first_pick_side = self.config.first_pick_side
            if "fearless_burned" in patch:
                self._draft_state.fearless_burned = list(self.config.fearless_burned)
            self._refresh_pregame_models()
            if self.show_flow is not None:
                self.show_flow.config = self.config
            if self.comms_recorder is not None:
                self.comms_recorder.configure(
                    mode="sim" if self.mode == "sim" else self.config.comms.mode,
                    recordings_dir=(
                        None if self.mode == "sim" else self.config.comms.recordings_dir
                    ),
                    funny_threshold_db=self.config.comms.funny_threshold_db,
                )
            await self._apply_features_live(self.config.features)
            self._twitch_predictions.configure(enabled=self.config.twitch_predictions_enabled)
            if "caster_setup" in patch or "features" in patch:
                await self._auto_align_obs_cameras(force=True)
            if payload.get("persist"):
                try:
                    self._persist_match_config()
                    result["persisted"] = True
                except Exception as exc:
                    result["persist_error"] = str(exc)
            result["config"] = self.config.model_dump()

        elif action == "set_features":
            raw_patch = payload.get("features") if isinstance(payload.get("features"), dict) else {
                k: v for k, v in payload.items() if k in FeatureToggles.model_fields
            }
            merged = self.config.features.model_dump()
            for k, v in raw_patch.items():
                if k in FeatureToggles.model_fields:
                    merged[k] = bool(v)
            new_features = FeatureToggles.model_validate(merged)
            await self._apply_features_live(new_features)
            if "caster_cameras" in raw_patch:
                await self._auto_align_obs_cameras(force=True)
            if payload.get("persist", True):
                try:
                    self._persist_match_config()
                    result["persisted"] = True
                except Exception as exc:
                    result["persist_error"] = str(exc)
            result["features"] = self.config.features.model_dump()

        elif action == "reset_features":
            new_features = FeatureToggles()
            await self._apply_features_live(new_features)
            await self._auto_align_obs_cameras(force=True)
            if payload.get("persist", True):
                try:
                    self._persist_match_config()
                    result["persisted"] = True
                except Exception as exc:
                    result["persist_error"] = str(exc)
            result["features"] = self.config.features.model_dump()

        elif action == "set_show_phase":
            phase = str(payload.get("phase") or "live")
            valid_phases = (
                "pregame",
                "draft",
                "loading",
                "live",
                "postgame_debrief",
                "postgame_montage",
                "postgame_breakdown",
                "awaiting_next_draft",
                "break",
            )
            if phase not in valid_phases:
                return {"ok": False, "error": f"Unknown show phase: {phase}"}
            self._manual_phase_lock = phase if phase in ("pregame", "draft", "loading", "break") else None
            if phase == "loading":
                if self.mode == "sim" and self.ingestor is not None and hasattr(self.ingestor, "pause"):
                    try:
                        self.ingestor.pause()
                    except Exception:
                        pass
                loading_st = await self._enter_loading_flow(
                    delay_source=str(payload.get("delay_source") or "configured"),
                    force=True,
                )
                result["loading"] = loading_st.model_dump()
                if self.show_flow is not None:
                    result["show_flow"] = self.show_flow.state.model_dump()
            else:
                if phase == "break" and self.mode == "sim" and self.ingestor is not None and hasattr(self.ingestor, "pause"):
                    try:
                        self.ingestor.pause()
                    except Exception:
                        pass
                if phase in ("postgame_debrief", "postgame_montage", "postgame_breakdown", "awaiting_next_draft"):
                    if self.show_flow is not None and self.show_flow.postgame is None:
                        await self._trigger_game_end(winner_side=payload.get("winner_side"))
                        if self._montage_task is not None and phase == "postgame_montage":
                            try:
                                await asyncio.wait_for(asyncio.shield(self._montage_task), timeout=5.0)
                            except Exception:
                                pass
                if self.show_flow is not None:
                    if phase == "break" and payload.get("duration_s") is not None and hasattr(self.show_flow, "enter_break"):
                        self.show_flow.enter_break(duration_s=float(payload["duration_s"]))
                    else:
                        self.show_flow.set_phase(phase)  # type: ignore[arg-type]
                    actual_phase = self.show_flow.state.phase
                    if actual_phase == "live" and self.mode == "sim" and self.ingestor is not None and hasattr(self.ingestor, "play"):
                        self.ingestor.play()
                    if phase == "live":
                        self._release_live_cut_gate_sync()
                    await self._sync_obs_scene_for_phase(actual_phase)
                    result["show_flow"] = self.show_flow.state.model_dump()

        elif action == "adjust_timer":
            if self.show_flow is None:
                return {"ok": False, "error": "ShowFlowController unavailable"}
            op = str(payload.get("op") or "").lower()
            pause_arg = payload.get("pause")
            resume_arg = payload.get("resume")
            skip_arg = bool(payload.get("skip", False))
            if op == "pause":
                pause_arg = True
            elif op == "resume":
                resume_arg = True
            elif op in ("toggle", "toggle_pause"):
                if self.show_flow.state.timer_paused:
                    resume_arg = True
                else:
                    pause_arg = True
            elif op == "skip":
                skip_arg = True

            if payload.get("spectator_delay_s") is not None:
                new_delay = max(0, min(600, int(payload["spectator_delay_s"])))
                self.config.postgame_timing.spectator_delay_s = new_delay
                self._loading_state.spectator_delay_s = new_delay

            # Wait briefly for montage WAVs if skipping straight from debrief -> montage
            if skip_arg and self.show_flow.state.phase == "postgame_debrief" and self._montage_task is not None:
                if not self._montage_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(self._montage_task), timeout=5.0)
                    except Exception:
                        pass

            adj_kwargs: Dict[str, Any] = {
                "delta_s": payload.get("delta_s"),
                "set_s": payload.get("set_s"),
                "pause": pause_arg,
                "resume": resume_arg,
                "skip": skip_arg,
                "debrief_duration_s": payload.get("debrief_duration_s"),
                "breakdown_duration_s": payload.get("breakdown_duration_s"),
                "breakdown_slide_duration_s": payload.get("breakdown_slide_duration_s"),
            }
            adj_sig = inspect.signature(self.show_flow.adjust_timer)
            if "spectator_delay_s" in adj_sig.parameters and payload.get("spectator_delay_s") is not None:
                adj_kwargs["spectator_delay_s"] = self.config.postgame_timing.spectator_delay_s
            if "break_duration_s" in adj_sig.parameters and payload.get("break_duration_s") is not None:
                adj_kwargs["break_duration_s"] = int(payload["break_duration_s"])

            new_phase = self.show_flow.adjust_timer(**adj_kwargs)
            if new_phase is not None:
                if new_phase == "live":
                    self._manual_phase_lock = None
                    if self.mode == "sim" and self.ingestor is not None and hasattr(self.ingestor, "play"):
                        self.ingestor.play()
                await self._sync_obs_scene_for_phase(new_phase)
            if self.show_flow.state.phase == "loading":
                self._loading_state.delay_remaining_s = round(float(self.show_flow.state.phase_remaining_s), 1)
            result["show_flow"] = self.show_flow.state.model_dump()
            result["postgame_timing"] = self.config.postgame_timing.model_dump()
            result["loading"] = self._loading_state.model_dump()

        elif action == "set_breakdown_slide":
            if self.show_flow is None:
                return {"ok": False, "error": "ShowFlowController unavailable"}
            slide_arg = payload.get("slide")
            if slide_arg is None:
                slide_arg = payload.get("kind") if payload.get("kind") is not None else payload.get("index", 0)
            kind = self.show_flow.set_breakdown_slide(slide_arg)
            if self.show_flow.state.phase != "postgame_breakdown":
                if self.show_flow.postgame is None:
                    await self._trigger_game_end()
                self.show_flow.set_phase("postgame_breakdown")
                self.show_flow.set_breakdown_slide(slide_arg)
            result["slide_kind"] = kind
            result["show_flow"] = self.show_flow.state.model_dump()

        elif action == "set_caster_cams":
            if self.show_flow is not None:
                updated = self.show_flow.set_caster_cams(
                    camera_count=payload.get("camera_count"),
                    vdo_ninja_room=payload.get("vdo_ninja_room"),
                    casters=payload.get("casters"),
                    show_cams_in_draft=payload.get("show_cams_in_draft"),
                    show_cams_in_breakdown=payload.get("show_cams_in_breakdown"),
                    caster1_obs_source=payload.get("caster1_obs_source"),
                    caster2_obs_source=payload.get("caster2_obs_source"),
                )
                self.config = self.show_flow.config
            else:
                self.config = merge_match_config(self.config, {"caster_setup": payload})
                updated = self.config.caster_setup.model_dump()
            self._state.config = self.config
            result["obs_alignment"] = await self._auto_align_obs_cameras(force=True)
            result["caster_setup"] = self.config.caster_setup.model_dump()
            result["vdo_links"] = self._build_vdo_links_payload()

        elif action == "auto_align_obs_cameras":
            cs = self.config.caster_setup
            if payload.get("caster1_obs_source") is not None:
                cs.caster1_obs_source = str(payload["caster1_obs_source"]).strip()
            if payload.get("caster2_obs_source") is not None:
                cs.caster2_obs_source = str(payload["caster2_obs_source"]).strip() or "VDO_CoCaster_Cam"
            if payload.get("camera_count") is not None:
                cs.camera_count = max(0, min(2, int(payload["camera_count"])))
            self._state.config = self.config
            result["obs_alignment"] = await self._auto_align_obs_cameras(force=True)
            result["caster_setup"] = cs.model_dump()

        elif action == "start_replay_buffer":
            if self.obs_client is not None and hasattr(self.obs_client, "start_replay_buffer"):
                try:
                    await self.obs_client.start_replay_buffer()
                    result["started"] = True
                except Exception as exc:
                    result["ok"] = False
                    result["error"] = str(exc)
            else:
                result["ok"] = False
                result["error"] = "OBS client unavailable"
            result["obs_status"] = self._get_obs_status().model_dump()

        elif action == "set_pregame_spotlight":
            raw_sp = str(payload.get("team") or payload.get("mode") or payload.get("spotlight") or "desk").lower().strip()
            if raw_sp in ("off", "none", "clear", "cameras"):
                raw_sp = "desk"
            if raw_sp not in ("desk", "blue", "red"):
                raw_sp = "desk"
            if self.show_flow is not None:
                self.show_flow.state.pregame_spotlight = raw_sp  # type: ignore[assignment]
            self._state.show_flow.pregame_spotlight = raw_sp  # type: ignore[assignment]
            result["obs_alignment"] = await self._auto_align_obs_cameras(force=True)
            result["pregame_spotlight"] = raw_sp

        elif action == "set_draft_source":
            raw_mode = str(payload.get("mode") or "auto").lower().strip()
            if raw_mode not in ("auto", "drafter_lol", "in_game_lcu", "manual"):
                raw_mode = "auto"
            url = payload.get("drafter_lol_url")
            if url is None and "url" in payload:
                url = payload.get("url")
            if self.show_flow is not None:
                ds = self.show_flow.set_draft_source(raw_mode, drafter_lol_url=url)  # type: ignore[arg-type]
                self.config = self.show_flow.config
            else:
                self.config.draft_source.mode = raw_mode  # type: ignore[assignment]
                if url is not None:
                    self.config.draft_source.drafter_lol_url = str(url).strip()
                ds = self.config.draft_source.model_dump()

            draft_wf = self._get_draft_waterfall(create=bool(url and str(url).strip()))
            if draft_wf is not None and hasattr(draft_wf, "set_source_mode"):
                try:
                    draft_wf.set_source_mode(raw_mode, drafter_lol_url=url)
                except Exception as exc:
                    logger.debug("DraftWaterfall set_source_mode warning: %s", exc)

            # Immediately poll drafter.lol when a real room URL is pasted so /draft hydrates right away
            if url and str(url).strip() and raw_mode in ("auto", "drafter_lol") and payload.get("poll_now", True):
                ext_draft = await self._poll_external_drafter_once()
                if ext_draft is not None:
                    await self._maybe_apply_drafter_side_swap()
                    skin = self._draft_state.skin
                    self._draft_state = ext_draft
                    self._draft_state.skin = skin
                    self._enrich_draft_state()
                    self._state.draft = self._draft_state
                    result["drafter_synced"] = True
                    result["draft_phase"] = self._draft_state.phase
                else:
                    result["drafter_synced"] = False

            self._state.config = self.config
            result["draft_source"] = ds
            result["draft_status"] = self._build_draft_status()

        elif action == "trigger_game_end":
            summary = await self._trigger_game_end(winner_side=payload.get("winner_side"))
            if payload.get("wait_montage") and self._montage_task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(self._montage_task), timeout=10.0)
                except Exception:
                    pass
            result["postgame"] = summary.model_dump() if summary is not None else None
            if self.show_flow is not None:
                result["show_flow"] = self.show_flow.state.model_dump()

        elif action == "start_next_draft":
            info = await self._start_next_draft_flow()
            result.update(info)
            if self.show_flow is not None:
                result["show_flow"] = self.show_flow.state.model_dump()

        elif action == "mark_funny_moment":
            if not self.config.features.funny_moments:
                result["ignored"] = True
                result["reason"] = "funny_moments_disabled"
            else:
                t_s = float(payload.get("t_game_s") if payload.get("t_game_s") is not None else self._state.frame.t_game_s)
                label = str(payload.get("label") or payload.get("title") or "Funny Comms Moment (F8)")
                speakers = payload.get("speakers")
                if self.comms_recorder is not None and self.config.features.discord_comms:
                    self.comms_recorder.mark_funny_moment(t_s, label=label, speakers=speakers)
                moment = None
                if self.show_flow is not None:
                    moment = self.show_flow.mark_funny_moment(
                        t_game_s=t_s,
                        label=label,
                        speakers=speakers if isinstance(speakers, list) else None,
                        transcript=str(payload.get("transcript") or ""),
                    )
                result["moment"] = moment.model_dump() if moment is not None else {"t_game_s": t_s, "label": label}

        elif action == "comms_control":
            if self.comms_recorder is None:
                return {"ok": False, "error": "DiscordCommsRecorder unavailable"}
            op = str(payload.get("op") or "status").lower()
            if op == "start":
                if not self.config.features.discord_comms:
                    result["ignored"] = True
                    result["reason"] = "discord_comms_disabled"
                else:
                    mid = str(payload.get("match_id") or self._current_match_id or self._compute_match_id())
                    self.comms_recorder.start_match_recording(mid)
                    if self.show_flow is not None:
                        self.show_flow.update_comms_telemetry(recording_active=True)
            elif op == "stop":
                self.comms_recorder.stop_recording()
                if self.show_flow is not None:
                    self.show_flow.update_comms_telemetry(recording_active=False, level_db=-60.0)
            elif op == "set_mode":
                cmode = str(payload.get("mode") or "obs_track").lower()
                if cmode in ("obs_track", "wav_folder", "discord_bot", "sim"):
                    self.config.comms.mode = cmode  # type: ignore[assignment]
                    self.comms_recorder.configure(
                        mode=cmode,  # type: ignore[arg-type]
                        recordings_dir=payload.get("recordings_dir"),
                        funny_threshold_db=payload.get("funny_threshold_db"),
                    )
            elif op == "scan":
                peaks = await asyncio.to_thread(self.comms_recorder.scan_for_excitement_peaks)
                result["peaks_found"] = len(peaks)
            result["comms"] = self.comms_recorder.status_dict()

        elif action in ("camera_control", "camera_mode", "camera_riot_directed"):
            if self.camera_director is None:
                return {"ok": False, "error": "AutoCameraDirector unavailable"}
            if action == "camera_riot_directed":
                if payload.get("enabled") is False or (
                    payload.get("toggle")
                    and (
                        self._camera_riot_directed
                        or getattr(self.camera_director, "mode", None) == "riot_directed"
                    )
                ):
                    self._apply_camera_mode("free_centroid")
                else:
                    self._apply_camera_mode("riot_directed")
            elif action == "camera_mode":
                mode_val = str(payload.get("mode") or "").strip().lower()
                if mode_val not in ("champion_lock", "free_centroid", "riot_directed"):
                    return {"ok": False, "error": f"Invalid camera mode: {mode_val}"}
                self._apply_camera_mode(mode_val)
            else:
                if "enabled" in payload and payload["enabled"] is not None:
                    en = bool(payload["enabled"])
                    self.config.features.auto_camera = en
                    self._state.config = self.config
                    if en and (
                        self._camera_riot_directed
                        or getattr(self.camera_director, "mode", None) == "riot_directed"
                    ):
                        self._camera_riot_directed = False
                        self.camera_director.set_mode("free_centroid")
                    self.camera_director.set_enabled(en)
                    if payload.get("persist"):
                        try:
                            self._persist_match_config()
                            result["persisted"] = True
                        except Exception as exc:
                            result["persist_error"] = str(exc)
                if "mode" in payload and payload["mode"] is not None:
                    mode_val = str(payload["mode"]).strip().lower()
                    if mode_val not in ("champion_lock", "free_centroid", "riot_directed"):
                        return {"ok": False, "error": f"Invalid camera mode: {mode_val}"}
                    self._apply_camera_mode(mode_val)
                if payload.get("focus_player"):
                    self._camera_riot_directed = False
                    self.camera_director.force_focus(
                        str(payload["focus_player"]),
                        self._state.frame,
                    )
                if payload.get("yield_now"):
                    self.camera_director.trigger_manual_yield(
                        self._state.frame.t_game_s,
                        duration_s=payload.get("yield_s"),
                    )
            self._state.camera = self._snapshot_camera_state(self._state.frame.t_game_s)
            result["camera"] = self._state.camera.model_dump()
            result["features"] = self.config.features.model_dump()

        elif action == "music_control":
            ms = self._music_state
            if "enabled" in payload and payload["enabled"] is not None:
                ms.enabled = bool(payload["enabled"])
            if "muted" in payload and payload["muted"] is not None:
                ms.muted = bool(payload["muted"])
            if "volume" in payload and payload["volume"] is not None:
                try:
                    ms.volume = round(max(0.0, min(1.0, float(payload["volume"]))), 3)
                except (TypeError, ValueError):
                    pass
            if payload.get("skip"):
                ms.skip_seq += 1
            if "force_silver_scrapes" in payload and payload["force_silver_scrapes"] is not None:
                raw_ss = payload["force_silver_scrapes"]
                if isinstance(raw_ss, str) and raw_ss.strip().lower() == "toggle":
                    ms.silver_scrapes_forced = not ms.silver_scrapes_forced
                else:
                    ms.silver_scrapes_forced = bool(raw_ss)
            if isinstance(payload.get("fallback_urls"), dict):
                fb = payload["fallback_urls"]
                if "bucket" in fb and "url" in fb:
                    bk = str(fb["bucket"]).strip().lower()
                    if bk in MUSIC_BUCKETS:
                        ms.fallback_urls[bk] = str(fb["url"] or "").strip()
                else:
                    for bk, val in fb.items():
                        bk_norm = str(bk).strip().lower()
                        if bk_norm in MUSIC_BUCKETS:
                            ms.fallback_urls[bk_norm] = str(val or "").strip()
            elif payload.get("bucket") and "url" in payload:
                bk_norm = str(payload["bucket"]).strip().lower()
                if bk_norm in MUSIC_BUCKETS:
                    ms.fallback_urls[bk_norm] = str(payload["url"] or "").strip()
            if payload.get("rescan"):
                self._scan_music_folders(force=True)
            if "report_track" in payload and payload["report_track"] is not None:
                ms.current_track = str(payload["report_track"]).strip()[:160]
            self._update_music_state(self._state)
            result["music"] = self._music_state.model_dump()

        elif action == "load_team_preset":
            from broadcast.config.match_config import apply_team_preset

            side = str(payload.get("side") or "").strip().lower()
            tag = str(payload.get("tag") or "").strip()
            self.config = apply_team_preset(self.config, side, tag)
            self._state.config = self.config
            team_obj = self.config.blue_team if side == "blue" else self.config.red_team

            # Sync team metadata onto live director, show_flow, ingestor, draft slots & active frame
            if self.director is not None:
                self.director.config = self.config
            if self.show_flow is not None:
                self.show_flow.config = self.config
            if self.ingestor is not None and hasattr(self.ingestor, "update_config"):
                try:
                    self.ingestor.update_config(self.config)
                except Exception:
                    pass

            picks_list = self._draft_state.picks_blue if side == "blue" else self._draft_state.picks_red
            for i, pick in enumerate(picks_list):
                if i < len(team_obj.roster) and team_obj.roster[i]:
                    pick.player_name = team_obj.roster[i]

            frame_team = self._state.frame.blue if side == "blue" else self._state.frame.red
            frame_team.tag = team_obj.tag
            frame_team.name = team_obj.name
            frame_team.logo_url = team_obj.logo_url

            self._refresh_pregame_models()
            self._enrich_draft_state()
            self._state.draft = self._draft_state
            self._state.loading = self._refresh_loading_state()
            self._current_match_id = self._compute_match_id()

            if payload.get("persist"):
                try:
                    self._persist_match_config()
                    result["persisted"] = True
                except Exception as exc:
                    result["persist_error"] = str(exc)

            result["side"] = side
            result["tag"] = team_obj.tag
            result["team"] = team_obj.model_dump()
            result["config"] = self.config.model_dump()
            result["xelo_preview"] = self._xelo_preview

        elif action == "sub_player":
            from broadcast.config.match_config import sub_in_player

            side = str(payload.get("side") or "").strip().lower()
            role_idx = int(payload.get("role_idx", 0))
            player_name = str(payload.get("player_name") or "").strip()
            self.config = sub_in_player(self.config, side, role_idx, player_name)
            self._state.config = self.config
            team_obj = self.config.blue_team if side == "blue" else self.config.red_team

            if self.director is not None:
                self.director.config = self.config
            if self.show_flow is not None:
                self.show_flow.config = self.config
            if self.ingestor is not None and hasattr(self.ingestor, "update_config"):
                try:
                    self.ingestor.update_config(self.config)
                except Exception:
                    pass

            picks_list = self._draft_state.picks_blue if side == "blue" else self._draft_state.picks_red
            if 0 <= role_idx < len(picks_list) and role_idx < len(team_obj.roster):
                picks_list[role_idx].player_name = team_obj.roster[role_idx]

            self._refresh_pregame_models()
            self._enrich_draft_state()
            self._state.draft = self._draft_state
            self._state.loading = self._refresh_loading_state()

            if payload.get("persist", True):
                try:
                    self._persist_match_config()
                    result["persisted"] = True
                except Exception as exc:
                    result["persist_error"] = str(exc)

            result["side"] = side
            result["role_idx"] = role_idx
            result["player_name"] = team_obj.roster[role_idx] if role_idx < len(team_obj.roster) else player_name
            result["team"] = team_obj.model_dump()
            result["config"] = self.config.model_dump()

        elif action == "reset_roster":
            from broadcast.config.match_config import reset_team_roster

            side = str(payload.get("side") or "").strip().lower()
            self.config = reset_team_roster(self.config, side)
            self._state.config = self.config
            team_obj = self.config.blue_team if side == "blue" else self.config.red_team

            if self.director is not None:
                self.director.config = self.config
            if self.show_flow is not None:
                self.show_flow.config = self.config
            if self.ingestor is not None and hasattr(self.ingestor, "update_config"):
                try:
                    self.ingestor.update_config(self.config)
                except Exception:
                    pass

            picks_list = self._draft_state.picks_blue if side == "blue" else self._draft_state.picks_red
            for i, pick in enumerate(picks_list):
                if i < len(team_obj.roster) and team_obj.roster[i]:
                    pick.player_name = team_obj.roster[i]

            self._refresh_pregame_models()
            self._enrich_draft_state()
            self._state.draft = self._draft_state
            self._state.loading = self._refresh_loading_state()

            if payload.get("persist", True):
                try:
                    self._persist_match_config()
                    result["persisted"] = True
                except Exception as exc:
                    result["persist_error"] = str(exc)

            result["side"] = side
            result["team"] = team_obj.model_dump()
            result["config"] = self.config.model_dump()

        elif action == "swap_sides":
            from broadcast.config.match_config import SIDE_COLORS, update_match_config

            old_blue = self.config.blue_team.model_dump()
            old_red = self.config.red_team.model_dump()
            old_blue["color"] = SIDE_COLORS["red"]
            old_red["color"] = SIDE_COLORS["blue"]
            self.config = update_match_config(
                self.config,
                {
                    "blue_team": old_red,
                    "red_team": old_blue,
                    "featured_player_blue": self.config.featured_player_red,
                    "featured_player_red": self.config.featured_player_blue,
                },
            )
            self._state.config = self.config

            if self.director is not None:
                self.director.config = self.config
            if self.show_flow is not None:
                self.show_flow.config = self.config
            if self.ingestor is not None and hasattr(self.ingestor, "update_config"):
                try:
                    self.ingestor.update_config(self.config)
                except Exception:
                    pass

            for i, pick in enumerate(self._draft_state.picks_blue):
                if i < len(self.config.blue_team.roster) and self.config.blue_team.roster[i]:
                    pick.player_name = self.config.blue_team.roster[i]
            for i, pick in enumerate(self._draft_state.picks_red):
                if i < len(self.config.red_team.roster) and self.config.red_team.roster[i]:
                    pick.player_name = self.config.red_team.roster[i]

            self._state.frame.blue.tag = self.config.blue_team.tag
            self._state.frame.blue.name = self.config.blue_team.name
            self._state.frame.blue.logo_url = self.config.blue_team.logo_url
            self._state.frame.red.tag = self.config.red_team.tag
            self._state.frame.red.name = self.config.red_team.name
            self._state.frame.red.logo_url = self.config.red_team.logo_url

            self._refresh_pregame_models()
            self._enrich_draft_state()
            self._state.draft = self._draft_state
            self._state.loading = self._refresh_loading_state()
            self._current_match_id = self._compute_match_id()

            if payload.get("persist", True):
                try:
                    self._persist_match_config()
                    result["persisted"] = True
                except Exception as exc:
                    result["persist_error"] = str(exc)

            result["config"] = self.config.model_dump()
            result["xelo_preview"] = self._xelo_preview

        elif action == "trigger_lower_third":
            title = str(payload.get("title") or "").strip()
            subtitle = str(payload.get("subtitle") or "").strip()
            if not title and payload.get("caster_index") is not None:
                try:
                    cidx = int(payload["caster_index"])
                    casters = self.config.caster_setup.casters
                    if 0 <= cidx < len(casters):
                        c = casters[cidx]
                        title = c.name
                        subtitle = f"{c.role} · {c.handle}".strip(" ·")
                except (TypeError, ValueError):
                    pass
            if not title:
                title = self.config.league_name
            accent = str(payload.get("accent") or "gold").strip().lower()
            if accent not in ("gold", "blue", "red"):
                accent = "gold"
            dur_s = max(1.0, min(60.0, float(payload.get("duration_s") or 8.0)))
            self._lower_third = LowerThirdState(
                active=True,
                title=title,
                subtitle=subtitle,
                accent=accent,  # type: ignore[arg-type]
                expires_at_wall=round(time.time() + dur_s, 3),
            )
            self._emit_sfx("lower_third_in", label=title)
            result["lower_third"] = self._lower_third.model_dump()

        elif action == "clear_lower_third":
            self._lower_third = LowerThirdState(active=False)
            result["lower_third"] = self._lower_third.model_dump()

        elif action == "set_panic_hide_hud":
            if payload.get("toggle"):
                self._panic_hide_hud = not self._panic_hide_hud
            elif "hidden" in payload and payload["hidden"] is not None:
                self._panic_hide_hud = bool(payload["hidden"])
            else:
                self._panic_hide_hud = not self._panic_hide_hud
            if self._replay_api is not None and hasattr(self._replay_api, "set_clean_feed"):
                try:
                    await asyncio.to_thread(self._replay_api.set_clean_feed, self._panic_hide_hud)
                except Exception as exc:
                    logger.debug("ReplayAPI set_clean_feed warning: %s", exc)
            result["panic_hide_hud"] = self._panic_hide_hud

        elif action == "set_fog_of_war":
            mode_val = str(payload.get("mode") or "all").strip().lower()
            if mode_val not in ("all", "blue", "red"):
                return {"ok": False, "error": f"Invalid fog_of_war mode: {mode_val}"}
            self._fog_of_war = mode_val
            if self._replay_api is not None and hasattr(self._replay_api, "set_fog_of_war"):
                try:
                    await asyncio.to_thread(self._replay_api.set_fog_of_war, mode_val)
                except Exception as exc:
                    logger.debug("ReplayAPI set_fog_of_war warning: %s", exc)
            result["fog_of_war"] = self._fog_of_war

        elif action == "update_sponsors":
            raw_sponsors = payload.get("sponsors")
            if isinstance(raw_sponsors, list):
                cleaned_sponsors: List[SponsorItem] = []
                for item in raw_sponsors:
                    if isinstance(item, dict) and str(item.get("name") or "").strip():
                        cleaned_sponsors.append(SponsorItem.model_validate(item))
                self.config.sponsors = cleaned_sponsors
                self._state.config = self.config
            if payload.get("persist"):
                try:
                    self._persist_match_config()
                    result["persisted"] = True
                except Exception as exc:
                    result["persist_error"] = str(exc)
            result["sponsors"] = [s.model_dump() for s in self.config.sponsors]

        elif action == "set_draft_audio":
            if "enabled" in payload and payload["enabled"] is not None:
                self.config.features.draft_voice_lines = bool(payload["enabled"])
                await self._apply_features_live(self.config.features)
            if "volume" in payload and payload["volume"] is not None:
                try:
                    self.config.draft_vo_volume = round(max(0.0, min(1.0, float(payload["volume"]))), 3)
                except (TypeError, ValueError):
                    pass
            self._state.config = self.config
            if payload.get("persist"):
                try:
                    self._persist_match_config()
                    result["persisted"] = True
                except Exception as exc:
                    result["persist_error"] = str(exc)
            result["draft_voice_lines"] = self.config.features.draft_voice_lines
            result["draft_vo_volume"] = self.config.draft_vo_volume

        elif action == "twitch_prediction_control":
            op = str(payload.get("op") or "status").strip().lower()
            if "enabled" in payload and payload["enabled"] is not None:
                en = bool(payload["enabled"])
                self.config.twitch_predictions_enabled = en
                self._twitch_predictions.configure(enabled=en)
            if any(k in payload for k in ("client_id", "access_token", "broadcaster_id")):
                self._twitch_predictions.configure(
                    client_id=payload.get("client_id"),
                    access_token=payload.get("access_token"),
                    broadcaster_id=payload.get("broadcaster_id"),
                )
            if op == "create":
                title = str(
                    payload.get("title")
                    or f"Game {self.config.game_number}: {self.config.blue_team.tag} vs {self.config.red_team.tag}"
                )
                outcomes = payload.get("outcomes") or [self.config.blue_team.name, self.config.red_team.name]
                pred_res = await self._twitch_predictions.create_prediction(
                    title,
                    outcomes,
                    prediction_window_s=int(payload.get("prediction_window_s") or 120),
                )
                result.update(pred_res)
            elif op == "resolve":
                pred_res = await self._twitch_predictions.resolve_prediction(
                    winner_index=payload.get("winner_index"),
                    winner_side=payload.get("winner_side"),
                )
                result.update(pred_res)
            elif op == "cancel":
                pred_res = await self._twitch_predictions.cancel_prediction()
                result.update(pred_res)
            result["twitch_prediction"] = self._twitch_predictions.status()

        elif action == "force_leaderboard":
            kind = str(payload.get("kind") or "leaderboard_vision").strip().lower()
            if self.director is not None:
                dir_res = self.director.handle_command(cmd)
                result.update(dir_res)
                self._state.slots = self.director.scheduler.slots
                self._state.director_metrics.manual_override = self.director.scheduler._manual_override_label
            else:
                if kind in ("auto", "clear", "none", "scoreboard"):
                    self._state.slots.bottom_dock.kind = "scoreboard"
                    self._state.slots.bottom_dock.manual_override = False
                else:
                    self._state.slots.bottom_dock.kind = kind
                    self._state.slots.bottom_dock.manual_override = True
                result["kind"] = kind

        elif action == "setup_obs_audio":
            audio_res = await self._setup_obs_audio()
            result["obs_audio_status"] = audio_res
            result["ok"] = bool(audio_res.get("ok", False))

        elif action == "sfx_control":
            if "volume" in payload and payload["volume"] is not None:
                try:
                    self._sfx_volume = round(max(0.0, min(1.0, float(payload["volume"]))), 3)
                except (TypeError, ValueError):
                    pass
            if "muted" in payload and payload["muted"] is not None:
                self._sfx_muted = bool(payload["muted"])
            result["sfx_volume"] = self._sfx_volume
            result["sfx_muted"] = self._sfx_muted

        elif action == "test_sfx":
            kind = str(payload.get("kind") or "stinger_in").strip()
            evt = self._emit_sfx(
                kind,
                team=str(payload.get("team") or "blue"),
                label=str(payload.get("label") or kind.replace("_", " ").upper()),
                champ_key=str(payload.get("champ_key") or ("Ahri" if kind in ("draft_pick", "draft_ban") else "")),
                streak=int(payload.get("streak") or (5 if kind == "multikill" else 0)),
            )
            result["sfx_event"] = evt

        elif action == "import_riot_music":
            if self._music_import_thread is not None and self._music_import_thread.is_alive():
                result["already_running"] = True
                result["import_progress"] = self._music_state.import_progress
            else:
                custom_url = str(payload.get("custom_playlist_url") or "").strip() or None
                bucket = str(payload.get("bucket") or "break").strip().lower()
                if bucket not in MUSIC_BUCKETS:
                    bucket = "break"
                max_tracks = max(1, min(30, int(payload.get("max_tracks") or 12)))
                music_dir = self.worktree_root / "music"
                self._music_state.import_progress = {
                    "running": True,
                    "current_idx": 0,
                    "total": max_tracks,
                    "current_title": "Starting Riot Music Pack import…",
                    "imported_count": 0,
                    "skipped_count": 0,
                    "errors": [],
                    "done": False,
                    "message": "Starting download…",
                }

                def _progress_cb(prog: Dict[str, Any]) -> None:
                    self._music_state.import_progress = dict(prog)

                def _run_import() -> None:
                    try:
                        from broadcast.music.riot_importer import import_riot_bo5_pack

                        summary = import_riot_bo5_pack(
                            music_dir,
                            progress_cb=_progress_cb,
                            custom_playlist_url=custom_url,
                            bucket=bucket,
                            max_tracks=max_tracks,
                        )
                        self._scan_music_folders(force=True)
                        if isinstance(summary, dict):
                            done_prog = dict(self._music_state.import_progress or {})
                            done_prog.update(summary)
                            done_prog["running"] = False
                            done_prog["done"] = True
                            self._music_state.import_progress = done_prog
                    except Exception as exc:
                        logger.warning("Riot music import failed: %s", exc)
                        self._music_state.import_progress = {
                            "running": False,
                            "current_idx": 0,
                            "total": 0,
                            "current_title": "",
                            "imported_count": 0,
                            "skipped_count": 0,
                            "errors": [str(exc)],
                            "done": True,
                            "message": f"Import error: {exc}",
                        }

                t_imp = threading.Thread(target=_run_import, name="riot-music-import", daemon=True)
                self._music_import_thread = t_imp
                t_imp.start()
                result["started"] = True
                result["import_progress"] = self._music_state.import_progress

        elif action == "swap_draft_roles":
            if payload.get("dismiss_review"):
                draft_wf = self._get_draft_waterfall(create=False)
                for wf in (draft_wf, self._external_draft_wf):
                    if wf is not None and hasattr(wf, "dismiss_role_review"):
                        try:
                            wf.dismiss_role_review()
                        except Exception as exc:
                            logger.debug("DraftWaterfall.dismiss_role_review warning: %s", exc)
                self._draft_state.role_needs_review = False
                self._draft_state.ambiguous_roles_blue = []
                self._draft_state.ambiguous_roles_red = []
                self._draft_state.roles_confirmed = True
                self._state.draft = self._draft_state
                result["dismissed"] = True
                result["draft"] = self._draft_state.model_dump()
            else:
                side = str(payload.get("side") or "blue").strip().lower()
                side = "red" if side == "red" else "blue"
                slot_a = max(0, min(4, int(payload.get("slot_a", 0))))
                slot_b = max(0, min(4, int(payload.get("slot_b", 1))))
                swapped_draft: Optional[DraftState] = None
                has_local_picks = any(
                    p.champion or p.champion_key
                    for p in (self._draft_state.picks_blue + self._draft_state.picks_red)
                )
                draft_wf = self._get_draft_waterfall(create=False)
                if draft_wf is not None and hasattr(draft_wf, "swap_pick_roles"):
                    try:
                        wf_last = getattr(draft_wf, "_last_polled_state", None)
                        wf_has_picks = bool(
                            wf_last is not None
                            and any(
                                p.champion or p.champion_key
                                for p in (wf_last.picks_blue + wf_last.picks_red)
                            )
                        )
                        if has_local_picks and not wf_has_picks:
                            draft_wf._last_polled_state = self._draft_state.model_copy(deep=True)
                        res_sw = draft_wf.swap_pick_roles(side, slot_a, slot_b)
                        if isinstance(res_sw, DraftState) and (
                            not has_local_picks
                            or any(
                                p.champion or p.champion_key
                                for p in (res_sw.picks_blue + res_sw.picks_red)
                            )
                        ):
                            swapped_draft = res_sw
                    except Exception as exc:
                        logger.debug("DraftWaterfall.swap_pick_roles warning: %s", exc)
                if swapped_draft is not None:
                    skin = self._draft_state.skin
                    self._draft_state = swapped_draft
                    self._draft_state.skin = skin
                else:
                    picks = (
                        self._draft_state.picks_blue
                        if side == "blue"
                        else self._draft_state.picks_red
                    )
                    roster = (
                        self.config.blue_team.roster
                        if side == "blue"
                        else self.config.red_team.roster
                    )
                    if slot_a < len(picks) and slot_b < len(picks) and slot_a != slot_b:
                        pa, pb = picks[slot_a], picks[slot_b]
                        for attr in ("champion", "champion_key", "locked", "hovering", "timed_out"):
                            va, vb = getattr(pa, attr), getattr(pb, attr)
                            setattr(pa, attr, vb)
                            setattr(pb, attr, va)
                        for idx_p, pk in enumerate(picks):
                            pk.role = ROLE_ORDER[idx_p]  # type: ignore[assignment]
                            if idx_p < len(roster) and roster[idx_p]:
                                pk.player_name = roster[idx_p]
                self._draft_state.roles_confirmed = True
                self._draft_state.role_needs_review = False
                if side == "blue":
                    self._draft_state.ambiguous_roles_blue = []
                else:
                    self._draft_state.ambiguous_roles_red = []
                self._draft_state.swap_notice = (
                    f"{side.upper()} {ROLE_ORDER[slot_a]} ↔ {ROLE_ORDER[slot_b]} SWAPPED"
                )
                self._enrich_draft_state()
                self._state.draft = self._draft_state
                if (
                    self.mode == "sim"
                    and self.ingestor is not None
                    and hasattr(self.ingestor, "_last_draft")
                ):
                    self.ingestor._last_draft = self._draft_state.model_copy(deep=True)
                self._state.loading = self._refresh_loading_state()
                self._emit_sfx("draft_swap", team=side, label=self._draft_state.swap_notice or "")
                result["side"] = side
                result["slot_a"] = slot_a
                result["slot_b"] = slot_b
                result["draft"] = self._draft_state.model_dump()

        self._attach_runtime_statuses(self._state)
        await self.ws_hub.broadcast_state(self._state)
        return result

    async def _handle_sim_control(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        op = str(payload.get("op") or payload.get("command") or "").lower()
        if self.mode != "sim" or self.ingestor is None:
            return {"ok": False, "error": "Simulation mode is not active"}

        ing = self.ingestor
        if op == "play":
            if hasattr(ing, "play"):
                ing.play()
            elif hasattr(ing, "set_playing"):
                ing.set_playing(True)
            else:
                setattr(ing, "playing", True)
        elif op == "pause":
            if hasattr(ing, "pause"):
                ing.pause()
            elif hasattr(ing, "set_playing"):
                ing.set_playing(False)
            else:
                setattr(ing, "playing", False)
        elif op == "toggle":
            cur = bool(getattr(ing, "playing", True))
            if cur and hasattr(ing, "pause"):
                ing.pause()
            elif not cur and hasattr(ing, "play"):
                ing.play()
            else:
                setattr(ing, "playing", not cur)
        elif op == "speed":
            spd = max(0.25, min(20.0, float(payload.get("speed") or payload.get("value") or 1.0)))
            if hasattr(ing, "set_speed"):
                ing.set_speed(spd)
            else:
                setattr(ing, "speed", spd)
        elif op in ("seek_chapter", "chapter", "jump"):
            chapter = str(payload.get("chapter") or payload.get("id") or "")
            if hasattr(ing, "seek_chapter"):
                ing.seek_chapter(chapter)
            self._game_ended_for_game = None
            self._loading_entered_for_game = None
            self._manual_phase_lock = None
            ch_low = chapter.lower()
            if self.show_flow is not None:
                if ch_low == "loading" and self.config.features.loading_screen:
                    await self._enter_loading_flow(delay_source="configured")
                elif self.show_flow.state.phase in (
                    "loading",
                    "postgame_debrief",
                    "postgame_montage",
                    "postgame_breakdown",
                    "awaiting_next_draft",
                ):
                    self.show_flow.set_phase("draft" if ch_low == "draft" else "live")
            if self.director is not None and hasattr(self.director, "reset"):
                self.director.reset()
            if self.replay_controller is not None and hasattr(self.replay_controller, "reset"):
                self.replay_controller.reset()
            if self.camera_director is not None:
                self.camera_director.reset()
            await self.step_once(dt=0.05)
        elif op in ("seek_time", "seek"):
            t_s = float(payload.get("t_game_s") or payload.get("time_s") or 0.0)
            if hasattr(ing, "seek_time"):
                ing.seek_time(t_s)
            self._game_ended_for_game = None
            self._manual_phase_lock = None
            if self.show_flow is not None and self.show_flow.state.phase in (
                "postgame_debrief",
                "postgame_montage",
                "postgame_breakdown",
                "awaiting_next_draft",
            ):
                self.show_flow.set_phase("live")
            if self.director is not None and hasattr(self.director, "reset"):
                self.director.reset()
            if self.replay_controller is not None and hasattr(self.replay_controller, "reset"):
                self.replay_controller.reset()
            if self.camera_director is not None:
                self.camera_director.reset()
            await self.step_once(dt=0.05)
        elif op == "restart":
            if hasattr(ing, "restart"):
                ing.restart()
            elif hasattr(ing, "seek_time"):
                ing.seek_time(0.0)
            self._game_ended_for_game = None
            self._manual_phase_lock = None
            if self.show_flow is not None:
                self.show_flow.reset_for_match(phase="draft")
            if self.director is not None and hasattr(self.director, "reset"):
                self.director.reset()
            if self.replay_controller is not None and hasattr(self.replay_controller, "reset"):
                self.replay_controller.reset()
            if self.camera_director is not None:
                self.camera_director.reset()
            await self.step_once(dt=0.05)
        else:
            return {"ok": False, "error": f"Unknown sim_control op: {op}"}

        return {"sim_status": self._get_sim_status().model_dump()}

    def _handle_draft_action(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Handle Companion Quick-Draft actions (ban, pick, hover, phase, fearless, reset)."""
        op = str(payload.get("op") or payload.get("type") or "").lower()
        side = str(payload.get("side") or "blue").lower()
        side = "red" if side == "red" else "blue"
        champ = str(payload.get("champion") or "").strip()
        champ_key = (
            self.models.canonical_champion_id(champ)
            if (self.models is not None and champ)
            else champ.replace(" ", "").replace("'", "")
        )

        if op == "reset":
            self._draft_state = self._build_initial_draft_state()
            self._draft_state.xelo_preview = self._xelo_preview
            self._state.draft = self._draft_state
            return {"draft": self._draft_state.model_dump()}

        if op == "set_phase":
            phase = str(payload.get("phase") or "BAN_PHASE_1")
            self._draft_state.phase = phase  # type: ignore[assignment]
            if phase == "COMPLETE":
                self._draft_state.post_draft_countdown_s = float(payload.get("countdown_s", 15.0))
        elif op == "ban" and champ:
            target_list = self._draft_state.bans_blue if side == "blue" else self._draft_state.bans_red
            if len(target_list) < 5:
                target_list.append(champ_key or champ)
            self._draft_lock_seq += 1
            self._draft_state.last_lock_in = ActiveDraftSlot(
                side=side,  # type: ignore[arg-type]
                action_type="ban",
                index=max(0, len(target_list) - 1),
                champion=champ,
                champion_key=champ_key,
                lock_seq=self._draft_lock_seq,
            )
            if self._draft_state.phase == "IDLE":
                self._draft_state.phase = "BAN_PHASE_1"
        elif op in ("pick", "hover") and champ:
            picks = self._draft_state.picks_blue if side == "blue" else self._draft_state.picks_red
            slot_idx = payload.get("slot_idx")
            if slot_idx is None:
                slot_idx = next((i for i, p in enumerate(picks) if not p.locked), 0)
            idx = max(0, min(4, int(slot_idx)))
            picks[idx].champion = champ
            picks[idx].champion_key = champ_key
            if op == "pick":
                picks[idx].locked = True
                picks[idx].hovering = False
                self._draft_lock_seq += 1
                self._draft_state.last_lock_in = ActiveDraftSlot(
                    side=side,  # type: ignore[arg-type]
                    action_type="pick",
                    index=idx,
                    champion=champ,
                    champion_key=champ_key,
                    player_name=picks[idx].player_name,
                    lock_seq=self._draft_lock_seq,
                )
            else:
                picks[idx].hovering = True
            self._draft_state.active_slot = ActiveDraftSlot(
                side=side,  # type: ignore[arg-type]
                action_type="pick",
                index=idx,
                champion=champ,
                champion_key=champ_key,
                player_name=picks[idx].player_name,
                lock_seq=self._draft_lock_seq,
            )
            if self._draft_state.phase == "IDLE":
                self._draft_state.phase = "PICK_PHASE_1"
            if all(p.locked for p in self._draft_state.picks_blue) and all(
                p.locked for p in self._draft_state.picks_red
            ):
                self._draft_state.phase = "COMPLETE"
                self._draft_state.post_draft_countdown_s = 15.0
        elif op == "fearless_add" and champ:
            target_nk = re.sub(r"[^a-z0-9]", "", (champ_key or champ).lower())
            existing_nks = {re.sub(r"[^a-z0-9]", "", c.lower()) for c in self._draft_state.fearless_burned}
            if target_nk and target_nk not in existing_nks:
                self._draft_state.fearless_burned.append(champ_key or champ)
        elif op == "fearless_set" and isinstance(payload.get("champions"), list):
            self._draft_state.fearless_burned = [str(c) for c in payload["champions"] if c]

        self._enrich_draft_state()
        self._state.draft = self._draft_state
        return {"draft": self._draft_state.model_dump()}

    # ------------------------------------------------------------------ WebSocket & HTTP Routing
    async def _handle_ws_connection(self, ws: ServerConnection, path: str) -> None:
        await self.ws_hub.handle_connection(
            ws,
            path=path,
            on_command=self.execute_command,
        )

    async def handle_http_request(
        self,
        method: str,
        target: str,
        headers: Dict[str, str],
        body: bytes,
    ) -> HttpResponse:
        if method == "OPTIONS":
            return HttpResponse(status=204, body=b"", content_type="text/plain")

        parsed = urlsplit(target)
        raw_path = unquote(parsed.path)
        norm_path = raw_path.rstrip("/") or "/"

        # 1. Root redirect -> /companion
        if norm_path == "/" and method in ("GET", "HEAD"):
            return redirect_response("/companion", status=302)

        # 2. REST API routes
        if norm_path == "/api/state" and method in ("GET", "HEAD"):
            return json_response(self._state)

        if norm_path == "/api/health" and method in ("GET", "HEAD"):
            return json_response(self._build_health_dict())

        if norm_path == "/api/chapters" and method in ("GET", "HEAD"):
            return json_response(
                {
                    "mode": self.mode,
                    "current_chapter": self._state.sim_status.current_chapter,
                    "chapters": self._get_chapters_list(),
                }
            )

        if norm_path == "/api/vdo-links" and method in ("GET", "HEAD"):
            return json_response(self._build_vdo_links_payload())

        if norm_path == "/api/obs/inputs" and method in ("GET", "HEAD"):
            return json_response(await self._handle_obs_inputs_request())

        if raw_path.startswith("/api/clips/") and method in ("GET", "HEAD"):
            clip_fname = raw_path[len("/api/clips/") :]
            return self._serve_archived_clip(
                clip_fname,
                range_header=headers.get("range"),
            )

        if raw_path.startswith("/api/vo/") and method in ("GET", "HEAD"):
            vo_rel = raw_path[len("/api/vo/") :]
            return await self._serve_champ_vo(vo_rel, range_header=headers.get("range"))

        if norm_path == "/api/runes" and method in ("GET", "HEAD"):
            return json_response({"ok": True, "runes": self._get_runes_map_safe()})

        if norm_path == "/api/integrations/bitfocus-profile" and method in ("GET", "HEAD"):
            return self._serve_bitfocus_profile()

        if norm_path == "/api/teams" and method in ("GET", "HEAD"):
            try:
                from broadcast.config.match_config import load_league_teams

                return json_response(load_league_teams())
            except Exception as exc:
                return json_response({"ok": False, "error": str(exc)}, status=500)

        if raw_path.startswith("/api/comms/clip/") and method in ("GET", "HEAD"):
            clip_name = raw_path[len("/api/comms/clip/") :]
            return self._serve_montage_media(
                clip_name,
                range_header=headers.get("range"),
                default_content_type="audio/wav",
            )

        if raw_path.startswith("/api/montage/") and method in ("GET", "HEAD"):
            fname = raw_path[len("/api/montage/") :]
            return self._serve_montage_media(
                fname,
                range_header=headers.get("range"),
                default_content_type="video/mp4",
            )

        if norm_path == "/api/command" and method == "POST":
            if not body:
                return json_response({"ok": False, "error": "Empty request body"}, status=400)
            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception as exc:
                return json_response({"ok": False, "error": f"Invalid JSON: {exc}"}, status=400)
            if not isinstance(payload, dict):
                return json_response({"ok": False, "error": "Command payload must be a JSON object"}, status=400)
            try:
                res = await self.execute_command(payload)
                return json_response(res, status=200)
            except Exception as exc:
                return json_response({"ok": False, "error": str(exc)}, status=400)

        # 3. HTML overlay & companion routes
        if norm_path in self.HTML_ROUTES and method in ("GET", "HEAD"):
            return self._serve_ui_file(self.HTML_ROUTES[norm_path])

        # 4. Static UI files (/ui/<subpath>)
        if raw_path.startswith("/ui/") and method in ("GET", "HEAD"):
            rel = raw_path[len("/ui/") :]
            return self._serve_ui_file(rel)

        # 4b. Drop-in creator-safe music files (/music-files/<bucket>/<filename>)
        if raw_path.startswith("/music-files/") and method in ("GET", "HEAD"):
            rel = raw_path[len("/music-files/") :]
            return self._serve_music_file(rel, range_header=headers.get("range"))

        # 5a. Champion high-res splash art (/assets/splash/<champ_file>) with graceful PNG fallback
        if raw_path.startswith("/assets/splash/") and method in ("GET", "HEAD"):
            champ_file = raw_path[len("/assets/splash/") :]
            return self._serve_splash_asset(champ_file)

        # 5b. Team & league logos (/assets/teams/<filename>)
        if raw_path.startswith("/assets/teams/") and method in ("GET", "HEAD"):
            team_file = raw_path[len("/assets/teams/") :]
            return self._serve_team_asset(team_file)

        # 5b2. Official Riot objective icons (/assets/objectives/<filename>)
        if raw_path.startswith("/assets/objectives/") and method in ("GET", "HEAD"):
            obj_file = raw_path[len("/assets/objectives/") :]
            return self._serve_objective_asset(obj_file)

        # 5c. Offline icon bank (/assets/<version>/<subpath>, e.g. /assets/16.22.1/champion/Jax.png)
        if raw_path.startswith("/assets/") and method in ("GET", "HEAD"):
            rel = raw_path[len("/assets/") :]
            return self._serve_offline_asset(rel)

        # 6. Convenience root-level UI static fallback (e.g. /tokens.css, /shared.js)
        if method in ("GET", "HEAD") and "/" not in raw_path.lstrip("/"):
            fname = raw_path.lstrip("/")
            if fname and (self.ui_dir / fname).is_file():
                return self._serve_ui_file(fname)

        return json_response({"ok": False, "error": f"Not Found: {raw_path}"}, status=404)

    def _serve_ui_file(self, rel_path: str) -> HttpResponse:
        safe = self._safe_resolve(self.ui_dir, rel_path)
        if safe is None or not safe.is_file():
            return text_response(f"UI asset not found: {rel_path}\n", status=404)
        return self._file_response(safe, cache_control="no-store")

    def _serve_music_file(
        self, rel_path: str, *, range_header: Optional[str] = None
    ) -> HttpResponse:
        """Serve drop-in audio files from music/<bucket>/<filename> with strict traversal guard & Range support."""
        cleaned = rel_path.replace("\\", "/").lstrip("/")
        parts = cleaned.split("/", 1)
        if len(parts) != 2:
            return text_response("Forbidden music path\n", status=403)
        bucket, fname = parts[0].strip().lower(), parts[1]
        if (
            bucket not in MUSIC_BUCKETS
            or not fname
            or "/" in fname
            or "\\" in fname
            or ".." in fname
            or "\x00" in fname
        ):
            return text_response("Forbidden music path\n", status=403)
        if Path(fname).suffix.lower() not in MUSIC_EXTENSIONS:
            return text_response("Unsupported audio file type\n", status=403)

        bucket_dir = self.worktree_root / "music" / bucket
        safe = self._safe_resolve(bucket_dir, fname)
        if safe is None or not safe.is_file():
            return text_response(f"Music file not found: {bucket}/{fname}\n", status=404)
        return self._file_response(
            safe,
            cache_control="no-store",
            range_header=range_header,
            fallback_content_type="audio/mpeg",
        )

    def _serve_splash_asset(self, champ_file: str) -> HttpResponse:
        """Serve high-res champion splash art with strict traversal guard & champion PNG fallback."""
        cleaned = champ_file.strip("/")
        if (
            not cleaned
            or "/" in cleaned
            or "\\" in cleaned
            or ".." in cleaned
            or "\x00" in cleaned
            or ":" in cleaned
        ):
            return text_response("Forbidden splash asset path\n", status=403)

        stem = Path(cleaned).stem
        candidates = [stem]
        if stem.endswith("_0") and len(stem) > 2:
            candidates.append(stem[:-2])

        if self.models is not None and hasattr(self.models, "resolve_splash_path"):
            for cand_stem in candidates:
                splash_path = self.models.resolve_splash_path(cand_stem)
                if splash_path is not None and splash_path.is_file():
                    return self._file_response(splash_path, cache_control="public, max-age=86400")

        # Standalone auto-cache from official Riot Data Dragon CDN
        base_stem = candidates[-1]
        champ_id = (
            self.models.canonical_champion_id(base_stem)
            if (self.models is not None and hasattr(self.models, "canonical_champion_id"))
            else base_stem
        )
        cached_splash = fetch_and_cache_splash(DDRAGON_CACHE_DIR, champ_id)
        if cached_splash is not None and cached_splash.is_file():
            return self._file_response(cached_splash, cache_control="public, max-age=86400")

        # Graceful fallback to local/cached champion square PNG
        ver = getattr(self.models, "ddragon_version", "16.22.1") if self.models is not None else "16.22.1"
        return self._serve_offline_asset(f"{ver}/champion/{champ_id}.png")

    def _serve_team_asset(self, filename: str) -> HttpResponse:
        """Serve local team/league logo from broadcast/assets/teams/ with strict traversal guard."""
        cleaned = filename.strip("/")
        if (
            not cleaned
            or "/" in cleaned
            or "\\" in cleaned
            or ".." in cleaned
            or "\x00" in cleaned
            or ":" in cleaned
        ):
            return text_response("Forbidden team asset path\n", status=403)

        resolved: Optional[Path] = None
        if self.models is not None and hasattr(self.models, "resolve_team_asset"):
            resolved = self.models.resolve_team_asset(cleaned)
        if resolved is None:
            resolved = self._safe_resolve(WORKTREE_ROOT / "broadcast" / "assets" / "teams", cleaned)
        if resolved is not None and resolved.is_file():
            return self._file_response(resolved, cache_control="public, max-age=86400")
        return text_response(f"Team asset not found: {cleaned}\n", status=404)

    def _serve_objective_asset(self, filename: str) -> HttpResponse:
        """Serve official Riot objective icon PNG from broadcast/assets/objectives/."""
        cleaned = filename.strip("/")
        if (
            not cleaned
            or "/" in cleaned
            or "\\" in cleaned
            or ".." in cleaned
            or "\x00" in cleaned
            or ":" in cleaned
        ):
            return text_response("Forbidden objective asset path\n", status=403)

        resolved = self._safe_resolve(WORKTREE_ROOT / "broadcast" / "assets" / "objectives", cleaned)
        if resolved is not None and resolved.is_file():
            return self._file_response(resolved, cache_control="public, max-age=86400")
        return text_response(f"Objective asset not found: {cleaned}\n", status=404)

    def _serve_offline_asset(self, rel_path: str) -> HttpResponse:
        """Serve local 16.22.1 PNG/JSON assets with traversal guard + folder alias fallback."""
        parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
        if not parts or any(p in (".", "..") or "\x00" in p for p in parts):
            return text_response("Forbidden asset path\n", status=403)

        # Normalize plural folder names (e.g. 16.22.1/champions/Jax.png -> 16.22.1/champion/Jax.png)
        if len(parts) >= 2 and parts[1].lower() in ASSET_FOLDER_ALIASES:
            parts[1] = ASSET_FOLDER_ALIASES[parts[1].lower()]

        candidate = self._safe_resolve(self.assets_base_dir, "/".join(parts))
        if candidate is not None and candidate.is_file():
            return self._file_response(candidate, cache_control="public, max-age=86400")

        # Standalone local DDragon cache check
        cache_candidate = self._safe_resolve(DDRAGON_CACHE_DIR, "/".join(parts))
        if cache_candidate is not None and cache_candidate.is_file():
            return self._file_response(cache_candidate, cache_control="public, max-age=86400")

        # Case-insensitive fallback within the validated parent folder (handles KaiSa vs Kaisa, etc.)
        if len(parts) >= 2:
            for base_root in (self.assets_base_dir, DDRAGON_CACHE_DIR):
                parent_dir = self._safe_resolve(base_root, "/".join(parts[:-1]))
                if parent_dir is not None and parent_dir.is_dir():
                    idx = self._asset_index_cache.get(parent_dir)
                    if idx is None:
                        idx = {p.name.lower(): p for p in parent_dir.iterdir() if p.is_file()}
                        self._asset_index_cache[parent_dir] = idx
                    hit = idx.get(parts[-1].lower())
                    if hit is not None and hit.is_file():
                        return self._file_response(hit, cache_control="public, max-age=86400")

        # On-demand fetch from official Riot Data Dragon CDN into local cache (for standalone caster PCs)
        if len(parts) >= 3:
            ver_part, cat_part, fname_part = parts[0], parts[1].lower(), parts[-1]
            if cat_part in ("champion", "item", "spell"):
                fetched = fetch_and_cache_icon(DDRAGON_CACHE_DIR, ver_part, cat_part, fname_part)
                if fetched is not None and fetched.is_file():
                    return self._file_response(fetched, cache_control="public, max-age=86400")
            elif cat_part == "ult":
                # Graceful fallback to champion square icon if ult icon isn't bundled locally
                fetched = fetch_and_cache_icon(DDRAGON_CACHE_DIR, ver_part, "champion", fname_part)
                if fetched is not None and fetched.is_file():
                    return self._file_response(fetched, cache_control="public, max-age=86400")

        return text_response(f"Asset not found: {rel_path}\n", status=404)

    @staticmethod
    def _safe_resolve(base_dir: Path, rel_path: str) -> Optional[Path]:
        """Resolve rel_path strictly inside base_dir, blocking any directory traversal."""
        if not rel_path or "\x00" in rel_path:
            return None
        cleaned = rel_path.replace("\\", "/").lstrip("/")
        if cleaned.startswith("/") or ":" in cleaned.split("/")[0]:
            return None
        rel = Path(cleaned)
        if any(part == ".." for part in rel.parts):
            return None
        try:
            root_resolved = base_dir.resolve()
            target = (root_resolved / rel).resolve()
            target.relative_to(root_resolved)
            return target
        except (ValueError, OSError):
            return None

    def _build_vdo_links_payload(self) -> Dict[str, Any]:
        """Return VDO.Ninja invite/view URLs and exact 1920x1080 cutout coordinates."""
        cs = self.config.caster_setup
        try:
            from broadcast.config.match_config import build_vdo_ninja_urls

            payload = build_vdo_ninja_urls(
                room=cs.vdo_ninja_room,
                casters=cs.casters,
                camera_count=cs.camera_count,
            )
        except Exception:
            room = cs.vdo_ninja_room or "whisky-dk-cast"
            payload = {
                "room": room,
                "camera_count": cs.camera_count,
                "director_url": f"https://vdo.ninja/?director={room}&cleanoutput",
                "casters": [
                    {
                        "index": idx,
                        "name": c.name,
                        "handle": c.handle,
                        "role": c.role,
                        "vdo_push_id": c.vdo_push_id,
                        "invite_push_url": f"https://vdo.ninja/?room={room}&push={c.vdo_push_id}&quality=2&autostart",
                        "obs_view_url": f"https://vdo.ninja/?room={room}&view={c.vdo_push_id}&cleanoutput&transparent&autostart",
                    }
                    for idx, c in enumerate(cs.casters[:2])
                ],
                "cutout_boxes_1080p": {},
            }
        # Always use the single-source-of-truth CAMERA_CUTOUT_LAYOUTS matching OBS + pregame/draft/postgame CSS
        from broadcast.config.match_config import CAMERA_CUTOUT_LAYOUTS

        payload["cutouts_1080p_exact"] = CAMERA_CUTOUT_LAYOUTS
        return payload

    async def _handle_obs_inputs_request(self) -> Dict[str, Any]:
        """Return OBS input sources (camera candidates highlighted) & 1080p cutout layouts."""
        from broadcast.config.match_config import CAMERA_CUTOUT_LAYOUTS

        cs = self.config.caster_setup
        inputs: List[Dict[str, Any]] = []
        connected = bool(getattr(self.obs_client, "connected", False)) if self.obs_client is not None else False
        is_mock = "Mock" in type(self.obs_client).__name__ if self.obs_client is not None else True
        if self.obs_client is not None and hasattr(self.obs_client, "get_input_list"):
            try:
                inputs = await self.obs_client.get_input_list()
            except Exception as exc:
                logger.debug("get_input_list warning: %s", exc)
        return {
            "ok": True,
            "connected": connected,
            "mock": is_mock,
            "inputs": inputs,
            "caster1_obs_source": cs.caster1_obs_source,
            "caster2_obs_source": cs.caster2_obs_source,
            "layouts": CAMERA_CUTOUT_LAYOUTS,
        }

    def _serve_archived_clip(
        self,
        rel_name: str,
        *,
        range_header: Optional[str] = None,
    ) -> HttpResponse:
        """Safely serve archived OBS replay video clips (.mp4/.mkv/.webm) with Range 206 support."""
        cleaned = rel_name.replace("\\", "/").strip("/")
        if (
            not cleaned
            or "/" in cleaned
            or "\\" in cleaned
            or ".." in cleaned
            or "\x00" in cleaned
            or ":" in cleaned
        ):
            return text_response("Forbidden clip path\n", status=403)
        if Path(cleaned).suffix.lower() not in (".mp4", ".mkv", ".webm"):
            return text_response("Unsupported clip file type\n", status=403)

        search_dirs: List[Path] = []
        try:
            arch_dir = Path(self.config.obs.highlight_archive_dir).resolve()
            if arch_dir.is_dir():
                search_dirs.append(arch_dir)
        except Exception:
            pass
        if self._latest_montage_dir is not None and self._latest_montage_dir.is_dir():
            if self._latest_montage_dir not in search_dirs:
                search_dirs.append(self._latest_montage_dir)
        if self.montage_runtime_dir.is_dir():
            if self.montage_runtime_dir not in search_dirs:
                search_dirs.append(self.montage_runtime_dir)

        for folder in search_dirs:
            candidate = self._safe_resolve(folder, cleaned)
            if candidate is not None and candidate.is_file():
                return self._file_response(
                    candidate,
                    cache_control="no-store",
                    range_header=range_header,
                    fallback_content_type="video/mp4",
                )
        return text_response(f"Clip not found: {cleaned}\n", status=404)

    def _get_runes_map_safe(self) -> Dict[str, str]:
        """Return rune/tree name -> icon URL map from ddragon_cache (with safe offline fallback)."""
        try:
            from broadcast.server import ddragon_cache

            fn = getattr(ddragon_cache, "get_runes_map", None)
            if callable(fn):
                res = fn()
                if isinstance(res, dict) and res:
                    return {str(k).lower(): str(v) for k, v in res.items()}
        except Exception as exc:
            logger.debug("get_runes_map warning: %s", exc)
        return {
            "precision": "https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/7201_Precision.png",
            "domination": "https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/7200_Domination.png",
            "sorcery": "https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/7202_Sorcery.png",
            "resolve": "https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/7204_Resolve.png",
            "inspiration": "https://ddragon.leagueoflegends.com/cdn/img/perk-images/Styles/7203_Whimsy.png",
        }

    async def _serve_champ_vo(
        self, rel_path: str, *, range_header: Optional[str] = None
    ) -> HttpResponse:
        """Stream CommunityDragon pick/ban champion voice line .ogg via GET /api/vo/<pick|ban>/<champ_key>."""
        cleaned = rel_path.replace("\\", "/").strip("/")
        parts = [p for p in cleaned.split("/") if p]
        if len(parts) != 2 or any(".." in p or "\x00" in p or ":" in p for p in parts):
            return text_response("Invalid VO path\n", status=400)
        kind, champ_raw = parts[0].lower(), parts[1]
        if kind not in ("pick", "ban"):
            return text_response("VO kind must be pick or ban\n", status=400)
        champ_clean = Path(champ_raw).stem
        if not champ_clean:
            return text_response("Missing champion key\n", status=400)
        try:
            from broadcast.server import ddragon_cache

            fn = getattr(ddragon_cache, "ensure_champ_vo", None)
            if callable(fn):
                vo_path = await asyncio.to_thread(fn, champ_clean, kind=kind)
                if vo_path is not None and Path(vo_path).is_file():
                    return self._file_response(
                        Path(vo_path),
                        cache_control="public, max-age=86400",
                        range_header=range_header,
                        fallback_content_type="audio/ogg",
                    )
        except Exception as exc:
            logger.debug("ensure_champ_vo warning (%s/%s): %s", kind, champ_clean, exc)
        return text_response(f"Champion VO not available: {kind}/{champ_clean}\n", status=404)

    def _serve_bitfocus_profile(self) -> HttpResponse:
        """Download ready-to-import Bitfocus Companion / Stream Deck preset JSON."""
        profile_path = self.worktree_root / "obs" / "bitfocus_companion_profile.json"
        if not profile_path.is_file():
            return json_response({"ok": False, "error": "Bitfocus profile not found"}, status=404)
        data = profile_path.read_bytes()
        return HttpResponse(
            status=200,
            body=data,
            content_type="application/json; charset=utf-8",
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": 'attachment; filename="shark_broadcast_bitfocus_companion.json"',
            },
        )

    def _serve_montage_media(
        self,
        rel_name: str,
        *,
        range_header: Optional[str] = None,
        default_content_type: str = "audio/wav",
    ) -> HttpResponse:
        """Safely serve compiled Discord comms WAVs or stitched montage MP4s with Range support."""
        cleaned = rel_name.replace("\\", "/").strip("/")
        if not cleaned or "/" in cleaned or ".." in cleaned or "\x00" in cleaned:
            return text_response("Forbidden media path\n", status=403)

        # Search priority: latest active montage output dir -> current match dir -> newest match subdir -> root
        search_dirs: List[Path] = []
        if self._latest_montage_dir is not None and self._latest_montage_dir.is_dir():
            search_dirs.append(self._latest_montage_dir)
        cur_match_dir = self.montage_runtime_dir / self._current_match_id
        if cur_match_dir.is_dir() and cur_match_dir not in search_dirs:
            search_dirs.append(cur_match_dir)
        if self.montage_runtime_dir.is_dir():
            subdirs = sorted(
                (p for p in self.montage_runtime_dir.iterdir() if p.is_dir()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for sd in subdirs:
                if sd not in search_dirs:
                    search_dirs.append(sd)
            search_dirs.append(self.montage_runtime_dir)

        for folder in search_dirs:
            candidate = self._safe_resolve(folder, cleaned)
            if candidate is not None and candidate.is_file():
                return self._file_response(
                    candidate,
                    cache_control="no-store",
                    range_header=range_header,
                    fallback_content_type=default_content_type,
                )

        return text_response(f"Montage media not found: {cleaned}\n", status=404)

    @staticmethod
    def _file_response(
        path: Path,
        *,
        cache_control: str,
        range_header: Optional[str] = None,
        fallback_content_type: str = "application/octet-stream",
    ) -> HttpResponse:
        suffix = path.suffix.lower()
        ctype = MIME_OVERRIDES.get(suffix)
        if not ctype:
            guessed, _ = mimetypes.guess_type(str(path))
            ctype = guessed or fallback_content_type
        data = path.read_bytes()
        total = len(data)

        if range_header and range_header.strip().lower().startswith("bytes=") and total > 0:
            spec = range_header.strip()[6:].split(",")[0].strip()
            if "-" in spec:
                start_s, end_s = spec.split("-", 1)
                try:
                    if start_s == "":
                        suffix_len = int(end_s)
                        start = max(0, total - suffix_len)
                        end = total - 1
                    else:
                        start = int(start_s)
                        end = int(end_s) if end_s else total - 1
                    if 0 <= start <= end < total:
                        chunk = data[start : end + 1]
                        return HttpResponse(
                            status=206,
                            body=chunk,
                            content_type=ctype,
                            headers={
                                "Cache-Control": cache_control,
                                "Accept-Ranges": "bytes",
                                "Content-Range": f"bytes {start}-{end}/{total}",
                            },
                        )
                    return HttpResponse(
                        status=416,
                        body=b"",
                        content_type="text/plain; charset=utf-8",
                        headers={"Content-Range": f"bytes */{total}"},
                    )
                except ValueError:
                    pass

        return HttpResponse(
            status=200,
            body=data,
            content_type=ctype,
            headers={
                "Cache-Control": cache_control,
                "Accept-Ranges": "bytes",
            },
        )
