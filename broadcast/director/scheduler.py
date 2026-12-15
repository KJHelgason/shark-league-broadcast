"""Statistical Broadcast Graphic Scheduler with mutual-exclusion slots, priorities,
lull gating, dwell locks, breathing gaps, and caster manual overrides.
"""

from __future__ import annotations

import collections
import math
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple

from broadcast.schema import (
    DirectorSlots,
    FeatureToggles,
    FightSummary,
    GameEvent,
    PowerPlayState,
    SlotPayload,
    TelemetryFrame,
)

# Priority constants matching technical architecture (#6)
P_TEAMFIGHT = 100
P_POWERPLAY = 90
P_MAJOR_TOAST = 85
P_POST_FIGHT = 80
P_REPLAY = 75
P_OBJECTIVE_SETUP = 65
P_SPIKE_TOAST = 55
P_GOLD_GRAPH = 45
P_LEADERBOARD = 43
P_WIN_PROB = 40
P_PLAYER_MATCHUP = 35
P_SCOREBOARD = 10

LEADERBOARD_KINDS: Tuple[str, ...] = (
    "leaderboard_vision",
    "leaderboard_cs",
    "leaderboard_role_gold",
)


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


@dataclass
class PendingPostFight:
    summary: FightSummary
    trigger_at_s: float
    expires_queue_s: float


@dataclass
class SchedulerContext:
    combat_intensity: float
    fight_state: str
    fight_duration_s: float
    last_fight_end_s: float
    delta_gold_120s: int
    gold_lead_flipped: bool
    delta_wp_90s: float
    featured_player: str
    featured_team: str
    matchup_card_data: Dict[str, Any] = field(default_factory=dict)
    item_wpa_lookup: Optional[Any] = None


