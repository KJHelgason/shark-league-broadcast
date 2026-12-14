"""Vanguard-safe Automated Broadcast Camera Director (Auto-Observer).

Uses ONLY official Riot local loopback APIs + out-of-process CV telemetry:
  - Reads live action signals from:
      1. Minimap champion ``(x, y)`` positions (``Demon_Drafter`` CV / ``PlayerFrame.pos_norm``)
      2. Sidebar champion HP% drop velocity & low-HP alerts
      3. Official Live Client Data API events (``ChampionKill``, ``DragonKill``, ``BaronKill``, ``TurretKilled``)
  - Drives the League Spectator camera via official ``POST https://127.0.0.1:2999/replay/render``
    (requires ``EnableReplayApi=1`` in ``Config/game.cfg``):
      - ``selectionName`` + ``cameraAttached=True`` for silky-smooth Riot-native champion follow
      - Optional ``cameraPosition`` centroid framing during huge 5v5 spreads
  - Automatically yields for ``manual_yield_s`` (default 10s) if the caster manually clicks
    the minimap or selects another champion, so the engine NEVER fights the caster's mouse.
"""
from __future__ import annotations

import math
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

# Summoner's Rift world size (used if free-centroid camera positioning is chosen)
MAP_WORLD_SIZE = 14870.0
DRAGON_PIT_NORM = (9866.0 / MAP_WORLD_SIZE, 4414.0 / MAP_WORLD_SIZE)
BARON_PIT_NORM = (5007.0 / MAP_WORLD_SIZE, 10471.0 / MAP_WORLD_SIZE)


