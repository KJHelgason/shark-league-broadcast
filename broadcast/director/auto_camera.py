"""Vanguard-safe Automated Broadcast Camera Director (Auto-Observer).

Uses ONLY official Riot local loopback APIs + out-of-process CV telemetry:
  - Reads live action signals from:
      1. Minimap champion ``(x, y)`` positions (filtered with temporal outlier/teleport
         rejection + low-pass EMA smoothing)
      2. Sidebar champion HP% drop velocity & low-HP alerts
      3. Official Live Client Data API events (``ChampionKill``, ``DragonKill``, ``BaronKill``, ``TurretKilled``)
  - Drives the League Spectator camera via official ``POST https://127.0.0.1:2999/replay/render``
    (requires ``EnableReplayApi=1`` in ``Config/game.cfg``):
      - ``free_centroid``: dedicated 60 Hz critically-damped 2nd-order spring overhead
        Worlds camera (``cameraMode="fps"``, fixed 56 deg pitch, high-resolution 1ms
        Windows timer pacing, thread-local keep-alive HTTP session, zero deadzone jerk,
        and zero ``mode=top`` whiplash).
      - ``champion_lock``: Riot-native attached champion follow with smooth FOV hysteresis.
  - Automatically yields for ``manual_yield_s`` (default 10s) if the caster manually clicks
    the minimap or selects another champion, so the engine NEVER fights the caster's mouse.
"""
from __future__ import annotations

import ctypes
import math
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from broadcast.schema import (
    CameraDirectorState,
    DirectorMetrics,
    GameEvent,
    MatchConfig,
    PlayerFrame,
    TelemetryFrame,
)

# Summoner's Rift world size (used for free-centroid overhead framing)
MAP_WORLD_SIZE = 14870.0
DRAGON_PIT_NORM = (9866.0 / MAP_WORLD_SIZE, 4414.0 / MAP_WORLD_SIZE)
BARON_PIT_NORM = (5007.0 / MAP_WORLD_SIZE, 10471.0 / MAP_WORLD_SIZE)

# Temporal outlier / base suppression constants
OUTLIER_JUMP_NORM = 0.22       # Ignore single-frame jumps > 0.22 map units (~3270u)
OUTLIER_CONFIRM_TICKS = 4      # Require >= 4 consecutive ticks near new spot to accept teleport
OUTLIER_CONFIRM_RADIUS = 0.06  # Confirmation cluster radius (~890u)
POS_DROPOUT_HOLD_S = 3.5       # Hold last filtered position during brief CV None dropouts
LANING_BASE_SUPPRESS_S = 900.0 # Suppress base/fountain focus before 15:00 unless in combat
LANING_FRAME_RADIUS = 0.095    # Tight calm-laning framing radius (~1410u)
LANING_MAX_HEIGHT_Y = 2350.0   # Cap calm-laning overhead height (unlock 2550..3250 for fights)


