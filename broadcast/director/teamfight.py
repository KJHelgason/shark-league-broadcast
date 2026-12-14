"""Multi-signal 10 Hz Teamfight Detector with hysteresis and anti-false-positive gating.

Combines:
- ``f_hp_vel``: rolling 2.0s HP% drop velocity across all 10 champions
- ``f_prox``: cross-team proximity clustering on normalized Summoner's Rift coords
  (missing coords are treated as ``MISSING``, never ``0``, with weight renormalization)
- ``f_cd_burst``: ultimate & combat summoner ``READY -> ON_CD`` expenditure burst (4.0s)
- ``f_kill_pulse``: exponentially decayed kill pulse (12s window)
- ``f_low_hp``: engaged champions below 45% HP
- Optional shadow-safe signal boost from ``demon.findings.fight_pull.FightPullDetector``
"""

from __future__ import annotations

import collections
import math
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Literal, Optional, Set, Tuple

from broadcast.schema import GameEvent, PlayerFrame, TelemetryFrame

FightStateName = Literal["IDLE", "SKIRMISH_CANDIDATE", "TEAMFIGHT_ACTIVE", "FIGHT_COOLDOWN"]

COMBAT_SUMMONERS: Set[str] = {
    "Flash",
    "Ignite",
    "Exhaust",
    "Heal",
    "Barrier",
    "Ghost",
    "Cleanse",
}

MAP_UNITS = 14870.0


@dataclass
class FightEvent:
    """Lifecycle event emitted by :class:`TeamfightDetector`."""

    kind: Literal["FIGHT_STARTED", "FIGHT_ENDED", "SOLO_HIGHLIGHT"]
    fight_id: str
    t_start_s: float
    t_end_s: float
    peak_intensity: float
    highlight_score: float
    kills_blue: int = 0
    kills_red: int = 0
    objective_contested: bool = False
    multikill_or_ace: bool = False
    featured_involved: bool = False
    reason: str = ""


@dataclass
class DetectorOutput:
    combat_intensity: float
    fight_state: FightStateName
    fight_duration_s: float
    engaged_champs: int
    multi_champ_hp_drop: int
    engaged_blue: int = 0
    engaged_red: int = 0
    features: Dict[str, Optional[float]] = field(default_factory=dict)
    events: List[FightEvent] = field(default_factory=list)
    fight_pull_trigger: Optional[str] = None


