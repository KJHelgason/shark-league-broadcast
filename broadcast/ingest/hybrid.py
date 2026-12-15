"""Unified Live Spectator Hybrid Ingestor and Deterministic SimFileIngestor.

- :class:`HybridSpectatorIngestor`: fuses :class:`LiveClientPoller`,
  :class:`ScreenCVExtractor`, :class:`DraftWaterfall`, and :class:`BroadcastModels`
  into 10 Hz ``(TelemetryFrame, List[GameEvent], DraftState)`` with a 2.0 s
  anti-flicker stale-frame hold so OBS browser sources never flash empty frames.
- :class:`SimFileIngestor`: plays back a deterministic ``sim_v1.jsonl`` match
  (e.g., ``broadcast/sim/whisky_danish_match.jsonl``) with play/pause, variable
  speed (0.25x..16x), chapter bookmark jumping, and restart.
"""
from __future__ import annotations

import inspect
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from broadcast.config.match_config import best_of_int, extract_lineup
from broadcast.ingest.draft_connectors import DraftWaterfall
from broadcast.ingest.live_client import LiveClientPoller
from broadcast.ingest.replay_api import ReplayAPIClient
from broadcast.ingest.screen_cv import ScreenCVExtractor
from broadcast.models.adapters import BroadcastModels
from broadcast.schema import (
    DraftState,
    GameEvent,
    MatchConfig,
    PlayerFrame,
    SimStatus,
    TeamFrame,
    TelemetryFrame,
)


def _players_to_wp_matrix(players: List[PlayerFrame]) -> Optional[Dict[str, List[List[Any]]]]:
    """Convert 10 PlayerFrames to LiveV2's 32-input player matrix."""
    if len(players) < 10:
        return None
    blue = [p for p in players if p.team == "blue"]
    red = [p for p in players if p.team == "red"]
    if len(blue) != 5 or len(red) != 5:
        return None
    role_order = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")

    def pack(side_list: List[PlayerFrame]) -> List[List[Any]]:
        by_r = {p.role: p for p in side_list}
        ordered = [by_r.get(r, side_list[i]) for i, r in enumerate(role_order)]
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

    return {"blue": pack(blue), "red": pack(red)}


def _enrich_frame_wp(frame: TelemetryFrame, models: BroadcastModels) -> TelemetryFrame:
    """Populate frame.win_prob_blue & frame.win_prob_driver using LiveV2."""
    b_dict = {
        "gold": frame.blue.gold,
        "kills": frame.blue.kills,
        "towers": frame.blue.towers,
        "inhib": frame.blue.inhibs,
        "barons": frame.blue.barons,
        "dragons": list(frame.blue.drakes) + (["elder"] * frame.blue.elders),
    }
    r_dict = {
        "gold": frame.red.gold,
        "kills": frame.red.kills,
        "towers": frame.red.towers,
        "inhib": frame.red.inhibs,
        "barons": frame.red.barons,
        "dragons": list(frame.red.drakes) + (["elder"] * frame.red.elders),
    }
    res = models.update_live_wp(
        frame.t_game_s,
        b_dict,
        r_dict,
        players=_players_to_wp_matrix(frame.players),
    )
    frame.win_prob_blue = float(res["wp_blue"])
    frame.win_prob_driver = str(res["driver"])
    return frame


# ---------------------------------------------------------------------------
# Live Hybrid Spectator Ingestor
# ---------------------------------------------------------------------------


