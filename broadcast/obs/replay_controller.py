"""Zero-Operator Instant Replay automation controller for a single caster.

Lifecycle:
1. Fight ends (``FIGHT_ENDED`` or ``SOLO_HIGHLIGHT`` with ``highlight_score >= 0.60``).
2. ``buffering``: wait ``3.0s`` tail pad -> ``SaveReplayBuffer`` -> capture ``savedReplayPath``.
3. Wait for lull window (``t_end + 6s .. t_end + 40s``, ``I(t) < 0.20``, ``P_lull >= 0.65``,
   ``obj_eta > 25s``) -> enter ``countdown`` (``3.0s`` caster notice with F9 Veto / F10 Force).
4. ``playing``: load ``Replay_Media``, set ``Transition_Stinger``, switch to ``Scene_Replay``,
   seek to exact ``seek_start_ms`` inside the 45s rolling buffer.
5. **Hard Auto-Abort**: if a new re-engage starts while ``playing`` (``I(t) >= 0.50``,
   new kill/objective event, or ``>= 2`` champs drop ``>20%`` HP in ``2s``), immediately
   cut back to ``Scene_Live`` and stop media so zero live action is ever missed.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Protocol, Tuple

from broadcast.director.teamfight import FightEvent
from broadcast.schema import GameEvent, OBSConfig, OBSStatus, PlayerFrame, ReplayState, TelemetryFrame

logger = logging.getLogger("broadcast.obs.replay_controller")


class OBSClientProtocol(Protocol):
    def on_event(self, cb: Any) -> None: ...
    async def start_replay_buffer(self) -> None: ...
    async def save_replay_buffer(self) -> None: ...
    async def get_last_replay_buffer_replay(self) -> Optional[str]: ...
    async def set_input_settings(
        self, input_name: str, input_settings: dict[str, Any], *, overlay: bool = True
    ) -> None: ...
    async def set_current_scene_transition(self, transition_name: str) -> None: ...
    async def set_current_program_scene(self, scene_name: str) -> None: ...
    async def set_media_input_cursor(self, input_name: str, media_cursor_ms: int) -> None: ...
    async def trigger_media_input_action(self, input_name: str, action: str) -> None: ...
    def status(self) -> OBSStatus: ...


@dataclass
class _QueuedClip:
    fight_id: str
    t_start_s: float
    t_end_s: float
    fight_dur_s: float
    highlight_score: float
    title: str
    save_at_s: float
    earliest_play_s: float
    expires_at_s: float
    save_requested: bool = False
    save_requested_wall: float = 0.0
    prev_saved_path: Optional[str] = None
    clip_path: Optional[str] = None
    seek_start_ms: int = 0
    play_window_ms: int = 12000


class InstantReplayController:
    """Drives automated OBS Replay Buffer capture, lull-gated playback, and auto-abort."""

    TAIL_PAD_S = 3.0
    POST_FIGHT_BREATH_S = 6.0
    MAX_QUEUE_WAIT_S = 40.0
    COUNTDOWN_S = 3.0
    REPLAY_COOLDOWN_S = 60.0
    HIGHLIGHT_MIN = 0.60

    def __init__(
        self,
        obs: OBSClientProtocol,
        config: Optional[OBSConfig] = None,
        *,
        enabled: bool = True,
        on_stinger: Optional[Callable[[str], None]] = None,
        on_clip_archived: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.obs = obs
        self.config = config or OBSConfig()
        self.enabled: bool = bool(enabled)
        self.on_stinger = on_stinger
        self.on_clip_archived = on_clip_archived
        self.archived_clips: Dict[str, str] = {}
        self.archived_clip_meta: Dict[str, Dict[str, Any]] = {}
        self._session_seq: int = 0
        self._session_prefix: str = f"s{int(time.time())}"
        self.obs.on_event(self._on_obs_event)
        self.reset()

    def set_enabled(self, enabled: bool) -> None:
        """Toggle automatic instant replays on/off cleanly (cancels queued countdown when OFF)."""
        self.enabled = bool(enabled)
        if not self.enabled and self.state.status in ("buffering", "countdown"):
            self._queued = None
            self.state = ReplayState(status="idle")

    def purge_stale_archive_files(
        self,
        *,
        keep_prefix: Optional[str] = None,
        min_age_s: float = 0.0,
    ) -> int:
        """Delete stale archived clips from prior games/recording sessions."""
        removed = 0
        try:
            archive_dir = Path(self.config.highlight_archive_dir).resolve()
            if not archive_dir.is_dir():
                return 0
            now_wall = time.time()
            prefix = keep_prefix if keep_prefix is not None else self._session_prefix
            for p in list(archive_dir.iterdir()):
                if not p.is_file():
                    continue
                if p.suffix.lower() not in (".mp4", ".mkv", ".webm"):
                    continue
                if prefix and p.name.startswith(f"{prefix}_"):
                    continue
                if min_age_s > 0.0:
                    try:
                        if (now_wall - p.stat().st_mtime) < min_age_s:
                            continue
                    except OSError:
                        continue
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
        except Exception:
            pass
        if removed:
            logger.info("Purged %d stale archived replay clip(s) from previous sessions", removed)
        return removed

    def _archive_clip(
        self,
        fight_id: str,
        saved_path: Optional[str],
        *,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Archive a saved OBS replay clip scoped to the active game session."""
        if not saved_path:
            return None
        raw_str = str(saved_path).strip()
        if not raw_str:
            return None
        is_real_obs = hasattr(self.obs, "request")
        final_path = raw_str.replace("\\", "/")
        src = Path(raw_str)
        if src.exists() and src.is_file():
            abs_src = src.resolve()
            # Guard against archiving an ancient OBS file left over from a previous session
            if is_real_obs:
                try:
                    age_s = time.time() - abs_src.stat().st_mtime
                    if age_s > 120.0:
                        logger.warning(
                            "Ignoring stale OBS replay file (age=%.0fs): %s",
                            age_s,
                            abs_src.name,
                        )
                        return None
                except OSError:
                    pass
            final_path = abs_src.as_posix()
            try:
                archive_dir = Path(self.config.highlight_archive_dir).resolve()
                archive_dir.mkdir(parents=True, exist_ok=True)
                ext = abs_src.suffix or ".mp4"
                safe_fid = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(fight_id)).strip("_") or "clip"
                dst = (archive_dir / f"{self._session_prefix}_{safe_fid}{ext}").resolve()
                if abs_src != dst:
                    shutil.copy2(abs_src, dst)
                final_path = dst.as_posix()
            except Exception:
                final_path = abs_src.as_posix()
        self.archived_clips[fight_id] = final_path
        clip_meta: Dict[str, Any] = {
            "fight_id": fight_id,
            "path": final_path,
            "session_prefix": self._session_prefix,
            "saved_wall_ts": time.time(),
            "buffer_s": float(self.config.replay_buffer_s),
            "tail_pad_s": float(self.TAIL_PAD_S),
        }
        q = self._queued
        if q is not None and q.fight_id == fight_id:
            clip_meta.update(
                {
                    "t_start_s": float(q.t_start_s),
                    "t_end_s": float(q.t_end_s),
                    "fight_dur_s": float(q.fight_dur_s),
                    "title": str(q.title),
                    "highlight_score": float(q.highlight_score),
                    "seek_start_ms": int(q.seek_start_ms),
                    "play_window_ms": int(q.play_window_ms),
                }
            )
        if isinstance(meta, dict):
            clip_meta.update(meta)
        self.archived_clip_meta[fight_id] = clip_meta
        if self.on_clip_archived is not None:
            try:
                self.on_clip_archived(fight_id, final_path)
            except Exception:
                pass
        return final_path

    def _resolve_playable_clip_path(self, clip_path: Optional[str]) -> Optional[str]:
        """Resolve clip_path to an OBS-safe absolute path, verifying existence on disk for real OBS."""
        if not clip_path or not str(clip_path).strip():
            return None
        raw = str(clip_path).strip()
        p = Path(raw)
        is_real_obs = hasattr(self.obs, "request")
        if p.exists() and p.is_file():
            abs_p = p.resolve()
            if is_real_obs and abs_p.stat().st_size <= 1024:
                return None
            return abs_p.as_posix()
        if is_real_obs:
            # Real OBS cannot open a missing/non-existent file -> refuse launching blank Scene_Replay
            return None
        # MockOBSClient virtual clip path (e.g. C:/Broadcast/Replays/replay_001.mkv)
        return raw.replace("\\", "/")

    def reset(self, *, clear_archive: bool = False) -> None:
        self.state = ReplayState()
        self._queued: Optional[_QueuedClip] = None
        self._last_saved_clip: Optional[_QueuedClip] = None
        self._countdown_end_s: float = 0.0
        self._play_started_s: float = 0.0
        self._play_started_wall: float = 0.0
        self._manual_launch_wall: float = 0.0
        self._manual_launch_game_s: float = -999.0
        self._last_replay_end_s: float = -999.0
        self._last_game_s: float = 0.0
        self._abort_clear_at_s: float = 0.0
        self._media_ended_flag: bool = False
        self._launching: bool = False
        self._finishing: bool = False
        self._preloading: bool = False
        self._preloaded_fight_id: Optional[str] = None
        self._preloaded_clip_path: Optional[str] = None
        self._last_obs_saved_path: Optional[str] = None
        self._last_obs_saved_wall: float = 0.0
        self._last_archive_save_wall: float = 0.0
        self._obs_saved_evt: Optional[asyncio.Event] = None
        self._play_hp_hist: Deque[Tuple[float, Dict[int, float]]] = collections.deque()
        if clear_archive:
            self.archived_clips.clear()
            self.archived_clip_meta.clear()
            self._session_seq += 1
            self._session_prefix = f"s{int(time.time())}_{self._session_seq}"

    async def capture_highlight_clip(
        self,
        fight_id: str,
        *,
        min_cooldown_s: float = 10.0,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Save & archive a replay-buffer clip for post-game montage without switching OBS scenes."""
        # Never capture while Scene_Replay is playing (would record a replay-of-a-replay!)
        if self.state.status == "playing" or self._launching:
            return self.archived_clips.get(fight_id)
        now = time.monotonic()
        if (now - self._last_archive_save_wall) < max(2.0, float(min_cooldown_s)):
            return self.archived_clips.get(fight_id)
        self._last_archive_save_wall = now
        return await self._save_and_wait_clip_path(fight_id, meta=meta)

    def _count_sides_taking_damage(self, t: float, players: List[PlayerFrame]) -> Tuple[int, int]:
        """Count alive blue & red champions taking >= 5% HP drop within a rolling 2.0s window."""
        curr: Dict[int, float] = {
            p.slot: float(p.hp_pct)
            for p in players
            if not p.is_dead and float(p.hp_pct) > 0.0
        }
        self._play_hp_hist.append((t, curr))
        while self._play_hp_hist and (t - self._play_hp_hist[0][0]) > 2.05:
            self._play_hp_hist.popleft()
        if len(self._play_hp_hist) < 2:
            return 0, 0

        blue_dmg = 0
        red_dmg = 0
        for p in players:
            if p.is_dead or p.slot not in curr:
                continue
            now_hp = curr[p.slot]
            peak_hp = max(
                (snap[p.slot] for _, snap in self._play_hp_hist if p.slot in snap),
                default=now_hp,
            )
            if (peak_hp - now_hp) >= 0.05:
                if p.team == "blue":
                    blue_dmg += 1
                else:
                    red_dmg += 1
        return blue_dmg, red_dmg

    @staticmethod
    def _norm_path(p: Optional[str]) -> Optional[str]:
        if not p or not str(p).strip():
            return None
        raw = str(p).strip()
        try:
            return str(Path(raw).resolve()).lower()
        except Exception:
            return raw.replace("\\", "/").lower()

    @staticmethod
    async def _wait_file_stable(path_str: str, max_wait_s: float = 2.0) -> bool:
        """Wait until a flushed OBS MP4 exists, is non-empty (>1 KB), and stops growing."""
        p = Path(str(path_str))
        deadline = time.monotonic() + max(0.2, float(max_wait_s))
        prev_size = -1
        while time.monotonic() <= deadline:
            try:
                if p.is_file():
                    sz = p.stat().st_size
                    if sz > 1024 and sz == prev_size:
                        return True
                    prev_size = sz
            except OSError:
                pass
            await asyncio.sleep(0.12)
        try:
            return p.is_file() and p.stat().st_size > 1024
        except OSError:
            return False

    async def _on_obs_event(self, ev_type: str, ev_data: dict[str, Any]) -> None:
        if ev_type == "ReplayBufferSaved":
            path = ev_data.get("savedReplayPath")
            if path:
                self._last_obs_saved_path = str(path)
                self._last_obs_saved_wall = time.monotonic()
                if self._obs_saved_evt is not None:
                    self._obs_saved_evt.set()
                elif self._queued is not None:
                    archived = self._archive_clip(self._queued.fight_id, str(path))
                    self._queued.clip_path = archived or str(path)
                    self.state.clip_path = self._queued.clip_path
        elif ev_type == "MediaInputPlaybackEnded":
            if ev_data.get("inputName") == self.config.replay_media_input:
                # Ignore stale MediaInputPlaybackEnded fired by OBS during file swap / first 1.5s!
                wall_elapsed_ms = (
                    (time.monotonic() - self._play_started_wall) * 1000.0
                    if self._play_started_wall > 0.0
                    else 0.0
                )
                if self._launching or self.state.status != "playing" or wall_elapsed_ms < 1500.0:
                    logger.debug(
                        "Ignoring early/stale MediaInputPlaybackEnded (launching=%s, status=%s, elapsed=%.0fms)",
                        self._launching,
                        self.state.status,
                        wall_elapsed_ms,
                    )
                    return
                self._media_ended_flag = True

    def compute_trim(self, fight_dur_s: float) -> tuple[int, int]:
        """Compute (seek_start_ms, play_window_ms) inside the rolling replay buffer."""
        buffer_ms = max(15000, int(self.config.replay_buffer_s) * 1000)
        clamped_dur = max(4.0, min(28.0, float(fight_dur_s)))
        total_capture_ms = int((clamped_dur + 4.0 + self.TAIL_PAD_S) * 1000)
        seek_start_ms = max(0, buffer_ms - total_capture_ms)
        play_window_ms = max(9000, min(22000, int((clamped_dur + 6.0) * 1000)))
        return seek_start_ms, play_window_ms

    # ------------------------------------------------------------------
    # Triggering & Caster Controls (F9 Veto / F10 Force)
    # ------------------------------------------------------------------

    def on_fight_event(self, fev: FightEvent) -> None:
        if not self.enabled:
            return
        if fev.kind not in ("FIGHT_ENDED", "SOLO_HIGHLIGHT"):
            return
        if fev.highlight_score < self.HIGHLIGHT_MIN:
            return
        # Don't overwrite an actively playing replay with a lower-value clip
        if self.state.status == "playing":
            return

        fight_dur = max(4.0, fev.t_end_s - fev.t_start_s)
        seek_ms, win_ms = self.compute_trim(fight_dur)
        mm = int(fev.t_start_s // 60)
        ss = int(fev.t_start_s % 60)
        title = (
            f"REPLAY · {mm:02d}:{ss:02d} ({fev.kills_blue}-{fev.kills_red})"
            if fev.kind == "FIGHT_ENDED"
            else f"REPLAY · {fev.reason.upper()} ({mm:02d}:{ss:02d})"
        )
        clip = _QueuedClip(
            fight_id=fev.fight_id,
            t_start_s=fev.t_start_s,
            t_end_s=fev.t_end_s,
            fight_dur_s=fight_dur,
            highlight_score=fev.highlight_score,
            title=title,
            save_at_s=fev.t_end_s + self.TAIL_PAD_S,
            earliest_play_s=fev.t_end_s + self.POST_FIGHT_BREATH_S,
            expires_at_s=fev.t_end_s + self.MAX_QUEUE_WAIT_S,
            seek_start_ms=seek_ms,
            play_window_ms=win_ms,
        )
        self._queued = clip
        self.state = ReplayState(
            status="buffering",
            fight_id=clip.fight_id,
            fight_timestamp_s=clip.t_start_s,
            seek_start_ms=seek_ms,
            play_window_ms=win_ms,
            speed_pct=self.config.replay_speed_pct,
            highlight_score=clip.highlight_score,
            title=clip.title,
        )

    async def veto(self, reason: str = "Caster veto (F9)") -> None:
        """Immediately cancel queued/countdown replay OR abort active replay."""
        if self.state.status == "playing" or self._launching:
            await self._abort_replay(self._last_game_s, reason=reason)
        else:
            self._queued = None
            self.state = ReplayState(status="idle", abort_reason=reason)

    async def _save_and_wait_clip_path(
        self,
        fight_id: str,
        *,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Request SaveReplayBuffer and wait cleanly for OBS to finish flushing the NEW MP4."""
        is_real_obs = hasattr(self.obs, "request")
        if is_real_obs and not getattr(self.obs, "connected", False):
            logger.warning("SaveReplayBuffer skipped: OBS WebSocket is not connected")
            return None
        prev_path = getattr(self.obs, "_last_saved_path", None)
        if is_real_obs:
            # Query OBS's current last replay path BEFORE saving so we NEVER confuse a stale
            # older clip (e.g. from before server boot) with the new SaveReplayBuffer output!
            try:
                queried_prev = await self.obs.get_last_replay_buffer_replay()
                if queried_prev:
                    prev_path = queried_prev
            except Exception:
                pass
            if not getattr(self.obs, "_replay_buffer_active", True):
                try:
                    await self.obs.start_replay_buffer()
                except Exception as exc:
                    logger.warning("Auto StartReplayBuffer warning: %s", exc)

        prev_norm = self._norm_path(prev_path)
        save_req_wall = time.monotonic()
        evt = asyncio.Event() if is_real_obs else None
        if evt is not None:
            self._obs_saved_evt = evt

        try:
            try:
                await self.obs.save_replay_buffer()
            except Exception as exc:
                logger.warning("SaveReplayBuffer warning: %s", exc)
                if is_real_obs:
                    try:
                        await self.obs.start_replay_buffer()
                    except Exception:
                        pass

            if not is_real_obs:
                try:
                    fetched = await self.obs.get_last_replay_buffer_replay()
                except Exception:
                    fetched = None
                path = fetched or prev_path
                return self._archive_clip(fight_id, path, meta=meta) if path else None

            # Real OBS: wait up to 6.0s for ReplayBufferSaved event OR a brand-new path from
            # GetLastReplayBufferReplay, then verify the MP4 has finished flushing to disk.
            deadline = save_req_wall + 6.0
            fresh_path: Optional[str] = None
            while time.monotonic() < deadline:
                if self._last_obs_saved_wall >= save_req_wall and self._last_obs_saved_path:
                    cand = self._last_obs_saved_path
                    if await self._wait_file_stable(cand, max_wait_s=2.0):
                        fresh_path = cand
                        break
                try:
                    fetched = await self.obs.get_last_replay_buffer_replay()
                except Exception:
                    fetched = None
                if fetched and self._norm_path(fetched) != prev_norm:
                    if await self._wait_file_stable(str(fetched), max_wait_s=2.0):
                        fresh_path = str(fetched)
                        break
                if evt is not None:
                    evt.clear()
                    try:
                        await asyncio.wait_for(evt.wait(), timeout=0.20)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(0.20)

            if not fresh_path:
                logger.warning(
                    "SaveReplayBuffer timed out waiting for a new MP4 (prev=%r)", prev_path
                )
                return None
            return self._archive_clip(fight_id, fresh_path, meta=meta)
        finally:
            if self._obs_saved_evt is evt:
                self._obs_saved_evt = None

    async def force_now(self, t_game_s: Optional[float] = None) -> bool:
        """Immediately launch queued clip (or save a fresh rolling clip on-demand) on F10."""
        if self._launching or self.state.status == "playing":
            return True
        t = self._last_game_s if t_game_s is None else t_game_s
        clip = self._queued
        if (
            clip is None
            and self._last_saved_clip is not None
            and self._last_saved_clip.fight_id != "manual_replay"
            and abs(t - self._last_saved_clip.t_end_s) <= 45.0
        ):
            clip = self._last_saved_clip
        if clip is None:
            # Save current rolling buffer on-demand and play last 12s!
            path = await self._save_and_wait_clip_path("manual_replay")
            seek_ms, win_ms = self.compute_trim(8.0)
            clip = _QueuedClip(
                fight_id="manual_replay",
                t_start_s=max(0.0, t - 12.0),
                t_end_s=t,
                fight_dur_s=8.0,
                highlight_score=1.0,
                title=f"MANUAL REPLAY · {int(t//60):02d}:{int(t%60):02d}",
                save_at_s=t,
                earliest_play_s=t,
                expires_at_s=t + 30.0,
                save_requested=True,
                clip_path=path,
                seek_start_ms=seek_ms,
                play_window_ms=win_ms,
            )
            self._queued = clip
        elif not clip.save_requested:
            clip.save_requested = True
            saved_path = await self._save_and_wait_clip_path(clip.fight_id)
            if saved_path:
                clip.clip_path = saved_path
        elif not self._resolve_playable_clip_path(clip.clip_path):
            saved_path = await self._save_and_wait_clip_path(clip.fight_id)
            if saved_path:
                clip.clip_path = saved_path
        return await self._launch_replay(clip, t, manual=True)

    # ------------------------------------------------------------------
    # Main 10 Hz Tick
    # ------------------------------------------------------------------

    async def tick(
        self,
        frame: TelemetryFrame,
        events: List[GameEvent],
        *,
        combat_intensity: float,
        p_lull: float,
        multi_champ_hp_drop: int = 0,
    ) -> ReplayState:
        t = float(frame.t_game_s)
        # Re-entrancy guard: never overlap OBS launch/finish awaits across 10 Hz ticks
        if self._launching or self._finishing:
            self._last_game_s = t
            return self.state

        # Backward seek reset (sim chapter jump)
        if t + 1.0 < self._last_game_s:
            if self.state.status == "playing":
                await self._finish_replay(t)
            self.reset()
        self._last_game_s = t

        if self.state.status == "aborted" and t >= self._abort_clear_at_s:
            self.state = ReplayState(status="idle")

        # 1. ACTIVE PLAYBACK -> check HARD AUTO-ABORT (2+ blue AND 2+ red taking damage) or completion
        if self.state.status == "playing":
            blue_dmg, red_dmg = self._count_sides_taking_damage(t, frame.players)
            if blue_dmg >= 2 and red_dmg >= 2:
                why = f"Live teamfight breaking out ({blue_dmg}v{red_dmg} taking damage)"
                await self._abort_replay(t, reason=why)
                return self.state

            game_elapsed_ms = max(0.0, (t - self._play_started_s) * 1000.0)
            wall_elapsed_ms = (
                max(0.0, (time.monotonic() - self._play_started_wall) * 1000.0)
                if self._play_started_wall > 0.0
                else 0.0
            )
            elapsed_ms = int(max(game_elapsed_ms, wall_elapsed_ms))
            self.state.elapsed_ms = elapsed_ms
            if self.state.play_window_ms > 0:
                self.state.progress_pct = round(
                    min(1.0, elapsed_ms / float(self.state.play_window_ms)), 3
                )
            media_done = self._media_ended_flag and wall_elapsed_ms >= 1500.0
            if media_done or elapsed_ms >= self.state.play_window_ms:
                await self._finish_replay(t)
            return self.state

        # 2. QUEUED CLIP -> BUFFERING / LULL CHECK / COUNTDOWN
        clip = self._queued
        if clip is None:
            return self.state

        if t > clip.expires_at_s:
            self._queued = None
            self.state = ReplayState(status="idle")
            return self.state

        # Step A: SaveReplayBuffer after 3.0s tail pad
        is_real_obs = hasattr(self.obs, "request")
        if not clip.save_requested and t >= clip.save_at_s:
            clip.save_requested = True
            clip.save_requested_wall = time.monotonic()
            if is_real_obs:
                try:
                    clip.prev_saved_path = await self.obs.get_last_replay_buffer_replay()
                except Exception:
                    clip.prev_saved_path = getattr(self.obs, "_last_saved_path", None)
            try:
                await self.obs.save_replay_buffer()
            except Exception as exc:
                logger.warning("SaveReplayBuffer tick warning: %s", exc)
            if not is_real_obs and not clip.clip_path:
                try:
                    fetched = await self.obs.get_last_replay_buffer_replay()
                    clip.clip_path = self._archive_clip(clip.fight_id, fetched)
                except Exception:
                    pass
            self.state.clip_path = clip.clip_path
            self._last_saved_clip = clip

        if not clip.save_requested:
            return self.state

        if not clip.clip_path and t >= clip.save_at_s + 2.5:
            try:
                fetched = await self.obs.get_last_replay_buffer_replay()
                if fetched and (
                    not is_real_obs
                    or (
                        self._norm_path(fetched) != self._norm_path(clip.prev_saved_path)
                        and Path(str(fetched)).is_file()
                        and Path(str(fetched)).stat().st_size > 1024
                    )
                ):
                    clip.clip_path = self._archive_clip(clip.fight_id, fetched)
            except Exception:
                pass
            self.state.clip_path = clip.clip_path

        # Step B: Lull-gated countdown
        min_obj_eta = min(frame.objectives.next_drake_eta_s, frame.objectives.top_pit_eta_s)
        cooldown_clear = (t - self._last_replay_end_s) >= self.REPLAY_COOLDOWN_S
        safe_lull = (
            t >= clip.earliest_play_s
            and combat_intensity < 0.20
            and p_lull >= 0.65
            and min_obj_eta > 25.0
            and cooldown_clear
        )

        if self.state.status == "buffering":
            if safe_lull and clip.clip_path:
                self.state.status = "countdown"
                self._countdown_end_s = t + self.COUNTDOWN_S
                self.state.countdown_s = self.COUNTDOWN_S
                # Pre-load & seek Replay_Media during the 3.0s countdown while still on Scene_Live
                # so Scene_Replay opens immediately on the exact first decoded frame (ZERO black flash!).
                if (
                    hasattr(self.obs, "request")
                    and not self._preloading
                    and self._preloaded_fight_id != clip.fight_id
                ):
                    try:
                        asyncio.get_running_loop().create_task(
                            self._preload_replay_media(clip),
                            name=f"preload-replay-{clip.fight_id}",
                        )
                    except RuntimeError:
                        pass
        elif self.state.status == "countdown":
            if combat_intensity >= 0.35 or p_lull < 0.45:
                # Action picked back up during countdown -> pause back to buffering
                self.state.status = "buffering"
                self.state.countdown_s = 0.0
            else:
                rem = max(0.0, self._countdown_end_s - t)
                self.state.countdown_s = round(rem, 1)
                if rem <= 0.05:
                    await self._launch_replay(clip, t)

        return self.state

    # ------------------------------------------------------------------
    # OBS Execution Helpers
    # ------------------------------------------------------------------

    async def _preload_replay_media(self, clip: _QueuedClip) -> bool:
        """Warm Replay_Media decoder, seek to exact fight start, and pause BEFORE switching scenes.

        Eliminates the black-screen / Frame-0 jump on Scene_Replay transitions by decoding
        the target keyframe in GPU memory while Scene_Live is still on program!
        """
        if self._preloading:
            return False
        playable_path = self._resolve_playable_clip_path(clip.clip_path)
        if not playable_path:
            return False
        self._preloading = True
        try:
            await self.obs.set_input_settings(
                self.config.replay_media_input,
                {
                    "local_file": playable_path,
                    "is_local_file": True,
                    "speed_percent": self.config.replay_speed_pct,
                    "restart_on_activate": False,
                    "looping": False,
                    "close_when_inactive": False,
                    "clear_on_media_end": False,
                    "hw_decode": True,
                },
            )
            if hasattr(self.obs, "request"):
                try:
                    await self.obs.trigger_media_input_action(
                        self.config.replay_media_input, "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART"
                    )
                except Exception:
                    pass
                media_dur_ms: Optional[int] = None
                for _ in range(12):
                    try:
                        ms = await self.obs.request(
                            "GetMediaInputStatus",
                            {"inputName": self.config.replay_media_input},
                            timeout=1.5,
                        )
                        if isinstance(ms, dict):
                            dur = ms.get("mediaDuration")
                            mstate = str(ms.get("mediaState") or "")
                            if dur and int(dur) > 0:
                                media_dur_ms = int(dur)
                            if mstate == "OBS_MEDIA_STATE_PLAYING" and media_dur_ms:
                                break
                    except Exception:
                        break
                    await asyncio.sleep(0.08)

                seek_ms = max(0, int(clip.seek_start_ms))
                if media_dur_ms is not None and media_dur_ms > 0:
                    max_seek = max(0, media_dur_ms - max(3000, int(clip.play_window_ms)))
                    if seek_ms > max_seek:
                        seek_ms = max_seek
                    clip.seek_start_ms = seek_ms
                    self.state.seek_start_ms = seek_ms
                try:
                    await self.obs.set_media_input_cursor(self.config.replay_media_input, seek_ms)
                    await asyncio.sleep(0.14)
                    await self.obs.trigger_media_input_action(
                        self.config.replay_media_input, "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PAUSE"
                    )
                except Exception as exc:
                    logger.debug("Replay preload seek/pause warning: %s", exc)
                    return False
                self._preloaded_fight_id = clip.fight_id
                self._preloaded_clip_path = playable_path
                return True
            return False
        except Exception as exc:
            logger.debug("Replay preload warning: %s", exc)
            return False
        finally:
            self._preloading = False

    async def _launch_replay(
        self, clip: _QueuedClip, t_game_s: float, *, manual: bool = False
    ) -> bool:
        if self._launching or self.state.status == "playing":
            return True

        playable_path = self._resolve_playable_clip_path(clip.clip_path)
        if not playable_path:
            # Never switch OBS to a blank Scene_Replay when no saved clip exists!
            if hasattr(self.obs, "request") and not getattr(self.obs, "_replay_buffer_active", True):
                try:
                    await self.obs.start_replay_buffer()
                except Exception:
                    pass
            self._queued = None
            self.state = ReplayState(
                status="idle",
                abort_reason="Start Replay Buffer in OBS first (no saved replay clip)",
            )
            logger.warning("Skipping replay launch: no playable clip file (%r)", clip.clip_path)
            return False

        clip.clip_path = playable_path

        # Lock state BEFORE first await so 10 Hz tick() can NEVER re-enter or spam OBS!
        self._launching = True
        self._media_ended_flag = False
        self._play_hp_hist.clear()
        self._play_started_s = t_game_s
        self._play_started_wall = time.monotonic()
        if manual:
            self._manual_launch_wall = self._play_started_wall
            self._manual_launch_game_s = t_game_s
        else:
            self._manual_launch_wall = 0.0
            self._manual_launch_game_s = -999.0
        self._last_saved_clip = clip
        self._queued = None
        self.state = ReplayState(
            status="playing",
            fight_id=clip.fight_id,
            fight_timestamp_s=clip.t_start_s,
            clip_path=playable_path,
            seek_start_ms=clip.seek_start_ms,
            play_window_ms=clip.play_window_ms,
            elapsed_ms=0,
            progress_pct=0.0,
            countdown_s=0.0,
            speed_pct=self.config.replay_speed_pct,
            highlight_score=clip.highlight_score,
            title=clip.title,
        )

        try:
            is_real_obs = hasattr(self.obs, "request")
            # Wait briefly if background countdown preload is finishing
            if is_real_obs and self._preloading:
                for _ in range(15):
                    if not self._preloading:
                        break
                    await asyncio.sleep(0.06)

            already_preloaded = bool(
                is_real_obs
                and self._preloaded_fight_id == clip.fight_id
                and self._preloaded_clip_path == playable_path
            )
            if is_real_obs and not already_preloaded:
                # Pre-load & seek BEFORE cutting to Scene_Replay (even on F10 manual force!)
                already_preloaded = await self._preload_replay_media(clip)

            if not already_preloaded:
                try:
                    await self.obs.set_input_settings(
                        self.config.replay_media_input,
                        {
                            "local_file": playable_path,
                            "is_local_file": True,
                            "speed_percent": self.config.replay_speed_pct,
                            "restart_on_activate": True,
                            "looping": False,
                            "close_when_inactive": False,
                            "clear_on_media_end": False,
                            "hw_decode": True,
                        },
                    )
                except Exception as exc:
                    logger.warning("OBS SetInputSettings warning: %s", exc)

            try:
                await self.obs.set_current_scene_transition(self.config.stinger_transition)
            except Exception as exc:
                logger.debug("OBS SetCurrentSceneTransition warning: %s", exc)

            if self.on_stinger:
                try:
                    self.on_stinger("INSTANT REPLAY")
                except Exception:
                    pass

            if already_preloaded:
                # Unpause pre-decoded frame right as the Stinger cuts to Scene_Replay -> ZERO black flash!
                try:
                    await self.obs.trigger_media_input_action(
                        self.config.replay_media_input, "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PLAY"
                    )
                except Exception as exc:
                    logger.debug("Replay resume PLAY warning: %s", exc)

            try:
                await self.obs.set_current_program_scene(self.config.scene_replay)
            except Exception as exc:
                logger.warning("OBS SetCurrentProgramScene(Scene_Replay) warning: %s", exc)

            if not already_preloaded:
                # Fallback path (MockOBSClient or if preload failed): seek cleanly after scene cut
                seek_ms = max(0, int(clip.seek_start_ms))
                if is_real_obs:
                    media_dur_ms: Optional[int] = None
                    for _ in range(10):
                        try:
                            ms = await self.obs.request(
                                "GetMediaInputStatus",
                                {"inputName": self.config.replay_media_input},
                                timeout=1.5,
                            )
                            if isinstance(ms, dict):
                                dur = ms.get("mediaDuration")
                                cur = ms.get("mediaCursor")
                                mstate = str(ms.get("mediaState") or "")
                                if dur and int(dur) > 0:
                                    media_dur_ms = int(dur)
                                if (
                                    mstate == "OBS_MEDIA_STATE_PLAYING"
                                    and media_dur_ms
                                    and cur is not None
                                    and int(cur) >= 80
                                ):
                                    break
                        except Exception:
                            break
                        await asyncio.sleep(0.08)
                    if media_dur_ms is not None and media_dur_ms > 0:
                        max_seek = max(0, media_dur_ms - max(3000, int(clip.play_window_ms)))
                        if seek_ms > max_seek:
                            seek_ms = max_seek
                            self.state.seek_start_ms = seek_ms

                try:
                    await self.obs.set_media_input_cursor(self.config.replay_media_input, seek_ms)
                except Exception as first_exc:
                    logger.debug("SetMediaInputCursor initial attempt failed (%s); retrying in 250ms", first_exc)
                    await asyncio.sleep(0.25)
                    try:
                        await self.obs.set_media_input_cursor(self.config.replay_media_input, seek_ms)
                    except Exception as retry_exc:
                        logger.warning("SetMediaInputCursor retry warning (continuing playback): %s", retry_exc)

            # Anchor wall-clock playback timer right after seek settles & discard any stale EOF event
            self._play_started_wall = time.monotonic()
            if manual:
                self._manual_launch_wall = self._play_started_wall
            self._media_ended_flag = False
            self._preloaded_fight_id = None
            self._preloaded_clip_path = None
            return True
        finally:
            self._launching = False

    async def _abort_replay(self, t_game_s: float, *, reason: str) -> None:
        if self._finishing:
            return
        self._finishing = True
        self._launching = False
        self._queued = None
        self._last_replay_end_s = t_game_s
        self._abort_clear_at_s = t_game_s + 4.0
        self.state.status = "aborted"
        self.state.abort_reason = reason
        try:
            try:
                await self.obs.set_current_scene_transition(self.config.default_transition)
            except Exception:
                pass
            if self.on_stinger:
                try:
                    self.on_stinger("LIVE ACTION")
                except Exception:
                    pass
            try:
                await self.obs.set_current_program_scene(self.config.scene_live)
            except Exception as exc:
                logger.warning("OBS SetCurrentProgramScene(Scene_Live) abort warning: %s", exc)
            try:
                await self.obs.trigger_media_input_action(
                    self.config.replay_media_input, "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_STOP"
                )
            except Exception:
                pass
        finally:
            self._finishing = False

    async def _finish_replay(self, t_game_s: float) -> None:
        if self._finishing:
            return
        self._finishing = True
        self._launching = False
        self._last_replay_end_s = t_game_s
        self.state = ReplayState(status="idle")
        try:
            try:
                await self.obs.set_current_scene_transition(self.config.stinger_transition)
            except Exception:
                pass
            if self.on_stinger:
                try:
                    self.on_stinger("BACK TO LIVE")
                except Exception:
                    pass
            try:
                await self.obs.set_current_program_scene(self.config.scene_live)
            except Exception as exc:
                logger.warning("OBS SetCurrentProgramScene(Scene_Live) finish warning: %s", exc)
            try:
                await self.obs.trigger_media_input_action(
                    self.config.replay_media_input, "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_STOP"
                )
            except Exception:
                pass
            try:
                await self.obs.set_current_scene_transition(self.config.default_transition)
            except Exception:
                pass
        finally:
            self._finishing = False
