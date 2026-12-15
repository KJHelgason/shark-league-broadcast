"""Full-series Show Flow Controller managing pre-game, draft, live, post-game
debrief, automated highlights + Discord comms montage, deep breakdown slides,
and next-game draft readiness.
"""

from __future__ import annotations

import math
import re
import time
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Tuple

from broadcast.director.teamfight import FightEvent
from broadcast.schema import (
    BreakdownSlideKind,
    BroadcastState,
    CasterProfile,
    FeatureToggles,
    FightSummary,
    GameEvent,
    HighlightMoment,
    MatchConfig,
    PostGamePlayerRow,
    PostGameSummary,
    ShowFlowState,
    ShowPhase,
)

BREAKDOWN_SLIDES: Tuple[BreakdownSlideKind, ...] = (
    "combat_share",
    "gold_wp_story",
    "player_wpa",
    "series_fearless",
)

PHASE_TO_OBS_SCENE_KEY: Dict[ShowPhase, str] = {
    "pregame": "scene_pregame",
    "draft": "scene_draft",
    "loading": "scene_loading",
    "live": "scene_live",
    "postgame_debrief": "scene_postgame",
    "postgame_montage": "scene_montage",
    "postgame_breakdown": "scene_postgame",
    "awaiting_next_draft": "scene_postgame",
    "break": "scene_break",
}


def _norm_champ_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def _dedupe_champions(
    existing: Sequence[str],
    additions: Sequence[str] = (),
) -> List[str]:
    """Deduplicate champion names using normalized alphanumeric keys ('Kaisa' == \"Kai'Sa\")."""
    out: List[str] = []
    seen: set[str] = set()
    for ch in list(existing) + list(additions):
        s = str(ch or "").strip()
        if not s:
            continue
        key = _norm_champ_key(s)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


