"""Top-level Broadcast Director Engine tying together detection, impact tracking,
power-play monitoring, statistical scheduling, history curves, and caster commands.
"""

from __future__ import annotations

import collections
import time
from typing import Any, Callable, Deque, Dict, List, Literal, Optional, Tuple

from broadcast.director.damage_tracker import FightImpactTracker
from broadcast.director.scheduler import BroadcastScheduler, SchedulerContext
from broadcast.director.teamfight import FightEvent, TeamfightDetector
from broadcast.schema import (
    BroadcastState,
    CasterCommand,
    DirectorMetrics,
    DraftState,
    FeatureToggles,
    FightSummary,
    GameEvent,
    InhibitorTimer,
    KillfeedEntry,
    MatchConfig,
    OBSStatus,
    PlayerFrame,
    PortraitPopup,
    PowerPlayState,
    ReplayState,
    SimStatus,
    TelemetryFrame,
)

EnrichFn = Callable[[TelemetryFrame, List[GameEvent]], TelemetryFrame]


class BroadcastDirectorEngine:
    """Orchestrates live/sim frames into the canonical 10 Hz :class:`BroadcastState`."""

    def __init__(
        self,
        config: Optional[MatchConfig] = None,
        *,
        mode: Literal["sim", "live"] = "sim",
        max_hp_fn: Optional[Callable[[PlayerFrame], float]] = None,
        enrich_frame_fn: Optional[EnrichFn] = None,
        matchup_card_fn: Optional[Callable[[TelemetryFrame, MatchConfig], Dict[str, Any]]] = None,
        models: Optional[Any] = None,
        use_fight_pull: bool = True,
    ) -> None:
        self.config = config or MatchConfig()
        self.mode = mode
        self.enrich_frame_fn = enrich_frame_fn
        self.matchup_card_fn = matchup_card_fn
        self.models = models

        self.detector = TeamfightDetector(
            featured_player=self.config.featured_player,
            use_fight_pull=use_fight_pull,
        )
        self.impact_tracker = FightImpactTracker(
            preferred_mode=self.config.spectator.damage_mode,
            max_hp_fn=max_hp_fn,
        )
        self.scheduler = BroadcastScheduler(features=self.config.features)

        self.draft = DraftState(
            first_pick_side=self.config.first_pick_side,
            fearless_burned=list(self.config.fearless_burned),
        )
        self.reset()

    def set_features(self, features: FeatureToggles) -> FeatureToggles:
        """Apply live FeatureToggles to engine config and scheduler."""
        self.config.features = features
        self.scheduler.set_features(features)
        return self.config.features

    def reset(self) -> None:
        self.detector.reset()
        self.impact_tracker.reset()
        self.scheduler.reset()

        self._seq: int = 0
        self._last_fight: Optional[FightSummary] = None
        self._last_fight_end_s: float = -999.0
        self._gold_history: List[Dict[str, Any]] = []
        self._wp_history: List[Dict[str, Any]] = []
        self._last_history_t: float = -10.0
        self._gold_window: Deque[Tuple[float, int]] = collections.deque()
        self._wp_window: Deque[Tuple[float, float]] = collections.deque()

        # Power-play state tracking (Baron 180s, Elder 150s)
        self._power_play: Optional[PowerPlayState] = None
        self._pp_start_gold_diff: int = 0
        self._pp_start_kills: int = 0
        self._pp_start_towers: int = 0
        self._pp_end_t: float = 0.0

        self._last_frame = TelemetryFrame()
        self._last_metrics = DirectorMetrics()
        self._latest_fight_events: List[FightEvent] = []
        # Schema v2 Pro Broadcast state trackers (inhibitors, killfeed, portrait popups, banners)
        self._inhib_down: Dict[Tuple[str, str], Tuple[float, bool]] = {}
        self._killfeed: Deque[KillfeedEntry] = collections.deque(maxlen=12)
        self._killfeed_seen_ids: set[int] = set()
        self._portrait_popups: List[PortraitPopup] = []
        self._seen_level_milestones: set[Tuple[int, int]] = set()
        self._seen_item_popups: set[Tuple[int, int]] = set()
        self._multikill_banner: Optional[Dict[str, Any]] = None
        self._objective_spawn_banner: Optional[Dict[str, Any]] = None
        self._spawn_banner_sent: set[Tuple[str, int, int]] = set()
        self._runes_map_cache: Optional[Dict[str, str]] = None

    @property
    def latest_fight_events(self) -> List[FightEvent]:
        return list(self._latest_fight_events)

    # ------------------------------------------------------------------
    # Core 10 Hz Step
    # ------------------------------------------------------------------

    def step(
        self,
        frame: TelemetryFrame,
        events: Optional[List[GameEvent]] = None,
        *,
        draft: Optional[DraftState] = None,
        replay_state: Optional[ReplayState] = None,
        obs_status: Optional[OBSStatus] = None,
        sim_status: Optional[SimStatus] = None,
        models_loaded: bool = False,
    ) -> BroadcastState:
        events = events or []
        if draft is not None:
            # Preserve caster's selected skin when ingest updates draft
            skin = self.draft.skin
            self.draft = draft.model_copy(update={"skin": skin})

        if self.enrich_frame_fn is not None:
            try:
                frame = self.enrich_frame_fn(frame, events)
            except Exception:
                pass
        elif self.models is not None:
            self._enrich_wp_with_models(frame)

        t = float(frame.t_game_s)
        # Detect backward time seek (e.g. chapter jump in simulation) -> reset director cleanly
        if self._seq > 0 and t + 1.0 < self._last_frame.t_game_s:
            saved_draft = self.draft
            self.reset()
            self.draft = saved_draft

        self._seq += 1
        self._last_frame = frame

        # 1. Update rolling gold & WP histories (every 5s or on major event)
        gold_diff = int(frame.blue.gold - frame.red.gold)
        self._update_histories(t, gold_diff, frame.win_prob_blue, events)
        delta_gold_120s, lead_flipped = self._gold_swing_120s(t, gold_diff)
        delta_wp_90s = self._wp_swing_90s(t, frame.win_prob_blue)

        # 2. Update Baron / Elder Power Play tracker & Pro Broadcast widgets
        self._update_power_play(frame, events)
        self._enrich_player_rune_icons(frame)
        inhibitors = self._update_inhibitors(frame, events)
        killfeed = self._update_killfeed(frame, events)
        portrait_popups = self._update_portrait_popups(frame, events)
        self._update_multikill_banner(frame, events)
        self._update_objective_spawn_banner(frame)

        # 3. Run Teamfight Detector
        det = self.detector.update(frame, events)
        self._latest_fight_events = list(det.events)

        # 4. Run Fight Impact Tracker alongside detector lifecycle
        if self.impact_tracker.active:
            self.impact_tracker.update(frame, events)

        for fev in det.events:
            if fev.kind == "FIGHT_STARTED":
                self.impact_tracker.start_fight(fev.fight_id, frame)
                self.impact_tracker.update(frame, events)
            elif fev.kind == "FIGHT_ENDED":
                if self.impact_tracker.active:
                    summary = self.impact_tracker.finalize(
                        frame,
                        t_end_s=fev.t_end_s,
                        peak_intensity=fev.peak_intensity,
                        highlight_score=fev.highlight_score,
                    )
                    self._last_fight = summary
                    self._last_fight_end_s = fev.t_end_s
                    self.scheduler.queue_post_fight(summary)

        # 5. Build optional featured-player matchup card data
        matchup_data = self._build_matchup_card(frame)

        # 6. Run Statistical Broadcast Scheduler
        replay_active = replay_state is not None and replay_state.status == "playing"
        ctx = SchedulerContext(
            combat_intensity=det.combat_intensity,
            fight_state=det.fight_state,
            fight_duration_s=det.fight_duration_s,
            last_fight_end_s=self._last_fight_end_s,
            delta_gold_120s=delta_gold_120s,
            gold_lead_flipped=lead_flipped,
            delta_wp_90s=delta_wp_90s,
            featured_player=self.config.featured_player,
            featured_team=self.config.featured_team,
            matchup_card_data=matchup_data,
        )
        slots, p_lull, active_reason, cooldowns, util_scores = self.scheduler.update(
            frame,
            events,
            ctx,
            replay_active=replay_active,
            power_play=self._power_play,
            last_fight=self._last_fight,
        )

        self._last_metrics = DirectorMetrics(
            combat_intensity=det.combat_intensity,
            p_lull=p_lull,
            fight_state=det.fight_state,
            fight_duration_s=det.fight_duration_s,
            active_reason=active_reason,
            cooldowns=cooldowns,
            utility_scores=util_scores,
            manual_override=self.scheduler._manual_override_label,
        )

        obs_st = obs_status or OBSStatus()
        sim_st = sim_status or SimStatus(active=(self.mode == "sim"), t_game_s=t)
        rep_st = replay_state or ReplayState()

        return BroadcastState(
            seq=self._seq,
            ts_ms=frame.t_wall_ms or int(time.time() * 1000),
            mode=self.mode,
            config=self.config,
            draft=self.draft,
            frame=frame,
            slots=slots,
            replay=rep_st,
            last_fight=self._last_fight,
            gold_history=list(self._gold_history),
            wp_history=list(self._wp_history),
            director_metrics=self._last_metrics,
            inhibitors=inhibitors if self.config.features.inhibitor_timers else [],
            killfeed=killfeed if self.config.features.killfeed else [],
            portrait_popups=portrait_popups,
            objective_spawn_banner=(
                dict(self._objective_spawn_banner)
                if (self.config.features.objective_spawn_banners and self._objective_spawn_banner)
                else None
            ),
            multikill_banner=dict(self._multikill_banner) if self._multikill_banner else None,
            health={
                "server_ok": True,
                "ingest_mode": self.mode,
                "liveclient": frame.source_health.get("liveclient", False),
                "cv_sidebar": frame.source_health.get("cv_sidebar", False),
                "cv_minimap": frame.source_health.get("cv_minimap", False),
                "ocr_gold": frame.source_health.get("ocr_gold", False),
                "obs_connected": obs_st.connected,
                "models_loaded": models_loaded,
            },
            obs_status=obs_st,
            sim_status=sim_st,
        )

    # ------------------------------------------------------------------
    # Caster Command Handling
    # ------------------------------------------------------------------

    def handle_command(self, cmd: CasterCommand) -> Dict[str, Any]:
        t = float(self._last_frame.t_game_s)
        p = cmd.payload or {}
        if cmd.action == "force_slot":
            slot = str(p.get("slot", "bottom_dock"))
            kind = str(p.get("kind", "scoreboard"))
            data = dict(p.get("data", {}) or {})
            if kind == "post_fight" and self._last_fight and not data:
                data = self._last_fight.model_dump()
            elif kind == "win_prob" and not data:
                d90 = self._wp_swing_90s(t, self._last_frame.win_prob_blue)
                data = {
                    "wp_blue": round(self._last_frame.win_prob_blue, 3),
                    "wp_red": round(1.0 - self._last_frame.win_prob_blue, 3),
                    "delta_90s": round(d90, 3),
                    "delta_pp": round(d90 * 100.0, 1),
                    "driver": self._last_frame.win_prob_driver or "Live Model",
                }
            elif kind == "player_matchup" and not data:
                data = self._build_matchup_card(self._last_frame)
            elif kind == "objective_setup" and not data:
                eta, name = self.scheduler._next_major_objective(self._last_frame)
                data = {
                    "objective": name,
                    "eta_s": round(eta, 1),
                    "soul_point_team": self._last_frame.objectives.soul_point_team,
                    "gold_diff": self._last_frame.blue.gold - self._last_frame.red.gold,
                }
            elif kind in ("leaderboard_vision", "leaderboard_cs", "leaderboard_role_gold") and not data:
                data = self.scheduler.build_leaderboard_data(self._last_frame, kind)
            self.scheduler.force_slot(slot=slot, kind=kind, t_game_s=t, data=data)
            return {"ok": True, "action": "force_slot", "slot": slot, "kind": kind}

        if cmd.action == "force_leaderboard":
            kind = str(p.get("kind") or "leaderboard_vision").strip().lower()
            if kind in ("auto", "clear", "none", "scoreboard"):
                self.scheduler.clear_override()
                return {"ok": True, "action": "force_leaderboard", "kind": "auto"}
            if kind not in ("leaderboard_vision", "leaderboard_cs", "leaderboard_role_gold"):
                kind = "leaderboard_vision"
            data = self.scheduler.build_leaderboard_data(self._last_frame, kind)
            self.scheduler.force_slot(slot="bottom_dock", kind=kind, t_game_s=t, data=data)
            return {"ok": True, "action": "force_leaderboard", "kind": kind, "data": data}

        if cmd.action == "clear_override":
            self.scheduler.clear_override()
            return {"ok": True, "action": "clear_override"}

        if cmd.action == "set_draft_skin":
            skin = str(p.get("skin", "frame"))
            if skin in ("frame", "bottom"):
                self.draft.skin = skin  # type: ignore[assignment]
            return {"ok": True, "skin": self.draft.skin}

        if cmd.action == "trigger_stinger":
            seq = self.scheduler.trigger_stinger(str(p.get("label", "DANISH LEAGUE")))
            return {"ok": True, "stinger_seq": seq}

        if cmd.action == "update_config":
            merged = self.config.model_dump()
            for k, v in p.items():
                if isinstance(v, dict) and isinstance(merged.get(k), dict):
                    merged[k].update(v)
                else:
                    merged[k] = v
            self.config = MatchConfig.model_validate(merged)
            self.detector.featured_player = self.config.featured_player.lower().strip()
            self.impact_tracker.preferred_mode = self.config.spectator.damage_mode
            self.scheduler.set_features(self.config.features)
            return {"ok": True, "config": self.config.model_dump()}

        if cmd.action == "set_features":
            raw = p.get("features") if isinstance(p.get("features"), dict) else p
            merged_ft = self.config.features.model_dump()
            for k, v in raw.items():
                if k in merged_ft:
                    merged_ft[k] = bool(v)
            updated = FeatureToggles.model_validate(merged_ft)
            self.set_features(updated)
            return {"ok": True, "features": updated.model_dump()}

        if cmd.action == "reset_features":
            updated = FeatureToggles()
            self.set_features(updated)
            return {"ok": True, "features": updated.model_dump()}

        return {"ok": False, "error": f"Unhandled director command: {cmd.action}"}

    # ------------------------------------------------------------------
    # Internal History, WP Model & Power-Play Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _players_to_wp_matrix(players: List[PlayerFrame]) -> Optional[Dict[str, List[List[Any]]]]:
        if len(players) < 10:
            return None
        blue = [p for p in players if p.team == "blue"]
        red = [p for p in players if p.team == "red"]
        if len(blue) != 5 or len(red) != 5:
            return None
        role_order = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")

        def _pack(side_list: List[PlayerFrame]) -> List[List[Any]]:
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

        return {"blue": _pack(blue), "red": _pack(red)}

    def _enrich_wp_with_models(self, frame: TelemetryFrame) -> None:
        if self.models is None or not hasattr(self.models, "update_live_wp"):
            return
        if self.mode != "live" and (frame.t_game_s <= 10.0 or bool(frame.win_prob_driver)):
            return
        try:
            blue_champs = [
                p.champion_key or p.champion
                for p in frame.players
                if p.team == "blue" and (p.champion_key or p.champion)
            ]
            red_champs = [
                p.champion_key or p.champion
                for p in frame.players
                if p.team == "red" and (p.champion_key or p.champion)
            ]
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
                players=self._players_to_wp_matrix(frame.players),
                blue_champs=blue_champs or None,
                red_champs=red_champs or None,
            )
            if self.mode == "live":
                frame.win_prob_blue = float(wp_res["wp_blue"])
            if not frame.win_prob_driver:
                frame.win_prob_driver = str(wp_res.get("driver") or "")
        except Exception:
            pass

    def _update_histories(
        self, t: float, gold_diff: int, wp_blue: float, events: List[GameEvent]
    ) -> None:
        event_marker: Optional[str] = None
        for ev in events:
            if ev.event_name == "BaronKill":
                event_marker = "BARON"
            elif ev.event_name == "DragonKill":
                dtype = str((ev.payload or {}).get("DragonType", "DRAKE"))
                event_marker = "ELDER" if dtype.lower() == "elder" else "DRAKE"
            elif ev.event_name == "HeraldKill":
                event_marker = "HERALD"
            elif ev.event_name == "HordeKill":
                event_marker = "GRUBS"
            elif ev.event_name == "Ace":
                event_marker = "ACE"

        if event_marker is not None or (t - self._last_history_t) >= 5.0 or not self._gold_history:
            self._gold_history.append(
                {"t": round(t, 1), "diff": gold_diff, "event": event_marker}
            )
            self._wp_history.append({"t": round(t, 1), "wp_blue": round(wp_blue, 4)})
            self._last_history_t = t
            if len(self._gold_history) > 600:
                self._gold_history = self._gold_history[::2] + [self._gold_history[-1]]
                self._wp_history = self._wp_history[::2] + [self._wp_history[-1]]

        self._gold_window.append((t, gold_diff))
        while self._gold_window and (t - self._gold_window[0][0]) > 120.0:
            self._gold_window.popleft()

        self._wp_window.append((t, wp_blue))
        while self._wp_window and (t - self._wp_window[0][0]) > 90.0:
            self._wp_window.popleft()

    def _gold_swing_120s(self, t: float, current_diff: int) -> Tuple[int, bool]:
        if not self._gold_window:
            return 0, False
        old_diff = self._gold_window[0][1]
        flipped = (old_diff > 500 and current_diff < -500) or (
            old_diff < -500 and current_diff > 500
        )
        return current_diff - old_diff, flipped

    def _wp_swing_90s(self, t: float, current_wp: float) -> float:
        if not self._wp_window:
            return 0.0
        return current_wp - self._wp_window[0][1]

    def _get_runes_map(self) -> Dict[str, str]:
        if self._runes_map_cache is not None:
            return self._runes_map_cache
        try:
            from broadcast.server import ddragon_cache

            fn = getattr(ddragon_cache, "get_runes_map", None)
            if callable(fn):
                res = fn()
                if isinstance(res, dict) and res:
                    self._runes_map_cache = {str(k).lower(): str(v) for k, v in res.items()}
                    return self._runes_map_cache
        except Exception:
            pass
        return {}

    def _enrich_player_rune_icons(self, frame: TelemetryFrame) -> None:
        rmap = self._get_runes_map()
        if not rmap:
            return
        for p in frame.players:
            if p.keystone and not p.keystone_icon:
                url = rmap.get(str(p.keystone).strip().lower())
                if url:
                    p.keystone_icon = url
            if p.secondary_rune_tree and not p.secondary_rune_icon:
                url = rmap.get(str(p.secondary_rune_tree).strip().lower())
                if url:
                    p.secondary_rune_icon = url

    @staticmethod
    def _parse_inhib_tag(raw: str) -> Optional[Tuple[str, str]]:
        s = str(raw or "").upper()
        if not s:
            return None
        team: Optional[str] = "blue" if ("T1" in s or "ORDER" in s or "BLUE" in s) else (
            "red" if ("T2" in s or "CHAOS" in s or "RED" in s) else None
        )
        lane: Optional[str] = None
        if "L1" in s or "TOP" in s:
            lane = "TOP"
        elif "C1" in s or "MID" in s:
            lane = "MID"
        elif "R1" in s or "BOT" in s:
            lane = "BOT"
        if team and lane:
            return team, lane
        return None

    def _update_inhibitors(
        self, frame: TelemetryFrame, events: List[GameEvent]
    ) -> List[InhibitorTimer]:
        if frame.inhibitors:
            return list(frame.inhibitors)
        t = float(frame.t_game_s)
        for ev in events:
            pl = ev.payload or {}
            raw_id = str(
                pl.get("InhibKilled")
                or pl.get("InhibRespawningSoon")
                or pl.get("InhibRespawned")
                or pl.get("inhib_id")
                or ""
            )
            parsed = self._parse_inhib_tag(raw_id)
            if parsed is None:
                it = str(pl.get("inhib_team") or pl.get("team") or "").lower().strip()
                il = str(pl.get("lane") or "").upper().strip()
                if it in ("blue", "red") and il in ("TOP", "MID", "BOT"):
                    parsed = (it, il)
            if parsed is None:
                continue
            if ev.event_name == "InhibKilled":
                self._inhib_down[parsed] = (float(ev.t_game_s or t), False)
            elif ev.event_name == "InhibRespawningSoon":
                kill_t = self._inhib_down.get(parsed, (t - 285.0, True))[0]
                self._inhib_down[parsed] = (kill_t, True)
            elif ev.event_name == "InhibRespawned":
                self._inhib_down.pop(parsed, None)

        active: List[InhibitorTimer] = []
        expired: List[Tuple[str, str]] = []
        for (team, lane), (kill_t, soon_flag) in self._inhib_down.items():
            rem = max(0.0, kill_t + 300.0 - t)
            if rem <= 0.0:
                expired.append((team, lane))
            else:
                active.append(
                    InhibitorTimer(
                        team=team,  # type: ignore[arg-type]
                        lane=lane,  # type: ignore[arg-type]
                        remaining_s=round(rem, 1),
                        respawning_soon=bool(soon_flag or rem <= 15.0),
                    )
                )
        for key in expired:
            self._inhib_down.pop(key, None)
        active.sort(key=lambda x: (x.team, {"TOP": 0, "MID": 1, "BOT": 2}[x.lane]))
        return active

    def _update_killfeed(
        self, frame: TelemetryFrame, events: List[GameEvent]
    ) -> List[KillfeedEntry]:
        t = float(frame.t_game_s)
        # Ingest structured killfeed from frame first (from LiveClientPoller)
        for entry in frame.killfeed:
            if entry.event_id not in self._killfeed_seen_ids:
                self._killfeed_seen_ids.add(entry.event_id)
                self._killfeed.append(entry)

        # Fallback: build KillfeedEntry from raw ChampionKill events (sim & live)
        by_name: Dict[str, PlayerFrame] = {}
        for p in frame.players:
            by_name[p.riot_id.lower()] = p
            by_name[p.display_name.lower()] = p
            by_name[p.riot_id.split("#", 1)[0].lower()] = p

        for ev in events:
            if ev.event_name != "ChampionKill" or ev.event_id in self._killfeed_seen_ids:
                continue
            pl = ev.payload or {}
            k_raw = str(pl.get("KillerName") or "").strip()
            v_raw = str(pl.get("VictimName") or "").strip()
            kp = by_name.get(k_raw.lower()) or by_name.get(k_raw.split("#", 1)[0].lower())
            vp = by_name.get(v_raw.lower()) or by_name.get(v_raw.split("#", 1)[0].lower())
            assisters: List[str] = []
            for a in pl.get("Assisters") or []:
                as_s = str(a or "").strip()
                ap = by_name.get(as_s.lower()) or by_name.get(as_s.split("#", 1)[0].lower())
                if ap is not None:
                    assisters.append(ap.champion_key or ap.champion)
            k_team: Literal["blue", "red", "neutral"] = (
                kp.team if kp is not None else (
                    ("red" if vp.team == "blue" else "blue") if vp is not None else "neutral"
                )
            )
            entry = KillfeedEntry(
                event_id=int(ev.event_id),
                t_game_s=float(ev.t_game_s or t),
                killer_name=kp.display_name if kp is not None else k_raw.split("#", 1)[0],
                killer_champ=kp.champion_key if kp is not None else "",
                killer_team=k_team,
                victim_name=vp.display_name if vp is not None else v_raw.split("#", 1)[0],
                victim_champ=vp.champion_key if vp is not None else "",
                assister_champs=assisters[:4],
                kill_streak=int(pl.get("KillStreak") or 1),
            )
            self._killfeed_seen_ids.add(ev.event_id)
            self._killfeed.append(entry)

        recent = [e for e in self._killfeed if (t - e.t_game_s) <= 6.0 and e.t_game_s <= t + 1.0]
        return recent[-4:]

    def _update_portrait_popups(
        self, frame: TelemetryFrame, events: List[GameEvent]
    ) -> List[PortraitPopup]:
        t = float(frame.t_game_s)
        existing_ids = {p.popup_id for p in self._portrait_popups}

        # 1. Accept popups emitted directly by LiveClientPoller / HybridSpectatorIngestor
        for pop in frame.portrait_popups:
            if pop.popup_id not in existing_ids:
                if pop.expires_at_s <= 0.0:
                    pop = pop.model_copy(update={"expires_at_s": (pop.t_game_s or t) + 4.5})
                self._portrait_popups.append(pop)
                existing_ids.add(pop.popup_id)

        # 2. Fallback detection for Level 6 / 11 / 16 milestones
        for p in frame.players:
            for milestone in (6, 11, 16):
                if p.level >= milestone and (p.slot, milestone) not in self._seen_level_milestones:
                    self._seen_level_milestones.add((p.slot, milestone))
                    # Avoid firing all 3 at once when joining mid-game at lvl 16
                    if p.level == milestone or (self._seq > 2 and p.level > milestone):
                        pid = f"lvl_{p.slot}_{milestone}"
                        if pid not in existing_ids:
                            self._portrait_popups.append(
                                PortraitPopup(
                                    popup_id=pid,
                                    slot=p.slot,
                                    team=p.team,
                                    kind="level",
                                    title=f"LVL {milestone}",
                                    subtitle=p.champion,
                                    level=milestone,
                                    t_game_s=t,
                                    expires_at_s=t + 4.5,
                                )
                            )
                            existing_ids.add(pid)

        # 3. Fallback detection for completed Legendary item events
        by_name: Dict[str, PlayerFrame] = {}
        for p in frame.players:
            by_name[p.riot_id.lower()] = p
            by_name[p.display_name.lower()] = p
            by_name[p.riot_id.split("#", 1)[0].lower()] = p

        for ev in events:
            if ev.event_name == "LevelMilestone":
                pl = ev.payload or {}
                lvl = int(pl.get("level") or 0)
                slot = pl.get("slot")
                team = str(pl.get("team") or "blue")
                if slot is not None and lvl in (6, 11, 16) and team in ("blue", "red"):
                    pid = str(pl.get("popup_id") or f"lvl_{int(slot)}_{lvl}")
                    if pid not in existing_ids:
                        self._portrait_popups.append(
                            PortraitPopup(
                                popup_id=pid,
                                slot=int(slot),
                                team=team,  # type: ignore[arg-type]
                                kind="level",
                                title=str(pl.get("title") or f"LVL {lvl}"),
                                subtitle=str(pl.get("subtitle") or pl.get("champion") or ""),
                                level=lvl,
                                t_game_s=float(ev.t_game_s or t),
                                expires_at_s=float(ev.t_game_s or t) + 4.5,
                            )
                        )
                        existing_ids.add(pid)
                continue
            if ev.event_name not in ("ItemCompleted", "ItemSpike", "ItemPurchasePopup"):
                continue
            pl = ev.payload or {}
            iid = int(pl.get("item_id") or 0)
            price = int(pl.get("price") or 3000)
            min_price = 900 if ev.event_name == "ItemPurchasePopup" else 2400
            if iid <= 0 or price < min_price:
                continue
            pname = str(pl.get("player_name") or pl.get("display_name") or "").strip()
            slot = pl.get("slot")
            pf = (
                next((x for x in frame.players if x.slot == int(slot)), None)
                if slot is not None
                else (by_name.get(pname.lower()) or by_name.get(pname.split("#", 1)[0].lower()))
            )
            if pf is None or (pf.slot, iid) in self._seen_item_popups:
                continue
            self._seen_item_popups.add((pf.slot, iid))
            pid = f"item_{pf.slot}_{iid}"
            if pid not in existing_ids:
                iname = str(pl.get("item_name") or f"Item {iid}")
                self._portrait_popups.append(
                    PortraitPopup(
                        popup_id=pid,
                        slot=pf.slot,
                        team=pf.team,
                        kind="item",
                        title=iname,
                        subtitle=pf.display_name,
                        icon_url=f"/assets/16.22.1/item/{iid}.png",
                        item_id=iid,
                        t_game_s=t,
                        expires_at_s=t + 4.5,
                    )
                )
                existing_ids.add(pid)

        self._portrait_popups = [p for p in self._portrait_popups if p.expires_at_s > t]
        return list(self._portrait_popups)

    def _update_multikill_banner(
        self, frame: TelemetryFrame, events: List[GameEvent]
    ) -> None:
        t = float(frame.t_game_s)
        if self._multikill_banner is not None and t >= float(self._multikill_banner.get("expires_at_s", 0.0)):
            self._multikill_banner = None

        by_name: Dict[str, PlayerFrame] = {}
        for p in frame.players:
            by_name[p.riot_id.lower()] = p
            by_name[p.display_name.lower()] = p
            by_name[p.riot_id.split("#", 1)[0].lower()] = p

        titles = {2: "DOUBLE KILL", 3: "TRIPLE KILL", 4: "QUADRA KILL", 5: "PENTA KILL"}
        for ev in events:
            if ev.event_name != "Multikill":
                continue
            pl = ev.payload or {}
            streak = int(pl.get("KillStreak") or pl.get("kill_streak") or pl.get("multikill") or 0)
            if streak < 2:
                continue
            k_raw = str(pl.get("KillerName") or pl.get("killer") or "").strip()
            kp = by_name.get(k_raw.lower()) or by_name.get(k_raw.split("#", 1)[0].lower())
            team = kp.team if kp is not None else str(pl.get("team") or "blue")
            if team not in ("blue", "red"):
                team = "blue"
            self._multikill_banner = {
                "kill_streak": min(5, streak),
                "title": titles.get(min(5, streak), "MULTIKILL"),
                "killer_name": kp.display_name if kp is not None else k_raw.split("#", 1)[0],
                "killer_champ": kp.champion if kp is not None else str(pl.get("champion") or ""),
                "killer_champ_key": kp.champion_key if kp is not None else str(pl.get("champion_key") or ""),
                "team": team,
                "t_game_s": round(t, 1),
                "expires_at_s": round(t + 5.0, 1),
            }

    def _update_objective_spawn_banner(self, frame: TelemetryFrame) -> None:
        t = float(frame.t_game_s)
        if not self.config.features.objective_spawn_banners or frame.game_phase == "DRAFT":
            self._objective_spawn_banner = None
            return

        obj = frame.objectives
        candidates: List[Tuple[str, float, bool]] = []
        drake_type = str(obj.next_drake_type or "").lower()
        if drake_type == "elder":
            drake_key = "ELDER DRAGON"
        elif obj.soul_point_team in ("blue", "red"):
            drake_key = "DRAGON SOUL"
        else:
            drake_key = "DRAGON"
        candidates.append((drake_key, float(obj.next_drake_eta_s), bool(obj.drake_alive)))

        top_map = {"GRUBS": "VOIDGRUBS", "HERALD": "RIFT HERALD", "BARON": "BARON"}
        top_key = top_map.get(str(obj.top_pit_type or "BARON").upper(), "BARON")
        candidates.append((top_key, float(obj.top_pit_eta_s), bool(obj.top_pit_alive)))

        # Refresh active banner countdown or clear if expired / objective spawned
        if self._objective_spawn_banner is not None:
            cur_obj = self._objective_spawn_banner.get("objective")
            match_cand = next((c for c in candidates if c[0] == cur_obj), None)
            if (
                t >= float(self._objective_spawn_banner.get("expires_at_s", 0.0))
                or match_cand is None
                or match_cand[2]
                or match_cand[1] <= 0.0
            ):
                self._objective_spawn_banner = None
            else:
                eta_i = max(1, int(round(match_cand[1])))
                self._objective_spawn_banner["eta_s"] = eta_i
                self._objective_spawn_banner["label"] = f"{cur_obj} SPAWNING IN 0:{eta_i:02d}"

        # Trigger new 60s (55..60) or 30s (24..30) spawn banner once per objective spawn
        for obj_key, eta, is_alive in candidates:
            if is_alive or eta <= 0.0:
                continue
            threshold: Optional[int] = None
            if 55.0 <= eta <= 60.0:
                threshold = 60
            elif 24.0 <= eta <= 30.0:
                threshold = 30
            if threshold is None:
                continue
            spawn_bucket = int(round((t + eta) / 30.0))
            dedupe_key = (obj_key, spawn_bucket, threshold)
            if dedupe_key in self._spawn_banner_sent:
                continue
            self._spawn_banner_sent.add(dedupe_key)
            eta_i = max(1, int(round(eta)))
            mm_s = f"{eta_i // 60}:{eta_i % 60:02d}"
            self._objective_spawn_banner = {
                "objective": obj_key,
                "eta_s": eta_i,
                "threshold_s": threshold,
                "label": f"{obj_key} SPAWNING IN {mm_s}",
                "expires_at_s": round(t + 6.0, 1),
            }
            break

    def _update_power_play(self, frame: TelemetryFrame, events: List[GameEvent]) -> None:
        t = float(frame.t_game_s)
        by_name = {p.riot_id.lower(): p.team for p in frame.players}
        by_name.update({p.display_name.lower(): p.team for p in frame.players})

        for ev in events:
            p = ev.payload or {}
            killer_team = by_name.get(str(p.get("KillerName", "")).lower())
            if ev.event_name == "BaronKill" and killer_team in ("blue", "red"):
                self._start_power_play(frame, "BARON", killer_team, 180.0)
            elif ev.event_name == "DragonKill" and str(p.get("DragonType", "")).lower() == "elder":
                if killer_team in ("blue", "red"):
                    self._start_power_play(frame, "ELDER", killer_team, 150.0)

        # Also honor direct baron_buff_rem_s / elder_buff_rem_s on TeamFrame if already active
        if self._power_play is None:
            for side, tf in (("blue", frame.blue), ("red", frame.red)):
                if tf.elder_buff_rem_s > 1.0:
                    self._start_power_play(frame, "ELDER", side, tf.elder_buff_rem_s)
                elif tf.baron_buff_rem_s > 1.0:
                    self._start_power_play(frame, "BARON", side, tf.baron_buff_rem_s)

        if self._power_play is not None:
            rem = max(0.0, self._pp_end_t - t)
            side = self._power_play.team
            tf = frame.blue if side == "blue" else frame.red
            if self._power_play.type == "BARON" and tf.baron_buff_rem_s > 0:
                rem = tf.baron_buff_rem_s
            elif self._power_play.type == "ELDER" and tf.elder_buff_rem_s > 0:
                rem = tf.elder_buff_rem_s

            sign = 1 if side == "blue" else -1
            cur_diff = (frame.blue.gold - frame.red.gold) * sign
            buffed_alive = sum(1 for pl in frame.players if pl.team == side and not pl.is_dead)

            if rem <= 0.1 or buffed_alive == 0:
                self._power_play.active = False
                self._power_play = None
            else:
                self._power_play.remaining_s = round(rem, 1)
                self._power_play.gold_diff_during = int(cur_diff - self._pp_start_gold_diff)
                self._power_play.kills_during = max(0, tf.kills - self._pp_start_kills)
                self._power_play.towers_during = max(0, tf.towers - self._pp_start_towers)
                self._power_play.buffed_alive = buffed_alive

    def _start_power_play(
        self,
        frame: TelemetryFrame,
        pp_type: Literal["BARON", "ELDER"],
        team: Literal["blue", "red"],
        duration_s: float,
    ) -> None:
        t = float(frame.t_game_s)
        sign = 1 if team == "blue" else -1
        tf = frame.blue if team == "blue" else frame.red
        self._pp_start_gold_diff = (frame.blue.gold - frame.red.gold) * sign
        self._pp_start_kills = tf.kills
        self._pp_start_towers = tf.towers
        self._pp_end_t = t + duration_s
        total = 180.0 if pp_type == "BARON" else 150.0
        self._power_play = PowerPlayState(
            active=True,
            type=pp_type,
            team=team,
            remaining_s=round(duration_s, 1),
            total_s=total,
            gold_diff_during=0,
            kills_during=0,
            towers_during=0,
            buffed_alive=sum(1 for pl in frame.players if pl.team == team and not pl.is_dead),
        )

    def _build_matchup_card(self, frame: TelemetryFrame) -> Dict[str, Any]:
        if self.matchup_card_fn is not None:
            try:
                out = self.matchup_card_fn(frame, self.config)
                if out:
                    return out
            except Exception:
                pass
        if not frame.players:
            return {}
        feat_key = self.config.featured_player.lower().strip()
        target = next(
            (p for p in frame.players if feat_key and (feat_key in p.display_name.lower() or feat_key in p.riot_id.lower())),
            frame.players[2] if len(frame.players) > 2 else frame.players[0],
        )
        opp = next(
            (p for p in frame.players if p.team != target.team and p.role == target.role),
            None,
        )
        if opp is None:
            return {}
        # Always keep Blue on left and Red on right so side colors/tags never swap
        blue_p, red_p = (target, opp) if target.team == "blue" else (opp, target)
        return {
            "role": blue_p.role,
            "left": {
                "name": blue_p.display_name,
                "champion": blue_p.champion,
                "champion_key": blue_p.champion_key,
                "team": blue_p.team,
                "kda": f"{blue_p.kills}/{blue_p.deaths}/{blue_p.assists}",
                "cs": blue_p.cs,
                "gold": blue_p.gold_est,
                "level": blue_p.level,
                "keystone": blue_p.keystone or "",
            },
            "right": {
                "name": red_p.display_name,
                "champion": red_p.champion,
                "champion_key": red_p.champion_key,
                "team": red_p.team,
                "kda": f"{red_p.kills}/{red_p.deaths}/{red_p.assists}",
                "cs": red_p.cs,
                "gold": red_p.gold_est,
                "level": red_p.level,
                "keystone": red_p.keystone or "",
            },
            "gold_diff": blue_p.gold_est - red_p.gold_est,
            "cs_diff": blue_p.cs - red_p.cs,
        }
