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

# Temporal outlier / base suppression / Worlds framing constants
OUTLIER_JUMP_NORM = 0.22       # Ignore single-frame jumps > 0.22 map units (~3270u)
OUTLIER_CONFIRM_TICKS = 4      # Require >= 4 consecutive ticks near new spot to accept teleport
OUTLIER_CONFIRM_RADIUS = 0.06  # Confirmation cluster radius (~890u)
POS_DROPOUT_HOLD_S = 3.5       # Hold last filtered position during brief CV None dropouts
LANING_BASE_SUPPRESS_S = 900.0 # Suppress base/fountain focus before 15:00 unless in combat
LANING_FRAME_RADIUS = 0.145    # Worlds Top/Mid 1v1 framing radius (~2150u)
BOT_2V2_FRAME_RADIUS = 0.155   # Worlds Bot 2v2 framing radius (~2300u, holds both ADCs + Supports)
GANK_APPROACH_RADIUS = 0.13    # Pre-gank jungler/roamer approach precursor radius (~1930u)
LANING_MAX_HEIGHT_Y = 2350.0   # Cap calm 1v1 overhead height
BOT_2V2_MAX_HEIGHT_Y = 2450.0  # Cap calm Bot 2v2 overhead height (never zooms to orbit)
SKIRMISH_MAX_HEIGHT_Y = 2850.0 # Cap skirmish / deadly-fight overhead height
TEAMFIGHT_MAX_HEIGHT_Y = 3050.0 # Cap true 5v5 teamfight overhead height
COMBAT_ENGAGED_ENEMY_RADIUS = 0.115  # Champion is actively engaged if enemy <= 0.115 (~1700u)
COMBAT_CORE_RADIUS = 0.130           # Keep fight box tight around active combat core (~1930u)
# Worlds 2024 Finals empirical camera pacing (measured across 277 verified cuts in G1+G4):
#   Early-Early (0:30-5:00): calm dwell 10-15s (never frantic lane-hopping without a fight)
#   Laning      (5:00-14:00): calm dwell 12-19s (measured G1 median 13.5s / mean 19.5s)
#   Mid Game    (14:00-25:00): calm dwell 9.5-15.5s (measured median 9.5-10.5s)
#   Late Game   (25:00+): calm dwell 6.5-11.0s (measured median 6.0s, mean 8.5s)
#   Simultaneous fights: stay strictly locked on current fight until conclusion!
FIGHT_SAME_CLUSTER_RADIUS = 0.22     # Spatial cluster radius (~3270u) defining the same fight
FIGHT_CONCLUSION_GRACE_S = 3.0       # Hold locked fight 3.0s after last combat burst/disengage
FIGHT_KILL_AFTERMATH_S = 1.8         # Brief aftermath hold when all opposing combatants in cluster die
HUD_CENTER_Z_FACTOR = 0.692    # Harmonious 56-deg pitch centering across Top/Mid/Bot (above 224px bottom dock)
SOUTH_SAFE_Z_FACTOR = 0.352    # Only nudge south if a champion would genuinely approach Y=856 scoreboard
BOT_ALCOVE_MIN_Z = 1050.0      # Champion inside Bot alcove if min_z < 1050 or max_x > 13700
BOT_ALCOVE_MAX_X = 13700.0
BOT_INTERIOR_MAX_X = 13250.0   # Clamp Bot lane aim point inward off empty bottom-right wall/alcove
BOT_INTERIOR_MIN_Z = 1650.0
TOP_ALCOVE_MIN_X = 1050.0      # Champion inside Top alcove if min_x < 1050 or max_z > 13700
TOP_ALCOVE_MAX_Z = 13700.0
TOP_INTERIOR_MIN_X = 1850.0    # Clamp Top lane aim point inward off outer top-left wall/alcove
TOP_INTERIOR_MAX_Z = 13150.0
TOP_CORRIDOR_CENTER = (2400.0, 12650.0)  # Top lane center wave-clash corridor for solo-laner bias
# Inside Riot's exact 255x255 minimap square (1654, 812, 1909, 1067), playable terrain has
# ~7px (0.0275 norm) black padding on all 4 edges -> unpad to true [0..14870] world coords!
MINIMAP_BORDER_PAD_NORM = 0.0275
# Worlds Opening Intro & Level-1 Pre-Minion Choreography (0:00 - 1:35):
#   - 0:00-0:13.0: tight Blue Homeguard gate staging with gentle forward drift (never static wall)
#   - 0:13.0-0:15.2: anticipatory pull-out ahead of barrier right as 0:15 gates drop
#   - 0:15.2-0:26.5: fast velocity-lead-ahead glide (+850u IN FRONT of fastest Homeguard vanguard)
#   - 0:26.5-1:35.0: Level-1 Pre-Minion Tactical Director -> immediate Botlane 2v2 brush control
#     priority, auto-preempted by Jungle/Mid early enemy-jungle ward crossings or Lv1 invades!
INTRO_FOUNTAIN_HOLD_END_S = 13.0   # Pull out 2s before 0:15 barrier drop so camera leads champs
INTRO_GATE_PULLOUT_END_S = 15.2    # Anticipatory pull-out ahead of Homeguard barrier
INTRO_EXIT_GLIDE_END_S = 26.5      # Crisp base-exit vanguard glide (hands off early if vanguard out)
INTRO_VANGUARD_HANDOFF_DIST = 0.38 # Hand off to Lv1 Director once vanguard clears outer turret line
INTRO_FOUNTAIN_WORLD = (1380.0, 1380.0)
INTRO_FOUNTAIN_NORM = (0.074, 0.074)
INTRO_INVADE_PREEMPT_RADIUS = 0.165 # Break out immediately if opposing teams approach for Lv1 fight
LEVEL1_PREMINION_END_S = 95.0      # Pre-minion Lv1 tactical window (0:25 - 1:35, first wave clash)
BOT_LV1_BRUSH_CENTER_NORM = (12650.0 / MAP_WORLD_SIZE, 2350.0 / MAP_WORLD_SIZE)
BOT_LV1_FRAME_RADIUS = 0.215       # Frame both approaching Bot/Sup duos around the 3 bot lane brushes
SEQ_ROLLOUT_DTS: Tuple[float, ...] = (
    0.0, 0.06, 0.12, 0.20, 0.30, 0.42, 0.56, 0.72, 0.90, 1.12, 1.38, 1.75
)