class HybridSpectatorIngestor:
    """Vanguard-safe live ingestor combining LiveClient + ScreenCV + DraftWaterfall."""

    def __init__(
        self,
        config: MatchConfig,
        models: Optional[BroadcastModels] = None,
        *,
        live_client: Optional[LiveClientPoller] = None,
        replay_api: Optional[ReplayAPIClient] = None,
        screen_cv: Optional[ScreenCVExtractor] = None,
        draft_waterfall: Optional[DraftWaterfall] = None,
        stale_hold_s: float = 2.0,
        sidebar_cv_enabled: bool = True,
    ) -> None:
        self.config = config
        self.models = models or BroadcastModels()
        self._sidebar_cv_enabled = bool(sidebar_cv_enabled)
        self.live_client = live_client or LiveClientPoller(
            base_url=config.spectator.live_client_url,
            models=self.models,
        )
        self.replay_api = replay_api or ReplayAPIClient(
            base_url=config.spectator.replay_api_url,
            live_mode=True,
        )
        if screen_cv is not None:
            self.screen_cv = screen_cv
        else:
            cv_kwargs: Dict[str, Any] = {
                "minimap_positions_enabled": bool(config.spectator.enable_screen_cv),
            }
            if "sidebar_cv_enabled" in inspect.signature(ScreenCVExtractor.__init__).parameters:
                cv_kwargs["sidebar_cv_enabled"] = self._sidebar_cv_enabled
            self.screen_cv = ScreenCVExtractor(**cv_kwargs)
        self.draft = draft_waterfall or DraftWaterfall(config=config, models=self.models)
        self.stale_hold_s = float(stale_hold_s)

        self._last_frame: Optional[TelemetryFrame] = None
        self._last_frame_wall_s: float = 0.0
        self._last_cv: Dict[str, Any] = {}
        self._last_cv_wall_s: float = 0.0
        self._game_started_reconciled: bool = False
        self._seen_lc_reset_seq: int = self.live_client.last_auto_reset_seq
        self._init_pregame_models()

    def reset_for_new_game(
        self,
        game_number: Optional[int] = None,
        burned_champions: Optional[List[str]] = None,
    ) -> None:
        """Reset all live ingestor, gold, event, CV, and Win-Prob state for Game 2/3/4/5."""
        self.live_client.reset_for_new_game()
        self._seen_lc_reset_seq = self.live_client.last_auto_reset_seq
        self._last_frame = None
        self._last_frame_wall_s = 0.0
        self._last_cv = {}
        self._last_cv_wall_s = 0.0
        self._game_started_reconciled = False
        if hasattr(self.screen_cv, "reset"):
            self.screen_cv.reset()
        elif hasattr(self.screen_cv, "_last_positions") and isinstance(self.screen_cv._last_positions, dict):
            self.screen_cv._last_positions.clear()
        self._init_pregame_models()
        if game_number is not None:
            self.draft.reset_for_next_game(int(game_number), burned_champions=burned_champions)

    @property
    def active_inhibitors(self) -> List[Any]:
        return list(self.live_client.active_inhibitors)

    @property
    def recent_killfeed(self) -> List[Any]:
        return list(self.live_client.recent_killfeed)

    @property
    def active_popups(self) -> List[Any]:
        return list(self.live_client.active_popups)

    def _init_pregame_models(self) -> None:
        xelo = self.models.pregame_xelo(
            self.config.blue_team.name,
            self.config.red_team.name,
            bo=best_of_int(self.config),
            lineup_blue=extract_lineup(self.config.blue_team),
            lineup_red=extract_lineup(self.config.red_team),
        )
        self.models.reset_game(
            xelo_logit=xelo.get("xelo_logit"),
            pre_game_wp_blue=float(xelo.get("p_game_blue", 0.5)),
        )

    def update_config(self, config: MatchConfig) -> None:
        self.config = config
        self.draft.update_config(config)
        self._init_pregame_models()

    def apply_draft_action(self, payload: Dict[str, Any]) -> DraftState:
        return self.draft.apply_companion_action(payload)

    def step(self) -> Tuple[TelemetryFrame, List[GameEvent], DraftState]:
        """Execute one live ingestion tick with 2.0 s anti-flicker stale-frame hold."""
        now = time.time()
        draft_state = self.draft.poll()

        # 1. Optional out-of-process Screen CV read
        cv_players: Optional[Dict[int, Dict[str, Any]]] = None
        ocr_gold: Optional[Dict[str, int]] = None
        cv_fresh = False
        minimap_fresh = False

        if self.config.spectator.enable_screen_cv:
            picks_map = self._picks_dict(self._last_frame)
            t_ref = self._last_frame.t_game_s if self._last_frame else 0.0
            try:
                cv_res = self.screen_cv.capture_and_extract(t_game_s=t_ref, picks=picks_map)
            except Exception:
                cv_res = {"ok": False}
            if cv_res.get("ok"):
                self._last_cv = cv_res
                self._last_cv_wall_s = now
                cv_fresh = True
                minimap_fresh = bool(cv_res.get("minimap_ok"))
            elif self._last_cv and (now - self._last_cv_wall_s) <= self.stale_hold_s:
                cv_res = self._last_cv
                cv_fresh = True
                minimap_fresh = bool(cv_res.get("minimap_ok"))
            if cv_fresh:
                raw_cv_players = self._last_cv.get("players")
                if isinstance(raw_cv_players, dict):
                    if self._sidebar_cv_enabled:
                        cv_players = raw_cv_players
                    else:
                        # Side frames (interfaceFrames=False) are hidden: forward ONLY minimap pos_norm
                        # so LiveClientPoller keeps clean hp_pct=1.0 (alive) / 0.0 (dead) with zero garbage reads.
                        cv_players = {
                            int(slot): {"pos_norm": pdata.get("pos_norm")}
                            for slot, pdata in raw_cv_players.items()
                            if isinstance(pdata, dict) and pdata.get("pos_norm") is not None
                        }
                ocr_gold = self._last_cv.get("team_gold")

        # 2. Poll local Live Client Data API
        frame, events = self.live_client.poll(
            self.config,
            ocr_team_gold=ocr_gold,
            cv_players=cv_players,
        )

        # Auto-propagate LiveClientPoller Game 2/3/4/5 reset into CV & Win-Prob models!
        if self.live_client.last_auto_reset_seq != self._seen_lc_reset_seq:
            self._seen_lc_reset_seq = self.live_client.last_auto_reset_seq
            self._game_started_reconciled = False
            self._last_cv = {}
            self._last_cv_wall_s = 0.0
            if hasattr(self.screen_cv, "reset"):
                self.screen_cv.reset()
            elif hasattr(self.screen_cv, "_last_positions") and isinstance(self.screen_cv._last_positions, dict):
                self.screen_cv._last_positions.clear()
            self._init_pregame_models()

        if frame is not None:
            if not self._game_started_reconciled and len(frame.players) >= 10:
                draft_state = self.draft.reconcile_from_live(frame.players)
                self._game_started_reconciled = True
            frame.source_health["draft"] = draft_state.phase != "IDLE"
            frame.source_health["cv_sidebar"] = bool(cv_fresh and self._sidebar_cv_enabled)
            frame.source_health["cv_minimap"] = minimap_fresh
            frame.source_health["ocr_gold"] = bool(ocr_gold)
            _enrich_frame_wp(frame, self.models)
            self._last_frame = frame
            self._last_frame_wall_s = now
            return frame, events, draft_state

        # 3. Anti-flicker grace window: hold last valid live frame up to stale_hold_s
        if self._last_frame is not None and (now - self._last_frame_wall_s) <= self.stale_hold_s:
            held = self._last_frame.model_copy(deep=True)
            held.t_wall_ms = int(now * 1000)
            held.source_health["liveclient"] = False
            held.source_health["draft"] = draft_state.phase != "IDLE"
            return held, [], draft_state

        # 4. Waiting in Draft / Pre-game lobby (no live game yet)
        idle_frame = TelemetryFrame(
            t_game_s=0.0,
            t_wall_ms=int(now * 1000),
            game_phase="DRAFT",
            blue=TeamFrame(
                side="blue",
                tag=self.config.blue_team.tag,
                name=self.config.blue_team.name,
                logo_url=self.config.blue_team.logo_url,
                series_score=self.config.blue_team.series_score,
            ),
            red=TeamFrame(
                side="red",
                tag=self.config.red_team.tag,
                name=self.config.red_team.name,
                logo_url=self.config.red_team.logo_url,
                series_score=self.config.red_team.series_score,
            ),
            players=[],
            win_prob_blue=self.models._pre_game_wp_blue,
            win_prob_driver="Pre-Game XElo Projection",
            source_health={
                "liveclient": False,
                "cv_sidebar": cv_fresh,
                "cv_minimap": minimap_fresh,
                "ocr_gold": bool(ocr_gold),
                "draft": draft_state.phase != "IDLE",
            },
        )
        return idle_frame, [], draft_state

    def health(self) -> Dict[str, Any]:
        return {
            "mode": "live",
            "liveclient_connected": self.live_client.connected,
            "liveclient_error": self.live_client.last_error,
            "cv_backend": self.screen_cv.capturer.backend,
            "cv_engine": "rust_native" if getattr(self.screen_cv, "native_available", False) else "python",
            "draft_tier": self.draft.active_tier,
            "drafter": self.draft.status(),
            "models": self.models.health(),
        }

    @staticmethod
    def _picks_dict(frame: Optional[TelemetryFrame]) -> Optional[Dict[str, Dict[str, str]]]:
        if frame is None or len(frame.players) < 10:
            return None
        out: Dict[str, Dict[str, str]] = {"blue": {}, "red": {}}
        role_map = {"TOP": "top", "JUNGLE": "jungle", "MIDDLE": "mid", "BOTTOM": "bot", "UTILITY": "support"}
        for p in frame.players:
            out[p.team][role_map.get(p.role, p.role.lower())] = p.champion_key
        return out