def _dist(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _player_team(p: Any) -> Optional[str]:
    return getattr(p, "team", None) or getattr(p, "side", None)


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

        self._prev_hp: Dict[str, float] = {}
        self._hp_history: Dict[str, List[Tuple[float, float]]] = {}
        self._last_deadly_snap_s: float = -999.0
        self._last_shown_at: Dict[str, float] = {}
        self._recent_kill_target: Optional[str] = None
        self._recent_kill_until_s: float = -1.0
        self._recent_kill_reason: str = ""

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
        self._smooth_cam_x: Optional[float] = None
        self._smooth_cam_z: Optional[float] = None
        self._smooth_cam_y: float = 2150.0
        self._goal_x: Optional[float] = None
        self._goal_z: Optional[float] = None
        self._goal_y: float = 2150.0
        self._goal_fov: float = 45.0
        self._snap_pending: bool = False
        self._glide_lock = threading.Lock()
        self._glide_stop = threading.Event()
        self._glide_thread: Optional[threading.Thread] = None
        self._last_render_poll_s: float = -999.0
        self._replay_connected: bool = False
        self._last_reason: str = "Auto-Camera armed"
        self._last_scores: Dict[str, float] = {}

        # Launch silky 30Hz camera glide loop for real Riot ReplayAPIClient (skip for unit-test mocks)
        if self.replay_api is not None and hasattr(self.replay_api, "session"):
            self._glide_thread = threading.Thread(
                target=self._glide_loop,
                name="auto-camera-30hz",
                daemon=True,
            )
            self._glide_thread.start()

    def stop(self) -> None:
        self._glide_stop.set()

    def _glide_loop(self) -> None:
        """Dedicated 30Hz critically-damped Worlds camera glide loop (FPS overhead mode)."""
        period = 1.0 / 30.0
        while not self._glide_stop.is_set():
            t0 = time.monotonic()
            try:
                if self.enabled and self.mode == "free_centroid" and self.replay_api is not None:
                    with self._glide_lock:
                        gx, gy, gz, gfov = self._goal_x, self._goal_y, self._goal_z, self._goal_fov
                        snap = self._snap_pending
                        self._snap_pending = False
                        cx, cy, cz = self._smooth_cam_x, self._smooth_cam_y, self._smooth_cam_z
                        cfov = self._last_sent_fov

                    if gx is not None and gz is not None:
                        moved = False
                        if snap or cx is None or cz is None:
                            cx, cy, cz, cfov = gx, gy, gz, gfov
                            moved = True
                        else:
                            dx = gx - cx
                            dz = gz - cz
                            dist = math.hypot(dx, dz)
                            dy = gy - cy
                            df = gfov - cfov
                            if dist > 3800.0:
                                # Clean broadcast cut to another lane / objective
                                cx, cy, cz, cfov = gx, gy, gz, gfov
                                moved = True
                            elif dist >= 75.0 or abs(dy) >= 12.0 or abs(df) >= 0.35:
                                if dist > 1e-3:
                                    # Gentle, velocity-capped drift (<=55u per 33ms = 1650u/s max)
                                    step = min(dist * 0.065, 55.0)
                                    cx += dx * (step / dist)
                                    cz += dz * (step / dist)
                                # Smooth height zoom (zoom out ~540u/s, ease back in ~240u/s)
                                max_dy = 18.0 if dy > 0.0 else 8.0
                                cy += max(-max_dy, min(max_dy, dy * 0.08))
                                cfov += max(-0.4, min(0.6, df * 0.12))
                                moved = True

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
                                    self._last_sent_fov = cfov
                                    self._replay_connected = True
            except Exception:
                pass
            dt = time.monotonic() - t0
            if dt < period:
                self._glide_stop.wait(period - dt)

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
        self._send_focus(sel, t_now, force=True)
        return True

    def reset(self) -> None:
        self._prev_hp.clear()
        self._hp_history.clear()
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
        self._smooth_cam_x = None
        self._smooth_cam_z = None
        self._smooth_cam_y = 2150.0
        with self._glide_lock:
            self._goal_x = None
            self._goal_z = None
            self._goal_y = 2150.0
            self._goal_fov = 45.0
            self._snap_pending = False
        self._last_scores.clear()
        self._last_reason = "Auto-Camera armed"

    def _selection_key(self, p: PlayerFrame) -> str:
        # Riot /replay/render selectionName accepts Summoner / GameName (strip #TAG if present)
        raw = (p.riot_id or p.display_name or p.champion or "").strip()
        return raw.split("#", 1)[0].strip() or p.display_name or p.champion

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
            if (
                isinstance(pos, dict)
                and self._smooth_cam_x is not None
                and self._smooth_cam_z is not None
                and (t_game_s - self._last_post_s) > 0.6
            ):
                lx = float(pos.get("x") or 0.0)
                lz = float(pos.get("z") or 0.0)
                if math.hypot(lx - self._smooth_cam_x, lz - self._smooth_cam_z) > 1400.0:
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
        # Zoom out smoothly (~1.5 deg/tick -> ~0.5s pull-out), ease back in slower (~0.6 deg/tick -> ~2s)
        max_step = 1.5 if diff > 0.0 else 0.6
        step = max(-max_step, min(max_step, diff))
        return round(self._last_sent_fov + step, 1)

    def _send_framed_group(
        self,
        pts_norm: Sequence[Tuple[float, float]],
        t_game_s: float,
        *,
        in_fight: bool = False,
        teamfight_active: bool = False,
        force: bool = False,
    ) -> None:
        """Frame 1+ champions with true Worlds overhead height (y=2150..3100, pitch=56 deg) & 30Hz glide.

        Uses Riot's ``cameraMode="fps"`` with fixed overhead broadcast pitch (56 deg):
          - Height ``y`` controls clean distortion-free Worlds zoom:
              2150u laning (1.30x) -> 2550u skirmish (1.60x) -> 2950-3150u 5v5 (1.95x).
          - Ground lead at 56 deg pitch is ``y / tan(56 deg) = 0.6745 * y``, so centering
            ground point ``(cx, cz)`` places the camera at ``(cx, y, cz - 0.6745 * y)``.
          - Live runs feed the dedicated 30Hz glide thread for buttery continuous motion;
            offline/unit-test stubs execute synchronously.
        """
        if self.replay_api is None or not pts_norm:
            return
        xs = [max(0.03, min(0.97, float(pt[0]))) * MAP_WORLD_SIZE for pt in pts_norm]
        zs = [max(0.03, min(0.97, float(pt[1]))) * MAP_WORLD_SIZE for pt in pts_norm]
        cx = 0.5 * (min(xs) + max(xs))
        cz = 0.5 * (min(zs) + max(zs))
        span_x = (max(xs) - min(xs)) * 1.42 + 1200.0
        span_z = (max(zs) - min(zs)) * 1.55 + 900.0

        # True Worlds height zoom (gentle 46-48 deg FOV -> zero fisheye!)
        desired_fov = 48.0 if teamfight_active else (47.0 if in_fight else 46.0)
        fov_scale = math.tan(math.radians(desired_fov * 0.5)) / math.tan(math.radians(20.0))
        req_y_x = span_x / (1.727 * fov_scale)
        req_y_z = span_z / (1.000 * fov_scale)
        base_y = 2950.0 if teamfight_active else (2550.0 if in_fight else 2150.0)
        raw_y = max(base_y, min(3250.0, max(req_y_x, req_y_z)))

        # Zoom-out immediately for action, hold height 4s before gently easing back in
        if raw_y >= self._goal_y + 120.0:
            self._zoom_hold_until_s = t_game_s + 4.0
            target_y = raw_y
        elif raw_y < self._goal_y - 120.0 and t_game_s < self._zoom_hold_until_s:
            target_y = self._goal_y
        else:
            target_y = raw_y

        # Pitch-compensated camera Z: ground center sits 0.6745 * y north of camera at 56 deg pitch
        cam_z = max(-800.0, cz - target_y * 0.6745)

        # Live path: hand off to the 30Hz silky glide thread!
        if self._glide_thread is not None:
            with self._glide_lock:
                self._goal_x = cx
                self._goal_y = target_y
                self._goal_z = cam_z
                self._goal_fov = desired_fov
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
            is_cut = True
        else:
            dx = cx - self._smooth_cam_x
            dz = cam_z - self._smooth_cam_z
            dist = math.hypot(dx, dz)
            if dist > 3800.0:
                self._smooth_cam_x, self._smooth_cam_z, self._smooth_cam_y = cx, cam_z, target_y
                is_cut = True
            elif dist < self.pan_deadzone_u and abs(desired_fov - self._last_sent_fov) < 0.8:
                return
            elif dist > 1e-3:
                step = min(dist * 0.16, self.max_pan_step_u)
                self._smooth_cam_x += dx * (step / dist)
                self._smooth_cam_z += dz * (step / dist)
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

        # Ingest high-priority live events (kills, objectives)
        for ev in events:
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

        # Precompute positions by side
        blue_pos = [(p, tuple(p.pos_norm)) for p in players if _player_team(p) == "blue" and not p.is_dead and p.pos_norm]
        red_pos = [(p, tuple(p.pos_norm)) for p in players if _player_team(p) == "red" and not p.is_dead and p.pos_norm]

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
            if p.pos_norm and enemies:
                pos = (float(p.pos_norm[0]), float(p.pos_norm[1]))
                has_enemy_near = any(_dist(pos, ep) <= 0.18 for _, ep in enemies)
            else:
                has_enemy_near = True

            # Sudden low-HP danger: rapid drop into lethal range or massive burst chunk
            if has_enemy_near:
                if (b_drop >= 0.25 and hp_now <= 0.38) or (b_drop >= 0.38 and hp_now <= 0.55):
                    single_deadly.add(sel)
            elif b_drop >= 0.35 and hp_now <= 0.25:
                # Even without a nearby minimap match (e.g. global ult / fog / missed icon)
                single_deadly.add(sel)

            if (b_drop >= 0.16 and hp_now <= 0.50) or (b_drop >= 0.25 and hp_now <= 0.62):
                bursting_champs.append((sel, p, b_drop))

        # Detect mutual deadly fights (opposing champions both rapidly losing HP / getting low)
        mutual_deadly: Dict[str, PlayerFrame] = {}
        for i in range(len(bursting_champs)):
            sel_a, pa, _ = bursting_champs[i]
            team_a = _player_team(pa)
            for j in range(i + 1, len(bursting_champs)):
                sel_b, pb, _ = bursting_champs[j]
                if _player_team(pb) == team_a:
                    continue
                if pa.pos_norm and pb.pos_norm:
                    if _dist(tuple(pa.pos_norm), tuple(pb.pos_norm)) > 0.18:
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
                # Active HP drop / low HP combat engagement
                if hp_drop >= 0.04 or b_drop >= 0.12:
                    score += min(2.4, max(hp_drop * 10.0, b_drop * 6.5))
                    reason = f"Active combat · {p.display_name} ({p.champion})"
                if hp_now < 0.45:
                    score += (0.45 - hp_now) * 1.8

            # 3. Cross-team proximity (minimap CV)
            p_team = _player_team(p)
            enemies = red_pos if p_team == "blue" else blue_pos
            if p.pos_norm and enemies:
                pos = (float(p.pos_norm[0]), float(p.pos_norm[1]))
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

            # 5. Subtle spotlight bias for featured team (Whisky) & carry roles during calm lulls
            if not in_fight and not is_deadly:
                if featured_side and p_team == featured_side:
                    score += 0.18
                if featured_player and (featured_player in p.display_name.lower() or featured_player in p.riot_id.lower()):
                    score += 0.12
                # Staleness bonus so calm lulls rotate naturally across lanes
                since_shown = t - self._last_shown_at.get(sel, -30.0)
                score += min(0.55, max(0.0, since_shown / 35.0))
                if p.role == "JUNGLE":
                    score += 0.10  # Junglers drive early ganks/pathing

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
            # Current target died -> switch immediately
            should_switch = True
            instant_snap = best_is_deadly
        elif best_is_deadly and (t - self._last_deadly_snap_s) >= self.deadly_snap_cooldown_s:
            # Deadly fight elsewhere -> bypass dwell & rate limits to snap IMMEDIATELY!
            cam_far = False
            if self.mode == "free_centroid" and best_player.pos_norm and self._smooth_cam_x is not None and self._smooth_cam_z is not None:
                bx = float(best_player.pos_norm[0]) * MAP_WORLD_SIZE
                bz = float(best_player.pos_norm[1]) * MAP_WORLD_SIZE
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

        # Measured Worlds zoom levels for champion_lock mode (wider than default 40 deg):
        #   - Laning baseline: 46 deg (~1.18x wider than LoL default — frames both laners)
        #   - Skirmish / deadly fight / pit setup: 53 deg (~1.38x)
        #   - Full 5v5 teamfight: 58 deg (~1.54x)
        teamfight_active = metrics.fight_state == "TEAMFIGHT_ACTIVE"
        fight_framing = in_fight or best_is_deadly
        raw_lock_fov = 58.0 if teamfight_active else (53.0 if fight_framing else 46.0)
        lock_fov = (
            self._apply_fov_hysteresis(raw_lock_fov, t, instant=should_switch)
            if self.mode == "champion_lock"
            else raw_lock_fov
        )

        # Build nearby active cluster around the active anchor champion (best_player on switch, cur_player while holding)
        anchor_player = best_player if (should_switch or cur_player is None) else cur_player
        anchor_deadly = best_is_deadly if (anchor_player is best_player) else False
        if anchor_deadly and anchor_player.pos_norm:
            bp_pos = (float(anchor_player.pos_norm[0]), float(anchor_player.pos_norm[1]))
            framed_pts = [bp_pos]
            for pl in players:
                if pl is anchor_player or pl.is_dead or not pl.pos_norm:
                    continue
                pp = (float(pl.pos_norm[0]), float(pl.pos_norm[1]))
                if _dist(bp_pos, pp) <= 0.18:
                    framed_pts.append(pp)
        else:
            framed_pts = list(fight_cluster_pts) if (in_fight and anchor_player is best_player) else []
            if not framed_pts and anchor_player.pos_norm:
                bp_pos = (float(anchor_player.pos_norm[0]), float(anchor_player.pos_norm[1]))
                framed_pts = [bp_pos]
                for pl in players:
                    if pl is anchor_player or pl.is_dead or not pl.pos_norm:
                        continue
                    pp = (float(pl.pos_norm[0]), float(pl.pos_norm[1]))
                    if _dist(bp_pos, pp) <= 0.16:
                        framed_pts.append(pp)

        if should_switch:
            self._current_target = best_sel
            self._current_champ = best_player.champion
            self._current_role = best_player.role
            self._current_team = _player_team(best_player)
            self._target_since_s = t
            self._last_shown_at[best_sel] = t
            self._last_reason = best_reason
            if self.mode == "free_centroid" and len(framed_pts) >= 1:
                self._send_framed_group(
                    framed_pts,
                    t,
                    in_fight=fight_framing,
                    teamfight_active=teamfight_active,
                    force=instant_snap,
                )
            else:
                self._send_focus(best_sel, t, force=instant_snap, field_of_view=lock_fov)
        elif self._current_target:
            self._last_shown_at[self._current_target] = t
            if best_is_deadly and best_sel == self._current_target:
                self._last_reason = best_reason
            if self.mode == "free_centroid" and len(framed_pts) >= 1:
                self._send_framed_group(
                    framed_pts,
                    t,
                    in_fight=fight_framing,
                    teamfight_active=teamfight_active,
                    force=best_is_deadly,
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