class TeamfightDetector:
    """Stateful causal 10 Hz teamfight detector with hysteresis."""

    def __init__(
        self,
        *,
        featured_player: str = "",
        enter_threshold: float = 0.48,
        exit_threshold: float = 0.22,
        sustain_enter_s: float = 0.8,
        quiet_exit_s: float = 4.5,
        cooldown_merge_s: float = 1.5,
        use_fight_pull: bool = True,
    ) -> None:
        self.featured_player = featured_player.lower().strip()
        self.enter_threshold = enter_threshold
        self.exit_threshold = exit_threshold
        self.sustain_enter_s = sustain_enter_s
        self.quiet_exit_s = quiet_exit_s
        self.cooldown_merge_s = cooldown_merge_s

        self._fight_pull = None
        if use_fight_pull:
            try:
                from demon.findings.fight_pull import FightPullDetector  # type: ignore

                self._fight_pull = FightPullDetector()
            except Exception:
                self._fight_pull = None

        self.reset()

    def reset(self) -> None:
        self.state: FightStateName = "IDLE"
        self._fight_counter: int = 0
        self._active_fight_id: Optional[str] = None
        self._fight_start_s: float = 0.0
        self._candidate_since_s: Optional[float] = None
        self._quiet_since_s: Optional[float] = None
        self._cooldown_since_s: Optional[float] = None
        self._peak_intensity: float = 0.0
        self._last_kill_s: float = -999.0
        self._last_heavy_hp_s: float = -999.0

        # Rolling histories
        self._last_t: float = -999.0
        self._hp_hist: Deque[Tuple[float, Dict[int, float]]] = collections.deque()
        self._prev_ult_ready: Dict[int, bool] = {}
        self._prev_summ_ready: Dict[Tuple[int, int], bool] = {}
        self._cd_events: Deque[Tuple[float, float]] = collections.deque()  # (t, weight)
        self._ult_burn_events: Deque[Tuple[float, int, str]] = collections.deque()  # (t, slot, team)
        self._last_known_pos: Dict[int, Tuple[float, Tuple[float, float]]] = {}
        self._kill_times: Deque[float] = collections.deque()

        # Per-fight tallies
        self._fight_kills_blue: int = 0
        self._fight_kills_red: int = 0
        self._fight_obj_contested: bool = False
        self._fight_multikill_or_ace: bool = False
        self._fight_featured_involved: bool = False

        if self._fight_pull is not None:
            try:
                from demon.findings.fight_pull import FightPullDetector  # type: ignore

                self._fight_pull = FightPullDetector()
            except Exception:
                self._fight_pull = None

    # ------------------------------------------------------------------
    # Internal feature extraction
    # ------------------------------------------------------------------

    def _proximity_metrics(
        self, t: float, players: List[PlayerFrame]
    ) -> Tuple[Optional[float], int, int, int, Set[int]]:
        """Return (f_prox or None if MISSING, largest_cluster_total, cluster_blue, cluster_red, slots_near_enemy).

        Uses connected spatial components (radius 0.12 normalized map units) so
        separate 1v1 top + 1v1 mid + 2v2 bot lanes are NEVER miscounted as one
        8-champion teamfight. Recently dead champions (<= 6.0s) retain their last
        known position for cluster counting so an early burst kill in a 4v4/5v5
        does not falsely disqualify the fight.
        """
        alive_with_pos = [p for p in players if not p.is_dead and p.pos_norm is not None]
        for p in alive_with_pos:
            self._last_known_pos[p.slot] = (t, p.pos_norm)  # type: ignore[arg-type]

        if len(alive_with_pos) < 2:
            return None, 0, 0, 0, set()

        # Include champions who died inside the last 6s at their last known position
        positioned: List[Tuple[PlayerFrame, Tuple[float, float]]] = [
            (p, p.pos_norm) for p in alive_with_pos if p.pos_norm is not None
        ]
        for p in players:
            if p.is_dead and p.slot in self._last_known_pos:
                last_t, last_pos = self._last_known_pos[p.slot]
                if 0.0 <= (t - last_t) <= 6.0:
                    positioned.append((p, last_pos))

        near_enemy: Set[int] = set()
        adj: Dict[int, List[int]] = {p.slot: [] for p, _ in positioned}
        by_slot: Dict[int, PlayerFrame] = {p.slot: p for p, _ in positioned}

        for i, (a, (ax, ay)) in enumerate(positioned):
            for b, (bx, by) in positioned[i + 1 :]:
                d = math.hypot(ax - bx, ay - by)
                if d <= 0.14 and a.team != b.team:
                    near_enemy.add(a.slot)
                    near_enemy.add(b.slot)
                if d <= 0.12:
                    adj[a.slot].append(b.slot)
                    adj[b.slot].append(a.slot)

        # Find largest connected component that contains BOTH blue and red champs
        visited: Set[int] = set()
        best_total = 0
        best_blue = 0
        best_red = 0
        for p, _ in positioned:
            if p.slot in visited:
                continue
            stack = [p.slot]
            comp: List[int] = []
            visited.add(p.slot)
            while stack:
                cur = stack.pop()
                comp.append(cur)
                for nxt in adj[cur]:
                    if nxt not in visited:
                        visited.add(nxt)
                        stack.append(nxt)
            nb = sum(1 for s in comp if by_slot[s].team == "blue")
            nr = sum(1 for s in comp if by_slot[s].team == "red")
            if nb >= 1 and nr >= 1:
                tot = nb + nr
                if (tot, min(nb, nr)) > (best_total, min(best_blue, best_red)):
                    best_total = tot
                    best_blue = nb
                    best_red = nr

        if best_total == 0:
            score = 0.0
        elif best_total <= 2:
            score = 0.12
        elif best_total <= 3:
            score = 0.25
        elif best_total <= 4:
            score = 0.35
        elif best_total <= 6:
            score = 0.60
        else:
            score = 1.00
        return score, best_total, best_blue, best_red, near_enemy

    def _hp_velocity(
        self,
        t: float,
        players: List[PlayerFrame],
        near_enemy: Set[int],
        has_positions: bool,
    ) -> Tuple[float, int, float, Set[int], Set[int]]:
        """Compute rolling 2.0s HP drop velocity, multi-champ drop count, low-HP fraction, and per-side drop slots."""
        curr_hp = {p.slot: (0.0 if p.is_dead else float(p.hp_pct)) for p in players}
        self._hp_hist.append((t, curr_hp))
        while self._hp_hist and (t - self._hp_hist[0][0]) > 2.2:
            self._hp_hist.popleft()

        # Find oldest sample within 2.0s lookback
        ref_hp = self._hp_hist[0][1] if self._hp_hist else curr_hp

        total_drop = 0.0
        multi_drop_count = 0
        low_hp_engaged = 0
        blue_drop_slots: Set[int] = set()
        red_drop_slots: Set[int] = set()

        for p in players:
            prev = ref_hp.get(p.slot, curr_hp[p.slot])
            now = curr_hp[p.slot]
            drop = max(0.0, prev - now)

            # Downweight uncontested PvE tanking if positions prove no enemy nearby
            weight = 1.0
            if has_positions and p.slot not in near_enemy:
                weight = 0.20

            eff_drop = drop * weight
            total_drop += eff_drop
            if eff_drop >= 0.14:
                multi_drop_count += 1
                if p.team == "blue":
                    blue_drop_slots.add(p.slot)
                else:
                    red_drop_slots.add(p.slot)

            if not p.is_dead and now < 0.45:
                if not has_positions or p.slot in near_enemy:
                    low_hp_engaged += 1

        # Extra uncontested PvE filter: if only one side takes small damage with 0 enemies near
        if has_positions and not near_enemy and not (blue_drop_slots and red_drop_slots):
            total_drop *= 0.25

        f_hp_vel = min(1.0, total_drop / 1.20)
        f_low_hp = min(1.0, low_hp_engaged / 4.0)
        return f_hp_vel, multi_drop_count, f_low_hp, blue_drop_slots, red_drop_slots

    def _cd_burst(self, t: float, players: List[PlayerFrame]) -> Tuple[float, int]:
        """Track Ultimate & combat Summoner READY -> ON_CD transitions in rolling 4.0s."""
        new_ults = 0
        for p in players:
            prev_u = self._prev_ult_ready.get(p.slot)
            if prev_u is True and not p.ult_ready and not p.is_dead:
                self._cd_events.append((t, 1.0))
                self._ult_burn_events.append((t, p.slot, p.team))
                new_ults += 1
            self._prev_ult_ready[p.slot] = bool(p.ult_ready)

            for idx, s in enumerate(p.summs[:2]):
                key = (p.slot, idx)
                prev_s = self._prev_summ_ready.get(key)
                if prev_s is True and not s.ready and s.name in COMBAT_SUMMONERS:
                    self._cd_events.append((t, 0.6))
                self._prev_summ_ready[key] = bool(s.ready)

        while self._cd_events and (t - self._cd_events[0][0]) > 4.0:
            self._cd_events.popleft()
        while self._ult_burn_events and (t - self._ult_burn_events[0][0]) > 4.0:
            self._ult_burn_events.popleft()

        burst = sum(w for _, w in self._cd_events)
        return min(1.0, burst / 3.0), new_ults

    def _step_fight_pull(self, frame: TelemetryFrame) -> Optional[str]:
        """Optional causal check against Demon_Drafter's FightPullDetector."""
        if self._fight_pull is None or not frame.players:
            return None
        try:
            pos_entries = []
            for p in frame.players:
                x = None if p.pos_norm is None else p.pos_norm[0] * MAP_UNITS
                y = None if p.pos_norm is None else p.pos_norm[1] * MAP_UNITS
                role_map = {
                    "TOP": "top",
                    "JUNGLE": "jungle",
                    "MIDDLE": "mid",
                    "BOTTOM": "bot",
                    "UTILITY": "support",
                }
                pos_entries.append(
                    {
                        "team": p.team,
                        "role": role_map.get(p.role, "top"),
                        "x": x,
                        "y": y,
                        "age": 0.0 if x is not None else 999.0,
                        "on_screen": True,
                        "hp_screen": None if p.is_dead else float(p.hp_pct),
                        "alive": not p.is_dead,
                    }
                )
            dec = self._fight_pull.update(
                snapshot={"clock": frame.t_game_s, "players": pos_entries}
            )
            return dec.trigger if dec is not None else None
        except Exception:
            return None

    def _compute_highlight(
        self,
        *,
        kills: int,
        peak_i: float,
        obj_contested: bool,
        multikill_or_ace: bool,
        featured_involved: bool,
    ) -> float:
        score = (
            0.30 * min(1.0, kills / 4.0)
            + 0.25 * min(1.0, peak_i)
            + 0.20 * (1.0 if obj_contested else 0.0)
            + 0.15 * (1.0 if multikill_or_ace else 0.0)
            + 0.10 * (1.0 if featured_involved else 0.0)
        )
        return round(max(0.0, min(1.0, score)), 3)

    # ------------------------------------------------------------------
    # Main Causal Tick
    # ------------------------------------------------------------------

    def update(
        self, frame: TelemetryFrame, events: Optional[List[GameEvent]] = None
    ) -> DetectorOutput:
        t = float(frame.t_game_s)
        events = events or []
        emitted: List[FightEvent] = []

        # Handle backward time jump (new Game 2/3/4/5 or replay rewind) with a clean full reset
        if self._last_t > -100.0 and (t + 20.0) < self._last_t:
            self.reset()

        # Handle large forward time gap (e.g. chapter skip in simulation) cleanly
        if self._last_t > -100.0 and (t - self._last_t) > 20.0:
            if self.state in ("TEAMFIGHT_ACTIVE", "FIGHT_COOLDOWN"):
                self._reset_active_fight()
            self._hp_hist.clear()
            self._cd_events.clear()
            self._ult_burn_events.clear()
            self._last_known_pos.clear()
            self._kill_times.clear()
        self._last_t = t

        # Map player names to team for event attribution
        name_to_team: Dict[str, str] = {}
        for p in frame.players:
            name_to_team[p.riot_id.lower()] = p.team
            name_to_team[p.display_name.lower()] = p.team
            name_to_team[p.champion.lower()] = p.team

        solo_candidates: List[GameEvent] = []
        tick_kills = 0
        for ev in events:
            ename = ev.event_name
            payload = ev.payload or {}
            if ename == "ChampionKill":
                tick_kills += 1
                self._last_kill_s = t
                self._kill_times.append(t)
                killer = str(payload.get("KillerName", "")).lower()
                victim = str(payload.get("VictimName", "")).lower()
                assisters = [str(a).lower() for a in payload.get("Assisters", [])]
                k_team = name_to_team.get(killer)
                if self.state in ("TEAMFIGHT_ACTIVE", "FIGHT_COOLDOWN"):
                    if k_team == "blue":
                        self._fight_kills_blue += 1
                    elif k_team == "red":
                        self._fight_kills_red += 1
                if self.featured_player and (
                    self.featured_player in killer
                    or self.featured_player in victim
                    or any(self.featured_player in a for a in assisters)
                ):
                    self._fight_featured_involved = True
                solo_candidates.append(ev)
            elif ename in ("Multikill", "Ace"):
                self._fight_multikill_or_ace = True
            elif ename in ("DragonKill", "BaronKill", "HeraldKill", "HordeKill"):
                if payload.get("Stolen") or self.state in ("TEAMFIGHT_ACTIVE", "FIGHT_COOLDOWN"):
                    self._fight_obj_contested = True
                if payload.get("Stolen"):
                    solo_candidates.append(ev)

        while self._kill_times and (t - self._kill_times[0]) > 12.0:
            self._kill_times.popleft()

        # Feature calculation
        f_prox, engaged_champs, engaged_blue, engaged_red, near_enemy = self._proximity_metrics(
            t, frame.players
        )
        has_positions = f_prox is not None
        f_hp_vel, multi_drop_count, f_low_hp, blue_drop_slots, red_drop_slots = self._hp_velocity(
            t, frame.players, near_enemy, has_positions
        )
        f_cd_burst, _ = self._cd_burst(t, frame.players)

        kill_pulse_raw = sum(math.exp(-(t - tk) / 5.0) for tk in self._kill_times)
        f_kill_pulse = min(1.0, kill_pulse_raw / 2.0)

        if f_hp_vel >= 0.25:
            self._last_heavy_hp_s = t

        # Composite Combat Intensity with MISSING renormalization
        weights: Dict[str, Tuple[float, Optional[float]]] = {
            "hp_vel": (0.30, f_hp_vel),
            "prox": (0.25, f_prox),
            "cd_burst": (0.20, f_cd_burst),
            "kill_pulse": (0.15, f_kill_pulse),
            "low_hp": (0.10, f_low_hp),
        }
        w_sum = sum(w for w, v in weights.values() if v is not None)
        intensity = (
            sum(w * v for w, v in weights.values() if v is not None) / w_sum
            if w_sum > 0
            else 0.0
        )

        # Optional FightPullDetector corroboration
        fp_trigger = self._step_fight_pull(frame)
        if fp_trigger in ("T1+T2", "T2_hp_drop"):
            intensity = min(1.0, intensity + 0.06)

        kills_last_6s = sum(1 for tk in self._kill_times if (t - tk) <= 6.0)
        kills_in_window = len(self._kill_times)

        # Strict true-teamfight qualification gate:
        # - With minimap positions: require >= 7 engaged champs AND >= 3 per side (4v3, 4v4, 5v4, 5v5).
        #   Strictly keeps 2v2 (4), 3v2 (5), and 3v3 (6) skirmishes in SKIRMISH_CANDIDATE.
        # - Without positions (--no-cv fallback): require >= 3 kills in combat window OR >= 4 distinct
        #   champions burning ults / taking heavy HP drops across BOTH teams (>= 2 per side).
        ult_blue = {slot for _, slot, tm in self._ult_burn_events if tm == "blue"}
        ult_red = {slot for _, slot, tm in self._ult_burn_events if tm == "red"}
        active_blue = blue_drop_slots | ult_blue
        active_red = red_drop_slots | ult_red

        if has_positions:
            teamfight_qualified = (
                engaged_champs >= 7 and engaged_blue >= 3 and engaged_red >= 3
            )
        else:
            teamfight_qualified = kills_in_window >= 3 or (
                len(active_blue) >= 2
                and len(active_red) >= 2
                and (len(active_blue) + len(active_red)) >= 4
            )

        # Anti-false-positive gate: avoid pure 1v1 lane poke without ult/kill
        enough_participants = engaged_champs >= 4 or multi_drop_count >= 3 or (
            not has_positions and multi_drop_count >= 2
        )
        poke_blocked = (
            has_positions
            and engaged_champs <= 2
            and kills_last_6s == 0
            and f_cd_burst < 0.25
        )
        enter_signal = (
            (intensity >= self.enter_threshold and enough_participants and not poke_blocked)
            or kills_last_6s >= 2
        )

        # State transitions
        if self.state == "IDLE":
            if teamfight_qualified and kills_last_6s >= 2:
                self._begin_fight(t, intensity, frame, emitted, reason="Multi-kill teamfight burst")
            elif enter_signal:
                self.state = "SKIRMISH_CANDIDATE"
                self._candidate_since_s = t
            elif solo_candidates:
                self._emit_solo_highlights(t, intensity, solo_candidates, name_to_team, emitted)

        elif self.state == "SKIRMISH_CANDIDATE":
            if teamfight_qualified and kills_last_6s >= 2:
                self._begin_fight(t, intensity, frame, emitted, reason="Multi-kill teamfight escalation")
            elif teamfight_qualified and enter_signal:
                if self._candidate_since_s is not None and (t - self._candidate_since_s) >= self.sustain_enter_s:
                    self._begin_fight(
                        self._candidate_since_s,
                        intensity,
                        frame,
                        emitted,
                        reason=f"Sustained teamfight ({engaged_blue}v{engaged_red}, intensity {intensity:.2f})",
                    )
            elif enter_signal:
                # Active 2v2 / 3v3 skirmish stays in SKIRMISH_CANDIDATE without firing TEAMFIGHT_ACTIVE
                pass
            else:
                self.state = "IDLE"
                self._candidate_since_s = None
                if solo_candidates:
                    self._emit_solo_highlights(t, intensity, solo_candidates, name_to_team, emitted)

        elif self.state == "TEAMFIGHT_ACTIVE":
            self._peak_intensity = max(self._peak_intensity, intensity)
            still_hot = (
                intensity >= self.exit_threshold
                or (t - self._last_kill_s) < self.quiet_exit_s
                or (t - self._last_heavy_hp_s) < 3.5
            )
            if still_hot:
                self._quiet_since_s = None
            else:
                if self._quiet_since_s is None:
                    self._quiet_since_s = t
                elif (t - self._quiet_since_s) >= self.quiet_exit_s:
                    self.state = "FIGHT_COOLDOWN"
                    self._cooldown_since_s = t

        elif self.state == "FIGHT_COOLDOWN":
            self._peak_intensity = max(self._peak_intensity, intensity)
            # Re-engage during 1.5s merge window continues same fight
            if intensity >= self.enter_threshold or tick_kills > 0:
                self.state = "TEAMFIGHT_ACTIVE"
                self._quiet_since_s = None
                self._cooldown_since_s = None
            elif self._cooldown_since_s is not None and (t - self._cooldown_since_s) >= self.cooldown_merge_s:
                t_end = self._quiet_since_s or t
                total_kills = self._fight_kills_blue + self._fight_kills_red
                hl = self._compute_highlight(
                    kills=total_kills,
                    peak_i=self._peak_intensity,
                    obj_contested=self._fight_obj_contested,
                    multikill_or_ace=self._fight_multikill_or_ace,
                    featured_involved=self._fight_featured_involved,
                )
                emitted.append(
                    FightEvent(
                        kind="FIGHT_ENDED",
                        fight_id=self._active_fight_id or f"fight_{self._fight_counter}",
                        t_start_s=self._fight_start_s,
                        t_end_s=t_end,
                        peak_intensity=round(self._peak_intensity, 3),
                        highlight_score=hl,
                        kills_blue=self._fight_kills_blue,
                        kills_red=self._fight_kills_red,
                        objective_contested=self._fight_obj_contested,
                        multikill_or_ace=self._fight_multikill_or_ace,
                        featured_involved=self._fight_featured_involved,
                        reason="Combat subsided cleanly",
                    )
                )
                self._reset_active_fight()

        fight_dur = (
            max(0.0, t - self._fight_start_s)
            if self.state in ("TEAMFIGHT_ACTIVE", "FIGHT_COOLDOWN")
            else 0.0
        )

        return DetectorOutput(
            combat_intensity=round(intensity, 3),
            fight_state=self.state,
            fight_duration_s=round(fight_dur, 2),
            engaged_champs=engaged_champs,
            multi_champ_hp_drop=multi_drop_count,
            engaged_blue=engaged_blue,
            engaged_red=engaged_red,
            features={
                "f_hp_vel": round(f_hp_vel, 3),
                "f_prox": None if f_prox is None else round(f_prox, 3),
                "f_cd_burst": round(f_cd_burst, 3),
                "f_kill_pulse": round(f_kill_pulse, 3),
                "f_low_hp": round(f_low_hp, 3),
            },
            events=emitted,
            fight_pull_trigger=fp_trigger,
        )

    def _begin_fight(
        self,
        t_start: float,
        intensity: float,
        frame: TelemetryFrame,
        emitted: List[FightEvent],
        *,
        reason: str,
    ) -> None:
        self._fight_counter += 1
        self._active_fight_id = f"fight_{self._fight_counter:03d}"
        self.state = "TEAMFIGHT_ACTIVE"
        self._fight_start_s = t_start
        self._peak_intensity = intensity
        self._quiet_since_s = None
        self._cooldown_since_s = None
        self._candidate_since_s = None
        self._fight_kills_blue = 0
        self._fight_kills_red = 0
        self._fight_obj_contested = (
            frame.objectives.drake_alive or frame.objectives.top_pit_alive
        ) and (
            frame.objectives.next_drake_eta_s <= 5.0
            or frame.objectives.top_pit_eta_s <= 5.0
        )
        self._fight_multikill_or_ace = False
        self._fight_featured_involved = False
        emitted.append(
            FightEvent(
                kind="FIGHT_STARTED",
                fight_id=self._active_fight_id,
                t_start_s=t_start,
                t_end_s=t_start,
                peak_intensity=round(intensity, 3),
                highlight_score=0.0,
                reason=reason,
            )
        )

    def _reset_active_fight(self) -> None:
        self.state = "IDLE"
        self._active_fight_id = None
        self._fight_start_s = 0.0
        self._quiet_since_s = None
        self._cooldown_since_s = None
        self._peak_intensity = 0.0
        self._fight_kills_blue = 0
        self._fight_kills_red = 0
        self._fight_obj_contested = False
        self._fight_multikill_or_ace = False
        self._fight_featured_involved = False

    def _emit_solo_highlights(
        self,
        t: float,
        intensity: float,
        candidates: List[GameEvent],
        name_to_team: Dict[str, str],
        emitted: List[FightEvent],
    ) -> None:
        for ev in candidates:
            payload = ev.payload or {}
            is_steal = bool(payload.get("Stolen"))
            bounty = int(payload.get("bounty_gold", 0) or 0)
            is_fb = bool(payload.get("first_blood"))
            killer = str(payload.get("KillerName", "")).lower()
            victim = str(payload.get("VictimName", "")).lower()
            assisters = payload.get("Assisters", []) or []
            featured = bool(
                self.featured_player
                and (self.featured_player in killer or self.featured_player in victim)
            )
            solo_kill = ev.event_name == "ChampionKill" and len(assisters) == 0

            hl = 0.0
            reason = ""
            if is_steal:
                hl = 0.90
                reason = f"Objective steal ({ev.event_name})"
            elif is_fb:
                hl = 0.72
                reason = "First Blood"
            elif bounty >= 450:
                hl = 0.75
                reason = f"Shutdown ({bounty}g)"
            elif solo_kill and featured:
                hl = 0.74
                reason = "Featured player solo kill"
            elif solo_kill:
                hl = 0.62
                reason = "Solo kill"

            if hl >= 0.60:
                self._fight_counter += 1
                k_team = name_to_team.get(killer)
                emitted.append(
                    FightEvent(
                        kind="SOLO_HIGHLIGHT",
                        fight_id=f"pick_{self._fight_counter:03d}",
                        t_start_s=max(0.0, t - 6.0),
                        t_end_s=t,
                        peak_intensity=round(max(intensity, 0.40), 3),
                        highlight_score=hl,
                        kills_blue=1 if k_team == "blue" else 0,
                        kills_red=1 if k_team == "red" else 0,
                        objective_contested=is_steal,
                        featured_involved=featured,
                        reason=reason,
                    )
                )
