"""Vanguard-safe Riot Replay API helper (https://127.0.0.1:2999/replay/*).

Requires ``EnableReplayApi=1`` under ``[General]`` in Riot's ``Config/game.cfg``.
Supports reading game/playback/render status and cleanly toggling spectator UI
elements (e.g., hiding native timeline/scoreboard while keeping sidebars +
minimap visible for CV).

SAFETY INVARIANT: Never seeks playback backward in live broadcast mode (seeking
breaks live spectator sync; instant replays are handled strictly by OBS Replay
Buffer).
"""
from __future__ import annotations

import threading
from typing import Any, Dict, Literal, Optional

import requests
from requests.adapters import HTTPAdapter
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class ReplayAPIClient:
    """Thread-safe read/render client for the local LoL Replay & Spectator API."""

    def __init__(
        self,
        base_url: str = "https://127.0.0.1:2999",
        timeout_s: float = 0.8,
        live_mode: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = float(timeout_s)
        self.live_mode = bool(live_mode)
        self._tls = threading.local()
        # Keep primary .session attribute for backward compatibility & detection
        self.session = self._make_session()
        self._tls.session = self.session
        self.last_error: Optional[str] = None
        self.fog_of_war_mode: Literal["all", "blue", "red"] = "all"
        self.clean_feed_hidden: bool = False

    def _make_session(self) -> requests.Session:
        sess = requests.Session()
        sess.verify = False
        sess.trust_env = False
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=0)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        return sess

    def _get_session(self) -> requests.Session:
        """Return a dedicated keep-alive Session per thread (zero cross-thread lock contention)."""
        sess = getattr(self._tls, "session", None)
        if sess is None:
            sess = self._make_session()
            self._tls.session = sess
        return sess

    def _request(self, method: str, path: str, json_body: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        sess = self._get_session()
        try:
            resp = sess.request(
                method,
                f"{self.base_url}{path}",
                json=json_body,
                timeout=(0.4, self.timeout_s),
            )
            if resp.status_code == 200:
                self.last_error = None
                return resp.json() if resp.content else {}
            self.last_error = f"HTTP {resp.status_code} on {method} {path}"
            return None
        except requests.RequestException as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return None

    def is_alive(self) -> bool:
        """Return True if the Replay API responds on /replay/game."""
        return self._request("GET", "/replay/game") is not None

    def get_game(self) -> Optional[Dict[str, Any]]:
        return self._request("GET", "/replay/game")

    def get_playback(self) -> Optional[Dict[str, Any]]:
        """Return playback state ({time, paused, speed, length, seeking})."""
        return self._request("GET", "/replay/playback")

    def get_render(self) -> Optional[Dict[str, Any]]:
        """Return current Spectator render settings (HUD toggles, cameraMode, etc.)."""
        return self._request("GET", "/replay/render")

    def set_render(self, **kwargs: Any) -> Optional[Dict[str, Any]]:
        """Update Spectator HUD toggles (e.g., interfaceTimeline=False, interfaceScoreboard=False)."""
        if not kwargs:
            return self.get_render()
        return self._request("POST", "/replay/render", json_body=kwargs)

    def configure_broadcast_hud(
        self,
        hide_native_scoreboard: bool = True,
        hide_native_top_bar: bool = False,
        hide_side_frames: bool = False,
        unlock_camera: bool = True,
        baseline_fov: float = 46.0,
    ) -> Optional[Dict[str, Any]]:
        """Apply clean Worlds-broadcast spectator defaults via official /replay/render:
        - Hides ALL clutter: native timeline, replay controls, target card, chat,
          neutral timers, quests, announcements, kill callouts, and bottom scoreboard.
        - Keeps native top gold bar (``interfaceScore=True`` by default, hidden
          underneath our opaque OBS Worlds top scorebar so exact Team Gold OCR
          reads live team gold!), native champion sidebars (``interfaceFrames=True``),
          and bottom-right minimap (``interfaceMinimap=True``) for 10Hz Rust CV.
        """
        payload: Dict[str, Any] = {
            "interfaceAll": True,
            "interfaceTimeline": False,
            "interfaceReplay": False,
            "interfaceTarget": False,
            "interfaceChat": False,
            "interfaceNeutralTimers": False,
            "interfaceQuests": False,
            "interfaceAnnounce": False,
            "interfaceKillCallouts": False,
            "interfaceFrames": not hide_side_frames,
            "interfaceMinimap": True,
            "interfaceScore": not hide_native_top_bar,
            "interfaceScoreboard": not hide_native_scoreboard,
        }
        if unlock_camera:
            payload["cameraMode"] = "top"
            payload["cameraAttached"] = False
            payload["fieldOfView"] = float(baseline_fov)
        self.clean_feed_hidden = False
        return self.set_render(**payload)

    def set_fog_of_war(
        self,
        mode: Literal["all", "blue", "red"],
        *,
        blue_anchor: Optional[str] = None,
        red_anchor: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Toggle Spectator Fog-of-War perspective via official ``/replay/render``.

        - ``"all"``: disables Fog of War (``fogOfWar=False``) to show full map vision.
        - ``"blue"`` / ``"red"``: enables Fog of War (``fogOfWar=True``) and optionally
          selects a team anchor champion if supplied (only official Replay API fields).
        """
        norm = str(mode or "all").strip().lower()
        if norm not in ("all", "blue", "red"):
            norm = "all"
        self.fog_of_war_mode = norm  # type: ignore[assignment]
        payload: Dict[str, Any] = {"fogOfWar": norm != "all"}
        if norm == "blue" and blue_anchor:
            payload["selectionName"] = str(blue_anchor)
        elif norm == "red" and red_anchor:
            payload["selectionName"] = str(red_anchor)
        return self.set_render(**payload)

    def set_clean_feed(self, hidden: bool) -> Optional[Dict[str, Any]]:
        """Toggle instant Riot Spectator Clean Feed (``interfaceAll=False`` vs broadcast HUD)."""
        self.clean_feed_hidden = bool(hidden)
        if self.clean_feed_hidden:
            return self.set_render(interfaceAll=False)
        return self.configure_broadcast_hud()

    def set_playback(self, **kwargs: Any) -> Optional[Dict[str, Any]]:
        """Update playback state — strictly refuses time seeking while live_mode=True."""
        if self.live_mode and "time" in kwargs:
            raise RuntimeError(
                "ReplayAPIClient refuses backward/manual playback seek in live_mode=True; "
                "use OBS Replay Buffer for instant replays."
            )
        return self._request("POST", "/replay/playback", json_body=kwargs)

    # ------------------------------------------------------------------ Automated Broadcast Camera Controls
    def get_camera_state(self) -> Optional[Dict[str, Any]]:
        """Return current camera render properties (selectionName, cameraAttached, cameraMode, cameraPosition)."""
        data = self.get_render()
        if not isinstance(data, dict):
            return None
        return {
            "selectionName": data.get("selectionName"),
            "cameraAttached": data.get("cameraAttached"),
            "cameraMode": data.get("cameraMode"),
            "cameraPosition": data.get("cameraPosition"),
        }

    def focus_champion(
        self,
        selection_name: str,
        *,
        attached: bool = True,
        camera_mode: str = "top",
        field_of_view: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Smoothly target & lock the Spectator camera onto a champion via Riot's official /replay/render API."""
        if not selection_name:
            return None
        payload: Dict[str, Any] = {
            "selectionName": str(selection_name),
            "cameraAttached": bool(attached),
            "cameraMode": str(camera_mode),
        }
        if field_of_view is not None:
            payload["fieldOfView"] = float(field_of_view)
        return self.set_render(**payload)

    def set_camera_position(
        self,
        x: float,
        z: float,
        *,
        y: float = 2150.0,
        field_of_view: Optional[float] = None,
        pitch_deg: float = 56.0,
    ) -> Optional[Dict[str, Any]]:
        """Move the Spectator camera smoothly to a Summoner's Rift world coordinate (x, y, z).

        Uses Riot's ``cameraMode="fps"`` with fixed overhead broadcast pitch (56 deg)
        because ``cameraMode="top"`` clamps height ``y`` at 1912u and ignores programmatic
        repositioning on attached targets. ``fps`` mode unlocks full Worlds zoom height
        (``y=2100..3100``) and 30Hz smooth gliding with zero fisheye.
        """
        payload: Dict[str, Any] = {
            "cameraMode": "fps",
            "cameraAttached": False,
            "cameraPosition": {"x": float(x), "y": float(y), "z": float(z)},
            "cameraRotation": {"x": 0.0, "y": float(pitch_deg), "z": 0.0},
        }
        if field_of_view is not None:
            payload["fieldOfView"] = float(field_of_view)
        return self.set_render(**payload)

    def set_camera_zoom(self, field_of_view: float) -> Optional[Dict[str, Any]]:
        """Adjust Worlds-style Spectator camera fieldOfView (default ~40 deg; wider ~52 deg in teamfights)."""
        return self.set_render(fieldOfView=float(field_of_view))

    def set_sequence(self, sequence: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Apply a Riot /replay/sequence keyframe track (or ``{}`` to clear)."""
        return self._request("POST", "/replay/sequence", json_body=sequence)

    def clear_sequence(self) -> Optional[Dict[str, Any]]:
        """Remove any active /replay/sequence override."""
        return self._request("POST", "/replay/sequence", json_body={})

    def enable_riot_directed_camera(self, field_of_view: float = 40.0) -> Optional[Dict[str, Any]]:
        """Hand camera control cleanly back to Riot's native Spectator / Directed Camera.

        Verified against live ``/swagger/v3/openapi.json`` (``HudCameraMode`` enum is
        ``["top", "fps", "tps", "focus", "path"]``; never send ``"focus"`` without a
        valid target as the client may drop the socket). Clears any ``/replay/sequence``
        and restores standard unattached overhead ``cameraMode="top"`` at default FOV.
        """
        try:
            self.clear_sequence()
        except Exception:
            pass
        return self.set_render(
            cameraMode="top",
            cameraAttached=False,
            selectionName="",
            fieldOfView=float(field_of_view),
        )