# ---------------------------------------------------------------------------
# Deterministic Simulation File Ingestor (sim_v1.jsonl)
# ---------------------------------------------------------------------------


class SimFileIngestor:
    """Streams a deterministic JSONL match file with play/pause, speed, and chapter seek.

    Accepts both:
      1. Record-typed lines: ``{"type": "meta"|"chapter"|"draft"|"frame"|"event", ...}``
      2. Bundled tick lines: ``{"t_game_s": ..., "chapter": ..., "frame": {...}, "events": [...], "draft": {...}}``
    """

    def __init__(
        self,
        sim_path: str | os.PathLike[str],
        config: Optional[MatchConfig] = None,
        models: Optional[BroadcastModels] = None,
        *,
        speed: float = 1.0,
        autoplay: bool = True,
    ) -> None:
        self.sim_path = Path(sim_path)
        self.models = models or BroadcastModels()
        self.config = config or MatchConfig()
        self.speed: float = max(0.1, float(speed))
        self.playing: bool = bool(autoplay)

        self._ticks: List[Dict[str, Any]] = []
        self._chapters: List[Dict[str, Any]] = []
        self._cursor: int = 0
        self._accum_s: float = 0.0
        self._total_duration_s: float = 0.0
        self._current_chapter: str = "draft"
        self._last_draft: DraftState = DraftState()
        self._last_frame: TelemetryFrame = TelemetryFrame()
        self._pending_seek: bool = False

        self._load_file()
        self._init_pregame_models()

    def _init_pregame_models(self) -> None:
        xelo = self.models.pregame_xelo(
            self.config.blue_team.name,
            self.config.red_team.name,
            bo=best_of_int(self.config),
            lineup_blue=extract_lineup(self.config.blue_team),
            lineup_red=extract_lineup(self.config.red_team),
        )
        self.models.reset_game(
            xelo_logit=xelo.get("xelo_logit"),
            pre_game_wp_blue=float(xelo.get("p_game_blue", 0.5)),
        )
        self._cached_xelo = xelo

    def _load_file(self) -> None:
        if not self.sim_path.exists():
            raise FileNotFoundError(f"Simulation JSONL not found: {self.sim_path}")

        ticks: List[Dict[str, Any]] = []
        chapters_seen: Dict[str, Dict[str, Any]] = {}
        cur_chapter = "draft"
        cur_draft: Optional[Dict[str, Any]] = None
        pending_events: List[Dict[str, Any]] = []

        with open(self.sim_path, encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                rtype = str(rec.get("type") or rec.get("kind") or "").lower()

                if rtype == "meta":
                    cfg_data = rec.get("config") or rec.get("match_config")
                    if isinstance(cfg_data, dict):
                        self.config = MatchConfig.model_validate(cfg_data)
                    for ch in rec.get("chapters") or []:
                        if isinstance(ch, dict) and ch.get("id"):
                            chapters_seen[str(ch["id"])] = dict(ch)
                    continue

                if rtype == "chapter":
                    cid = str(rec.get("id") or rec.get("name") or rec.get("chapter") or f"ch_{len(chapters_seen)}")
                    cur_chapter = cid
                    chapters_seen[cid] = {
                        "id": cid,
                        "label": str(rec.get("label") or cid.replace("_", " ").title()),
                        "t_game_s": float(rec.get("t_game_s") or 0.0),
                        "tick_index": len(ticks),
                    }
                    continue

                if rtype == "event":
                    ev = rec.get("event") if isinstance(rec.get("event"), dict) else rec
                    pending_events.append(ev)
                    continue

                if rtype == "draft":
                    cur_draft = rec.get("draft") if isinstance(rec.get("draft"), dict) else rec
                    ch_tag = str(rec.get("chapter") or cur_chapter)
                    if ch_tag not in chapters_seen:
                        chapters_seen[ch_tag] = {
                            "id": ch_tag,
                            "label": ch_tag.replace("_", " ").title(),
                            "t_game_s": float(rec.get("t_game_s") or 0.0),
                            "tick_index": len(ticks),
                        }
                    ticks.append(
                        {
                            "t_game_s": float(rec.get("t_game_s") or 0.0),
                            "dt_s": float(rec.get("dt_s") or 0.5),
                            "chapter": ch_tag,
                            "draft": cur_draft,
                            "frame": rec.get("frame"),
                            "events": list(pending_events) + list(rec.get("events") or []),
                        }
                    )
                    pending_events.clear()
                    continue

                # Frame record or bundled tick record
                frame_dict = rec.get("frame") if isinstance(rec.get("frame"), dict) else (
                    rec if "t_game_s" in rec and ("players" in rec or "blue" in rec) else None
                )
                if isinstance(rec.get("draft"), dict):
                    cur_draft = rec["draft"]
                if rec.get("chapter"):
                    cur_chapter = str(rec["chapter"])
                    if cur_chapter not in chapters_seen:
                        t_val = float((frame_dict or rec).get("t_game_s") or 0.0)
                        chapters_seen[cur_chapter] = {
                            "id": cur_chapter,
                            "label": cur_chapter.replace("_", " ").title(),
                            "t_game_s": t_val,
                            "tick_index": len(ticks),
                        }

                if frame_dict is not None or cur_draft is not None:
                    t_val = float((frame_dict or rec).get("t_game_s") or 0.0)
                    evs = list(pending_events)
                    pending_events.clear()
                    for ev in rec.get("events") or []:
                        evs.append(ev)
                    ticks.append(
                        {
                            "t_game_s": t_val,
                            "dt_s": float(rec.get("dt_s") or 0.0),
                            "chapter": cur_chapter,
                            "draft": cur_draft,
                            "frame": frame_dict,
                            "events": evs,
                        }
                    )

        # Infer tick dt_s from neighboring timestamps when not explicitly provided
        for i in range(len(ticks)):
            if ticks[i]["dt_s"] <= 0.0:
                if i + 1 < len(ticks):
                    delta = ticks[i + 1]["t_game_s"] - ticks[i]["t_game_s"]
                    ticks[i]["dt_s"] = max(0.1, min(2.0, delta)) if delta > 0 else 0.5
                else:
                    ticks[i]["dt_s"] = 0.5

        # Ensure every chapter points to a valid tick_index
        for ch in chapters_seen.values():
            if "tick_index" not in ch:
                target_t = float(ch.get("t_game_s") or 0.0)
                idx = next((i for i, tk in enumerate(ticks) if tk["t_game_s"] >= target_t), 0)
                ch["tick_index"] = idx

        self._ticks = ticks
        self._chapters = sorted(chapters_seen.values(), key=lambda c: (int(c.get("tick_index", 0)), float(c.get("t_game_s", 0.0))))
        self._total_duration_s = max((tk["t_game_s"] for tk in ticks), default=0.0)
        if ticks:
            self._current_chapter = ticks[0]["chapter"]

    # ------------------------------------------------------------------ transport controls
    def chapters(self) -> List[Dict[str, Any]]:
        return list(self._chapters)

    def play(self) -> None:
        self.playing = True

    def pause(self) -> None:
        self.playing = False

    def set_speed(self, speed: float) -> None:
        self.speed = max(0.1, min(32.0, float(speed)))

    def restart(self) -> None:
        self._cursor = 0
        self._accum_s = 0.0
        self._pending_seek = True
        self._init_pregame_models()

    def seek_chapter(self, chapter_id: str) -> bool:
        key = str(chapter_id or "").strip().lower()
        for ch in self._chapters:
            if ch["id"].lower() == key or ch.get("label", "").lower() == key:
                self._cursor = max(0, min(len(self._ticks) - 1, int(ch["tick_index"])))
                self._accum_s = 0.0
                self._current_chapter = ch["id"]
                self._pending_seek = True
                self._init_pregame_models()
                return True
        return False

    def seek_time(self, t_game_s: float) -> None:
        target = float(t_game_s)
        idx = next((i for i, tk in enumerate(self._ticks) if tk["t_game_s"] >= target), max(0, len(self._ticks) - 1))
        self._cursor = idx
        self._accum_s = 0.0
        self._pending_seek = True
        self._init_pregame_models()

    def status(self) -> SimStatus:
        t_cur = self._ticks[self._cursor]["t_game_s"] if self._ticks and self._cursor < len(self._ticks) else self._total_duration_s
        return SimStatus(
            active=True,
            playing=self.playing,
            speed=self.speed,
            current_chapter=self._current_chapter,
            chapters=self.chapters(),
            t_game_s=round(float(t_cur), 2),
            total_duration_s=round(float(self._total_duration_s), 2),
        )

    def step(self, dt_wall_s: float = 0.1) -> Tuple[TelemetryFrame, List[GameEvent], DraftState]:
        """Advance simulation by `dt_wall_s * speed` and emit latest frame + events + draft."""
        if not self._ticks:
            return self._last_frame, [], self._last_draft

        emitted_events: List[GameEvent] = []
        steps_to_emit: List[Dict[str, Any]] = []

        if self._pending_seek or (self._cursor == 0 and self._last_frame.t_wall_ms == 0):
            self._pending_seek = False
            steps_to_emit.append(self._ticks[self._cursor])
        elif self.playing:
            self._accum_s += max(0.0, float(dt_wall_s)) * self.speed
            while self._cursor < len(self._ticks):
                tk = self._ticks[self._cursor]
                if self._accum_s < tk["dt_s"]:
                    break
                self._accum_s -= tk["dt_s"]
                self._cursor = min(len(self._ticks) - 1, self._cursor + 1)
                steps_to_emit.append(self._ticks[self._cursor])
                if self._cursor >= len(self._ticks) - 1:
                    self.playing = False
                    break

        if not steps_to_emit:
            # Still return current frame (paused or sub-tick hold) with updated wall clock
            held = self._last_frame.model_copy(deep=True)
            held.t_wall_ms = int(time.time() * 1000)
            return held, [], self._last_draft

        for tk in steps_to_emit:
            self._current_chapter = tk["chapter"]
            if tk.get("draft"):
                self._last_draft = DraftState.model_validate(tk["draft"])
                if self._last_draft.xelo_preview is None:
                    self._last_draft.xelo_preview = self._cached_xelo
            if tk.get("frame"):
                fr = TelemetryFrame.model_validate(tk["frame"])
                fr.t_wall_ms = int(time.time() * 1000)
                if fr.game_phase != "DRAFT" and fr.players:
                    _enrich_frame_wp(fr, self.models)
                self._last_frame = fr
            else:
                self._last_frame = TelemetryFrame(
                    t_game_s=tk["t_game_s"],
                    t_wall_ms=int(time.time() * 1000),
                    game_phase="DRAFT",
                    blue=TeamFrame(
                        side="blue",
                        tag=self.config.blue_team.tag,
                        name=self.config.blue_team.name,
                        series_score=self.config.blue_team.series_score,
                    ),
                    red=TeamFrame(
                        side="red",
                        tag=self.config.red_team.tag,
                        name=self.config.red_team.name,
                        series_score=self.config.red_team.series_score,
                    ),
                    win_prob_blue=self.models._pre_game_wp_blue,
                    win_prob_driver="Pre-Game XElo Projection",
                    source_health={
                        "liveclient": True,
                        "cv_sidebar": True,
                        "cv_minimap": True,
                        "ocr_gold": True,
                        "draft": True,
                    },
                )
            for raw_ev in tk.get("events") or []:
                emitted_events.append(GameEvent.model_validate(raw_ev))

        return self._last_frame, emitted_events, self._last_draft