def _dist(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _is_base_pos(pos: Tuple[float, float]) -> bool:
    nx, ny = float(pos[0]), float(pos[1])
    return (nx < 0.09 and ny < 0.09) or (nx > 0.91 and ny > 0.91)


def _player_team(p: Any) -> Optional[str]:
    return getattr(p, "team", None) or getattr(p, "side", None)


def _smooth_damp(
    current: float,
    target: float,
    velocity: float,
    smooth_time: float,
    max_speed: float,
    dt: float,
) -> Tuple[float, float]:
    """Critically-damped 2nd-order spring (C1 continuous velocity, zero overshoot)."""
    st = max(0.05, float(smooth_time))
    omega = 2.0 / st
    x = omega * dt
    exp_f = 1.0 / (1.0 + x + 0.48 * x * x + 0.235 * x * x * x)

    change = current - target
    max_change = max_speed * st
    if change > max_change:
        change = max_change
    elif change < -max_change:
        change = -max_change

    clamped_target = current - change
    temp = (velocity + omega * change) * dt
    new_vel = (velocity - omega * temp) * exp_f
    new_val = clamped_target + (change + temp) * exp_f

    # Prevent overshoot past original target
    if (target - current > 0.0) == (new_val > target):
        new_val = target
        new_vel = (new_val - target) / dt if dt > 1e-6 else 0.0
    return new_val, new_vel


def _smooth_damp_2d(
    cx: float,
    cz: float,
    gx: float,
    gz: float,
    vx: float,
    vz: float,
    smooth_time: float,
    max_speed: float,
    dt: float,
) -> Tuple[float, float, float, float]:
    """Isotropic 2D critically-damped spring with radial speed clamping."""
    st = max(0.05, float(smooth_time))
    omega = 2.0 / st
    x = omega * dt
    exp_f = 1.0 / (1.0 + x + 0.48 * x * x + 0.235 * x * x * x)

    dx = cx - gx
    dz = cz - gz
    d = math.hypot(dx, dz)
    max_change = max_speed * st
    if d > max_change and d > 1e-6:
        scale = max_change / d
        dx *= scale
        dz *= scale

    tx = cx - dx
    tz = cz - dz
    temp_x = (vx + omega * dx) * dt
    temp_z = (vz + omega * dz) * dt
    nvx = (vx - omega * temp_x) * exp_f
    nvz = (vz - omega * temp_z) * exp_f
    nx = tx + (dx + temp_x) * exp_f
    nz = tz + (dz + temp_z) * exp_f

    # Radial velocity cap so sudden goal shifts never spike speed
    spd = math.hypot(nvx, nvz)
    if spd > max_speed and spd > 1e-6:
        s = max_speed / spd
        nvx *= s
        nvz *= s
    return nx, nz, nvx, nvz


class AutoCameraDirector:
    """Broadcast-grade automated camera director targeting Riot ``/replay/render``."""

    def __init__(
        self,
        replay_api: Optional[Any] = None,
        *,
        enabled: bool = True,
        mode: str = "champion_lock",
        min_dwell_s: float = 6.0,
        fight_min_dwell_s: float = 3.0,
        lull_rotate_s: float = 14.0,
        manual_yield_s: float = 10.0,
        min_post_interval_s: float = 0.09,
        deadly_window_s: float = 2.5,
        deadly_snap_cooldown_s: float = 1.8,
        max_pan_step_u: float = 220.0,
        pan_deadzone_u: float = 90.0,
        glide_hz: float = 60.0,
    ) -> None:
        self.replay_api = replay_api
        self.enabled = bool(enabled)
        self.mode = mode if mode in ("champion_lock", "free_centroid") else "champion_lock"
        self.min_dwell_s = float(min_dwell_s)
        self.fight_min_dwell_s = float(fight_min_dwell_s)
        self.lull_rotate_s = float(lull_rotate_s)
        self.manual_yield_s = float(manual_yield_s)
        self.min_post_interval_s = float(min_post_interval_s)
        self.deadly_window_s = float(deadly_window_s)
        self.deadly_snap_cooldown_s = float(deadly_snap_cooldown_s)
        self.max_pan_step_u = float(max_pan_step_u)
        self.pan_deadzone_u = float(pan_deadzone_u)
        self.glide_hz = max(30.0, min(120.0, float(glide_hz)))

        self._prev_hp: Dict[str, float] = {}
        self._hp_history: Dict[str, List[Tuple[float, float]]] = {}
        self._last_deadly_snap_s: float = -999.0
        self._last_shown_at: Dict[str, float] = {}
        self._recent_kill_target: Optional[str] = None
        self._recent_kill_until_s: float = -1.0
        self._recent_kill_reason: str = ""

        # Per-champion temporal position filter state:
        #   _filt_pos[sel] = (nx, ny, last_seen_t)
        #   _outlier_cand[sel] = (cand_nx, cand_ny, consecutive_ticks)
        self._filt_pos: Dict[str, Tuple[float, float, float]] = {}
        self._outlier_cand: Dict[str, Tuple[float, float, int]] = {}

        self._current_target: Optional[str] = None
        self._current_champ: Optional[str] = None
        self._current_role: Optional[str] = None
        self._current_team: Optional[str] = None
        self._target_since_s: float = -999.0
        self._last_post_s: float = -999.0
        self._yield_until_s: float = -1.0
        self._last_sent_selection: Optional[str] = None
        self._last_sent_fov: float = 46.0
        self._target_fov: float = 46.0
        self._zoom_hold_until_s: float = -1.0

        # 2nd-order critically-damped spring state (position + velocity)
        self._smooth_cam_x: Optional[float] = None
        self._smooth_cam_z: Optional[float] = None
        self._smooth_cam_y: float = 2150.0
        self._vel_x: float = 0.0
        self._vel_y: float = 0.0
        self._vel_z: float = 0.0
        self._vel_fov: float = 0.0
        self._goal_x: Optional[float] = None
        self._goal_z: Optional[float] = None
        self._goal_y: float = 2150.0
        self._goal_fov: float = 46.0
        self._goal_in_fight: bool = False
        self._snap_pending: bool = False
        self._glide_lock = threading.Lock()
        self._glide_stop = threading.Event()
        self._glide_thread: Optional[threading.Thread] = None
        self._last_render_poll_s: float = -999.0
        self._replay_connected: bool = False
        self._last_reason: str = "Auto-Camera armed"
        self._last_scores: Dict[str, float] = {}

        # Launch silky 60Hz critically-damped camera glide loop for real Riot ReplayAPIClient
        if self.replay_api is not None and hasattr(self.replay_api, "session"):
            self._glide_thread = threading.Thread(
                target=self._glide_loop,
                name="auto-camera-60hz",
                daemon=True,
            )
            self._glide_thread.start()

    def stop(self) -> None:
        self._glide_stop.set()

    def _glide_loop(self) -> None:
        """Dedicated 60 Hz critically-damped 2nd-order spring Worlds camera glide loop.

        Uses Windows 1ms multimedia timer resolution (``timeBeginPeriod(1)``) +
        hybrid sleep/yield pacing so HTTP updates land at rock-steady 16.67ms
        intervals matching 60 FPS stream output 1-to-1 with zero staircase judder.
        """
        winmm = None
        if sys.platform == "win32":
            try:
                winmm = ctypes.windll.winmm
                winmm.timeBeginPeriod(1)
            except Exception:
                winmm = None

        period = 1.0 / self.glide_hz
        last_tick = time.perf_counter()
        try:
            while not self._glide_stop.is_set():
                now = time.perf_counter()
                dt = max(0.004, min(0.08, now - last_tick))
                last_tick = now
                try:
                    if self.enabled and self.mode == "free_centroid" and self.replay_api is not None:
                        with self._glide_lock:
                            gx, gy, gz, gfov = self._goal_x, self._goal_y, self._goal_z, self._goal_fov
                            in_fight = self._goal_in_fight
                            snap = self._snap_pending
                            self._snap_pending = False
                            cx, cy, cz = self._smooth_cam_x, self._smooth_cam_y, self._smooth_cam_z
                            vx, vy, vz = self._vel_x, self._vel_y, self._vel_z
                            cfov, vfov = self._last_sent_fov, self._vel_fov

                        if gx is not None and gz is not None:
                            moved = False
                            if (snap and (cx is None or cz is None or math.hypot(gx - cx, gz - cz) > 2400.0)) or cx is None or cz is None:
                                cx, cy, cz, cfov = gx, gy, gz, gfov
                                vx = vy = vz = vfov = 0.0
                                moved = True
                            else:
                                dist = math.hypot(gx - cx, gz - cz)
                                dy = gy - cy
                                df = gfov - cfov
                                if dist > 3800.0:
                                    # Clean broadcast cut to another lane / objective
                                    cx, cy, cz, cfov = gx, gy, gz, gfov
                                    vx = vy = vz = vfov = 0.0
                                    moved = True
                                else:
                                    spd = math.hypot(vx, vz)
                                    at_rest = (
                                        dist < 3.0
                                        and spd < 10.0
                                        and abs(dy) < 2.0
                                        and abs(vy) < 8.0
                                        and abs(df) < 0.05
                                    )
                                    if not at_rest:
                                        pan_st = 0.34 if in_fight else 0.68
                                        pan_max = 3000.0 if in_fight else 1700.0
                                        cx, cz, vx, vz = _smooth_damp_2d(
                                            cx, cz, gx, gz, vx, vz, pan_st, pan_max, dt
                                        )
                                        y_st = 0.48 if dy > 0.0 else 0.90
                                        y_max = 700.0 if dy > 0.0 else 360.0
                                        cy, vy = _smooth_damp(cy, gy, vy, y_st, y_max, dt)
                                        cfov, vfov = _smooth_damp(cfov, gfov, vfov, 0.55, 16.0, dt)
                                        moved = True
                                    else:
                                        vx = vy = vz = vfov = 0.0

                            if moved and cx is not None and cz is not None:
                                res = self.replay_api.set_camera_position(
                                    cx,
                                    cz,
                                    y=cy,
                                    field_of_view=round(cfov, 2),
                                )
                                if res is not None:
                                    with self._glide_lock:
                                        self._smooth_cam_x = cx
                                        self._smooth_cam_y = cy
                                        self._smooth_cam_z = cz
                                        self._vel_x = vx
                                        self._vel_y = vy
                                        self._vel_z = vz
                                        self._last_sent_fov = cfov
                                        self._vel_fov = vfov
                                        self._replay_connected = True
                except Exception:
                    pass

                # Precision hybrid sleep to hit exact 16.67ms frame cadence
                target_next = now + period
                rem = target_next - time.perf_counter()
                if rem > 0.0025:
                    self._glide_stop.wait(rem - 0.0015)
                while not self._glide_stop.is_set() and time.perf_counter() < target_next:
                    time.sleep(0)
        finally:
            if winmm is not None:
                try:
                    winmm.timeEndPeriod(1)
                except Exception:
                    pass

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        if not self.enabled:
            self._last_reason = "Auto-Camera disabled"

    def set_mode(self, mode: str) -> None:
        if mode in ("champion_lock", "free_centroid"):
            self.mode = mode

    def trigger_manual_yield(self, t_game_s: float, duration_s: Optional[float] = None) -> None:
        self._yield_until_s = t_game_s + float(duration_s if duration_s is not None else self.manual_yield_s)
        self._last_reason = "Yielded to caster mouse"

    def force_focus(self, player_name: str, frame: Optional[TelemetryFrame] = None) -> bool:
        """Manually focus a specific player/champion from Companion Deck."""
        target = None
        if frame is not None:
            low = player_name.strip().lower()
            for p in frame.players:
                if low in (
                    p.display_name.lower(),
                    p.riot_id.lower(),
                    p.champion.lower(),
                    p.role.lower(),
                ):
                    target = p
                    break
        sel = (target.riot_id.split("#")[0] if target and target.riot_id else None) or (
            target.display_name if target else player_name
        )
        t_now = frame.t_game_s if frame is not None else 0.0
        self._current_target = sel
        self._current_champ = target.champion if target else None
        self._current_role = target.role if target else None
        self._current_team = _player_team(target) if target else None
        self._target_since_s = t_now
        self._last_reason = f"Manual focus: {sel}"
        if self.mode == "free_centroid" and target is not None:
            pos = self._get_filtered_pos(sel, target.pos_norm, t_now, alive=not target.is_dead, in_fight=True)
            if pos is not None:
                self._send_framed_group([pos], t_now, in_fight=False, teamfight_active=False, force=True)
                return True
        self._send_focus(sel, t_now, force=True)
        return True

    def reset(self) -> None:
        self._prev_hp.clear()
        self._hp_history.clear()
        self._filt_pos.clear()
        self._outlier_cand.clear()
        self._last_deadly_snap_s = -999.0
        self._last_shown_at.clear()
        self._recent_kill_target = None
        self._recent_kill_until_s = -1.0
        self._current_target = None
        self._current_champ = None
        self._current_role = None
        self._current_team = None
        self._target_since_s = -999.0
        self._last_post_s = -999.0
        self._yield_until_s = -1.0
        self._last_sent_selection = None
        self._last_sent_fov = 46.0
        self._target_fov = 46.0
        self._zoom_hold_until_s = -1.0
        with self._glide_lock:
            self._smooth_cam_x = None
            self._smooth_cam_z = None
            self._smooth_cam_y = 2150.0
            self._vel_x = 0.0
            self._vel_y = 0.0
            self._vel_z = 0.0
            self._vel_fov = 0.0
            self._goal_x = None
            self._goal_z = None
            self._goal_y = 2150.0
            self._goal_fov = 46.0
            self._goal_in_fight = False
            self._snap_pending = False
        self._last_scores.clear()
        self._last_reason = "Auto-Camera armed"

    def _selection_key(self, p: PlayerFrame) -> str:
        # Riot /replay/render selectionName accepts Summoner / GameName (strip #TAG if present)
        raw = (p.riot_id or p.display_name or p.champion or "").strip()
        return raw.split("#", 1)[0].strip() or p.display_name or p.champion

    def _get_filtered_pos(
        self,
        sel: str,
        raw_pos: Optional[Sequence[float]],
        t_game_s: float,
        *,
        alive: bool,
        in_fight: bool,
    ) -> Optional[Tuple[float, float]]:
        """Apply temporal outlier/teleport rejection + EMA low-pass smoothing to minimap ``pos_norm``.

        - Ignores single-frame jumps ``> 0.22`` normalized units (~3270u) unless confirmed
          for ``>= 4`` consecutive ticks (prevents CV false matches at Red Base / turrets).
        - Holds last valid filtered position up to ``3.5s`` during brief ``None`` dropouts
          so overlapping minimap icons never trigger camera dropouts or ``mode=top`` whiplash.
        """
        if not alive:
            self._filt_pos.pop(sel, None)
            self._outlier_cand.pop(sel, None)
            return None

        prev = self._filt_pos.get(sel)
        if raw_pos is None or len(raw_pos) < 2:
            if prev is not None and 0.0 <= (t_game_s - prev[2]) <= POS_DROPOUT_HOLD_S:
                return (prev[0], prev[1])
            return None

        rx = max(0.0, min(1.0, float(raw_pos[0])))
        ry = max(0.0, min(1.0, float(raw_pos[1])))

        if prev is None or t_game_s < prev[2]:
            # First observation (or time rewound): initialize cleanly
            self._filt_pos[sel] = (rx, ry, t_game_s)
            self._outlier_cand.pop(sel, None)
            return (rx, ry)

        fx, fy, _last_t = prev
        jump = _dist((fx, fy), (rx, ry))
        if jump > OUTLIER_JUMP_NORM:
            cand = self._outlier_cand.get(sel)
            if cand is not None and _dist((cand[0], cand[1]), (rx, ry)) <= OUTLIER_CONFIRM_RADIUS:
                streak = cand[2] + 1
                if streak >= OUTLIER_CONFIRM_TICKS:
                    # Confirmed genuine recall / TP / respawn -> accept smoothly
                    self._filt_pos[sel] = (rx, ry, t_game_s)
                    self._outlier_cand.pop(sel, None)
                    return (rx, ry)
                self._outlier_cand[sel] = (0.5 * (cand[0] + rx), 0.5 * (cand[1] + ry), streak)
            else:
                self._outlier_cand[sel] = (rx, ry, 1)
            # Reject unconfirmed outlier jump; hold previous filtered coordinate
            return (fx, fy)

        # Normal continuous motion: clear outlier state and apply adaptive EMA
        # (gentle 0.28 for <= 0.03 minimap pixel shimmer; responsive up to 0.85 for real dashes/walks)
        self._outlier_cand.pop(sel, None)
        if jump <= 0.03:
            alpha = 0.45 if in_fight else 0.28
        else:
            t_ramp = min(1.0, (jump - 0.03) / 0.09)
            base_a = 0.45 if in_fight else 0.28
            alpha = base_a + (0.85 - base_a) * t_ramp
        nx = fx + alpha * (rx - fx)
        ny = fy + alpha * (ry - fy)
        self._filt_pos[sel] = (nx, ny, t_game_s)
        return (nx, ny)

    def _check_manual_caster_takeover(self, t_game_s: float) -> None:
        """Detect if the caster manually clicked another champ or dragged the camera."""
        if self.replay_api is None or (t_game_s - self._last_render_poll_s) < 2.5:
            return
        self._last_render_poll_s = t_game_s
        try:
            cam = self.replay_api.get_camera_state()
        except Exception:
            cam = None
        if not cam:
            self._replay_connected = False
            return
        self._replay_connected = True
        if self.mode == "free_centroid":
            pos = cam.get("cameraPosition")
            with self._glide_lock:
                sx, sz = self._smooth_cam_x, self._smooth_cam_z
                gx, gz = self._goal_x, self._goal_z
            if (
                isinstance(pos, dict)
                and sx is not None
                and sz is not None
                and (t_game_s - self._last_post_s) > 0.6
            ):
                lx = float(pos.get("x") or 0.0)
                lz = float(pos.get("z") or 0.0)
                d_smooth = math.hypot(lx - sx, lz - sz)
                d_goal = math.hypot(lx - gx, lz - gz) if (gx is not None and gz is not None) else d_smooth
                if min(d_smooth, d_goal) > 1600.0:
                    self._yield_until_s = t_game_s + self.manual_yield_s
                    self._last_reason = "Yielded to caster mouse"
                    with self._glide_lock:
                        self._goal_x = None
                        self._goal_z = None
            return
        live_sel = str(cam.get("selectionName") or "").strip()
        if (
            self._last_sent_selection
            and live_sel
            and live_sel.lower() != self._last_sent_selection.lower()
            and (t_game_s - self._last_post_s) > 1.2
        ):
            self._yield_until_s = t_game_s + self.manual_yield_s
            self._last_sent_selection = live_sel
            self._last_reason = f"Yielded to caster ({live_sel})"

    def _send_focus(
        self,
        selection_name: str,
        t_game_s: float,
        *,
        force: bool = False,
        field_of_view: Optional[float] = None,
    ) -> None:
        if self.replay_api is None:
            return
        if not force and (t_game_s - self._last_post_s) < self.min_post_interval_s:
            return
        try:
            kwargs: Dict[str, Any] = {"attached": True, "camera_mode": "top"}
            if field_of_view is not None:
                kwargs["field_of_view"] = field_of_view
            res = self.replay_api.focus_champion(selection_name, **kwargs)
            self._replay_connected = res is not None
            if res is not None:
                self._last_sent_selection = selection_name
                if field_of_view is not None:
                    self._last_sent_fov = float(field_of_view)
                self._last_post_s = t_game_s
        except Exception:
            self._replay_connected = False

    def _apply_fov_hysteresis(self, desired_fov: float, t_game_s: float, *, instant: bool = False) -> float:
        """Smoothly ramp FOV (cinematic pull-out for fights, slow gentle ease-in after 4s hold)."""
        if desired_fov >= self._target_fov + 1.5:
            self._target_fov = desired_fov
            self._zoom_hold_until_s = t_game_s + 4.0
        elif desired_fov < self._target_fov - 1.5 and t_game_s >= self._zoom_hold_until_s:
            self._target_fov = desired_fov

        if instant:
            return round(self._target_fov, 1)

        diff = self._target_fov - self._last_sent_fov
        if abs(diff) <= 0.25:
            return round(self._last_sent_fov, 1)
        max_step = 1.5 if diff > 0.0 else 0.6
        step = max(-max_step, min(max_step, diff))
        return round(self._last_sent_fov + step, 1)

    def _send_framed_group(
        self,
        pts_norm: Sequence[Tuple[float, float]],
        t_game_s: float,
        *,
        weights: Optional[Sequence[float]] = None,
        in_fight: bool = False,
        teamfight_active: bool = False,
        force: bool = False,
    ) -> None:
        """Frame 1+ champions with true Worlds overhead height & 60Hz critically-damped glide.

        Uses Riot's ``cameraMode="fps"`` with fixed overhead broadcast pitch (56 deg):
          - Calm laning height is strictly capped at ``y <= 2350u`` (tight Worlds lane feel).
          - Real skirmishes/deadly fights unlock ``2550..2950u``; 5v5 teamfights unlock ``2950..3250u``.
          - Soft distance weights prevent centroid popping when a champion enters/leaves radius.
          - Live runs feed the dedicated 60Hz critically-damped spring thread; unit-test stubs run synchronously.
        """
        if self.replay_api is None or not pts_norm:
            return
        xs = [max(0.03, min(0.97, float(pt[0]))) * MAP_WORLD_SIZE for pt in pts_norm]
        zs = [max(0.03, min(0.97, float(pt[1]))) * MAP_WORLD_SIZE for pt in pts_norm]
        if weights and len(weights) == len(xs):
            ws = [max(0.0, float(w)) for w in weights]
            w_sum = sum(ws)
            if w_sum > 1e-6:
                cx = sum(x * w for x, w in zip(xs, ws)) / w_sum
                cz = sum(z * w for z, w in zip(zs, ws)) / w_sum
                # Weighted bounding span so edge-weighted champs slide zoom smoothly
                eff_xs = [cx + (x - cx) * min(1.0, w) for x, w in zip(xs, ws)]
                eff_zs = [cz + (z - cz) * min(1.0, w) for z, w in zip(zs, ws)]
                span_x = (max(eff_xs) - min(eff_xs)) * 1.40 + 1150.0
                span_z = (max(eff_zs) - min(eff_zs)) * 1.52 + 880.0
            else:
                cx, cz = xs[0], zs[0]
                span_x, span_z = 1150.0, 880.0
        else:
            cx = 0.5 * (min(xs) + max(xs))
            cz = 0.5 * (min(zs) + max(zs))
            span_x = (max(xs) - min(xs)) * 1.40 + 1150.0
            span_z = (max(zs) - min(zs)) * 1.52 + 880.0

        desired_fov = 48.0 if teamfight_active else (47.0 if in_fight else 46.0)
        fov_scale = math.tan(math.radians(desired_fov * 0.5)) / math.tan(math.radians(20.0))
        req_y_x = span_x / (1.727 * fov_scale)
        req_y_z = span_z / (1.000 * fov_scale)
        base_y = 2850.0 if teamfight_active else (2550.0 if in_fight else 2150.0)
        max_y = 3050.0 if teamfight_active else (2800.0 if in_fight else LANING_MAX_HEIGHT_Y)
        raw_y = max(base_y, min(max_y, max(req_y_x, req_y_z)))

        # Reset height hold on cross-map broadcast cuts so a cut from a wide teamfight
        # to a calm 1v1 lane immediately lands at tight Worlds laning height
        if self._smooth_cam_x is not None and self._smooth_cam_z is not None:
            est_cam_z = max(-800.0, cz - raw_y * 0.6745)
            if math.hypot(cx - self._smooth_cam_x, est_cam_z - self._smooth_cam_z) > 2400.0:
                self._zoom_hold_until_s = -1.0

        # Zoom-out immediately for action, hold height 4s before gently easing back in
        if raw_y >= self._goal_y + 100.0:
            self._zoom_hold_until_s = t_game_s + 4.0
            target_y = raw_y
        elif raw_y < self._goal_y - 100.0 and t_game_s < self._zoom_hold_until_s:
            target_y = min(max_y, self._goal_y)
        else:
            target_y = raw_y

        # Pitch-compensated camera Z: ground center sits 0.6745 * y north of camera at 56 deg pitch
        cam_z = max(-800.0, cz - target_y * 0.6745)

        # Live path: hand off to the 60Hz critically-damped spring thread!
        if self._glide_thread is not None:
            with self._glide_lock:
                self._goal_x = cx
                self._goal_y = target_y
                self._goal_z = cam_z
                self._goal_fov = desired_fov
                self._goal_in_fight = bool(in_fight or teamfight_active)
                if force:
                    self._snap_pending = True
            self._last_post_s = t_game_s
            return

        # Synchronous path (unit tests / mock ReplayAPI)
        if not force and (t_game_s - self._last_post_s) < self.min_post_interval_s:
            return
        is_cut = False
        if force or self._smooth_cam_x is None or self._smooth_cam_z is None:
            self._smooth_cam_x, self._smooth_cam_z, self._smooth_cam_y = cx, cam_z, target_y
            self._vel_x = self._vel_y = self._vel_z = 0.0
            is_cut = True
        else:
            dx = cx - self._smooth_cam_x
            dz = cam_z - self._smooth_cam_z
            dist = math.hypot(dx, dz)
            if dist > 3800.0:
                self._smooth_cam_x, self._smooth_cam_z, self._smooth_cam_y = cx, cam_z, target_y
                self._vel_x = self._vel_y = self._vel_z = 0.0
                is_cut = True
            elif dist < self.pan_deadzone_u and abs(desired_fov - self._last_sent_fov) < 0.8 and abs(target_y - self._smooth_cam_y) < 35.0:
                return
            elif dist > 1e-3:
                step = min(dist * 0.16, self.max_pan_step_u)
                self._smooth_cam_x += dx * (step / dist)
                self._smooth_cam_z += dz * (step / dist)
                self._smooth_cam_y += 0.16 * (target_y - self._smooth_cam_y)
            else:
                self._smooth_cam_y += 0.16 * (target_y - self._smooth_cam_y)

        target_fov = self._apply_fov_hysteresis(desired_fov, t_game_s, instant=is_cut)
        try:
            res = self.replay_api.set_camera_position(
                self._smooth_cam_x,
                self._smooth_cam_z,
                y=self._smooth_cam_y,
                field_of_view=target_fov,
            )
            self._replay_connected = res is not None
            if res is not None:
                self._last_sent_fov = target_fov
                self._last_post_s = t_game_s
        except Exception:
            self._replay_connected = False

    def update(
        self,
        frame: TelemetryFrame,
        events: Sequence[GameEvent],
        metrics: DirectorMetrics,
        config: MatchConfig,
    ) -> CameraDirectorState:
        """Score all 10 champions and smoothly steer the Spectator camera."""
        t = float(frame.t_game_s)
        players = list(frame.players or [])

        # Ingest high-priority live events (kills, objectives); ignore stale backlog on mid-game join
        for ev in events:
            if (t - float(ev.t_game_s)) > 8.0:
                continue
            en = ev.event_name
            pl = ev.payload or {}
            if en == "ChampionKill":
                killer = str(pl.get("KillerName") or "").split("#", 1)[0].strip()
                victim = str(pl.get("VictimName") or "").split("#", 1)[0].strip()
                if killer or victim:
                    self._recent_kill_target = killer or victim
                    self._recent_kill_until_s = t + 4.5
                    self._recent_kill_reason = f"Kill action: {killer or victim}"
            elif en in ("DragonKill", "BaronKill", "HeraldKill", "HordeKill"):
                killer = str(pl.get("KillerName") or "").split("#", 1)[0].strip()
                if killer:
                    self._recent_kill_target = killer
                    self._recent_kill_until_s = t + 5.0
                    self._recent_kill_reason = f"Objective secure: {en.replace('Kill', '')}"

        if not self.enabled or not players:
            return self.state(t)

        # Check manual caster override
        self._check_manual_caster_takeover(t)
        if t < self._yield_until_s:
            return self.state(t)

        # Compute per-champion action & interest scores
        in_fight = metrics.fight_state in ("TEAMFIGHT_ACTIVE", "SKIRMISH_CANDIDATE") or metrics.combat_intensity >= 0.35
        featured_team = (config.featured_team or "").strip().lower()
        featured_player = (config.featured_player or "").strip().lower()
        featured_side = (
            "blue"
            if featured_team and featured_team in (config.blue_team.name.lower(), config.blue_team.tag.lower())
            else ("red" if featured_team and featured_team in (config.red_team.name.lower(), config.red_team.tag.lower()) else "")
        )

        # Pass 0: filter minimap positions (outlier/teleport rejection + EMA + dropout hold)
        filt_by_sel: Dict[str, Optional[Tuple[float, float]]] = {}
        blue_pos: List[Tuple[PlayerFrame, Tuple[float, float]]] = []
        red_pos: List[Tuple[PlayerFrame, Tuple[float, float]]] = []
        for p in players:
            sel = self._selection_key(p)
            fpos = self._get_filtered_pos(sel, p.pos_norm, t, alive=not p.is_dead, in_fight=in_fight)
            filt_by_sel[sel] = fpos
            if fpos is not None and not p.is_dead:
                if _player_team(p) == "blue":
                    blue_pos.append((p, fpos))
                elif _player_team(p) == "red":
                    red_pos.append((p, fpos))

        # Pass 1: rolling 2.5s HP burst detection for instant deadly-fight snapping
        burst_drops: Dict[str, float] = {}
        tick_drops: Dict[str, float] = {}
        single_deadly: set[str] = set()
        bursting_champs: List[Tuple[str, PlayerFrame, float]] = []

        for p in players:
            sel = self._selection_key(p)
            if p.is_dead:
                self._prev_hp[sel] = 0.0
                self._hp_history[sel] = []
                continue

            hp_now = float(p.hp_pct)
            # Occlusion guard: a living champion cannot have 0% HP (window/popup covering sidebar)
            if hp_now <= 0.02:
                hp_now = self._prev_hp.get(sel, 1.0)
            hp_prev = self._prev_hp.get(sel, hp_now)
            tick_drops[sel] = max(0.0, hp_prev - hp_now)
            self._prev_hp[sel] = hp_now

            hist = self._hp_history.get(sel, [])
            if hist and t < hist[-1][0]:
                hist = []
            cutoff = t - self.deadly_window_s
            hist = [(ts, hv) for ts, hv in hist if ts >= cutoff]
            hist.append((t, hp_now))
            self._hp_history[sel] = hist

            peak_hp = max(hv for _, hv in hist)
            b_drop = max(0.0, peak_hp - hp_now)
            burst_drops[sel] = b_drop

            p_team = _player_team(p)
            enemies = red_pos if p_team == "blue" else blue_pos
            pos = filt_by_sel.get(sel)
            if pos is not None and enemies:
                has_enemy_near = any(_dist(pos, ep) <= 0.18 for _, ep in enemies)
            else:
                has_enemy_near = True

            if has_enemy_near:
                if (b_drop >= 0.25 and hp_now <= 0.38) or (b_drop >= 0.38 and hp_now <= 0.55):
                    single_deadly.add(sel)
            elif b_drop >= 0.35 and hp_now <= 0.25:
                single_deadly.add(sel)

            if (b_drop >= 0.16 and hp_now <= 0.50) or (b_drop >= 0.25 and hp_now <= 0.62):
                bursting_champs.append((sel, p, b_drop))

        # Detect mutual deadly fights
        mutual_deadly: Dict[str, PlayerFrame] = {}
        for i in range(len(bursting_champs)):
            sel_a, pa, _ = bursting_champs[i]
            team_a = _player_team(pa)
            pos_a = filt_by_sel.get(sel_a)
            for j in range(i + 1, len(bursting_champs)):
                sel_b, pb, _ = bursting_champs[j]
                if _player_team(pb) == team_a:
                    continue
                pos_b = filt_by_sel.get(sel_b)
                if pos_a is not None and pos_b is not None:
                    if _dist(pos_a, pos_b) > 0.18:
                        continue
                elif min(float(pa.hp_pct), float(pb.hp_pct)) > 0.45:
                    continue
                mutual_deadly.setdefault(sel_a, pb)
                mutual_deadly.setdefault(sel_b, pa)

        scored: List[Tuple[float, PlayerFrame, str, bool]] = []
        scores_map: Dict[str, float] = {}
        fight_cluster_pts: List[Tuple[float, float]] = []

        for p in players:
            sel = self._selection_key(p)
            if p.is_dead:
                scores_map[p.display_name] = 0.0
                continue

            hp_now = float(p.hp_pct)
            hp_drop = tick_drops.get(sel, 0.0)
            b_drop = burst_drops.get(sel, 0.0)
            is_deadly = False
            pos = filt_by_sel.get(sel)

            score = 0.15
            reason = f"Lane view · {p.display_name} ({p.champion})"

            # 1. Recent kill / objective secure priority
            if self._recent_kill_target and t <= self._recent_kill_until_s:
                if sel.lower() == self._recent_kill_target.lower() or p.display_name.lower() == self._recent_kill_target.lower():
                    score += 3.2
                    reason = self._recent_kill_reason

            # 2. Deadly sudden-burst fight detection (highest snap priority!)
            if sel in mutual_deadly:
                partner = mutual_deadly[sel]
                score += 4.6 + max(0.0, 0.50 - hp_now) * 1.5
                is_deadly = True
                reason = (
                    f"Deadly fight · {p.display_name} ({int(round(hp_now * 100))}%) "
                    f"vs {partner.display_name} ({int(round(float(partner.hp_pct) * 100))}%)"
                )
            elif sel in single_deadly:
                score += 4.0 + max(0.0, 0.45 - hp_now) * 1.5
                is_deadly = True
                reason = f"Deadly burst · {p.display_name} ({int(round(hp_now * 100))}% HP)"
            else:
                if hp_drop >= 0.04 or b_drop >= 0.12:
                    score += min(2.4, max(hp_drop * 10.0, b_drop * 6.5))
                    reason = f"Active combat · {p.display_name} ({p.champion})"
                if hp_now < 0.45:
                    score += (0.45 - hp_now) * 1.8

            # 3. Cross-team proximity (filtered minimap CV)
            p_team = _player_team(p)
            enemies = red_pos if p_team == "blue" else blue_pos
            if pos is not None and enemies:
                near_enemies = sum(1 for _, ep in enemies if _dist(pos, ep) <= 0.12)
                close_enemies = sum(1 for _, ep in enemies if _dist(pos, ep) <= 0.07)
                if near_enemies > 0:
                    score += 0.9 * min(near_enemies, 3) + 0.55 * min(close_enemies, 2)
                    if near_enemies >= 2 or in_fight:
                        fight_cluster_pts.append(pos)
                        if not is_deadly:
                            reason = f"Teamfight focus · {p.display_name} ({p.champion})"
                    elif near_enemies == 1 and not is_deadly:
                        reason = f"Skirmish / trade · {p.display_name} ({p.champion})"

                # 4. Objective pit presence when Dragon / Baron / Grubs / Herald is alive
                obj = frame.objectives
                if obj.next_drake_eta_s <= 15.0 and _dist(pos, DRAGON_PIT_NORM) <= 0.14:
                    score += 0.85
                    if not in_fight and not is_deadly:
                        reason = f"Dragon pit · {p.display_name} ({p.champion})"
                if obj.top_pit_eta_s <= 15.0 and _dist(pos, BARON_PIT_NORM) <= 0.14:
                    score += 0.95
                    if not in_fight and not is_deadly:
                        reason = f"{obj.top_pit_type.title()} pit · {p.display_name} ({p.champion})"

            # 4b. Suppress base / fountain focus during laning (< 15:00) unless active combat there
            if (
                pos is not None
                and t < LANING_BASE_SUPPRESS_S
                and _is_base_pos(pos)
                and not is_deadly
                and hp_drop < 0.04
                and b_drop < 0.12
            ):
                score = max(0.01, score - 1.5)

            # 5. Subtle spotlight bias for featured team (Whisky) & carry roles during calm lulls
            if not in_fight and not is_deadly:
                if featured_side and p_team == featured_side:
                    score += 0.18
                if featured_player and (featured_player in p.display_name.lower() or featured_player in p.riot_id.lower()):
                    score += 0.12
                since_shown = t - self._last_shown_at.get(sel, -30.0)
                score += min(0.55, max(0.0, since_shown / 35.0))
                if p.role == "JUNGLE":
                    score += 0.10

            scores_map[p.display_name] = round(score, 2)
            scored.append((score, p, reason, is_deadly))

        self._last_scores = scores_map
        if not scored:
            return self.state(t)

        scored.sort(key=lambda item: item[0], reverse=True)
        best_score, best_player, best_reason, best_is_deadly = scored[0]
        best_sel = self._selection_key(best_player)

        dwell = max(0.0, t - self._target_since_s)
        cur_score = 0.0
        cur_player: Optional[PlayerFrame] = None
        for sc, pl, _, _ in scored:
            if self._selection_key(pl) == self._current_target:
                cur_score = sc
                cur_player = pl
                break

        # Decide whether to switch camera target (anti-jitter hysteresis + instant deadly-fight snap)
        should_switch = False
        instant_snap = False
        if self._current_target is None:
            should_switch = True
            instant_snap = best_is_deadly
        elif cur_score <= 0.0:
            should_switch = True
            instant_snap = best_is_deadly
        elif best_is_deadly and (t - self._last_deadly_snap_s) >= self.deadly_snap_cooldown_s:
            cam_far = False
            bpos = filt_by_sel.get(best_sel)
            if self.mode == "free_centroid" and bpos is not None and self._smooth_cam_x is not None and self._smooth_cam_z is not None:
                bx = bpos[0] * MAP_WORLD_SIZE
                bz = bpos[1] * MAP_WORLD_SIZE
                cam_far = math.hypot(bx - self._smooth_cam_x, bz - self._smooth_cam_z) > 2200.0
            if best_sel != self._current_target or cam_far:
                should_switch = True
                instant_snap = True
                self._last_deadly_snap_s = t
        elif best_sel != self._current_target:
            if in_fight and dwell >= self.fight_min_dwell_s and best_score >= cur_score + 0.65:
                should_switch = True
            elif best_score >= 2.6 and dwell >= 1.5 and best_score >= cur_score + 0.8:
                should_switch = True
            elif dwell >= self.min_dwell_s and best_score >= cur_score + 0.45:
                should_switch = True
            elif not in_fight and dwell >= self.lull_rotate_s:
                should_switch = True

        teamfight_active = metrics.fight_state == "TEAMFIGHT_ACTIVE"
        fight_framing = in_fight or best_is_deadly
        raw_lock_fov = 58.0 if teamfight_active else (53.0 if fight_framing else 46.0)
        lock_fov = (
            self._apply_fov_hysteresis(raw_lock_fov, t, instant=should_switch)
            if self.mode == "champion_lock"
            else raw_lock_fov
        )

        # Build nearby active cluster around anchor champion with tight calm-laning rules
        anchor_player = best_player if (should_switch or cur_player is None) else cur_player
        anchor_sel = self._selection_key(anchor_player)
        anchor_pos = filt_by_sel.get(anchor_sel)
        anchor_deadly = best_is_deadly if (anchor_player is best_player) else False
        anchor_team = _player_team(anchor_player)

        framed_pts: List[Tuple[float, float]] = []
        framed_weights: List[float] = []

        if anchor_deadly and anchor_pos is not None:
            framed_pts.append(anchor_pos)
            framed_weights.append(1.0)
            for pl in players:
                if pl is anchor_player or pl.is_dead:
                    continue
                pp = filt_by_sel.get(self._selection_key(pl))
                if pp is None:
                    continue
                d = _dist(anchor_pos, pp)
                if d <= 0.18:
                    framed_pts.append(pp)
                    framed_weights.append(max(0.25, min(1.0, (0.18 - d) / 0.06)))
        elif in_fight and anchor_player is best_player and fight_cluster_pts:
            framed_pts = list(fight_cluster_pts)
            framed_weights = [1.0] * len(framed_pts)
        elif anchor_pos is not None:
            framed_pts.append(anchor_pos)
            framed_weights.append(1.0)
            if in_fight:
                # Active skirmish: include nearby combatants within 0.15
                r_max = 0.15
                for pl in players:
                    if pl is anchor_player or pl.is_dead:
                        continue
                    pp = filt_by_sel.get(self._selection_key(pl))
                    if pp is None:
                        continue
                    d = _dist(anchor_pos, pp)
                    if d <= r_max:
                        framed_pts.append(pp)
                        framed_weights.append(max(0.15, min(1.0, (r_max - d) / (0.35 * r_max))))
            else:
                # Calm laning: tight <= 0.095 radius, ONLY opposing laner or bot/sup duo
                # (NEVER pull in a passing non-combat jungler farming camps!)
                r_max = LANING_FRAME_RADIUS
                for pl in players:
                    if pl is anchor_player or pl.is_dead:
                        continue
                    pl_team = _player_team(pl)
                    is_opp_laner = pl_team != anchor_team and (
                        pl.role != "JUNGLE" or anchor_player.role == "JUNGLE"
                    )
                    is_bot_duo = (
                        pl_team == anchor_team
                        and anchor_player.role in ("BOTTOM", "UTILITY")
                        and pl.role in ("BOTTOM", "UTILITY")
                    )
                    if not (is_opp_laner or is_bot_duo):
                        continue
                    pp = filt_by_sel.get(self._selection_key(pl))
                    if pp is None:
                        continue
                    d = _dist(anchor_pos, pp)
                    if d <= r_max:
                        framed_pts.append(pp)
                        framed_weights.append(max(0.15, min(1.0, (r_max - d) / (0.35 * r_max))))

        if should_switch:
            self._current_target = best_sel
            self._current_champ = best_player.champion
            self._current_role = best_player.role
            self._current_team = _player_team(best_player)
            self._target_since_s = t
            self._last_shown_at[best_sel] = t
            self._last_reason = best_reason
            if self.mode == "free_centroid":
                if framed_pts:
                    self._send_framed_group(
                        framed_pts,
                        t,
                        weights=framed_weights,
                        in_fight=fight_framing,
                        teamfight_active=teamfight_active,
                        force=instant_snap,
                    )
                # IMPORTANT: Never fall back to _send_focus(camera_mode="top") in free_centroid!
                # Falling back to mode="top" causes violent 1290u / -238u height whiplash when
                # _glide_loop resumes FPS mode 16ms later.
            else:
                self._send_focus(best_sel, t, force=instant_snap, field_of_view=lock_fov)
        elif self._current_target:
            self._last_shown_at[self._current_target] = t
            if best_is_deadly and best_sel == self._current_target:
                self._last_reason = best_reason
            if self.mode == "free_centroid":
                if framed_pts:
                    self._send_framed_group(
                        framed_pts,
                        t,
                        weights=framed_weights,
                        in_fight=fight_framing,
                        teamfight_active=teamfight_active,
                        force=False,
                    )
            elif (
                self.replay_api is not None
                and abs(lock_fov - self._last_sent_fov) >= 0.4
                and (best_is_deadly or (t - self._last_post_s) >= self.min_post_interval_s)
                and hasattr(self.replay_api, "set_camera_zoom")
            ):
                try:
                    if self.replay_api.set_camera_zoom(lock_fov) is not None:
                        self._last_sent_fov = lock_fov
                        self._last_post_s = t
                except Exception:
                    pass

        return self.state(t)

    def state(self, t_game_s: float = 0.0) -> CameraDirectorState:
        yield_rem = max(0.0, self._yield_until_s - float(t_game_s))
        effective_mode = "manual_yield" if yield_rem > 0.0 else self.mode
        dwell = max(0.0, float(t_game_s) - self._target_since_s) if self._target_since_s >= 0 else 0.0
        return CameraDirectorState(
            enabled=self.enabled,
            mode=effective_mode,  # type: ignore[arg-type]
            target_name=self._current_target,
            target_champ=self._current_champ,
            target_role=self._current_role,
            target_team=self._current_team,  # type: ignore[arg-type]
            reason=self._last_reason,
            dwell_s=round(dwell, 1),
            yield_remaining_s=round(yield_rem, 1),
            replay_api_connected=self._replay_connected,
            interest_scores=dict(self._last_scores),
        )