class ShowFlowController:
    """Drives the end-to-end broadcast show lifecycle across a Bo1/Bo3/Bo5 series."""

    def __init__(
        self,
        config: Optional[MatchConfig] = None,
        *,
        initial_phase: ShowPhase = "live",
        on_stinger: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.config = config or MatchConfig()
        self.on_stinger = on_stinger
        self.state = ShowFlowState(
            phase=initial_phase,
            next_game_number=self.config.game_number + 1,
            awaiting_draft_source=self.config.draft_source.mode,
        )
        self.postgame: Optional[PostGameSummary] = None
        self.completed_fights: List[FightSummary] = []
        self._highlights: List[HighlightMoment] = []
        self._clip_paths: Dict[str, str] = {}
        self._funny_counter: int = 0
        self._manual_slide_pinned: bool = False
        self._slide_elapsed_s: float = 0.0
        self._series_score_applied_for_game: Optional[int] = None
        self.loading_delay_source: Literal["configured", "lcu_auto", "live_detected"] = "configured"
        self.loading_live_client_ready: bool = False
        self._montage_wall_started: float = 0.0
        self._montage_max_duration_s: float = 0.0

    @property
    def features(self) -> FeatureToggles:
        return self.config.features

    def should_auto_next_draft(self) -> bool:
        return bool(self.config.features.auto_next_draft)

    def _featured_side(self) -> Literal["blue", "red"]:
        ft = self.config.featured_team.lower().strip()
        if ft and (
            ft in self.config.red_team.name.lower()
            or ft == self.config.red_team.tag.lower()
        ):
            return "red"
        return "blue"

    def _featured_roster(self) -> List[str]:
        return (
            list(self.config.red_team.roster)
            if self._featured_side() == "red"
            else list(self.config.blue_team.roster)
        )

    def _fire_stinger(self, label: str) -> None:
        if self.on_stinger is not None and self.config.features.stinger_transitions:
            self.on_stinger(label)

    def _is_postgame_phase_enabled(self, phase: ShowPhase) -> bool:
        ft = self.config.features
        if phase == "postgame_debrief":
            return bool(ft.postgame_debrief)
        if phase == "postgame_montage":
            return bool(ft.postgame_montage)
        if phase == "postgame_breakdown":
            return bool(ft.postgame_breakdown)
        return True

    def _first_enabled_postgame_phase(self, start_from: ShowPhase = "postgame_debrief") -> ShowPhase:
        chain: Tuple[ShowPhase, ...] = (
            "postgame_debrief",
            "postgame_montage",
            "postgame_breakdown",
            "awaiting_next_draft",
        )
        start_idx = chain.index(start_from) if start_from in chain else 0
        for candidate in chain[start_idx:]:
            if self._is_postgame_phase_enabled(candidate):
                return candidate
        return "awaiting_next_draft"

    def apply_features(self, features: FeatureToggles) -> Optional[ShowPhase]:
        """Apply live FeatureToggles updates mid-show."""
        self.config.features = features
        if not features.discord_comms:
            self.state.comms_recording_active = False
            self.state.comms_level_db = -60.0
        if not features.funny_moments:
            self._highlights = [m for m in self._highlights if m.kind != "funny_comms"]
            if self.postgame is not None:
                self.postgame.highlights = [
                    m for m in self.postgame.highlights if m.kind != "funny_comms"
                ]
        # If currently in loading or a post-game phase that was just turned OFF, smoothly advance
        if self.state.phase == "loading" and not features.loading_screen:
            return self.set_phase("live")
        if self.state.phase in ("postgame_debrief", "postgame_montage", "postgame_breakdown"):
            if not self._is_postgame_phase_enabled(self.state.phase):
                nxt = self._first_enabled_postgame_phase(self.state.phase)
                return self.set_phase(nxt)
        return None

    def enter_loading(
        self,
        *,
        delay_s: Optional[float] = None,
        delay_source: Literal["configured", "lcu_auto", "live_detected"] = "configured",
        force: bool = False,
    ) -> ShowPhase:
        """Enter the Spectator-Delay Loading phase (or skip straight to live if toggled OFF)."""
        if not force and not self.config.features.loading_screen:
            return self.set_phase("live")
        dur = float(delay_s if delay_s is not None else self.config.postgame_timing.spectator_delay_s)
        dur = max(0.0, dur)
        self.state.phase = "loading"
        self.state.phase_elapsed_s = 0.0
        self.state.phase_duration_s = round(dur, 1)
        self.state.phase_remaining_s = round(dur, 1)
        self.state.timer_paused = False
        self.loading_delay_source = delay_source
        self.loading_live_client_ready = False
        self._fire_stinger("LOADING INTO RIFT")
        return "loading"

    def enter_break(self, *, duration_s: Optional[float] = None) -> ShowPhase:
        """Enter dedicated Caster Break / Intermission phase (holds cleanly at 00:00)."""
        dur = float(duration_s if duration_s is not None else self.config.postgame_timing.break_duration_s)
        dur = max(0.0, dur)
        self.state.phase = "break"
        self.state.phase_elapsed_s = 0.0
        self.state.phase_duration_s = round(dur, 1)
        self.state.phase_remaining_s = round(dur, 1)
        self.state.timer_paused = False
        self._fire_stinger("INTERMISSION")
        return "break"

    def on_draft_complete(
        self,
        *,
        delay_s: Optional[float] = None,
        delay_source: Literal["configured", "lcu_auto", "live_detected"] = "configured",
    ) -> ShowPhase:
        """Transition cleanly from Draft Complete into Loading (if enabled) or Live."""
        if self.config.features.loading_screen:
            return self.enter_loading(delay_s=delay_s, delay_source=delay_source)
        return self.set_phase("live")

    def on_live_game_detected(self) -> ShowPhase:
        """Immediately transition from Loading (or Draft) into Live when Riot Spectator loads."""
        self.loading_live_client_ready = True
        self.loading_delay_source = "live_detected"
        prev = self.state.phase
        self.set_phase("live")
        if prev != "live":
            self._fire_stinger("LIVE ON THE RIFT")
        return "live"

    def reset_for_match(self, *, phase: ShowPhase = "draft") -> None:
        """Reset per-game accumulators when starting a new game in the series."""
        self.completed_fights.clear()
        self._highlights.clear()
        self._clip_paths.clear()
        self._funny_counter = 0
        self._manual_slide_pinned = False
        self._slide_elapsed_s = 0.0
        self.postgame = None
        self.state = ShowFlowState(
            phase=phase,
            next_game_number=self.config.game_number + 1,
            awaiting_draft_source=self.config.draft_source.mode,
            comms_recording_active=(phase == "live" and bool(self.config.features.discord_comms)),
        )

    # ------------------------------------------------------------------
    # Live Match Highlight & Funny-Moment Accumulation
    # ------------------------------------------------------------------

    def record_fight_summary(
        self, summary: FightSummary, *, video_clip_path: Optional[str] = None
    ) -> Optional[HighlightMoment]:
        self.completed_fights.append(summary)
        clip = video_clip_path or self._clip_paths.get(summary.fight_id)
        total_kills = summary.kills_blue + summary.kills_red
        if summary.highlight_score < 0.50 and total_kills < 2 and not summary.objective_tag:
            return None

        kind: Literal["teamfight", "solo_kill", "steal", "funny_comms", "ace", "baron"] = "teamfight"
        if summary.multikill_tag and "ACE" in summary.multikill_tag.upper():
            kind = "ace"
        elif summary.objective_tag and "STOLEN" in summary.objective_tag.upper():
            kind = "steal"
        elif summary.objective_tag and "BARON" in summary.objective_tag.upper():
            kind = "baron"

        mm = int(summary.t_start_s // 60)
        ss = int(summary.t_start_s % 60)
        title = summary.objective_tag or summary.multikill_tag or f"TEAMFIGHT ({summary.kills_blue}-{summary.kills_red})"
        gold_str = f"{summary.gold_swing_blue:+,}g" if summary.gold_swing_blue else "Even gold"
        subtitle = f"{mm:02d}:{ss:02d} · {summary.kills_blue}-{summary.kills_red} · {gold_str}"

        mvp_row = next((r for r in summary.players if r.mvp), None)
        feat_side = self._featured_side()
        speakers = [r.display_name for r in summary.players if r.team == feat_side][:4]
        feat_label = (
            self.config.featured_team
            or (self.config.red_team.name if feat_side == "red" else self.config.blue_team.name)
            or "the squad"
        )
        transcript = (
            f"\"{mvp_row.display_name} on {mvp_row.champion} carries the {title.lower()}!\""
            if mvp_row
            else f"\"Huge {title.lower()} call from {feat_label}!\""
        )

        moment = HighlightMoment(
            moment_id=summary.fight_id,
            t_start_s=max(0.0, summary.t_start_s - 2.0),
            t_end_s=summary.t_end_s + 2.0,
            kind=kind,
            title=title,
            subtitle=subtitle,
            score=round(max(summary.highlight_score, 0.55), 3),
            duration_s=round(
                min(
                    float(self.config.postgame_timing.montage_clip_duration_s),
                    max(8.0, summary.duration_s),
                ),
                1,
            ),
            video_clip_path=clip,
            comms_speakers=speakers,
            comms_transcript=transcript,
            waveform_peaks=self._default_waveform(summary.fight_id),
        )
        self._upsert_highlight(moment)
        return moment

    def record_fight_event(
        self, fev: FightEvent, *, video_clip_path: Optional[str] = None
    ) -> Optional[HighlightMoment]:
        if fev.kind != "SOLO_HIGHLIGHT":
            return None
        clip = video_clip_path or self._clip_paths.get(fev.fight_id)
        mm = int(fev.t_start_s // 60)
        ss = int(fev.t_start_s % 60)
        kind: Literal["teamfight", "solo_kill", "steal", "funny_comms", "ace", "baron"] = (
            "steal" if fev.objective_contested else "solo_kill"
        )
        moment = HighlightMoment(
            moment_id=fev.fight_id,
            t_start_s=max(0.0, fev.t_start_s),
            t_end_s=fev.t_end_s + 2.0,
            kind=kind,
            title=fev.reason.upper() or "HIGHLIGHT PLAY",
            subtitle=f"{mm:02d}:{ss:02d} · Highlight score {fev.highlight_score:.2f}",
            score=fev.highlight_score,
            duration_s=min(10.0, float(self.config.postgame_timing.montage_clip_duration_s)),
            video_clip_path=clip,
            comms_speakers=self._featured_roster()[:3],
            comms_transcript=f"\"Clean {fev.reason.lower()} — tempo is ours!\"",
            waveform_peaks=self._default_waveform(fev.fight_id),
        )
        self._upsert_highlight(moment)
        return moment

    def record_game_event(self, ev: GameEvent) -> Optional[HighlightMoment]:
        if ev.event_name == "FunnyComms":
            if not self.config.features.funny_moments:
                return None
            p = ev.payload or {}
            return self.mark_funny_moment(
                t_game_s=ev.t_game_s,
                label=str(p.get("title") or p.get("label") or "Funny Voice Comms"),
                speakers=list(p.get("speakers") or self._featured_roster()[:3]),
                transcript=str(p.get("transcript") or ""),
                peak_db=float(p.get("peak_db", 12.0) or 12.0),
            )
        return None

    def reset_live_highlights(self) -> None:
        """Clear accumulated highlights/fights/clip paths cleanly when a new live game or replay starts."""
        self._highlights.clear()
        self.completed_fights.clear()
        self._clip_paths.clear()
        self._funny_counter = 0

    @property
    def all_highlights(self) -> List[HighlightMoment]:
        """Return all accumulated highlights from the active game (before top-5 truncation)."""
        return list(self._highlights)

    def attach_video_clip(self, fight_id: str, clip_path: str) -> None:
        self._clip_paths[fight_id] = clip_path
        for m in self._highlights:
            if m.moment_id == fight_id:
                m.video_clip_path = clip_path
        if self.postgame is not None:
            for m in self.postgame.highlights:
                if m.moment_id == fight_id:
                    m.video_clip_path = clip_path

    def mark_funny_moment(
        self,
        t_game_s: float,
        label: str = "Funny Voice Comms Moment",
        *,
        speakers: Optional[List[str]] = None,
        transcript: str = "",
        peak_db: float = 12.0,
    ) -> Optional[HighlightMoment]:
        if not self.config.features.funny_moments:
            return None
        self._funny_counter += 1
        self.state.comms_funny_peaks += 1
        mid = f"funny_{self._funny_counter:03d}"
        mm = int(max(0.0, t_game_s) // 60)
        ss = int(max(0.0, t_game_s) % 60)
        moment = HighlightMoment(
            moment_id=mid,
            t_start_s=max(0.0, t_game_s - 6.0),
            t_end_s=max(4.0, t_game_s + 6.0),
            kind="funny_comms",
            title=label.upper() if len(label) <= 42 else label[:39].upper() + "...",
            subtitle=f"{mm:02d}:{ss:02d} · Voice Comms Peak (+{peak_db:.1f} dB)",
            score=round(min(0.98, 0.78 + max(0.0, peak_db - 9.0) * 0.03), 3),
            duration_s=min(12.0, float(self.config.postgame_timing.montage_clip_duration_s)),
            comms_speakers=speakers or self._featured_roster()[:3],
            comms_transcript=transcript or f"\"{label}\"",
            waveform_peaks=self._default_waveform(mid, funny=True),
        )
        self._upsert_highlight(moment)
        return moment

    def get_candidate_highlights(self, max_clips: int = 5) -> List[HighlightMoment]:
        """Select deduplicated top highlights, guaranteeing >=1 funny comms clip if enabled & present."""
        if not self._highlights:
            return []
        allow_funny = bool(self.config.features.funny_moments)
        funny = (
            sorted(
                [m for m in self._highlights if m.kind == "funny_comms"],
                key=lambda x: x.score,
                reverse=True,
            )
            if allow_funny
            else []
        )
        combat = sorted(
            [m for m in self._highlights if m.kind != "funny_comms"],
            key=lambda x: x.score,
            reverse=True,
        )

        selected: List[HighlightMoment] = []
        if funny:
            selected.append(funny[0])
        for m in combat + funny[1:]:
            if len(selected) >= max_clips:
                break
            # Deduplicate clips overlapping within 10s
            if any(abs(m.t_start_s - s.t_start_s) < 10.0 for s in selected):
                continue
            selected.append(m)

        selected.sort(key=lambda m: m.t_start_s)
        return selected

    def _upsert_highlight(self, moment: HighlightMoment) -> None:
        for i, existing in enumerate(self._highlights):
            if existing.moment_id == moment.moment_id:
                self._highlights[i] = moment
                return
        self._highlights.append(moment)

    # ------------------------------------------------------------------
    # Game End -> Post-Game Summary + Automated Debrief Countdown
    # ------------------------------------------------------------------

    def on_game_end(
        self,
        engine_state: BroadcastState,
        models: Any = None,
        highlights: Optional[List[HighlightMoment]] = None,
        *,
        winner_side: Optional[Literal["blue", "red"]] = None,
    ) -> PostGameSummary:
        frame = engine_state.frame
        dur_s = max(60.0, float(frame.t_game_s))
        dur_min = dur_s / 60.0

        # Determine winner
        if winner_side not in ("blue", "red"):
            if frame.blue.inhibs > frame.red.inhibs:
                winner_side = "blue"
            elif frame.red.inhibs > frame.blue.inhibs:
                winner_side = "red"
            elif frame.win_prob_blue >= 0.5:
                winner_side = "blue"
            else:
                winner_side = "red"

        winner_tag = frame.blue.tag if winner_side == "blue" else frame.red.tag

        is_live = getattr(engine_state, "mode", "sim") == "live"
        stats_source: Literal["live", "sim"] = "live" if is_live else "sim"

        # Accumulate per-player fight damage & damage taken across completed fights
        fight_dmg: Dict[int, int] = {}
        fight_taken: Dict[int, int] = {}
        for f in self.completed_fights:
            for r in f.players:
                fight_dmg[r.slot] = fight_dmg.get(r.slot, 0) + max(0, int(r.damage_value))
                fight_taken[r.slot] = fight_taken.get(r.slot, 0) + max(0, int(r.hp_lost))

        # In live mode NEVER fabricate damage/damage_taken from gold/KDA formulas.
        # Only use real observed combat damage from completed fights (or 0 when unavailable).
        raw_dmg: Dict[int, int] = {}
        raw_taken: Dict[int, int] = {}
        for p in frame.players:
            if is_live:
                raw_dmg[p.slot] = fight_dmg.get(p.slot, 0)
                raw_taken[p.slot] = fight_taken.get(p.slot, 0)
            else:
                role_mult = {"TOP": 1.05, "JUNGLE": 0.92, "MIDDLE": 1.25, "BOTTOM": 1.38, "UTILITY": 0.42}.get(p.role, 1.0)
                baseline_dmg = int(
                    (p.gold_est * 0.95 + p.kills * 1150 + p.assists * 480 + p.cs * 16) * role_mult
                )
                raw_dmg[p.slot] = max(baseline_dmg, fight_dmg.get(p.slot, 0) + int(baseline_dmg * 0.65))
                tank_mult = {"TOP": 1.35, "JUNGLE": 1.25, "UTILITY": 1.15, "MIDDLE": 0.80, "BOTTOM": 0.72}.get(p.role, 1.0)
                baseline_taken = int((p.max_hp_est * (3.2 + p.deaths * 1.4)) * tank_mult)
                raw_taken[p.slot] = max(baseline_taken, fight_taken.get(p.slot, 0) + int(baseline_taken * 0.55))

        team_dmg_raw = {
            "blue": sum(raw_dmg[p.slot] for p in frame.players if p.team == "blue"),
            "red": sum(raw_dmg[p.slot] for p in frame.players if p.team == "red"),
        }
        team_kills = {
            "blue": max(1, frame.blue.kills or sum(p.kills for p in frame.players if p.team == "blue")),
            "red": max(1, frame.red.kills or sum(p.kills for p in frame.players if p.team == "red")),
        }

        rows: List[PostGamePlayerRow] = []
        for p in frame.players:
            dmg = raw_dmg[p.slot]
            taken = raw_taken[p.slot]
            dmg_share = round(dmg / team_dmg_raw[p.team], 3) if team_dmg_raw[p.team] > 0 else 0.0
            kp = min(100.0, round(100.0 * (p.kills + p.assists) / team_kills[p.team], 1))
            build_wpa, ks_wpa = self._lookup_player_wpa(p, frame.players, models)
            rows.append(
                PostGamePlayerRow(
                    slot=p.slot,
                    team=p.team,
                    role=p.role,
                    riot_id=p.riot_id,
                    display_name=p.display_name,
                    champ=p.champion,
                    champion_key=p.champion_key,
                    level=p.level,
                    kda=f"{p.kills}/{p.deaths}/{p.assists}",
                    cs=p.cs,
                    cs_per_min=round(p.cs / dur_min, 1),
                    gold=p.gold_est,
                    damage_dealt=dmg,
                    dpm=round(dmg / dur_min, 1) if dmg > 0 else 0.0,
                    damage_share=dmg_share,
                    damage_taken=taken,
                    damage_estimated=(not is_live),
                    kp_pct=kp,
                    vision_score=round(p.ward_score, 1),
                    items=list(p.items),
                    role_quest_done=p.role_quest_done,
                    build_wpa_pp=build_wpa,
                    keystone_wpa_pp=ks_wpa,
                )
            )

        # Pick Game MVP on winning team
        mvp_row: Optional[PostGamePlayerRow] = None
        winning_rows = [r for r in rows if r.team == winner_side] or rows
        if winning_rows:
            mvp_row = max(
                winning_rows,
                key=lambda r: self._mvp_score(r),
            )
            mvp_row.is_mvp = True

        # Turning points (top objective / gold-swing fights)
        turning_points = self._extract_turning_points(engine_state)

        # Series update + Shape odds + Hard-Fearless burned pool for next game
        series_update = self._build_series_update(frame, winner_side, models)

        chosen_highlights = list(highlights) if highlights is not None else self.get_candidate_highlights(5)
        if not chosen_highlights and not is_live:
            chosen_highlights = self._fallback_highlights(frame)

        # Ensure gold_history ends with the exact final game-end gold diff
        final_t = round(dur_s, 1)
        final_diff = int(frame.blue.gold - frame.red.gold)
        gold_hist = [dict(pt) for pt in (engine_state.gold_history or [])]
        if not gold_hist:
            gold_hist = [
                {"t": 0.0, "diff": 0, "event": None},
                {"t": final_t, "diff": final_diff, "event": None},
            ]
        else:
            last_pt = gold_hist[-1]
            last_t = float(last_pt.get("t", -1.0))
            last_diff = int(last_pt.get("diff", 0))
            if abs(final_t - last_t) > 1.0 or last_diff != final_diff:
                gold_hist.append({"t": final_t, "diff": final_diff})
            if len(gold_hist) < 2:
                gold_hist.insert(0, {"t": 0.0, "diff": 0, "event": None})

        # Ensure wp_history has >= 2 points (backfill from gold_history heuristic after chapter seek)
        final_wp = round(max(0.01, min(0.99, float(frame.win_prob_blue))), 4)
        wp_hist = [dict(pt) for pt in (engine_state.wp_history or [])]
        if len(wp_hist) < 2:
            backfilled: List[Dict[str, Any]] = []
            for pt in gold_hist:
                pt_t = round(float(pt.get("t", 0.0)), 1)
                pt_diff = float(pt.get("diff", 0.0))
                scale = 0.35 + 0.15 * min(pt_t / 1800.0, 1.5)
                z = max(-6.0, min(6.0, scale * (pt_diff / 1000.0)))
                wp_est = round(1.0 / (1.0 + math.exp(-z)), 4)
                backfilled.append({"t": pt_t, "wp_blue": wp_est})
            if len(backfilled) >= 2:
                if abs(backfilled[-1]["t"] - final_t) <= 1.0:
                    backfilled[-1]["wp_blue"] = final_wp
                wp_hist = backfilled
            else:
                wp_hist = [
                    {"t": 0.0, "wp_blue": 0.5},
                    {"t": final_t, "wp_blue": final_wp},
                ]
        elif abs(final_t - float(wp_hist[-1].get("t", -1.0))) > 1.0:
            wp_hist.append({"t": final_t, "wp_blue": final_wp})

        summary = PostGameSummary(
            game_number=self.config.game_number,
            winner_side=winner_side,
            winner_tag=winner_tag,
            duration_s=final_t,
            blue_kills=frame.blue.kills,
            red_kills=frame.red.kills,
            blue_gold=frame.blue.gold,
            red_gold=frame.red.gold,
            blue_towers=frame.blue.towers,
            red_towers=frame.red.towers,
            blue_drakes=list(frame.blue.drakes),
            red_drakes=list(frame.red.drakes),
            blue_barons=frame.blue.barons,
            red_barons=frame.red.barons,
            mvp=mvp_row,
            players=rows,
            gold_history=gold_hist,
            wp_history=wp_hist,
            turning_points=turning_points,
            series_update=series_update,
            highlights=chosen_highlights,
            stats_source=stats_source,
        )
        self.postgame = summary
        # Enter first enabled post-game phase (debrief -> montage -> breakdown -> awaiting_next_draft)
        first_phase = self._first_enabled_postgame_phase("postgame_debrief")
        self.state.montage_status = "building" if self.config.features.postgame_montage else "idle"
        self.state.montage_active_index = 0
        self.state.montage_clip_elapsed_s = 0.0
        self.state.montage_video_url = None
        self.state.montage_clips = []
        self.state.breakdown_slide_index = 0
        self.state.breakdown_slide_kind = BREAKDOWN_SLIDES[0]
        self.state.next_game_number = self.config.game_number + 1
        self.state.awaiting_draft_source = self.config.draft_source.mode
        self.state.comms_recording_active = False
        self._manual_slide_pinned = False
        self._slide_elapsed_s = 0.0

        if first_phase == "postgame_debrief":
            debrief_s = float(self.config.postgame_timing.debrief_duration_s)
            self.state.phase = "postgame_debrief"
            self.state.phase_elapsed_s = 0.0
            self.state.phase_duration_s = debrief_s
            self.state.phase_remaining_s = debrief_s
            self.state.timer_paused = False
            self._fire_stinger(f"{winner_tag} VICTORY")
        else:
            self._fire_stinger(f"{winner_tag} VICTORY")
            self.set_phase(first_phase)
        return summary

    def enrich_postgame_exact_stats(
        self, exact_stats: Dict[str, Dict[str, Any]]
    ) -> bool:
        """Patch self.postgame with exact LCU EOG or Riot Match-V5 stats (damage, vision, gold)."""
        if self.postgame is None or not exact_stats:
            return False
        norm_map: Dict[str, Dict[str, Any]] = {}
        for k, v in exact_stats.items():
            if not isinstance(v, dict):
                continue
            kl = str(k or "").strip().lower()
            if kl:
                norm_map[kl] = v
                base = kl.split("#", 1)[0].strip()
                if base and base not in norm_map:
                    norm_map[base] = v

        dur_min = max(1.0, float(self.postgame.duration_s or 60.0) / 60.0)
        patched_any = False
        for row in self.postgame.players:
            keys = [
                str(row.riot_id or "").strip().lower(),
                str(row.riot_id or "").split("#", 1)[0].strip().lower(),
                str(row.display_name or "").strip().lower(),
            ]
            hit = next((norm_map[k] for k in keys if k and k in norm_map), None)
            if hit is None:
                continue
            dmg = hit.get("damage_dealt")
            if dmg is not None:
                row.damage_dealt = max(0, int(round(float(dmg))))
                row.dpm = round(row.damage_dealt / dur_min, 1) if row.damage_dealt > 0 else 0.0
                row.damage_estimated = False
                patched_any = True
            taken = hit.get("damage_taken")
            if taken is not None:
                row.damage_taken = max(0, int(round(float(taken))))
                patched_any = True
            vis = hit.get("vision_score")
            if vis is not None:
                row.vision_score = round(max(0.0, float(vis)), 1)
                patched_any = True
            gold_earned = hit.get("gold_earned")
            if gold_earned is not None and int(round(float(gold_earned))) > 0:
                row.gold = int(round(float(gold_earned)))
                patched_any = True

        if not patched_any:
            return False

        # Recompute team damage shares cleanly
        for side in ("blue", "red"):
            side_rows = [r for r in self.postgame.players if r.team == side]
            tot_dmg = sum(max(0, int(r.damage_dealt)) for r in side_rows)
            for r in side_rows:
                r.damage_share = round(r.damage_dealt / tot_dmg, 3) if tot_dmg > 0 else 0.0

        # Refresh MVP snapshot reference
        winning_rows = [r for r in self.postgame.players if r.team == self.postgame.winner_side] or self.postgame.players
        if winning_rows:
            for r in self.postgame.players:
                r.is_mvp = False
            mvp_row = max(winning_rows, key=lambda r: self._mvp_score(r))
            mvp_row.is_mvp = True
            self.postgame.mvp = mvp_row
        return True

    def set_montage_ready(
        self,
        highlights: List[HighlightMoment],
        *,
        montage_video_url: Optional[str] = None,
        montage_clips: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[ShowPhase]:
        if self.postgame is not None:
            self.postgame.highlights = list(highlights)
        self.state.montage_video_url = montage_video_url
        if montage_clips is not None:
            self.state.montage_clips = [dict(c) for c in montage_clips]
        if not highlights and not montage_video_url and not self.state.montage_clips:
            self.state.montage_status = "done"
            if self.state.phase == "postgame_montage":
                return self._enter_breakdown()
            return None
        if self.state.phase == "postgame_montage":
            self.state.montage_status = "playing"
            # Recompute total montage duration from updated clip durations
            if self.postgame and self.postgame.highlights:
                total_dur = sum(max(4.0, float(h.duration_s)) for h in self.postgame.highlights)
                self.state.phase_duration_s = round(total_dur, 1)
                self.state.phase_remaining_s = round(max(0.0, total_dur - self.state.phase_elapsed_s), 1)
                self._montage_max_duration_s = min(150.0, max(15.0, total_dur + 8.0))
        elif self.state.montage_status in ("idle", "building"):
            self.state.montage_status = "ready"
        return None

    # ------------------------------------------------------------------
    # Real-Time Tick & Auto-Advancement
    # ------------------------------------------------------------------

    def tick(self, dt_wall_s: float) -> Optional[ShowPhase]:
        """Advance timers & auto-transitions. Returns new ShowPhase if phase changed."""
        dt = max(0.0, float(dt_wall_s))
        if self.state.timer_paused or dt == 0.0:
            return None

        phase = self.state.phase
        auto_adv = bool(self.config.postgame_timing.auto_advance)

        if phase == "loading":
            self.state.phase_elapsed_s = round(self.state.phase_elapsed_s + dt, 2)
            self.state.phase_remaining_s = round(
                max(0.0, self.state.phase_duration_s - self.state.phase_elapsed_s), 2
            )
            if self.state.phase_remaining_s <= 0.0 and auto_adv:
                return self.on_live_game_detected()

        elif phase == "postgame_debrief":
            self.state.phase_elapsed_s = round(self.state.phase_elapsed_s + dt, 2)
            self.state.phase_remaining_s = round(
                max(0.0, self.state.phase_duration_s - self.state.phase_elapsed_s), 2
            )
            if self.state.phase_remaining_s <= 0.0 and auto_adv:
                return self._enter_montage()

        elif phase == "break":
            self.state.phase_elapsed_s = round(self.state.phase_elapsed_s + dt, 2)
            self.state.phase_remaining_s = round(
                max(0.0, self.state.phase_duration_s - self.state.phase_elapsed_s), 2
            )
            # Hold cleanly on "break" at 00:00 (UI flips to STARTING SOON) — never auto-jump!

        elif phase == "postgame_montage":
            highlights = self.postgame.highlights if self.postgame else []
            if not highlights:
                self.state.montage_status = "done"
                return self._enter_breakdown()

            self.state.montage_status = "playing"
            self.state.phase_elapsed_s = round(self.state.phase_elapsed_s + dt, 2)
            self.state.montage_clip_elapsed_s = round(self.state.montage_clip_elapsed_s + dt, 2)

            # Wall-clock safety cap so Scene_Montage can NEVER hang indefinitely
            if (
                self._montage_wall_started > 0.0
                and self._montage_max_duration_s > 0.0
                and (time.monotonic() - self._montage_wall_started) >= self._montage_max_duration_s
            ):
                self.state.montage_status = "done"
                return self._enter_breakdown()

            idx = min(self.state.montage_active_index, len(highlights) - 1)
            clip_dur = max(3.0, float(highlights[idx].duration_s))
            if self.state.montage_clip_elapsed_s >= clip_dur:
                if idx + 1 < len(highlights):
                    self.state.montage_active_index = idx + 1
                    self.state.montage_clip_elapsed_s = 0.0
                    self._fire_stinger("VOICE COMMS" if self.config.features.discord_comms else "HIGHLIGHTS")
                else:
                    self.state.montage_status = "done"
                    if auto_adv:
                        return self._enter_breakdown()

            # Compute remaining across remaining clips
            rem = max(0.0, clip_dur - self.state.montage_clip_elapsed_s)
            for j in range(self.state.montage_active_index + 1, len(highlights)):
                rem += max(3.0, float(highlights[j].duration_s))
            self.state.phase_remaining_s = round(rem, 2)

        elif phase == "postgame_breakdown":
            self.state.phase_elapsed_s = round(self.state.phase_elapsed_s + dt, 2)
            self.state.phase_remaining_s = round(
                max(0.0, self.state.phase_duration_s - self.state.phase_elapsed_s), 2
            )
            if not self._manual_slide_pinned:
                self._slide_elapsed_s += dt
                slide_dur = max(3.0, float(self.config.postgame_timing.breakdown_slide_duration_s))
                if self._slide_elapsed_s >= slide_dur:
                    self._slide_elapsed_s = 0.0
                    nxt = (self.state.breakdown_slide_index + 1) % len(BREAKDOWN_SLIDES)
                    self.state.breakdown_slide_index = nxt
                    self.state.breakdown_slide_kind = BREAKDOWN_SLIDES[nxt]

            if self.state.phase_remaining_s <= 0.0 and auto_adv:
                return self._enter_awaiting_next_draft()

        elif phase in ("pregame", "awaiting_next_draft"):
            self.state.phase_elapsed_s = round(self.state.phase_elapsed_s + dt, 2)

        return None

    # ------------------------------------------------------------------
    # Explicit Phase Transitions & Caster Controls
    # ------------------------------------------------------------------

    def set_phase(self, phase: ShowPhase) -> ShowPhase:
        if phase == "loading":
            return self.enter_loading(force=True)
        if phase == "break":
            return self.enter_break()
        if phase == "postgame_montage":
            return self._enter_montage()
        if phase == "postgame_breakdown":
            return self._enter_breakdown()
        if phase == "awaiting_next_draft":
            return self._enter_awaiting_next_draft()
        if phase == "postgame_debrief":
            dur = float(self.config.postgame_timing.debrief_duration_s)
            self.state.phase = "postgame_debrief"
            self.state.phase_elapsed_s = 0.0
            self.state.phase_duration_s = dur
            self.state.phase_remaining_s = dur
            self.state.timer_paused = False
            return phase

        self.state.phase = phase
        self.state.phase_elapsed_s = 0.0
        self.state.phase_duration_s = 0.0
        self.state.phase_remaining_s = 0.0
        self.state.timer_paused = False
        if phase == "live":
            self.state.comms_recording_active = bool(self.config.features.discord_comms)
        return phase

    def adjust_timer(
        self,
        *,
        delta_s: Optional[float] = None,
        set_s: Optional[float] = None,
        pause: Optional[bool] = None,
        resume: Optional[bool] = None,
        skip: bool = False,
        debrief_duration_s: Optional[int] = None,
        breakdown_duration_s: Optional[int] = None,
        breakdown_slide_duration_s: Optional[int] = None,
        spectator_delay_s: Optional[int] = None,
        break_duration_s: Optional[int] = None,
    ) -> Optional[ShowPhase]:
        if break_duration_s is not None:
            self.config.postgame_timing.break_duration_s = max(10, min(3600, int(break_duration_s)))
            if self.state.phase == "break":
                new_dur = float(self.config.postgame_timing.break_duration_s)
                self.state.phase_duration_s = round(new_dur, 1)
                self.state.phase_remaining_s = round(max(0.0, new_dur - self.state.phase_elapsed_s), 1)
        if spectator_delay_s is not None:
            self.config.postgame_timing.spectator_delay_s = max(0, min(600, int(spectator_delay_s)))
            if self.state.phase == "loading":
                new_dur = float(self.config.postgame_timing.spectator_delay_s)
                self.state.phase_duration_s = round(new_dur, 1)
                self.state.phase_remaining_s = round(max(0.0, new_dur - self.state.phase_elapsed_s), 1)
        if debrief_duration_s is not None:
            self.config.postgame_timing.debrief_duration_s = max(5, min(1800, int(debrief_duration_s)))
        if breakdown_duration_s is not None:
            self.config.postgame_timing.breakdown_duration_s = max(5, min(1800, int(breakdown_duration_s)))
        if breakdown_slide_duration_s is not None:
            self.config.postgame_timing.breakdown_slide_duration_s = max(3, min(300, int(breakdown_slide_duration_s)))

        if pause is True:
            self.state.timer_paused = True
        if resume is True:
            self.state.timer_paused = False

        if set_s is not None:
            val = max(0.0, float(set_s))
            self.state.phase_remaining_s = round(val, 1)
            self.state.phase_duration_s = round(max(val, self.state.phase_elapsed_s + val), 1)
        elif delta_s is not None:
            new_rem = max(0.0, self.state.phase_remaining_s + float(delta_s))
            self.state.phase_remaining_s = round(new_rem, 1)
            self.state.phase_duration_s = round(max(new_rem, self.state.phase_elapsed_s + new_rem), 1)

        if skip:
            return self.skip_current_phase()
        return None

    def skip_current_phase(self) -> Optional[ShowPhase]:
        if self.state.phase == "pregame":
            return self.set_phase("draft")
        if self.state.phase == "draft":
            return self.on_draft_complete()
        if self.state.phase == "loading":
            return self.on_live_game_detected()
        if self.state.phase == "live":
            return self.set_phase(self._first_enabled_postgame_phase("postgame_debrief"))
        if self.state.phase == "postgame_debrief":
            return self.set_phase(self._first_enabled_postgame_phase("postgame_montage"))
        if self.state.phase == "postgame_montage":
            return self.set_phase(self._first_enabled_postgame_phase("postgame_breakdown"))
        if self.state.phase == "postgame_breakdown":
            return self.set_phase("awaiting_next_draft")
        if self.state.phase == "awaiting_next_draft":
            return self.set_phase("draft")
        if self.state.phase == "break":
            return self.set_phase("pregame")
        return None

    def set_breakdown_slide(self, slide: int | str) -> BreakdownSlideKind:
        if isinstance(slide, int) or (isinstance(slide, str) and slide.isdigit()):
            idx = int(slide) % len(BREAKDOWN_SLIDES)
            kind = BREAKDOWN_SLIDES[idx]
        elif isinstance(slide, str) and slide in BREAKDOWN_SLIDES:
            kind = slide  # type: ignore[assignment]
            idx = BREAKDOWN_SLIDES.index(kind)
        else:
            idx = 0
            kind = BREAKDOWN_SLIDES[0]
        self.state.breakdown_slide_index = idx
        self.state.breakdown_slide_kind = kind
        self._slide_elapsed_s = 0.0
        self._manual_slide_pinned = True
        return kind

    def set_caster_cams(
        self,
        *,
        camera_count: Optional[int] = None,
        vdo_ninja_room: Optional[str] = None,
        casters: Optional[List[Dict[str, Any]]] = None,
        show_cams_in_draft: Optional[bool] = None,
        show_cams_in_breakdown: Optional[bool] = None,
        caster1_obs_source: Optional[str] = None,
        caster2_obs_source: Optional[str] = None,
    ) -> Dict[str, Any]:
        cs = self.config.caster_setup
        if camera_count is not None:
            cs.camera_count = max(0, min(2, int(camera_count)))
        if vdo_ninja_room is not None and str(vdo_ninja_room).strip():
            cs.vdo_ninja_room = str(vdo_ninja_room).strip()
        if casters is not None:
            cs.casters = [CasterProfile.model_validate(c) for c in casters[:2]]
        if show_cams_in_draft is not None:
            cs.show_cams_in_draft = bool(show_cams_in_draft)
        if show_cams_in_breakdown is not None:
            cs.show_cams_in_breakdown = bool(show_cams_in_breakdown)
        if caster1_obs_source is not None:
            cs.caster1_obs_source = str(caster1_obs_source).strip()
        if caster2_obs_source is not None:
            cs.caster2_obs_source = str(caster2_obs_source).strip() or "VDO_CoCaster_Cam"
        return cs.model_dump()

    def set_draft_source(
        self,
        mode: Literal["auto", "drafter_lol", "in_game_lcu", "manual"],
        drafter_lol_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        self.config.draft_source.mode = mode
        if drafter_lol_url is not None:
            self.config.draft_source.drafter_lol_url = drafter_lol_url.strip()
            self.config.draft_url = drafter_lol_url.strip() or None
        self.state.awaiting_draft_source = mode
        return self.config.draft_source.model_dump()

    def update_comms_telemetry(
        self,
        *,
        recording_active: Optional[bool] = None,
        level_db: Optional[float] = None,
        funny_peaks: Optional[int] = None,
    ) -> None:
        if recording_active is not None:
            self.state.comms_recording_active = bool(recording_active)
        if level_db is not None:
            self.state.comms_level_db = round(float(level_db), 1)
        if funny_peaks is not None:
            self.state.comms_funny_peaks = max(self.state.comms_funny_peaks, int(funny_peaks))

    def start_next_draft(self) -> Dict[str, Any]:
        """Advance to next game in series, update Hard-Fearless burned pool & scores, enter draft."""
        if self.postgame is not None:
            su = self.postgame.series_update or {}
            if self._series_score_applied_for_game != self.postgame.game_number:
                if "blue_wins" in su:
                    self.config.blue_team.series_score = int(su["blue_wins"])
                if "red_wins" in su:
                    self.config.red_team.series_score = int(su["red_wins"])
                self._series_score_applied_for_game = self.postgame.game_number

            if self.config.hard_fearless and self.config.features.fearless_draft:
                played = [r.champ for r in self.postgame.players if r.champ]
                self.config.fearless_burned = _dedupe_champions(
                    self.config.fearless_burned,
                    played,
                )

        self.config.game_number += 1
        self.config.match_label = f"{self.config.series_format} · GAME {self.config.game_number}"
        self.reset_for_match(phase="draft")
        self._fire_stinger(f"GAME {self.config.game_number} DRAFT")
        return {
            "game_number": self.config.game_number,
            "blue_wins": self.config.blue_team.series_score,
            "red_wins": self.config.red_team.series_score,
            "fearless_burned": list(self.config.fearless_burned),
            "draft_source": self.config.draft_source.model_dump(),
        }

    # ------------------------------------------------------------------
    # Internal Phase Entry & Summary Helpers
    # ------------------------------------------------------------------

    def _enter_montage(self) -> ShowPhase:
        if not self.config.features.postgame_montage:
            return self._enter_breakdown()
        highlights = self.postgame.highlights if self.postgame else []
        if not highlights:
            return self._enter_breakdown()
        total_dur = sum(max(3.0, float(h.duration_s)) for h in highlights)
        self.state.phase = "postgame_montage"
        self.state.phase_elapsed_s = 0.0
        self.state.phase_duration_s = round(total_dur, 1)
        self.state.phase_remaining_s = round(total_dur, 1)
        self.state.timer_paused = False
        self.state.montage_status = "playing"
        self.state.montage_active_index = 0
        self.state.montage_clip_elapsed_s = 0.0
        self._montage_wall_started = time.monotonic()
        self._montage_max_duration_s = min(150.0, max(15.0, total_dur + 8.0))
        self._fire_stinger("HIGHLIGHTS & VOICE COMMS" if self.config.features.discord_comms else "GAME HIGHLIGHTS")
        return "postgame_montage"

    def _enter_breakdown(self) -> ShowPhase:
        if not self.config.features.postgame_breakdown:
            return self._enter_awaiting_next_draft()
        dur = float(self.config.postgame_timing.breakdown_duration_s)
        self.state.phase = "postgame_breakdown"
        self.state.phase_elapsed_s = 0.0
        self.state.phase_duration_s = dur
        self.state.phase_remaining_s = dur
        self.state.timer_paused = False
        self.state.breakdown_slide_index = 0
        self.state.breakdown_slide_kind = BREAKDOWN_SLIDES[0]
        self._manual_slide_pinned = False
        self._slide_elapsed_s = 0.0
        self._fire_stinger("POST-GAME BREAKDOWN")
        return "postgame_breakdown"

    def _enter_awaiting_next_draft(self) -> ShowPhase:
        self.state.phase = "awaiting_next_draft"
        self.state.phase_elapsed_s = 0.0
        self.state.phase_duration_s = 0.0
        self.state.phase_remaining_s = 0.0
        self.state.timer_paused = False
        self.state.next_game_number = self.config.game_number + 1
        self.state.awaiting_draft_source = self.config.draft_source.mode
        return "awaiting_next_draft"

    @staticmethod
    def _mvp_score(row: PostGamePlayerRow) -> float:
        parts = [int(x) for x in row.kda.split("/")[:3]]
        k, d, a = parts if len(parts) == 3 else (0, 0, 0)
        kda_val = (k * 2.5 + a * 1.2) / max(1.0, d * 0.8 + 1.0)
        return kda_val + row.damage_share * 14.0 + (row.kp_pct / 25.0) + row.build_wpa_pp * 0.5

    @staticmethod
    def _lookup_player_wpa(player: Any, all_players: Sequence[Any], models: Any) -> Tuple[float, float]:
        if models is None:
            return 0.0, 0.0
        build_wpa = 0.0
        ks_wpa = 0.0
        role_map = {"TOP": "top", "JUNGLE": "jungle", "MIDDLE": "mid", "BOTTOM": "bot", "UTILITY": "support"}
        role = role_map.get(player.role, "mid")
        try:
            for iid in player.items:
                info = models.item_spike_info(player.champion_key, role, iid)
                if isinstance(info, dict) and info.get("wpa_pp") is not None:
                    build_wpa += float(info["wpa_pp"])
        except Exception:
            pass
        try:
            opp = next((o for o in all_players if o.team != player.team and o.role == player.role), None)
            if player.keystone and hasattr(models, "keystone_matchup_edge"):
                kinfo = models.keystone_matchup_edge(
                    player.champion_key,
                    role,
                    player.keystone,
                    opponent=opp.champion_key if opp else None,
                )
                if isinstance(kinfo, dict) and kinfo.get("wpa_pp") is not None:
                    ks_wpa = float(kinfo["wpa_pp"])
        except Exception:
            pass
        return round(build_wpa, 2), round(ks_wpa, 2)

    def _extract_turning_points(self, state: BroadcastState) -> List[Dict[str, Any]]:
        tps: List[Dict[str, Any]] = []
        for f in sorted(self.completed_fights, key=lambda x: abs(x.gold_swing_blue) + x.highlight_score * 1500, reverse=True)[:4]:
            t_val = round(float(f.t_start_s), 1)
            mm = int(t_val // 60)
            ss = int(t_val % 60)
            label = f.objective_tag or f.multikill_tag or f"Teamfight {f.kills_blue}-{f.kills_red}"
            gold_str = f"{f.gold_swing_blue:+,}g" if f.gold_swing_blue else "Even gold"
            wp_pp = round(f.wp_delta_blue * 100.0, 1)
            detail = f"{mm:02d}:{ss:02d} · {f.kills_blue}-{f.kills_red} kills · {gold_str} ({wp_pp:+.1f}pp)"
            tps.append(
                {
                    "t": t_val,
                    "t_s": t_val,
                    "clock": f"{mm:02d}:{ss:02d}",
                    "label": label,
                    "detail": detail,
                    "gold_swing_blue": f.gold_swing_blue,
                    "wp_delta_blue": wp_pp,
                }
            )
        tps.sort(key=lambda x: x["t"])
        return tps

    def _build_series_update(
        self, frame: Any, winner_side: Literal["blue", "red"], models: Any
    ) -> Dict[str, Any]:
        blue_wins = self.config.blue_team.series_score + (1 if winner_side == "blue" else 0)
        red_wins = self.config.red_team.series_score + (1 if winner_side == "red" else 0)
        best_of = {"BO1": 1, "BO3": 3, "BO5": 5}.get(self.config.series_format, 3)
        need = (best_of // 2) + 1
        series_over = bool(blue_wins >= need or red_wins >= need)

        fearless_active = bool(self.config.hard_fearless and self.config.features.fearless_draft)
        next_burned = (
            _dedupe_champions(
                self.config.fearless_burned,
                [p.champion for p in frame.players if getattr(p, "champion", None)],
            )
            if fearless_active
            else []
        )

        series_probs: Dict[str, Any] = {}
        dist_map: Dict[str, Any] = {}
        p_series_blue = 1.0 if blue_wins >= need else (0.0 if red_wins >= need else 0.56)
        if models is not None and not series_over:
            try:
                sp = models.series_probabilities(0.58, best_of, blue_wins, red_wins)
                if isinstance(sp, dict):
                    series_probs = sp
                    dist_map = sp.get("score_dist") or sp.get("dist") or {}
                    if "p_blue_series" in sp:
                        p_series_blue = float(sp["p_blue_series"])
                    elif dist_map:
                        p_series_blue = sum(
                            float(v) for k, v in dist_map.items() if int(str(k).split("-")[0]) >= need
                        )
            except Exception:
                pass

        series_winner_tag = (
            self.config.blue_team.tag
            if blue_wins >= need
            else (self.config.red_team.tag if red_wins >= need else None)
        )

        return {
            "series_format": self.config.series_format,
            "game_completed": self.config.game_number,
            "next_game_number": self.config.game_number + 1,
            "blue_tag": self.config.blue_team.tag,
            "red_tag": self.config.red_team.tag,
            "blue_wins": blue_wins,
            "red_wins": red_wins,
            "wins_needed": need,
            "series_over": series_over,
            "series_winner_tag": series_winner_tag,
            "p_series_blue": round(p_series_blue, 3),
            "score_dist": dist_map,
            "next_fearless_burned": next_burned,
            "hard_fearless": fearless_active,
        }

    def _fallback_highlights(self, frame: Any) -> List[HighlightMoment]:
        t = max(300.0, float(frame.t_game_s))
        feat_tag = (
            self.config.featured_team
            or getattr(getattr(frame, "blue", None), "tag", "")
            or "TEAM"
        ).upper()
        return [
            HighlightMoment(
                moment_id="hl_decider",
                t_start_s=max(0.0, t - 45.0),
                t_end_s=max(10.0, t - 33.0),
                kind="teamfight",
                title="GAME-WINNING TEAMFIGHT",
                subtitle=f"{int((t-45)//60):02d}:{int((t-45)%60):02d} · Decisive Push",
                score=0.90,
                duration_s=10.0,
                comms_speakers=self._featured_roster()[:4],
                comms_transcript=f"\"END THE GAME! END THE GAME! LET'S GO {feat_tag}!\"",
                waveform_peaks=self._default_waveform("hl_decider"),
            )
        ]

    @staticmethod
    def _default_waveform(seed_key: str, *, funny: bool = False) -> List[float]:
        h = sum((i + 1) * ord(ch) for i, ch in enumerate(seed_key))
        peaks: List[float] = []
        for i in range(64):
            phase = (i / 64.0) * math.pi * (9.0 if funny else 5.0) + (h % 17)
            env = math.sin((i / 63.0) * math.pi)
            val = 0.22 + 0.72 * abs(math.sin(phase)) * (0.45 + 0.55 * env)
            peaks.append(round(min(1.0, max(0.08, val)), 3))
        return peaks