class BroadcastScheduler:
    """Computes which Worlds overlays occupy each mutually exclusive display slot."""

    MIN_DWELL_LOCK_S = 5.0
    BREATHING_GAP_S = 8.0
    UTILITY_THRESHOLD = 0.55

    def __init__(self, features: Optional[FeatureToggles] = None) -> None:
        self.features: FeatureToggles = features or FeatureToggles()
        self.reset()

    def set_features(self, features: FeatureToggles) -> None:
        """Apply live feature toggle updates, immediately clearing newly disabled slots."""
        self.features = features

        # Clear newly disabled BottomDock slots (unless manually overridden)
        if not self.slots.bottom_dock.manual_override:
            dock_kind = self.slots.bottom_dock.kind
            if (
                (dock_kind == "teamfight" and not features.teamfight_overlay)
                or (dock_kind == "post_fight" and not features.post_fight_damage)
                or (dock_kind == "gold_graph" and not features.gold_graph)
                or (dock_kind in LEADERBOARD_KINDS and not features.lull_leaderboards)
            ):
                self.slots.bottom_dock = SlotPayload(
                    kind="scoreboard",
                    priority=P_SCOREBOARD,
                    reason=f"Feature {dock_kind} disabled -> scoreboard",
                    shown_at_s=self.slots.bottom_dock.shown_at_s,
                )
        if not features.teamfight_overlay:
            self._teamfight_linger_until_s = -1.0
        if not features.post_fight_damage:
            self._pending_post_fight = None

        # Clear newly disabled Top-Right cards (unless manually overridden)
        if self.slots.top_right_card is not None and not self.slots.top_right_card.manual_override:
            tk = self.slots.top_right_card.kind
            if (
                (tk == "win_prob" and not features.win_prob_card)
                or (tk == "objective_setup" and not features.objective_setup_card)
                or (tk == "player_matchup" and not features.player_matchup_card)
            ):
                self.slots.top_right_card = None

        # Clear Power Play bar if disabled
        if not features.power_play_bar:
            self.slots.power_play = None

        # Purge disabled micro-toasts from active slot and queue
        major_kinds = {"first_blood", "shutdown", "steal", "ace"}
        spike_kinds = {"item_spike", "role_quest"}
        if not features.major_event_toasts:
            self._toast_queue = collections.deque(
                t for t in self._toast_queue if t.kind not in major_kinds
            )
            if self.slots.micro_toast and self.slots.micro_toast.kind in major_kinds:
                self.slots.micro_toast = None
        if not features.item_quest_toasts:
            self._toast_queue = collections.deque(
                t for t in self._toast_queue if t.kind not in spike_kinds
            )
            if self.slots.micro_toast and self.slots.micro_toast.kind in spike_kinds:
                self.slots.micro_toast = None

    def reset(self) -> None:
        self.slots = DirectorSlots()
        self._last_shown_at: Dict[str, float] = {}
        self._slot_cleared_at: Dict[str, float] = {
            "bottom_dock": -999.0,
            "top_right_card": -999.0,
            "micro_toast": -999.0,
        }
        self._recent_card_times: Deque[float] = collections.deque()
        self._pending_post_fight: Optional[PendingPostFight] = None
        self._toast_queue: Deque[SlotPayload] = collections.deque()
        self._teamfight_linger_until_s: float = -1.0
        self._manual_override_label: Optional[str] = None
        self._manual_slot_locks: Dict[str, SlotPayload] = {}
        self._active_reason: str = "Standard broadcast flow"
        self._last_utility_scores: Dict[str, float] = {}
        self._last_milestone_shown: int = 0
        self._draft_intro_shown: bool = False
        self._matchup_shown: bool = False
        self._leaderboard_cycle_idx: int = 0

    @staticmethod
    def build_leaderboard_data(frame: TelemetryFrame, kind: str) -> Dict[str, Any]:
        """Build structured Top-5 or 5-role leaderboard payload for BottomDock lull tabs."""
        players = list(frame.players or [])
        dur_min = max(1.0, float(frame.t_game_s or 0.0) / 60.0)
        if kind == "leaderboard_vision":
            ranked = sorted(players, key=lambda p: (-float(p.ward_score), p.slot))[:5]
            return {
                "title": "VISION LEADERS",
                "metric": "WARD SCORE",
                "rows": [
                    {
                        "slot": p.slot,
                        "team": p.team,
                        "display_name": p.display_name,
                        "champion": p.champion,
                        "champion_key": p.champion_key,
                        "role": p.role,
                        "value": round(float(p.ward_score), 1),
                        "display": f"{float(p.ward_score):.0f}",
                    }
                    for p in ranked
                ],
            }
        if kind == "leaderboard_cs":
            ranked = sorted(
                players,
                key=lambda p: (-float(p.cs) / dur_min, -int(p.cs), p.slot),
            )[:5]
            return {
                "title": "FARM LEADERS",
                "metric": "CS / MIN",
                "rows": [
                    {
                        "slot": p.slot,
                        "team": p.team,
                        "display_name": p.display_name,
                        "champion": p.champion,
                        "champion_key": p.champion_key,
                        "role": p.role,
                        "cs": int(p.cs),
                        "cs_per_min": round(float(p.cs) / dur_min, 1),
                        "value": round(float(p.cs) / dur_min, 1),
                        "display": f"{int(p.cs)} ({float(p.cs) / dur_min:.1f}/m)",
                    }
                    for p in ranked
                ],
            }
        # Default: leaderboard_role_gold (5-role Blue vs Red Gold Diff head-to-head)
        role_order = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
        blue_by_role = {p.role: p for p in players if p.team == "blue"}
        red_by_role = {p.role: p for p in players if p.team == "red"}
        blue_list = [p for p in players if p.team == "blue"]
        red_list = [p for p in players if p.team == "red"]
        rows: List[Dict[str, Any]] = []
        for idx, role in enumerate(role_order):
            bp = blue_by_role.get(role) or (blue_list[idx] if idx < len(blue_list) else None)
            rp = red_by_role.get(role) or (red_list[idx] if idx < len(red_list) else None)
            bg = int(bp.gold_est) if bp is not None else 0
            rg = int(rp.gold_est) if rp is not None else 0
            rows.append(
                {
                    "role": role,
                    "blue_name": bp.display_name if bp is not None else "",
                    "blue_champ": bp.champion if bp is not None else "",
                    "blue_champ_key": bp.champion_key if bp is not None else "",
                    "blue_gold": bg,
                    "red_name": rp.display_name if rp is not None else "",
                    "red_champ": rp.champion if rp is not None else "",
                    "red_champ_key": rp.champion_key if rp is not None else "",
                    "red_gold": rg,
                    "diff": bg - rg,
                }
            )
        return {
            "title": "GOLD DIFF BY ROLE",
            "metric": "GOLD DIFF BY ROLE",
            "rows": rows,
        }

    # ------------------------------------------------------------------
    # Public Caster Controls & Event Hooks
    # ------------------------------------------------------------------

    def queue_post_fight(self, summary: FightSummary) -> None:
        if not self.features.post_fight_damage:
            return
        total_kills = summary.kills_blue + summary.kills_red
        if total_kills >= 2 or summary.duration_s >= 7.0 or summary.objective_tag is not None:
            self._pending_post_fight = PendingPostFight(
                summary=summary,
                trigger_at_s=summary.t_end_s + 3.0,
                expires_queue_s=summary.t_end_s + 22.0,
            )

    def force_slot(
        self,
        *,
        slot: str,
        kind: str,
        t_game_s: float,
        data: Optional[Dict[str, Any]] = None,
        dwell_s: Optional[float] = None,
    ) -> None:
        """Manually pin a graphic slot from the Companion Deck."""
        payload = SlotPayload(
            kind=kind,
            priority=95,
            reason=f"Manual override ({kind})",
            shown_at_s=t_game_s,
            expires_at_s=(t_game_s + dwell_s) if dwell_s else None,
            manual_override=True,
            data=data or {},
        )
        if slot == "bottom_dock":
            self._manual_slot_locks["bottom_dock"] = payload
            self.slots.bottom_dock = payload
            if kind != "teamfight":
                self._teamfight_linger_until_s = -1.0
        elif slot == "top_right_card":
            if kind in ("none", "clear", ""):
                self._manual_slot_locks.pop("top_right_card", None)
                self.slots.top_right_card = None
            else:
                self._manual_slot_locks["top_right_card"] = payload
                self.slots.top_right_card = payload
        elif slot == "micro_toast":
            payload.expires_at_s = t_game_s + (dwell_s or 5.0)
            self.slots.micro_toast = payload
        elif slot == "scene" and kind in ("draft", "live", "replay"):
            self.slots.scene = kind  # type: ignore[assignment]
            self._manual_slot_locks["scene"] = payload
        self._manual_override_label = f"{slot}:{kind}"
        self._active_reason = f"Caster manual override -> {slot}:{kind}"

    def clear_override(self) -> None:
        self._manual_slot_locks.clear()
        self._manual_override_label = None
        if self.slots.bottom_dock.manual_override:
            self.slots.bottom_dock = SlotPayload(
                kind="scoreboard",
                priority=P_SCOREBOARD,
                reason="Returned to Auto Director",
                shown_at_s=self.slots.bottom_dock.shown_at_s,
            )
        if self.slots.top_right_card is not None and self.slots.top_right_card.manual_override:
            self.slots.top_right_card = None
        self._active_reason = "Returned to Auto Director"

    def trigger_stinger(self, label: str = "REPLAY") -> int:
        if not self.features.stinger_transitions:
            return self.slots.stinger_seq
        self.slots.stinger_seq += 1
        self.slots.stinger_label = label
        return self.slots.stinger_seq

    # ------------------------------------------------------------------
    # Statistical Feature Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def compute_p_lull(
        frame: TelemetryFrame,
        *,
        combat_intensity: float,
        last_fight_end_s: float,
    ) -> float:
        t = float(frame.t_game_s)
        # Gate to 0 when a major objective is imminent (< 20s) and alive/spawning
        min_obj_eta = min(frame.objectives.next_drake_eta_s, frame.objectives.top_pit_eta_s)
        if min_obj_eta < 20.0 and frame.objectives.contested_precursor:
            return 0.0

        t_since_fight = max(0.0, t - last_fight_end_s) if last_fight_end_s > 0 else min(t, 60.0)
        dead_or_low = sum(1 for p in frame.players if p.is_dead or p.hp_pct < 0.35)
        dead_frac = dead_or_low / max(1, len(frame.players))

        # Centroid distance between blue & red alive players on minimap
        blue_pos = [p.pos_norm for p in frame.players if p.team == "blue" and not p.is_dead and p.pos_norm]
        red_pos = [p.pos_norm for p in frame.players if p.team == "red" and not p.is_dead and p.pos_norm]
        if blue_pos and red_pos:
            bx = sum(p[0] for p in blue_pos) / len(blue_pos)
            by = sum(p[1] for p in blue_pos) / len(blue_pos)
            rx = sum(p[0] for p in red_pos) / len(red_pos)
            ry = sum(p[1] for p in red_pos) / len(red_pos)
            centroid_dist = math.hypot(bx - rx, by - ry)
        else:
            centroid_dist = 0.45

        logit = (
            2.5 * (1.0 - combat_intensity)
            + 0.04 * min(t_since_fight, 60.0)
            + 0.35 * dead_frac
            + 1.5 * centroid_dist
            - 2.6
        )
        p_lull = _sigmoid(logit)
        if min_obj_eta < 20.0:
            p_lull *= 0.45
        return round(max(0.0, min(1.0, p_lull)), 3)

    def _cooldown_remaining(self, kind: str, t: float, cd_s: float) -> float:
        last = self._last_shown_at.get(kind)
        if last is None:
            return 0.0
        return max(0.0, cd_s - (t - last))

    def _freshness(self, kind: str, t: float, cd_s: float) -> float:
        last = self._last_shown_at.get(kind)
        if last is None:
            return 1.0
        elapsed = t - last
        if elapsed < cd_s:
            return 0.0
        return min(1.0, (elapsed - cd_s) / max(30.0, cd_s * 0.5) + 0.65)

    def _anti_fatigue(self, t: float) -> float:
        while self._recent_card_times and (t - self._recent_card_times[0]) > 60.0:
            self._recent_card_times.popleft()
        return max(0.25, 1.0 - 0.35 * len(self._recent_card_times))

    def _can_replace(self, current: Optional[SlotPayload], new_priority: int, t: float) -> bool:
        if current is None:
            return True
        if current.manual_override and new_priority < P_TEAMFIGHT:
            return False
        if new_priority >= P_TEAMFIGHT:
            return True
        if new_priority >= P_MAJOR_TOAST and current.priority < P_MAJOR_TOAST:
            return True
        # Minimum dwell lock for non-urgent overlays
        if (t - current.shown_at_s) < self.MIN_DWELL_LOCK_S and current.kind != "scoreboard":
            return False
        return new_priority > current.priority

    # ------------------------------------------------------------------
    # Event Ingestion for Micro-Toasts
    # ------------------------------------------------------------------

    def ingest_events(
        self,
        frame: TelemetryFrame,
        events: List[GameEvent],
        ctx: SchedulerContext,
    ) -> None:
        t = float(frame.t_game_s)
        by_name = {}
        for p in frame.players:
            by_name[p.riot_id.lower()] = p
            by_name[p.display_name.lower()] = p

        for ev in events:
            p = ev.payload or {}
            en = ev.event_name
            if en == "FirstBlood" and self.features.major_event_toasts:
                killer = str(p.get("KillerName", "Player")).split("#")[0]
                self._toast_queue.append(
                    SlotPayload(
                        kind="first_blood",
                        priority=P_MAJOR_TOAST,
                        reason="First Blood secured",
                        shown_at_s=t,
                        expires_at_s=t + 5.0,
                        data={"title": "FIRST BLOOD", "subtitle": killer, "accent": "gold"},
                    )
                )
            elif en == "Ace" and self.features.major_event_toasts:
                team = str(p.get("AcingTeam", "")).upper()
                self._toast_queue.append(
                    SlotPayload(
                        kind="ace",
                        priority=P_MAJOR_TOAST,
                        reason="Team Ace",
                        shown_at_s=t,
                        expires_at_s=t + 5.5,
                        data={"title": "ACED", "subtitle": team, "accent": "gold"},
                    )
                )
            elif en in ("DragonKill", "BaronKill", "HeraldKill") and p.get("Stolen") and self.features.major_event_toasts:
                obj_label = p.get("DragonType", en.replace("Kill", "")).upper()
                killer = str(p.get("KillerName", "")).split("#")[0]
                self._toast_queue.append(
                    SlotPayload(
                        kind="steal",
                        priority=P_MAJOR_TOAST,
                        reason=f"{obj_label} stolen",
                        shown_at_s=t,
                        expires_at_s=t + 5.5,
                        data={"title": f"{obj_label} STOLEN!", "subtitle": killer, "accent": "gold"},
                    )
                )
            elif en == "ChampionKill" and int(p.get("bounty_gold", 0) or 0) >= 450 and self.features.major_event_toasts:
                bounty = int(p.get("bounty_gold", 0))
                killer = str(p.get("KillerName", "")).split("#")[0]
                victim = str(p.get("VictimName", "")).split("#")[0]
                self._toast_queue.append(
                    SlotPayload(
                        kind="shutdown",
                        priority=P_MAJOR_TOAST,
                        reason=f"Shutdown ({bounty}g)",
                        shown_at_s=t,
                        expires_at_s=t + 5.0,
                        data={
                            "title": f"SHUTDOWN +{bounty}G",
                            "subtitle": f"{killer} ends {victim}'s spree",
                            "bounty_gold": bounty,
                            "accent": "gold",
                        },
                    )
                )
            elif en in ("ItemCompleted", "ItemSpike") and self.features.item_quest_toasts and not self.features.custom_sidebars:
                item_id = int(p.get("item_id", 0) or 0)
                item_name = str(p.get("item_name", f"Item {item_id}"))
                price = int(p.get("price", 3000) or 3000)
                player_name = str(p.get("player_name") or p.get("display_name") or "").split("#")[0]
                champ = str(p.get("champion", ""))
                champ_key = str(p.get("champion_key", champ.replace(" ", "")))
                wpa_val = p.get("wpa_delta")
                if price >= 2500 and self._cooldown_remaining("item_spike", t, 18.0) <= 0.0:
                    self._toast_queue.append(
                        SlotPayload(
                            kind="item_spike",
                            priority=P_SPIKE_TOAST,
                            reason=f"Core item spike ({item_name})",
                            shown_at_s=t,
                            expires_at_s=t + 4.5,
                            data={
                                "title": f"ITEM SPIKE · {item_name.upper()}",
                                "subtitle": f"{player_name} ({champ}) @ {int(t//60)}:{int(t%60):02d}",
                                "item_id": item_id,
                                "champion_key": champ_key,
                                "wpa_delta": wpa_val,
                                "team": p.get("team", "blue"),
                            },
                        )
                    )
            elif en in ("RoleQuestCompleted", "RoleQuestComplete") and self.features.item_quest_toasts:
                player_name = str(p.get("player_name") or p.get("display_name") or "").split("#")[0]
                role = str(p.get("role", "")).upper()
                reward = str(p.get("reward") or p.get("label") or "ROLE QUEST COMPLETE")
                self._toast_queue.append(
                    SlotPayload(
                        kind="role_quest",
                        priority=P_SPIKE_TOAST,
                        reason=f"2026 Role Quest ({role})",
                        shown_at_s=t,
                        expires_at_s=t + 4.5,
                        data={
                            "title": f"{role} QUEST UNLOCKED",
                            "subtitle": f"{player_name} · {reward}",
                            "team": p.get("team", "blue"),
                            "champion_key": p.get("champion_key", ""),
                        },
                    )
                )

    # ------------------------------------------------------------------
    # Main 10 Hz Scheduling Tick
    # ------------------------------------------------------------------

    def update(
        self,
        frame: TelemetryFrame,
        events: List[GameEvent],
        ctx: SchedulerContext,
        *,
        replay_active: bool = False,
        power_play: Optional[PowerPlayState] = None,
        last_fight: Optional[FightSummary] = None,
    ) -> Tuple[DirectorSlots, float, str, Dict[str, float], Dict[str, float]]:
        t = float(frame.t_game_s)
        self.ingest_events(frame, events, ctx)

        p_lull = self.compute_p_lull(
            frame,
            combat_intensity=ctx.combat_intensity,
            last_fight_end_s=ctx.last_fight_end_s,
        )

        # Scene determination (draft vs replay vs live)
        if "scene" not in self._manual_slot_locks:
            if frame.game_phase == "DRAFT":
                self.slots.scene = "draft"
            elif replay_active:
                self.slots.scene = "replay"
            else:
                self.slots.scene = "live"

        # Power Play slot (P90 — persistent under Top-Left Rail)
        self.slots.power_play = (
            power_play if (self.features.power_play_bar and power_play and power_play.active) else None
        )

        # During Draft or Replay scene, keep TopRight cleared (Live PIP occupies it in Replay)
        if self.slots.scene in ("draft", "replay"):
            if self.slots.scene == "replay":
                self.slots.top_right_card = None
                self.slots.micro_toast = None
            return (
                self.slots,
                p_lull,
                f"Scene active: {self.slots.scene}",
                self._current_cooldowns(t),
                self._last_utility_scores,
            )

        # Expire any timed slots cleanly
        self._expire_slots(t)

        in_teamfight = ctx.fight_state in ("TEAMFIGHT_ACTIVE", "FIGHT_COOLDOWN")
        if in_teamfight:
            self._teamfight_linger_until_s = t + 3.0

        # 1. P100 — TEAMFIGHT OVERLAY (Immediate Preemption on BottomDock unless disabled or manually overridden)
        if in_teamfight or t < self._teamfight_linger_until_s:
            if self.features.teamfight_overlay and not self.slots.bottom_dock.manual_override:
                if self.slots.bottom_dock.kind != "teamfight":
                    self.slots.bottom_dock = SlotPayload(
                        kind="teamfight",
                        priority=P_TEAMFIGHT,
                        reason=f"Active combat (I={ctx.combat_intensity:.2f})",
                        shown_at_s=t,
                        expires_at_s=None,
                        data={"fight_duration_s": ctx.fight_duration_s},
                    )
                    self._last_shown_at["teamfight"] = t
                else:
                    self.slots.bottom_dock.data["fight_duration_s"] = ctx.fight_duration_s
                self._active_reason = f"P100 Teamfight Strip active (I={ctx.combat_intensity:.2f})"
            # Suppress analytical top-right cards during combat unless manually pinned
            if self.slots.top_right_card and not self.slots.top_right_card.manual_override:
                self.slots.top_right_card = None
                self._slot_cleared_at["top_right_card"] = t
        else:
            # Transition out of Teamfight Strip back to Scoreboard if not overridden
            if self.slots.bottom_dock.kind == "teamfight" and not self.slots.bottom_dock.manual_override:
                self.slots.bottom_dock = SlotPayload(
                    kind="scoreboard",
                    priority=P_SCOREBOARD,
                    reason="Combat ended -> standard scoreboard",
                    shown_at_s=t,
                )
                self._slot_cleared_at["bottom_dock"] = t

        # 2. P85 / P55 — MICRO TOASTS (Single-queue, suppressed in fight except P85)
        self._step_micro_toast(t, in_teamfight)

        # 3. P80 — POST-FIGHT BREAKDOWN CARD (BottomDock)
        if self._pending_post_fight is not None:
            if not self.features.post_fight_damage or t > self._pending_post_fight.expires_queue_s:
                self._pending_post_fight = None
            elif (
                not in_teamfight
                and t >= self._pending_post_fight.trigger_at_s
                and self._cooldown_remaining("post_fight", t, 25.0) <= 0.0
                and self._can_replace(self.slots.bottom_dock, P_POST_FIGHT, t)
            ):
                summary = self._pending_post_fight.summary
                self.slots.bottom_dock = SlotPayload(
                    kind="post_fight",
                    priority=P_POST_FIGHT,
                    reason=f"Post-fight breakdown ({summary.kills_blue}-{summary.kills_red})",
                    shown_at_s=t,
                    expires_at_s=t + 11.0,
                    data=summary.model_dump(),
                )
                self._last_shown_at["post_fight"] = t
                self._recent_card_times.append(t)
                self._pending_post_fight = None
                self._active_reason = "P80 Post-Fight Breakdown card"

        # 4. P65..P35 — STATISTICAL UTILITY ANALYTICAL GRAPHICS (when not fighting)
        util_scores: Dict[str, float] = {}
        if not in_teamfight:
            fatigue = self._anti_fatigue(t)

            # 4a. P65 — Objective Setup / Countdown (TopRightCard)
            obj_eta, obj_name = self._next_major_objective(frame)
            obj_salience = 0.0
            if self.features.objective_setup_card:
                if frame.objectives.contested_precursor and obj_eta <= 75.0:
                    obj_salience = 1.0
                elif 15.0 <= obj_eta <= 60.0:
                    obj_salience = 0.85
            obj_u = round(obj_salience * self._freshness("objective_setup", t, 90.0), 3)
            util_scores["objective_setup"] = obj_u
            if (
                self.features.objective_setup_card
                and obj_salience >= 0.80
                and self._cooldown_remaining("objective_setup", t, 90.0) <= 0.0
                and self._can_replace(self.slots.top_right_card, P_OBJECTIVE_SETUP, t)
                and (t - self._slot_cleared_at["top_right_card"]) >= self.BREATHING_GAP_S
            ):
                self.slots.top_right_card = SlotPayload(
                    kind="objective_setup",
                    priority=P_OBJECTIVE_SETUP,
                    reason=f"{obj_name} spawning in {int(obj_eta)}s",
                    shown_at_s=t,
                    expires_at_s=t + 12.0,
                    data={
                        "objective": obj_name,
                        "eta_s": round(obj_eta, 1),
                        "soul_point_team": frame.objectives.soul_point_team,
                        "precursor_label": frame.objectives.precursor_label,
                        "blue_ults_ready": sum(1 for p in frame.players if p.team == "blue" and p.ult_ready),
                        "red_ults_ready": sum(1 for p in frame.players if p.team == "red" and p.ult_ready),
                        "gold_diff": frame.blue.gold - frame.red.gold,
                    },
                )
                self._last_shown_at["objective_setup"] = t
                self._recent_card_times.append(t)
                self._active_reason = f"P65 Objective Setup ({obj_name})"

            # 4b. P45 — Gold Diff Graph (BottomDock)
            milestone_bucket = int(t // 300)  # every 5 minutes (5, 10, 15, 20, 25, 30)
            milestone_due = milestone_bucket >= 2 and milestone_bucket > self._last_milestone_shown
            gold_salience = 0.0
            if self.features.gold_graph:
                if abs(ctx.delta_gold_120s) >= 1800:
                    gold_salience = min(1.0, 0.72 + abs(ctx.delta_gold_120s) / 6000.0)
                elif ctx.gold_lead_flipped:
                    gold_salience = 0.90
                elif milestone_due:
                    gold_salience = 0.78
            gold_u = round(
                gold_salience * p_lull * self._freshness("gold_graph", t, 150.0) * fatigue, 3
            )
            util_scores["gold_graph"] = gold_u
            if (
                self.features.gold_graph
                and gold_u >= self.UTILITY_THRESHOLD
                and self.slots.bottom_dock.kind == "scoreboard"
                and not self.slots.bottom_dock.manual_override
                and (t - self._slot_cleared_at["bottom_dock"]) >= self.BREATHING_GAP_S
            ):
                self.slots.bottom_dock = SlotPayload(
                    kind="gold_graph",
                    priority=P_GOLD_GRAPH,
                    reason=f"Lull gold swing (U={gold_u:.2f}, Δ120s={ctx.delta_gold_120s:+d}g)",
                    shown_at_s=t,
                    expires_at_s=t + 12.0,
                    data={
                        "gold_diff": frame.blue.gold - frame.red.gold,
                        "delta_120s": ctx.delta_gold_120s,
                    },
                )
                self._last_shown_at["gold_graph"] = t
                self._last_milestone_shown = max(self._last_milestone_shown, milestone_bucket)
                self._recent_card_times.append(t)
                self._active_reason = f"P45 Gold Diff Graph (U={gold_u:.2f})"

            # 4b2. P43 — Multi-Tab Lull Leaderboards (Vision / CS / Role Gold Diff on BottomDock)
            lb_salience = 0.0
            if self.features.lull_leaderboards and t >= 300.0 and len(frame.players) >= 10:
                if p_lull >= 0.65 and self._cooldown_remaining("lull_leaderboard", t, 120.0) <= 0.0:
                    lb_salience = 0.85
            lb_u = round(
                lb_salience * p_lull * self._freshness("lull_leaderboard", t, 120.0) * fatigue, 3
            )
            util_scores["lull_leaderboard"] = lb_u
            if (
                self.features.lull_leaderboards
                and lb_u >= self.UTILITY_THRESHOLD
                and self.slots.bottom_dock.kind == "scoreboard"
                and not self.slots.bottom_dock.manual_override
                and (t - self._slot_cleared_at["bottom_dock"]) >= self.BREATHING_GAP_S
            ):
                lb_kind = LEADERBOARD_KINDS[self._leaderboard_cycle_idx % len(LEADERBOARD_KINDS)]
                self._leaderboard_cycle_idx += 1
                self.slots.bottom_dock = SlotPayload(
                    kind=lb_kind,
                    priority=P_LEADERBOARD,
                    reason=f"Lull leaderboard ({lb_kind}, U={lb_u:.2f})",
                    shown_at_s=t,
                    expires_at_s=t + 11.0,
                    data=self.build_leaderboard_data(frame, lb_kind),
                )
                self._last_shown_at["lull_leaderboard"] = t
                self._last_shown_at[lb_kind] = t
                self._recent_card_times.append(t)
                self._active_reason = f"P43 Lull Leaderboard ({lb_kind})"

            # 4c. P40 — Win Probability & Draft/Macro Edge (TopRightCard)
            wp_salience = 0.0
            if self.features.win_prob_card:
                if 85.0 <= t <= 130.0 and not self._draft_intro_shown:
                    wp_salience = 0.95
                elif abs(ctx.delta_wp_90s) >= 0.10:
                    wp_salience = min(1.0, 0.75 + abs(ctx.delta_wp_90s) * 1.5)
                elif t >= 240.0 and self._cooldown_remaining("win_prob", t, 180.0) <= 0.0:
                    wp_salience = 0.72
            wp_u = round(
                wp_salience * p_lull * self._freshness("win_prob", t, 180.0) * fatigue, 3
            )
            util_scores["win_prob"] = wp_u
            if (
                self.features.win_prob_card
                and wp_u >= self.UTILITY_THRESHOLD
                and self.slots.top_right_card is None
                and (t - self._slot_cleared_at["top_right_card"]) >= self.BREATHING_GAP_S
            ):
                self.slots.top_right_card = SlotPayload(
                    kind="win_prob",
                    priority=P_WIN_PROB,
                    reason=f"Win Prob & Macro Edge (U={wp_u:.2f})",
                    shown_at_s=t,
                    expires_at_s=t + 11.0,
                    data={
                        "wp_blue": round(frame.win_prob_blue, 3),
                        "wp_red": round(1.0 - frame.win_prob_blue, 3),
                        "delta_90s": round(ctx.delta_wp_90s, 3),
                        "delta_pp": round(ctx.delta_wp_90s * 100.0, 1),
                        "driver": frame.win_prob_driver or "Gold & Objective Tempo",
                    },
                )
                self._last_shown_at["win_prob"] = t
                if t <= 140.0:
                    self._draft_intro_shown = True
                self._recent_card_times.append(t)
                self._active_reason = f"P40 Win Prob Card (U={wp_u:.2f})"

            # 4d. P35 — Featured Player / Whisky Matchup Spotlight (Early-Mid Lull)
            matchup_salience = (
                0.85
                if (
                    self.features.player_matchup_card
                    and 160.0 <= t <= 420.0
                    and not self._matchup_shown
                    and ctx.matchup_card_data
                )
                else 0.0
            )
            matchup_u = round(matchup_salience * p_lull * fatigue, 3)
            util_scores["player_matchup"] = matchup_u
            if (
                self.features.player_matchup_card
                and matchup_u >= self.UTILITY_THRESHOLD
                and self.slots.top_right_card is None
                and (t - self._slot_cleared_at["top_right_card"]) >= self.BREATHING_GAP_S
            ):
                self.slots.top_right_card = SlotPayload(
                    kind="player_matchup",
                    priority=P_PLAYER_MATCHUP,
                    reason=f"Featured matchup spotlight ({ctx.featured_player})",
                    shown_at_s=t,
                    expires_at_s=t + 11.0,
                    data=ctx.matchup_card_data,
                )
                self._last_shown_at["player_matchup"] = t
                self._matchup_shown = True
                self._recent_card_times.append(t)
                self._active_reason = f"P35 Matchup Spotlight ({ctx.featured_player})"

        self._last_utility_scores = util_scores
        return (
            self.slots,
            p_lull,
            self._active_reason,
            self._current_cooldowns(t),
            util_scores,
        )

    def _step_micro_toast(self, t: float, in_teamfight: bool) -> None:
        if not self._toast_queue:
            return
        nxt = self._toast_queue[0]
        if in_teamfight and nxt.priority < P_MAJOR_TOAST:
            return
        if self._can_replace(self.slots.micro_toast, nxt.priority, t):
            toast = self._toast_queue.popleft()
            dur = (toast.expires_at_s - toast.shown_at_s) if toast.expires_at_s else 4.5
            toast.shown_at_s = t
            toast.expires_at_s = t + max(3.5, dur)
            self.slots.micro_toast = toast
            self._last_shown_at[toast.kind] = t

    def _expire_slots(self, t: float) -> None:
        if (
            self.slots.bottom_dock.expires_at_s is not None
            and t >= self.slots.bottom_dock.expires_at_s
            and not self.slots.bottom_dock.manual_override
        ):
            self.slots.bottom_dock = SlotPayload(
                kind="scoreboard",
                priority=P_SCOREBOARD,
                reason="Dwell complete -> scoreboard",
                shown_at_s=t,
            )
            self._slot_cleared_at["bottom_dock"] = t

        if (
            self.slots.top_right_card is not None
            and self.slots.top_right_card.expires_at_s is not None
            and t >= self.slots.top_right_card.expires_at_s
            and not self.slots.top_right_card.manual_override
        ):
            self.slots.top_right_card = None
            self._slot_cleared_at["top_right_card"] = t

        if (
            self.slots.micro_toast is not None
            and self.slots.micro_toast.expires_at_s is not None
            and t >= self.slots.micro_toast.expires_at_s
        ):
            self.slots.micro_toast = None
            self._slot_cleared_at["micro_toast"] = t

    @staticmethod
    def _next_major_objective(frame: TelemetryFrame) -> Tuple[float, str]:
        d_eta = float(frame.objectives.next_drake_eta_s)
        t_eta = float(frame.objectives.top_pit_eta_s)
        if d_eta <= t_eta:
            name = (
                "ELDER DRAGON"
                if frame.objectives.next_drake_type.lower() == "elder"
                else f"{frame.objectives.next_drake_type.upper()} DRAKE"
            )
            return d_eta, name
        return t_eta, frame.objectives.top_pit_type

    def _current_cooldowns(self, t: float) -> Dict[str, float]:
        specs = {
            "post_fight": 25.0,
            "objective_setup": 90.0,
            "gold_graph": 150.0,
            "lull_leaderboard": 120.0,
            "win_prob": 180.0,
            "item_spike": 18.0,
        }
        return {k: round(self._cooldown_remaining(k, t, cd), 1) for k, cd in specs.items()}