def _caster_mouse_override_active() -> bool:
    """Detect active caster mouse camera control while League is foreground (Windows).

    Triggers ONLY on explicit camera-control gestures:
      - Middle-mouse button drag (0x04), OR
      - Left-click inside the bottom-right minimap (x >= 1630, y >= 790) or sidebars
    Never false-triggers from passive cursor rest in the gameplay area.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        fg = user32.GetForegroundWindow()
        if not fg:
            return False
        buf = ctypes.create_unicode_buffer(128)
        user32.GetWindowTextW(fg, buf, 128)
        if "league of legends" not in (buf.value or "").lower():
            return False
        # Middle mouse drag anywhere in League
        if user32.GetAsyncKeyState(0x04) & 0x8000:
            return True
        # Left click specifically inside minimap or spectator sidebars
        if user32.GetAsyncKeyState(0x01) & 0x8000:
            pt = wt.POINT()
            if user32.GetCursorPos(ctypes.byref(pt)):
                if pt.x >= 1630 and pt.y >= 790:
                    return True
                if (pt.x <= 95 or pt.x >= 1825) and 140 <= pt.y <= 680:
                    return True
    except Exception:
        pass
    return False


def _dist(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _norm_to_world(pt: Tuple[float, float]) -> Tuple[float, float]:
    """Convert normalized minimap ``(nx, ny)`` into calibrated Summoner's Rift world ``(x, z)``.

    Removes the 7px (2.75%) black inner margin inside Riot's 255x255 minimap box so Top,
    Mid, and Bot all project onto exact world coordinates without edge bias.
    """
    pad = MINIMAP_BORDER_PAD_NORM
    span = 1.0 - 2.0 * pad
    ux = max(0.015, min(0.985, (float(pt[0]) - pad) / span))
    uz = max(0.015, min(0.985, (float(pt[1]) - pad) / span))
    return ux * MAP_WORLD_SIZE, uz * MAP_WORLD_SIZE


def _in_lv1_ward_or_invade_zone(pos: Tuple[float, float], team: str) -> bool:
    """True when a champion crosses river or enters the enemy jungle for an early Lv1 ward/invade."""
    x, z = pos
    # Ignore pure Top-lane corner (x < 0.16, z > 0.78) and pure Bot-lane corner (x > 0.78, z < 0.16)
    if (x < 0.16 and z > 0.78) or (x > 0.78 and z < 0.16):
        return False
    diag = x + z  # River runs right along x + z == 1.00
    if team == "blue":
        return diag >= 0.96
    if team == "red":
        return diag <= 1.04
    return False


def _in_deep_enemy_jungle_lv1(pos: Tuple[float, float], team: str) -> bool:
    """True when a champion pushes clearly past the river line into enemy jungle quadrants."""
    x, z = pos
    if (x < 0.18 and z > 0.76) or (x > 0.76 and z < 0.18):
        return False
    diag = x + z
    if team == "blue":
        return diag >= 1.06
    if team == "red":
        return diag <= 0.94
    return False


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
        min_dwell_s: float = 10.0,
        fight_min_dwell_s: float = 3.0,
        lull_rotate_s: float = 16.0,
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
        self.mode = mode if mode in ("champion_lock", "free_centroid", "riot_directed") else "champion_lock"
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
        self._recent_kill_pos: Optional[Tuple[float, float]] = None
        self._recent_kill_event_s: float = -999.0

        # Active Fight Lock-On state: stay on the current fight until its conclusion!
        self._active_fight_anchor_pos: Optional[Tuple[float, float]] = None
        self._active_fight_last_combat_s: float = -999.0

        # Per-champion temporal position filter & pre-gank approach velocity state:
        #   _filt_pos[sel] = (nx, ny, last_seen_t)
        #   _outlier_cand[sel] = (cand_nx, cand_ny, consecutive_ticks)
        self._filt_pos: Dict[str, Tuple[float, float, float]] = {}
        self._outlier_cand: Dict[str, Tuple[float, float, int]] = {}
        self._prev_enemy_dist: Dict[str, float] = {}
        self._ever_had_cv: bool = False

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
        self._goal_version: int = 0
        self._sequence_supported: bool = bool(
            self.replay_api is not None and hasattr(self.replay_api, "set_sequence")
        )
        self._seq_active: bool = False
        self._seq_mode_inited: bool = False
        self._seq_t0: Optional[float] = None
        self._seq_last_wall: float = 0.0
        self._seq_last_goal_ver: int = -1
        self._seq_prev_goal: Optional[Tuple[float, float, float, float, bool]] = None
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
        self._release_sequence()

    def _release_sequence(self) -> None:
        """Clear any active Riot /replay/sequence override so caster mouse is 100% free."""
        if self._seq_active and self.replay_api is not None and hasattr(self.replay_api, "clear_sequence"):
            try:
                self.replay_api.clear_sequence()
            except Exception:
                pass
        self._seq_active = False
        self._seq_t0 = None
        self._seq_prev_goal = None

    def _build_sequence_rollout(
        self,
        t0: float,
        speed: float,
        cx: float,
        cy: float,
        cz: float,
        cfov: float,
        vx: float,
        vy: float,
        vz: float,
        vfov: float,
        gx: float,
        gy: float,
        gz: float,
        gfov: float,
        in_fight: bool,
    ) -> Dict[str, Any]:
        """Simulate the critically-damped 2nd-order spring forward 1.75s into native C++ keyframes."""
        pan_st = 0.34 if in_fight else 0.52
        pan_max = 2100.0 if in_fight else 1350.0
        y_st = 0.48 if (gy - cy) > 0.0 else 0.90
        y_max = 650.0 if (gy - cy) > 0.0 else 340.0

        px, py, pz, pfov = cx, cy, cz, cfov
        pvx, pvy, pvz, pvfov = vx, vy, vz, vfov
        pos_kfs: List[Dict[str, Any]] = []
        rot_kfs: List[Dict[str, Any]] = []
        fov_kfs: List[Dict[str, Any]] = []
        prev_dt = 0.0
        spd_scale = max(0.25, min(4.0, float(speed)))

        for dt_wall in SEQ_ROLLOUT_DTS:
            step = dt_wall - prev_dt
            if step > 1e-6:
                n_sub = max(1, int(math.ceil(step / 0.02)))
                h = step / n_sub
                for _ in range(n_sub):
                    px, pz, pvx, pvz = _smooth_damp_2d(px, pz, gx, gz, pvx, pvz, pan_st, pan_max, h)
                    py, pvy = _smooth_damp(py, gy, pvy, y_st, y_max, h)
                    pfov, pvfov = _smooth_damp(pfov, gfov, pvfov, 0.55, 16.0, h)
            prev_dt = dt_wall
            t_kf = round(t0 + dt_wall * spd_scale, 4)
            pos_kfs.append({
                "time": t_kf,
                "value": {"x": round(px, 2), "y": round(py, 2), "z": round(pz, 2)},
                "blend": "linear",
            })
            rot_kfs.append({
                "time": t_kf,
                "value": {"x": 0.0, "y": 56.0, "z": 0.0},
                "blend": "linear",
            })
            fov_kfs.append({
                "time": t_kf,
                "value": round(pfov, 2),
                "blend": "linear",
            })
        return {
            "cameraPosition": pos_kfs,
            "cameraRotation": rot_kfs,
            "fieldOfView": fov_kfs,
        }

    def _step_sequence_mode(self, now_wall: float) -> bool:
        """Drive Riot's native C++ GPU-interpolated ``/replay/sequence`` (144/240 FPS, zero GIL stutter).

        Returns True when sequence mode handled this tick; False to fall back to 60 Hz ``/replay/render``.
        """
        if not self._sequence_supported or self.replay_api is None:
            return False

        # Instant foreground mouse yield while a sequence is active
        if self._seq_active and _caster_mouse_override_active():
            pb_y = self.replay_api.get_playback()
            tg_y = float(pb_y.get("time", 0.0)) if isinstance(pb_y, dict) else (self._seq_t0 or 0.0)
            self._release_sequence()
            self.trigger_manual_yield(tg_y)
            with self._glide_lock:
                self._goal_x = None
                self._goal_z = None
            return True

        with self._glide_lock:
            gx, gy, gz, gfov = self._goal_x, self._goal_y, self._goal_z, self._goal_fov
            in_fight = self._goal_in_fight
            snap = self._snap_pending
            goal_ver = self._goal_version
            cx, cy, cz = self._smooth_cam_x, self._smooth_cam_y, self._smooth_cam_z
            vx, vy, vz = self._vel_x, self._vel_y, self._vel_z
            cfov, vfov = self._last_sent_fov, self._vel_fov

        if gx is None or gz is None:
            return True

        dist_now = math.hypot(gx - cx, gz - cz) if (cx is not None and cz is not None) else 9999.0
        is_cut = (cx is None or cz is None) or (snap and dist_now > 2400.0) or dist_now > 3400.0
        goal_changed = goal_ver != self._seq_last_goal_ver
        age_wall = now_wall - self._seq_last_wall

        # Re-anchor immediately on cross-map cut; otherwise refresh rolling horizon at ~5 Hz (200ms)
        if not is_cut and self._seq_active:
            if age_wall < 0.20:
                return True
            if not goal_changed and age_wall < 0.85 and dist_now < 4.0 and abs(gy - cy) < 3.0:
                return True

        pb = self.replay_api.get_playback()
        if not isinstance(pb, dict) or pb.get("paused") or pb.get("seeking"):
            if self._seq_active:
                self._release_sequence()
            return False
        speed = float(pb.get("speed") or 0.0)
        if speed <= 0.01:
            if self._seq_active:
                self._release_sequence()
            return False
        tg = float(pb.get("time") or 0.0)

        # Ensure fps mode once before first sequence
        if not self._seq_mode_inited:
            self.replay_api.set_render(cameraMode="fps", cameraAttached=False)
            self._seq_mode_inited = True

        if is_cut or self._seq_t0 is None or tg < self._seq_t0:
            cx, cy, cz, cfov = gx, gy, gz, gfov
            vx = vy = vz = vfov = 0.0
        else:
            # Advance along PREVIOUS goal over [seq_t0, tg] for mathematically C1-exact seam!
            dt_game = max(0.0, min(1.2, tg - self._seq_t0))
            dt_wall_adv = dt_game / max(0.25, speed)
            if dt_wall_adv > 1e-4 and self._seq_prev_goal is not None:
                pgx, pgy, pgz, pgfov, pfight = self._seq_prev_goal
                p_pan_st = 0.34 if pfight else 0.52
                p_pan_max = 2100.0 if pfight else 1350.0
                p_y_st = 0.48 if (pgy - cy) > 0.0 else 0.90
                p_y_max = 650.0 if (pgy - cy) > 0.0 else 340.0
                n_sub = max(1, int(math.ceil(dt_wall_adv / 0.01)))
                h = dt_wall_adv / n_sub
                for _ in range(n_sub):
                    cx, cz, vx, vz = _smooth_damp_2d(cx, cz, pgx, pgz, vx, vz, p_pan_st, p_pan_max, h)
                    cy, vy = _smooth_damp(cy, pgy, vy, p_y_st, p_y_max, h)
                    cfov, vfov = _smooth_damp(cfov, pgfov, vfov, 0.55, 16.0, h)

        seq_payload = self._build_sequence_rollout(
            tg, speed, cx, cy, cz, cfov, vx, vy, vz, vfov, gx, gy, gz, gfov, in_fight
        )
        res = self.replay_api.set_sequence(seq_payload)
        if res is None:
            # Endpoint unsupported on this client build -> fall back cleanly to 60 Hz /replay/render
            self._sequence_supported = False
            self._seq_active = False
            return False

        self._seq_active = True
        self._seq_t0 = tg
        self._seq_last_wall = now_wall
        self._seq_last_goal_ver = goal_ver
        self._seq_prev_goal = (gx, gy, gz, gfov, in_fight)
        with self._glide_lock:
            self._snap_pending = False
            self._smooth_cam_x = cx
            self._smooth_cam_y = cy
            self._smooth_cam_z = cz
            self._vel_x = vx
            self._vel_y = vy
            self._vel_z = vz
            self._last_sent_fov = cfov
            self._vel_fov = vfov
            self._replay_connected = True
        return True

    def _glide_loop(self) -> None:
        """Background Worlds camera motion thread.

        Primary path: Rolling-horizon C++ ``/replay/sequence`` (interpolated by Riot's
        render engine at native 144/240 FPS with zero Python GIL stutter and C1-exact seams).
        Fallback path: 60 Hz critically-damped 2nd-order spring via ``/replay/render``
        paced with Windows 1ms ``timeBeginPeriod(1)`` when paused or if sequences are unavailable.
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
                        # Primary: native C++ /replay/sequence rolling horizon (zero GIL chop)
                        if self._step_sequence_mode(now):
                            # Still pace at 60 Hz so mouse overrides & cuts respond in <= 16ms
                            target_next = now + period
                            rem = target_next - time.perf_counter()
                            if rem > 0.0025:
                                self._glide_stop.wait(rem - 0.0015)
                            continue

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
                                if dist > 3400.0:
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
                                        pan_st = 0.34 if in_fight else 0.52
                                        pan_max = 2100.0 if in_fight else 1350.0
                                        cx, cz, vx, vz = _smooth_damp_2d(
                                            cx, cz, gx, gz, vx, vz, pan_st, pan_max, dt
                                        )
                                        y_st = 0.48 if dy > 0.0 else 0.90
                                        y_max = 650.0 if dy > 0.0 else 340.0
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
                    else:
                        if self._seq_active:
                            self._release_sequence()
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
            self._release_sequence()
            if winmm is not None:
                try:
                    winmm.timeEndPeriod(1)
                except Exception:
                    pass

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        if not self.enabled:
            self._last_reason = "Auto-Camera disabled"
            self._release_sequence()

    def set_mode(self, mode: str) -> None:
        if mode == "riot_directed":
            self.activate_riot_directed()
        elif mode in ("champion_lock", "free_centroid"):
            was_riot = self.mode == "riot_directed"
            self.mode = mode
            if mode != "free_centroid":
                self._release_sequence()
            if was_riot:
                with self._glide_lock:
                    self._smooth_cam_x = None
                    self._smooth_cam_z = None
                    self._seq_mode_inited = False
                self._last_reason = f"Worlds Auto-Camera resumed ({mode})"

    def activate_riot_directed(self, t_game_s: float = 0.0) -> CameraDirectorState:
        """1-click emergency fallback: pause Worlds glide & hand control to Riot's client camera."""
        self.mode = "riot_directed"
        with self._glide_lock:
            self._goal_x = None
            self._goal_z = None
            self._snap_pending = False
            self._smooth_cam_x = None
            self._smooth_cam_z = None
        self._release_sequence()
        if self.replay_api is not None:
            try:
                if hasattr(self.replay_api, "enable_riot_directed_camera"):
                    res = self.replay_api.enable_riot_directed_camera()
                elif hasattr(self.replay_api, "set_render"):
                    res = self.replay_api.set_render(
                        cameraMode="top",
                        cameraAttached=False,
                        selectionName="",
                        fieldOfView=40.0,
                    )
                else:
                    res = None
                if res is not None:
                    self._replay_connected = True
                    self._last_sent_fov = 40.0
            except Exception:
                pass
        self._last_reason = "Riot Directed Camera (Emergency fallback)"
        return self.state(t_game_s)

    def trigger_manual_yield(self, t_game_s: float, duration_s: Optional[float] = None) -> None:
        self._yield_until_s = t_game_s + float(duration_s if duration_s is not None else self.manual_yield_s)
        self._last_reason = "Yielded to caster mouse"
        self._release_sequence()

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
        if self.mode == "free_centroid":
            if target is not None:
                pos = self._get_filtered_pos(sel, target.pos_norm, t_now, alive=not target.is_dead, in_fight=True)
                if pos is not None:
                    self._send_framed_group([pos], t_now, in_fight=False, teamfight_active=False, force=True)
            return True
        if self.mode == "riot_directed":
            return True
        self._send_focus(sel, t_now, force=True)
        return True

    def reset(self) -> None:
        self._release_sequence()
        self._prev_hp.clear()
        self._hp_history.clear()
        self._filt_pos.clear()
        self._outlier_cand.clear()
        self._prev_enemy_dist.clear()
        self._ever_had_cv = False
        self._last_deadly_snap_s = -999.0
        self._last_shown_at.clear()
        self._recent_kill_target = None
        self._recent_kill_until_s = -1.0
        self._recent_kill_pos = None
        self._recent_kill_event_s = -999.0
        self._active_fight_anchor_pos = None
        self._active_fight_last_combat_s = -999.0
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
            self._goal_version = 0
            self._seq_mode_inited = False
            self._seq_last_goal_ver = -1
        self._last_scores.clear()
        self._last_reason = "Auto-Camera armed"

    @staticmethod
    def _worlds_phase_pacing(t_game_s: float) -> Tuple[float, float, float]:
        """Return Worlds-calibrated ``(min_dwell_s, lull_rotate_s, calm_switch_margin)`` for ``t_game_s``.

        Empirically calibrated from 277 verified observer cuts across Riot Worlds 2024 Finals
        (T1 vs BLG G1 & G4):
          - Early-Early (0:30-5:00): calm lane hold 10.0s min / 15.0s rotate (never frantic hopping)
          - Laning      (5:00-14:00): calm lane hold 12.0s min / 19.0s rotate (longest calm dwells)
          - Mid Game    (14:00-25:00): calm dwell 9.5s min / 15.5s rotate (macro wave/pit setup)
          - Late Game   (25:00+): calm dwell 6.5s min / 11.0s rotate (faster Baron/Elder/flank checks)
        """
        if t_game_s < 300.0:
            return (10.0, 15.0, 1.05)
        if t_game_s < 840.0:
            return (12.0, 19.0, 0.95)
        if t_game_s < 1500.0:
            return (9.5, 15.5, 0.80)
        return (6.5, 11.0, 0.65)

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

    def _send_world_pose(
        self,
        gx: float,
        gy: float,
        gz: float,
        desired_fov: float,
        t_game_s: float,
        *,
        force: bool = False,
        fast_glide: bool = False,
    ) -> None:
        """Steer ``free_centroid`` camera directly to a world ground target ``(gx, gz)`` at height ``gy``.

        Used by the Worlds Opening Intro Choreography so fountain staging and
        velocity-lead-ahead Homeguard exit use the exact same C++ ``/replay/sequence`` spring pipeline.
        """
        if self.replay_api is None:
            return
        cam_z = max(-800.0, gz - gy * HUD_CENTER_Z_FACTOR)
        if self._glide_thread is not None:
            with self._glide_lock:
                self._goal_x = gx
                self._goal_y = gy
                self._goal_z = cam_z
                self._goal_fov = desired_fov
                self._goal_in_fight = bool(fast_glide)
                self._goal_version += 1
                if force:
                    self._snap_pending = True
            self._last_post_s = t_game_s
            return

        # Synchronous path (unit tests / mock ReplayAPI)
        if not force and (t_game_s - self._last_post_s) < self.min_post_interval_s:
            return
        if force or self._smooth_cam_x is None or self._smooth_cam_z is None:
            self._smooth_cam_x, self._smooth_cam_z, self._smooth_cam_y = gx, cam_z, gy
        else:
            dx = gx - self._smooth_cam_x
            dz = cam_z - self._smooth_cam_z
            dist = math.hypot(dx, dz)
            if dist > 1e-3:
                gain = 0.65 if fast_glide else 0.45
                cap = self.max_pan_step_u * (2.6 if fast_glide else 2.0)
                step = min(dist * gain, cap)
                self._smooth_cam_x += dx * (step / dist)
                self._smooth_cam_z += dz * (step / dist)
            self._smooth_cam_y += (0.65 if fast_glide else 0.55) * (gy - self._smooth_cam_y)
        try:
            res = self.replay_api.set_camera_position(
                self._smooth_cam_x,
                self._smooth_cam_z,
                y=self._smooth_cam_y,
                field_of_view=round(desired_fov, 1),
            )
            self._replay_connected = res is not None
            if res is not None:
                self._last_sent_fov = float(desired_fov)
                self._last_post_s = t_game_s
        except Exception:
            self._replay_connected = False

    def _send_framed_group(
        self,
        pts_norm: Sequence[Tuple[float, float]],
        t_game_s: float,
        *,
        weights: Optional[Sequence[float]] = None,
        in_fight: bool = False,
        teamfight_active: bool = False,
        is_bot_2v2: bool = False,
        force: bool = False,
    ) -> None:
        """Frame 1+ champions with Worlds HUD-compensated viewport centering & smooth glide.

        Uses exact 56-deg pitch / 46-deg vFOV / 1080p overlay geometry:
          - Bottom dock covers 224px (21%), top bar covers 80px (7.5%) -> unobstructed
            visual center sits at Y=468px (``cam_z = cz - 0.760 * y``).
          - South safe margin clamp (``cam_z <= min_z - 0.413 * y``) prevents bottom-side
            supports from ever clipping behind the lower-third scoreboard.
          - Calm 1v1 capped ``<= 2350u``, calm Bot 2v2 capped ``<= 2450u``, skirmishes
            ``2550..2800u``, 5v5 teamfights ``2850..3050u``.
        """
        if self.replay_api is None or not pts_norm:
            return
        world_pts = [_norm_to_world((float(pt[0]), float(pt[1]))) for pt in pts_norm]
        xs = [wp[0] for wp in world_pts]
        zs = [wp[1] for wp in world_pts]
        min_x_all, max_x_all = min(xs), max(xs)
        min_z_all, max_z_all = min(zs), max(zs)
        if weights and len(weights) == len(xs):
            ws = [max(0.0, float(w)) for w in weights]
            w_sum = sum(ws)
            if w_sum > 1e-6:
                cx = sum(x * w for x, w in zip(xs, ws)) / w_sum
                cz = sum(z * w for z, w in zip(zs, ws)) / w_sum
                eff_xs = [cx + (x - cx) * min(1.0, w) for x, w in zip(xs, ws)]
                eff_zs = [cz + (z - cz) * min(1.0, w) for z, w in zip(zs, ws)]
                span_x = max(eff_xs) - min(eff_xs)
                span_z = max(eff_zs) - min(eff_zs)
                min_z = min(eff_zs)
            else:
                cx, cz = xs[0], zs[0]
                span_x, span_z = 0.0, 0.0
                min_z = zs[0]
        else:
            cx = 0.5 * (min(xs) + max(xs))
            cz = 0.5 * (min(zs) + max(zs))
            span_x = max(xs) - min(xs)
            span_z = max(zs) - min(zs)
            min_z = min(zs)

        # Harmonious Lane-Edge / Alcove Interior Framing:
        # Never waste half the screen on empty Bot/Top alcoves or outer map walls UNLESS
        # a champion is actually standing inside the alcove!
        top_lane_corridor_boost = False
        if cx > 8500.0 and cz < 4800.0:
            # Bot lane (lower-right corner)
            in_bot_alcove = (min_z_all < BOT_ALCOVE_MIN_Z) or (max_x_all > BOT_ALCOVE_MAX_X)
            if not in_bot_alcove:
                cx = min(cx, BOT_INTERIOR_MAX_X)
                cz = max(cz, BOT_INTERIOR_MIN_Z)
        elif cx < 5500.0 and cz > 9200.0:
            # Top lane (upper-left corner)
            in_top_alcove = (min_x_all < TOP_ALCOVE_MIN_X) or (max_z_all > TOP_ALCOVE_MAX_Z)
            if not in_top_alcove:
                if len(world_pts) == 1 and not in_fight and not teamfight_active:
                    # Gently bias solo Top laner 25% toward Top wave-clash corridor so lane stays rich
                    cx = 0.75 * cx + 0.25 * TOP_CORRIDOR_CENTER[0]
                    cz = 0.75 * cz + 0.25 * TOP_CORRIDOR_CENTER[1]
                    top_lane_corridor_boost = True
                cx = max(cx, TOP_INTERIOR_MIN_X)
                cz = min(cz, TOP_INTERIOR_MAX_Z)

        desired_fov = 48.0 if teamfight_active else (47.0 if in_fight else 46.0)
        # Safe viewport ground bounds calibrated to 56 deg pitch & 46 deg vFOV
        fov_scale = math.tan(math.radians(desired_fov * 0.5)) / math.tan(math.radians(23.0))
        req_y_x = (span_x + 700.0) / (1.365 * fov_scale)
        req_y_z = (span_z + 500.0) / (0.860 * fov_scale)
        base_y = 2800.0 if teamfight_active else (2550.0 if in_fight else (2250.0 if top_lane_corridor_boost else 2150.0))
        calm_cap = BOT_2V2_MAX_HEIGHT_Y if is_bot_2v2 else LANING_MAX_HEIGHT_Y
        max_y = TEAMFIGHT_MAX_HEIGHT_Y if teamfight_active else (SKIRMISH_MAX_HEIGHT_Y if in_fight else calm_cap)
        raw_y = max(base_y, min(max_y, max(req_y_x, req_y_z)))

        # Reset height hold on cross-map broadcast cuts so a cut from a wide teamfight
        # to a calm 1v1/2v2 lane immediately lands at tight Worlds laning height
        if self._smooth_cam_x is not None and self._smooth_cam_z is not None:
            est_cam_z = max(-800.0, cz - raw_y * HUD_CENTER_Z_FACTOR)
            if math.hypot(cx - self._smooth_cam_x, est_cam_z - self._smooth_cam_z) > 2400.0:
                self._zoom_hold_until_s = -1.0

        # Zoom-out immediately for action, hold height 4.5s through cleanup before gently easing in
        if raw_y >= self._goal_y + 100.0:
            self._zoom_hold_until_s = t_game_s + 4.5
            target_y = raw_y
        elif raw_y < self._goal_y - 100.0 and t_game_s < self._zoom_hold_until_s:
            target_y = min(max_y, self._goal_y)
        else:
            target_y = raw_y

        # Harmonious HUD-compensated camera Z: centers Top/Mid/Bot in [80..856px] above bottom dock
        # + gentle south-margin clamp ONLY if a champion would genuinely approach Y=856 scoreboard
        cam_z = cz - target_y * HUD_CENTER_Z_FACTOR
        south_clamp = min_z - target_y * SOUTH_SAFE_Z_FACTOR
        if south_clamp < cam_z:
            cam_z = max(south_clamp, cz - target_y * 0.79)
        cam_z = max(-800.0, cam_z)

        # Live path: hand off to the rolling-horizon C++ /replay/sequence (or 60Hz fallback) thread!
        if self._glide_thread is not None:
            with self._glide_lock:
                self._goal_x = cx
                self._goal_y = target_y
                self._goal_z = cam_z
                self._goal_fov = desired_fov
                self._goal_in_fight = bool(in_fight or teamfight_active)
                self._goal_version += 1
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
                    self._recent_kill_event_s = t
                    self._recent_kill_reason = f"Kill action: {killer or victim}"
            elif en in ("DragonKill", "BaronKill", "HeraldKill", "HordeKill"):
                killer = str(pl.get("KillerName") or "").split("#", 1)[0].strip()
                if killer:
                    self._recent_kill_target = killer
                    self._recent_kill_until_s = t + 5.0
                    self._recent_kill_reason = f"Objective secure: {en.replace('Kill', '')}"

        if not self.enabled or self.mode == "riot_directed" or not players:
            return self.state(t)

        # Alt-Tab / CV-paused guard: if ScreenCV was active and is now explicitly paused
        # (user tabbed out to another window), hold camera steady instead of flying to Baron!
        src_health = getattr(frame, "source_health", None) or {}
        if any(p.pos_norm is not None for p in players):
            self._ever_had_cv = True
        if self._ever_had_cv and src_health.get("screen_cv") is False:
            self._last_reason = "Paused (League not focused)"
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

        # Precompute contested objective pit flags (BOTH teams near pit!)
        drake_blue_near = any(_dist(ep, DRAGON_PIT_NORM) <= 0.16 for _, ep in blue_pos)
        drake_red_near = any(_dist(ep, DRAGON_PIT_NORM) <= 0.16 for _, ep in red_pos)
        drake_contested = drake_blue_near and drake_red_near
        baron_blue_near = any(_dist(ep, BARON_PIT_NORM) <= 0.16 for _, ep in blue_pos)
        baron_red_near = any(_dist(ep, BARON_PIT_NORM) <= 0.16 for _, ep in red_pos)
        baron_contested = baron_blue_near and baron_red_near

        # Precompute pre-gank jungler/roamer approach precursors (<= 0.13 & closing distance)
        ganking_sels: set[str] = set()
        for p in players:
            if p.is_dead or p.role not in ("JUNGLE", "UTILITY"):
                continue
            sel = self._selection_key(p)
            pos = filt_by_sel.get(sel)
            if pos is None:
                continue
            p_team = _player_team(p)
            enemies = red_pos if p_team == "blue" else blue_pos
            if not enemies:
                continue
            min_d = min(_dist(pos, ep) for _, ep in enemies)
            prev_d = self._prev_enemy_dist.get(sel, min_d)
            self._prev_enemy_dist[sel] = min_d
            if min_d <= GANK_APPROACH_RADIUS and (prev_d - min_d) >= 0.004:
                ganking_sels.add(sel)

        scored: List[Tuple[float, PlayerFrame, str, bool]] = []
        scores_map: Dict[str, float] = {}
        fight_cluster_pts: List[Tuple[float, float]] = []
        active_combat_sels: set[str] = set()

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
                    if pos is not None:
                        self._recent_kill_pos = pos
                    # Only treat the kill itself as active combat on the kill tick so
                    # fight-lock releases cleanly after FIGHT_KILL_AFTERMATH_S (1.8s) once foes die!
                    if 0.0 <= (t - self._recent_kill_event_s) <= 0.35:
                        active_combat_sels.add(sel)

            # 2. Deadly sudden-burst fight detection (highest snap priority!)
            if sel in mutual_deadly:
                partner = mutual_deadly[sel]
                score += 4.6 + max(0.0, 0.50 - hp_now) * 1.5
                is_deadly = True
                active_combat_sels.add(sel)
                reason = (
                    f"Deadly fight · {p.display_name} ({int(round(hp_now * 100))}%) "
                    f"vs {partner.display_name} ({int(round(float(partner.hp_pct) * 100))}%)"
                )
            elif sel in single_deadly:
                score += 4.0 + max(0.0, 0.45 - hp_now) * 1.5
                is_deadly = True
                active_combat_sels.add(sel)
                reason = f"Deadly burst · {p.display_name} ({int(round(hp_now * 100))}% HP)"
            else:
                if hp_drop >= 0.04 or b_drop >= 0.12:
                    score += min(2.4, max(hp_drop * 10.0, b_drop * 6.5))
                    reason = f"Active combat · {p.display_name} ({p.champion})"
                if hp_now < 0.45:
                    score += (0.45 - hp_now) * 1.8

            # 3. Cross-team proximity & pre-gank approach precursor (filtered minimap CV)
            #    Separate calm laning proximity (gentle bonus, NEVER fakes a fight in Bot 2v2!)
            #    from real active combat (HP burst / 3+ enemy teamfight clump).
            p_team = _player_team(p)
            enemies = red_pos if p_team == "blue" else blue_pos
            nearest_enemy_d = 9.9
            if pos is not None and enemies:
                nearest_enemy_d = min(_dist(pos, ep) for _, ep in enemies)
                near_enemies = sum(1 for _, ep in enemies if _dist(pos, ep) <= 0.12)
                close_enemies = sum(1 for _, ep in enemies if _dist(pos, ep) <= 0.07)
                taking_pvp_dmg = (hp_drop >= 0.04 or b_drop >= 0.12) and nearest_enemy_d <= 0.18
                if taking_pvp_dmg or near_enemies >= 3:
                    active_combat_sels.add(sel)
                if near_enemies > 0:
                    if taking_pvp_dmg or is_deadly or near_enemies >= 3 or in_fight:
                        score += 0.90 * min(near_enemies, 3) + 0.55 * min(close_enemies, 2)
                    else:
                        # Calm lane occupancy (e.g. standard Bot 2v2 or Top/Mid 1v1 farming):
                        # modest preference over empty lanes, never triggers urgent fight cuts!
                        score += (0.45 if near_enemies >= 2 else 0.30) + (0.18 if close_enemies > 0 else 0.0)
                    if near_enemies >= 3 or (near_enemies >= 2 and (taking_pvp_dmg or in_fight)):
                        fight_cluster_pts.append(pos)
                        if not is_deadly:
                            reason = f"Teamfight focus · {p.display_name} ({p.champion})"
                    elif (taking_pvp_dmg or close_enemies > 0) and not is_deadly:
                        reason = f"Skirmish / trade · {p.display_name} ({p.champion})"
                elif sel in ganking_sels:
                    # Worlds pre-gank cut: jungler/roaming support closing in <= 0.13 before engage!
                    score += 1.35
                    if not is_deadly:
                        reason = f"Gank incoming · {p.display_name} ({p.champion})"

                # 4. Contested-only Objective Pit setup bonus (NEVER jump to an empty/1-team pit!)
                obj = frame.objectives
                in_pit_combat = (hp_drop >= 0.04 or b_drop >= 0.12) and nearest_enemy_d <= 0.18
                if obj.next_drake_eta_s <= 25.0 and _dist(pos, DRAGON_PIT_NORM) <= 0.16 and (drake_contested or in_pit_combat):
                    score += 0.85
                    if not in_fight and not is_deadly:
                        reason = f"Dragon contest · {p.display_name} ({p.champion})"
                if obj.top_pit_eta_s <= 25.0 and _dist(pos, BARON_PIT_NORM) <= 0.16 and (baron_contested or in_pit_combat):
                    score += 0.95
                    if not in_fight and not is_deadly:
                        reason = f"{obj.top_pit_type.title()} contest · {p.display_name} ({p.champion})"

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

            # 4c. Worlds Level-1 Pre-Minion Tactical Director (0:20 - 1:35):
            #     Prioritizes:
            #       (1) Active Lv1 skirmishes / opposing champions converging in river/bushes
            #       (2) Jungler/Mid/Support crossing river into enemy jungle for early wards
            #       (3) Default post-exit destination: Botlane 2v2 brush & ward control!
            if (
                pos is not None
                and 18.0 <= t <= LEVEL1_PREMINION_END_S
                and not _is_base_pos(pos)
                and not is_deadly
            ):
                if nearest_enemy_d <= 0.15:
                    score += 2.65
                    reason = f"Level-1 contest · {p.display_name} ({p.champion})"
                elif (
                    p.role in ("JUNGLE", "MIDDLE", "UTILITY")
                    and _in_lv1_ward_or_invade_zone(pos, p_team)
                    and nearest_enemy_d <= 0.24
                ):
                    score += 2.35
                    reason = f"Level-1 early ward / invade · {p.display_name} ({p.champion})"
                elif p.role in ("BOTTOM", "UTILITY"):
                    # Primary post-base destination: Botlane 2v2 brush control before minions spawn!
                    bot_contest_bonus = 0.70 if nearest_enemy_d <= 0.26 else 0.0
                    score += 1.85 + bot_contest_bonus
                    if not in_fight:
                        reason = (
                            f"Level-1 bot brush control · {p.display_name} ({p.champion})"
                            if bot_contest_bonus > 0.0
                            else f"Opening · Botlane setup ({p.display_name})"
                        )
                elif p.role in ("JUNGLE", "MIDDLE") and _in_deep_enemy_jungle_lv1(pos, p_team):
                    score += 1.25
                    reason = f"Level-1 deep ward · {p.display_name} ({p.champion})"

            # 5. Subtle spotlight bias for featured team (Whisky) & lane rotation during calm lulls
            if not in_fight and not is_deadly:
                if featured_side and p_team == featured_side:
                    score += 0.18
                if featured_player and (featured_player in p.display_name.lower() or featured_player in p.riot_id.lower()):
                    score += 0.12
                since_shown = t - self._last_shown_at.get(sel, -30.0)
                score += min(0.55, max(0.0, since_shown / 35.0))
                # Worlds observer rule: ignore routine jungle camp clearing; only boost jungler when near enemy!
                if p.role == "JUNGLE" and nearest_enemy_d > 0.14:
                    score = max(0.05, score - 0.35)
                elif p.role != "JUNGLE" and hp_now < 0.70 and nearest_enemy_d <= 0.14:
                    score += 0.20

            scores_map[p.display_name] = round(score, 2)
            scored.append((score, p, reason, is_deadly))

        self._last_scores = scores_map
        if not scored:
            return self.state(t)

        scored.sort(key=lambda item: item[0], reverse=True)
        best_score, best_player, best_reason, best_is_deadly = scored[0]
        best_sel = self._selection_key(best_player)

        # Worlds Opening Intro Choreography (0:00 - 0:26.5, standard 56-deg overhead angle):
        #   - 0:00-0:13.0: tight Blue Homeguard gate staging with gentle forward drift (y: 1740->1830u, FOV=43)
        #   - 0:13.0-0:15.2: anticipatory pull-out ahead of gate before 0:15 drop (y: 1830->2180u, FOV: 43->45)
        #   - 0:15.2-0:26.5: fast velocity-lead-ahead glide (+850u IN FRONT of leading Blue Homeguard vanguard)
        #   - Hands off early to Level-1 Tactical Director (Botlane / Early Wards) as soon as vanguard clears
        #     outer turret line or opposing teams approach within INTRO_INVADE_PREEMPT_RADIUS!
        if self.mode == "free_centroid" and 0.0 <= t <= INTRO_EXIT_GLIDE_END_S:
            recent_kill_live = bool(self._recent_kill_target and t <= self._recent_kill_until_s)
            early_invade_clash = any(
                _dist(bp, rp) <= INTRO_INVADE_PREEMPT_RADIUS
                for _, bp in blue_pos
                for _, rp in red_pos
            )
            max_blue_exit_d = max(
                (_dist(bp, INTRO_FOUNTAIN_NORM) for _, bp in blue_pos),
                default=0.0,
            )
            vanguard_cleared_base = t >= 23.0 and max_blue_exit_d >= INTRO_VANGUARD_HANDOFF_DIST
            if (
                not best_is_deadly
                and not in_fight
                and not recent_kill_live
                and not early_invade_clash
                and not vanguard_cleared_base
            ):
                # Keep a stable Blue anchor for #champFocusPanel metadata during intro
                blue_living = [pl for pl in players if not pl.is_dead and _player_team(pl) == "blue"]
                intro_anchor = next((pl for pl in blue_living if pl.role == "MIDDLE"), None) or (
                    blue_living[0] if blue_living else best_player
                )
                intro_sel = self._selection_key(intro_anchor)
                if self._current_target is None:
                    self._target_since_s = t
                self._current_target = intro_sel
                self._current_champ = intro_anchor.champion
                self._current_role = intro_anchor.role
                self._current_team = _player_team(intro_anchor)

                fx0, fz0 = INTRO_FOUNTAIN_WORLD
                is_first_intro_frame = self._smooth_cam_x is None or self._smooth_cam_z is None
                fast_glide = False
                if t < INTRO_FOUNTAIN_HOLD_END_S:
                    # Phase 1: Tight Blue Homeguard gate staging with gentle continuous forward drift
                    u_hold = max(0.0, min(1.0, t / max(1.0, INTRO_FOUNTAIN_HOLD_END_S)))
                    gx = fx0 + 200.0 * u_hold
                    gz = fz0 + 200.0 * u_hold
                    near_base = [
                        _norm_to_world(bp)
                        for _, bp in blue_pos
                        if _dist(bp, INTRO_FOUNTAIN_NORM) <= 0.16
                    ]
                    if near_base:
                        mx = sum(p[0] for p in near_base) / len(near_base)
                        mz = sum(p[1] for p in near_base) / len(near_base)
                        gx = 0.72 * gx + 0.28 * mx
                        gz = 0.72 * gz + 0.28 * mz
                    gy = 1740.0 + 90.0 * u_hold
                    gfov = 43.0
                    self._last_reason = "Opening intro · Blue Base Gate"
                elif t < INTRO_GATE_PULLOUT_END_S:
                    # Phase 2a: Anticipatory pull-out ahead of barrier right before 0:15 drop
                    u = max(0.0, min(1.0, (t - INTRO_FOUNTAIN_HOLD_END_S) / (INTRO_GATE_PULLOUT_END_S - INTRO_FOUNTAIN_HOLD_END_S)))
                    gx = (fx0 + 200.0) + 770.0 * u
                    gz = (fz0 + 200.0) + 770.0 * u
                    gy = 1830.0 + 350.0 * u
                    gfov = 43.0 + 2.0 * u
                    fast_glide = True
                    self._last_reason = "Opening intro · Gates dropping"
                else:
                    # Phase 2b: Velocity-lead-ahead vanguard glide (+850u IN FRONT of fastest Homeguard champs!)
                    u = max(0.0, min(1.0, (t - INTRO_GATE_PULLOUT_END_S) / (INTRO_EXIT_GLIDE_END_S - INTRO_GATE_PULLOUT_END_S)))
                    gy = 2180.0 + 160.0 * u
                    gfov = 45.0 + 1.0 * u
                    fast_glide = True
                    # Track ONLY the fastest 2-3 champions past the base gate (ignore slow fountain shoppers!)
                    advancing = [
                        (_dist(bp, INTRO_FOUNTAIN_NORM), _norm_to_world(bp))
                        for _, bp in blue_pos
                        if _dist(bp, INTRO_FOUNTAIN_NORM) >= 0.08
                    ]
                    if advancing:
                        advancing.sort(key=lambda item: item[0], reverse=True)
                        vanguard = [pt for _, pt in advancing[:3]]
                        gx = sum(pt[0] for pt in vanguard) / len(vanguard)
                        gz = sum(pt[1] for pt in vanguard) / len(vanguard)
                        # Strong forward lead (+850u) along exit vector so champs sprint INTO frame,
                        # never trailing behind empty base concrete!
                        vx_e, vz_e = gx - fx0, gz - fz0
                        elen = math.hypot(vx_e, vz_e)
                        if elen > 100.0:
                            lead_u = 850.0
                            gx = min(MAP_WORLD_SIZE - 1400.0, gx + lead_u * (vx_e / elen))
                            gz = min(MAP_WORLD_SIZE - 1400.0, gz + lead_u * (vz_e / elen))
                    else:
                        # Proactive diagonal lead-ahead sweep while stacked fountain icons separate
                        gx = 2350.0 + (4800.0 - 2350.0) * u
                        gz = 2350.0 + (4800.0 - 2350.0) * u
                    self._last_reason = "Opening intro · Homeguard vanguard glide"

                self._send_world_pose(gx, gy, gz, gfov, t, force=is_first_intro_frame, fast_glide=fast_glide)
                return self.state(t)

        dwell = max(0.0, t - self._target_since_s)
        cur_score = 0.0
        cur_player: Optional[PlayerFrame] = None
        for sc, pl, _, _ in scored:
            if self._selection_key(pl) == self._current_target:
                cur_score = sc
                cur_player = pl
                break

        # Active Fight Lock-On Until Conclusion:
        # If the camera is currently watching an active fight (deadly burst, PvP damage exchange,
        # or recent kill inside the current camera cluster), stay strictly locked on THAT fight
        # until its conclusion — NEVER jump away mid-fight to a second simultaneous fight!
        cur_ref_pos = (
            filt_by_sel.get(self._current_target)
            if self._current_target is not None
            else None
        ) or self._active_fight_anchor_pos
        cur_cluster_combat_pts: List[Tuple[float, float]] = []
        cur_cluster_blue = 0
        cur_cluster_red = 0
        if cur_ref_pos is not None:
            for pl in players:
                if pl.is_dead:
                    continue
                psel = self._selection_key(pl)
                pp = filt_by_sel.get(psel)
                if pp is None or _dist(cur_ref_pos, pp) > FIGHT_SAME_CLUSTER_RADIUS:
                    continue
                if _player_team(pl) == "blue":
                    cur_cluster_blue += 1
                elif _player_team(pl) == "red":
                    cur_cluster_red += 1
                if psel in active_combat_sels:
                    cur_cluster_combat_pts.append(pp)
            # Also count a fresh ChampionKill at this fight cluster as active combat on the kill tick
            if (
                self._recent_kill_pos is not None
                and 0.0 <= (t - self._recent_kill_event_s) <= 0.35
                and _dist(cur_ref_pos, self._recent_kill_pos) <= FIGHT_SAME_CLUSTER_RADIUS
            ):
                cur_cluster_combat_pts.append(self._recent_kill_pos)
        elif self._current_target is not None and self._current_target in active_combat_sels:
            # Position-less fallback (e.g. unit tests without minimap positions)
            self._active_fight_last_combat_s = t

        if cur_cluster_combat_pts:
            self._active_fight_last_combat_s = t
            mx_f = sum(pt[0] for pt in cur_cluster_combat_pts) / len(cur_cluster_combat_pts)
            my_f = sum(pt[1] for pt in cur_cluster_combat_pts) / len(cur_cluster_combat_pts)
            self._active_fight_anchor_pos = (mx_f, my_f)

        since_fight_combat = t - self._active_fight_last_combat_s
        both_sides_present = (cur_cluster_blue > 0 and cur_cluster_red > 0) or (cur_ref_pos is None)
        cur_fight_locked = (
            self._current_target is not None
            and 0.0 <= since_fight_combat <= (FIGHT_CONCLUSION_GRACE_S if both_sides_present else FIGHT_KILL_AFTERMATH_S)
        )
        if not cur_fight_locked:
            self._active_fight_anchor_pos = None

        # Worlds-calibrated phase pacing (Early-Early -> Laning -> Mid -> Late)
        phase_min_dwell, phase_lull_rotate, phase_calm_margin = self._worlds_phase_pacing(t)
        best_pos = filt_by_sel.get(best_sel)
        best_in_same_fight = (
            self._active_fight_anchor_pos is None
            or best_pos is None
            or _dist(best_pos, self._active_fight_anchor_pos) <= FIGHT_SAME_CLUSTER_RADIUS
        )
        best_is_real_fight = (
            best_is_deadly
            or best_sel in active_combat_sels
            or metrics.fight_state == "TEAMFIGHT_ACTIVE"
        )

        # If our current anchor died mid-fight while the current fight is STILL ongoing,
        # hand off to the highest-scoring living combatant INSIDE the same fight!
        if cur_fight_locked and cur_score <= 0.0 and not best_in_same_fight and self._active_fight_anchor_pos is not None:
            same_fight_candidates = [
                item
                for item in scored
                if item[0] > 0.0
                and filt_by_sel.get(self._selection_key(item[1])) is not None
                and _dist(filt_by_sel[self._selection_key(item[1])], self._active_fight_anchor_pos) <= FIGHT_SAME_CLUSTER_RADIUS  # type: ignore[arg-type]
            ]
            if same_fight_candidates:
                best_score, best_player, best_reason, best_is_deadly = same_fight_candidates[0]
                best_sel = self._selection_key(best_player)
                best_pos = filt_by_sel.get(best_sel)
                best_in_same_fight = True

        # Decide whether to switch camera target (Worlds phase pacing + fight lock-on until conclusion!)
        should_switch = False
        instant_snap = False
        if self._current_target is None:
            should_switch = True
            instant_snap = best_is_deadly
        elif cur_fight_locked and not best_in_same_fight:
            # STRICT WORLDS RULE: Two fights at once -> STAY on the current fight until conclusion!
            should_switch = False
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
            if cur_fight_locked and best_in_same_fight:
                # Within the SAME fight, smoothly follow the hottest combatant after fight_min_dwell_s
                if dwell >= self.fight_min_dwell_s and best_score >= cur_score + 0.85:
                    should_switch = True
            elif best_is_real_fight and best_score >= 2.2 and dwell >= 1.5 and best_score >= cur_score + 0.8:
                # Real fight / gank / kill breaking out elsewhere while current lane is calm -> cut promptly!
                should_switch = True
                instant_snap = best_is_deadly
            elif dwell >= phase_min_dwell and best_score >= cur_score + phase_calm_margin:
                # Calm Worlds lane pacing: wait out phase min_dwell (10-12s early/laning, 9.5s mid, 6.5s late)
                should_switch = True
            elif not in_fight and dwell >= phase_lull_rotate:
                # Calm Worlds lull rotation (15s early-early, 19s laning, 15.5s mid, 11s late)
                should_switch = True

        # Reset fight lock anchor cleanly when switching to a brand-new fight zone
        if should_switch and best_pos is not None and best_is_real_fight:
            self._active_fight_anchor_pos = best_pos
            self._active_fight_last_combat_s = t
        elif should_switch and not best_is_real_fight:
            self._active_fight_anchor_pos = None
            self._active_fight_last_combat_s = -999.0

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

        # Combat Core Priority Filter: identify champions actively engaged in a clash
        # (opposing living enemy <= 0.115 norm, OR active combat damage, OR recent kill target)
        # so fight framing NEVER pans away or zooms to orbit for a peripheral bystander recalling in a bush!
        engaged_sels: set[str] = set()
        for pl in players:
            if pl.is_dead:
                continue
            psel = self._selection_key(pl)
            pp = filt_by_sel.get(psel)
            if pp is None:
                continue
            pl_team = _player_team(pl)
            pl_enemies = red_pos if pl_team == "blue" else blue_pos
            enemy_in_clash = any(_dist(pp, ep) <= COMBAT_ENGAGED_ENEMY_RADIUS for _, ep in pl_enemies)
            taking_dmg = tick_drops.get(psel, 0.0) >= 0.04 or burst_drops.get(psel, 0.0) >= 0.12
            is_kill_actor = bool(
                self._recent_kill_target
                and t <= self._recent_kill_until_s
                and psel.lower() == self._recent_kill_target.lower()
            )
            if enemy_in_clash or taking_dmg or is_kill_actor:
                engaged_sels.add(psel)

        def _build_combat_core(seed_pos: Tuple[float, float]) -> Tuple[List[Tuple[float, float]], List[float]]:
            """Keep ONLY actively engaged combatants within <= 0.130 of the combat-core centroid."""
            core_pts: List[Tuple[float, float]] = [seed_pos]
            for pl in players:
                if pl.is_dead:
                    continue
                psel = self._selection_key(pl)
                if psel not in engaged_sels:
                    continue
                pp = filt_by_sel.get(psel)
                if pp is None or pp == seed_pos:
                    continue
                if _dist(seed_pos, pp) <= COMBAT_CORE_RADIUS:
                    core_pts.append(pp)
            # Re-center around the engaged core centroid & prune any peripheral straggler > 0.130
            if len(core_pts) >= 2:
                mx = sum(p[0] for p in core_pts) / len(core_pts)
                my = sum(p[1] for p in core_pts) / len(core_pts)
                tight = [p for p in core_pts if _dist((mx, my), p) <= COMBAT_CORE_RADIUS]
                if tight:
                    core_pts = tight
            return core_pts, [1.0] * len(core_pts)

        framed_pts: List[Tuple[float, float]] = []
        framed_weights: List[float] = []
        is_bot_2v2_frame = False

        if anchor_deadly and anchor_pos is not None:
            framed_pts, framed_weights = _build_combat_core(anchor_pos)
        elif in_fight and anchor_pos is not None:
            framed_pts, framed_weights = _build_combat_core(anchor_pos)
        elif in_fight and anchor_player is best_player and fight_cluster_pts:
            framed_pts, framed_weights = _build_combat_core(fight_cluster_pts[0])
        elif anchor_pos is not None:
            framed_pts.append(anchor_pos)
            framed_weights.append(1.0)
            # Authentic Worlds Laning Framing:
            #   - Bot 2v2: include ALL living bot laners (both ADCs + both Supports within 0.155)
            #   - Top/Mid 1v1: include opposing laner up to 0.145
            #   - Exclude routine farming JUNGLE unless actively ganking (<= 0.13 & closing/combat)
            is_bot_anchor = anchor_player.role in ("BOTTOM", "UTILITY")
            r_max = (
                BOT_LV1_FRAME_RADIUS
                if (is_bot_anchor and t <= LEVEL1_PREMINION_END_S)
                else (BOT_2V2_FRAME_RADIUS if is_bot_anchor else LANING_FRAME_RADIUS)
            )
            for pl in players:
                if pl is anchor_player or pl.is_dead:
                    continue
                pl_sel = self._selection_key(pl)
                pp = filt_by_sel.get(pl_sel)
                if pp is None:
                    continue
                d = _dist(anchor_pos, pp)
                if d > r_max:
                    continue
                pl_team = _player_team(pl)
                if is_bot_anchor:
                    # Include ALL bot-lane participants (both ADCs + both Supports!)
                    is_bot_participant = pl.role in ("BOTTOM", "UTILITY")
                    is_ganking_jgl = (
                        pl.role == "JUNGLE"
                        and (pl_sel in ganking_sels or d <= 0.10 or tick_drops.get(pl_sel, 0.0) >= 0.04)
                    )
                    if not (is_bot_participant or is_ganking_jgl):
                        continue
                    is_bot_2v2_frame = True
                    # Full weight (1.0) for all 4 bot laners inside 0.135 so none gets cropped!
                    w = 1.0 if (is_bot_participant and d <= 0.135) else max(0.35, min(1.0, (r_max - d) / 0.035))
                    framed_pts.append(pp)
                    framed_weights.append(w)
                else:
                    is_opp_laner = pl_team != anchor_team and (
                        pl.role != "JUNGLE" or anchor_player.role == "JUNGLE"
                    )
                    is_ganking_jgl = (
                        pl.role == "JUNGLE"
                        and (pl_sel in ganking_sels or d <= 0.10 or tick_drops.get(pl_sel, 0.0) >= 0.04)
                    )
                    is_roaming_ally = (
                        pl_team == anchor_team
                        and pl.role != "JUNGLE"
                        and d <= 0.11
                    )
                    if not (is_opp_laner or is_ganking_jgl or is_roaming_ally):
                        continue
                    w = 1.0 if d <= 0.12 else max(0.25, min(1.0, (r_max - d) / 0.035))
                    framed_pts.append(pp)
                    framed_weights.append(w)

            # During Level-1 botlane brush setup (0:24 - 1:35), if only one team's bot duo is
            # in frame so far, bias gently forward toward the 3 botlane lane brushes so viewers
            # see the enemy duo walking into the brush ambush!
            if (
                is_bot_anchor
                and t <= LEVEL1_PREMINION_END_S
                and _dist(anchor_pos, BOT_LV1_BRUSH_CENTER_NORM) <= 0.25
                and not any(
                    _player_team(pl) != anchor_team
                    and pl.role in ("BOTTOM", "UTILITY")
                    and filt_by_sel.get(self._selection_key(pl)) is not None
                    and _dist(anchor_pos, filt_by_sel[self._selection_key(pl)]) <= r_max
                    for pl in players
                    if not pl.is_dead
                )
            ):
                framed_pts.append(BOT_LV1_BRUSH_CENTER_NORM)
                framed_weights.append(0.38)

        # Mark ALL champions currently visible in this lane/cluster as shown so calm rotations
        # cycle cleanly across DIFFERENT lanes (Top -> Mid -> Bot) instead of bouncing inside one lane!
        if anchor_pos is not None:
            for pl in players:
                if pl.is_dead:
                    continue
                psel = self._selection_key(pl)
                pp = filt_by_sel.get(psel)
                if pp is not None and _dist(anchor_pos, pp) <= 0.16:
                    self._last_shown_at[psel] = t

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
                        is_bot_2v2=is_bot_2v2_frame,
                        force=instant_snap,
                    )
                # IMPORTANT: Never fall back to _send_focus(camera_mode="top") in free_centroid!
                # Falling back to mode="top" causes violent 1290u / -238u height whiplash when
                # _glide_loop resumes FPS mode 16ms later.
            else:
                self._send_focus(best_sel, t, force=instant_snap, field_of_view=lock_fov)
        elif self._current_target:
            self._last_shown_at[self._current_target] = t
            if (best_is_deadly and best_sel == self._current_target) or self._last_reason.startswith("Opening intro"):
                self._last_reason = best_reason
            if self.mode == "free_centroid":
                if framed_pts:
                    self._send_framed_group(
                        framed_pts,
                        t,
                        weights=framed_weights,
                        in_fight=fight_framing,
                        teamfight_active=teamfight_active,
                        is_bot_2v2=is_bot_2v2_frame,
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
        effective_mode = (
            "riot_directed"
            if self.mode == "riot_directed"
            else ("manual_yield" if yield_rem > 0.0 else self.mode)
        )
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
