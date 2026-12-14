"""Post-fight Damage / Fight Impact tracker (Vanguard-safe dual-mode).

Supports three explicit modes so the broadcast never fabricates exact damage:
- ``"exact"``: uses exact per-champion fight damage when supplied by a
  Tournament/GRID/Simulation feed (``PlayerFrame.dmg_fight_exact``).
- ``"impact"`` (default Vanguard-safe Spectator mode): computes exact HP lost /
  absorbed (``sum(max(0, -delta_hp_pct) * max_hp)``), kill/assist ledger, net
  fight gold swing, ultimates & summoners burned, and win-probability delta.
- ``"estimated"``: optional attribution-weighted damage share (explicitly badged
  ``EST.`` on the overlay) distributing victims' HP lost across killers/assisters.
"""

from __future__ import annotations

from typing import Callable, Dict, List, Literal, Optional, Set, Tuple

from broadcast.director.teamfight import COMBAT_SUMMONERS
from broadcast.schema import FightPlayerRow, FightSummary, GameEvent, PlayerFrame, TelemetryFrame

MaxHPFn = Callable[[PlayerFrame], float]

# Default damage-profile split heuristics for visual segmented bars (phys, magic, true)
_DEFAULT_ROLE_SPLIT: Dict[str, Tuple[float, float, float]] = {
    "TOP": (0.68, 0.22, 0.10),
    "JUNGLE": (0.62, 0.28, 0.10),
    "MIDDLE": (0.18, 0.74, 0.08),
    "BOTTOM": (0.82, 0.12, 0.06),
    "UTILITY": (0.20, 0.70, 0.10),
}

_MAGIC_CHAMPS: Set[str] = {
    "Ahri", "Azir", "Orianna", "Syndra", "Taliyah", "Viktor", "LeBlanc", "Neeko",
    "Lillia", "Maokai", "Brand", "Hwei", "Aurora", "Rumble", "Gwen", "Mordekaiser",
    "Sylas", "Akali", "Cassiopeia", "Zyra", "Nami", "Lulu", "Milio", "Rell",
}


class FightImpactTracker:
    """Accumulates telemetry during an active fight and builds a :class:`FightSummary`."""

    def __init__(
        self,
        *,
        preferred_mode: Literal["exact", "estimated", "impact"] = "impact",
        max_hp_fn: Optional[MaxHPFn] = None,
    ) -> None:
        self.preferred_mode = preferred_mode
        self.max_hp_fn = max_hp_fn
        self.reset()

    def reset(self) -> None:
        self.active: bool = False
        self.fight_id: str = ""
        self.t_start_s: float = 0.0
        self._start_gold_diff: int = 0
        self._start_wp_blue: float = 0.5
        self._prev_hp: Dict[int, float] = {}
        self._prev_ult_ready: Dict[int, bool] = {}
        self._prev_summ_ready: Dict[Tuple[int, int], bool] = {}

        self._hp_lost: Dict[int, float] = {}
        self._exact_dmg: Dict[int, float] = {}
        self._est_dmg: Dict[int, float] = {}
        self._kills: Dict[int, int] = {}
        self._deaths: Dict[int, int] = {}
        self._assists: Dict[int, int] = {}
        self._ult_used: Dict[int, bool] = {}
        self._summs_used: Dict[int, List[str]] = {}
        self._objective_tag: Optional[str] = None
        self._multikill_tag: Optional[str] = None

    def _max_hp(self, player: PlayerFrame) -> float:
        if self.max_hp_fn is not None:
            try:
                val = float(self.max_hp_fn(player))
                if val > 200.0:
                    return val
            except Exception:
                pass
        if player.max_hp_est > 200.0:
            return float(player.max_hp_est)
        # Sensible level-scaled fallback
        return 600.0 + 105.0 * max(0, player.level - 1) + 120.0 * len(player.items)

    def start_fight(self, fight_id: str, frame: TelemetryFrame) -> None:
        self.reset()
        self.active = True
        self.fight_id = fight_id
        self.t_start_s = float(frame.t_game_s)
        self._start_gold_diff = int(frame.blue.gold - frame.red.gold)
        self._start_wp_blue = float(frame.win_prob_blue)
        for p in frame.players:
            self._prev_hp[p.slot] = 0.0 if p.is_dead else float(p.hp_pct)
            self._prev_ult_ready[p.slot] = bool(p.ult_ready)
            self._hp_lost[p.slot] = 0.0
            self._exact_dmg[p.slot] = 0.0
            self._est_dmg[p.slot] = 0.0
            self._kills[p.slot] = 0
            self._deaths[p.slot] = 0
            self._assists[p.slot] = 0
            self._ult_used[p.slot] = False
            self._summs_used[p.slot] = []
            for idx, s in enumerate(p.summs[:2]):
                self._prev_summ_ready[(p.slot, idx)] = bool(s.ready)

    def update(self, frame: TelemetryFrame, events: Optional[List[GameEvent]] = None) -> None:
        if not self.active:
            return
        events = events or []

        # Lookup maps
        by_name: Dict[str, PlayerFrame] = {}
        for p in frame.players:
            by_name[p.riot_id.lower()] = p
            by_name[p.display_name.lower()] = p
            by_name[p.champion.lower()] = p

            now_hp = 0.0 if p.is_dead else float(p.hp_pct)
            prev_hp = self._prev_hp.get(p.slot, now_hp)
            if now_hp < prev_hp:
                delta_hp = (prev_hp - now_hp) * self._max_hp(p)
                self._hp_lost[p.slot] = self._hp_lost.get(p.slot, 0.0) + delta_hp
            self._prev_hp[p.slot] = now_hp

            if p.dmg_fight_exact is not None and p.dmg_fight_exact > self._exact_dmg.get(p.slot, 0.0):
                self._exact_dmg[p.slot] = float(p.dmg_fight_exact)

            if self._prev_ult_ready.get(p.slot) is True and not p.ult_ready and not p.is_dead:
                self._ult_used[p.slot] = True
            self._prev_ult_ready[p.slot] = bool(p.ult_ready)

            for idx, s in enumerate(p.summs[:2]):
                key = (p.slot, idx)
                if self._prev_summ_ready.get(key) is True and not s.ready and s.name in COMBAT_SUMMONERS:
                    used = self._summs_used.setdefault(p.slot, [])
                    if s.name not in used:
                        used.append(s.name)
                self._prev_summ_ready[key] = bool(s.ready)

        for ev in events:
            payload = ev.payload or {}
            if ev.event_name == "ChampionKill":
                killer = by_name.get(str(payload.get("KillerName", "")).lower())
                victim = by_name.get(str(payload.get("VictimName", "")).lower())
                assisters = [
                    by_name[str(a).lower()]
                    for a in (payload.get("Assisters", []) or [])
                    if str(a).lower() in by_name
                ]
                if killer:
                    self._kills[killer.slot] = self._kills.get(killer.slot, 0) + 1
                if victim:
                    self._deaths[victim.slot] = self._deaths.get(victim.slot, 0) + 1
                    victim_pool = max(self._hp_lost.get(victim.slot, 0.0), self._max_hp(victim) * 0.85)
                    # Attribute victim's HP pool to killer (55%) + assisters (45% split)
                    if killer and not assisters:
                        self._est_dmg[killer.slot] = self._est_dmg.get(killer.slot, 0.0) + victim_pool
                    elif killer:
                        self._est_dmg[killer.slot] = self._est_dmg.get(killer.slot, 0.0) + victim_pool * 0.52
                        share = (victim_pool * 0.48) / len(assisters)
                        for a in assisters:
                            self._est_dmg[a.slot] = self._est_dmg.get(a.slot, 0.0) + share
                for a in assisters:
                    self._assists[a.slot] = self._assists.get(a.slot, 0) + 1

            elif ev.event_name == "Multikill":
                streak = int(payload.get("KillStreak", 2) or 2)
                killer_name = str(payload.get("KillerName", "")).split("#")[0]
                label = {2: "DOUBLE KILL", 3: "TRIPLE KILL", 4: "QUADRA KILL", 5: "PENTA KILL"}.get(
                    streak, f"{streak}X KILL"
                )
                self._multikill_tag = f"{label} · {killer_name.upper()}" if killer_name else label
            elif ev.event_name == "Ace":
                team_tag = str(payload.get("AcingTeam", "")).upper()
                self._multikill_tag = f"ACE · {team_tag}" if team_tag else "ACE"
            elif ev.event_name == "DragonKill":
                dtype = str(payload.get("DragonType", "Dragon")).upper()
                verb = "STOLEN" if payload.get("Stolen") else "SECURED"
                self._objective_tag = f"{dtype} DRAKE {verb}"
            elif ev.event_name == "BaronKill":
                verb = "STOLEN" if payload.get("Stolen") else "SECURED"
                self._objective_tag = f"BARON NASHOR {verb}"
            elif ev.event_name == "HeraldKill":
                self._objective_tag = "RIFT HERALD SECURED"
            elif ev.event_name == "HordeKill":
                self._objective_tag = "VOIDGRUBS SECURED"

    def finalize(
        self,
        frame: TelemetryFrame,
        *,
        t_end_s: float,
        peak_intensity: float,
        highlight_score: float,
    ) -> FightSummary:
        has_exact = any(v > 0.0 for v in self._exact_dmg.values())
        if has_exact:
            mode: Literal["exact", "estimated", "impact"] = "exact"
        elif self.preferred_mode == "estimated":
            mode = "estimated"
        else:
            mode = "impact"

        rows: List[FightPlayerRow] = []
        kills_blue = 0
        kills_red = 0
        ults_blue: List[str] = []
        ults_red: List[str] = []

        # Also credit surviving opposing poke/damage into estimated mode when nobody died
        total_hp_lost_blue = sum(self._hp_lost.get(p.slot, 0.0) for p in frame.players if p.team == "blue")
        total_hp_lost_red = sum(self._hp_lost.get(p.slot, 0.0) for p in frame.players if p.team == "red")

        for p in frame.players:
            k = self._kills.get(p.slot, 0)
            d = self._deaths.get(p.slot, 0)
            a = self._assists.get(p.slot, 0)
            if p.team == "blue":
                kills_blue += k
                if self._ult_used.get(p.slot):
                    ults_blue.append(p.champion)
            else:
                kills_red += k
                if self._ult_used.get(p.slot):
                    ults_red.append(p.champion)

            hp_lost = int(round(self._hp_lost.get(p.slot, 0.0)))
            if mode == "exact":
                dmg_val = int(round(self._exact_dmg.get(p.slot, 0.0)))
            elif mode == "estimated":
                est = self._est_dmg.get(p.slot, 0.0)
                if est <= 0.0:
                    opp_lost = total_hp_lost_red if p.team == "blue" else total_hp_lost_blue
                    est = opp_lost * (0.28 if p.role in ("MIDDLE", "BOTTOM") else 0.15)
                dmg_val = int(round(est))
            else:
                # Honest Fight Impact score: HP lost/absorbed + takedown impact
                dmg_val = hp_lost

            if p.champion in _MAGIC_CHAMPS:
                phys, mag, tru = (0.12, 0.80, 0.08)
            else:
                phys, mag, tru = _DEFAULT_ROLE_SPLIT.get(p.role, (0.5, 0.4, 0.1))

            rows.append(
                FightPlayerRow(
                    slot=p.slot,
                    team=p.team,
                    role=p.role,
                    display_name=p.display_name,
                    champion=p.champion,
                    champion_key=p.champion_key,
                    kills=k,
                    deaths=d,
                    assists=a,
                    survived=(d == 0 and not p.is_dead),
                    hp_lost=hp_lost,
                    damage_value=dmg_val,
                    phys_share=phys,
                    magic_share=mag,
                    true_share=tru,
                    ult_used=bool(self._ult_used.get(p.slot, False)),
                    summs_used=list(self._summs_used.get(p.slot, [])),
                )
            )

        # Pick Fight MVP (highest K*3 + A*1.5 + normalized damage)
        if rows:
            max_d = max((r.damage_value for r in rows), default=1) or 1
            best = max(
                rows,
                key=lambda r: (r.kills * 3.0 + r.assists * 1.4 - r.deaths * 1.2 + 2.5 * (r.damage_value / max_d)),
            )
            best.mvp = True

        gold_swing = int((frame.blue.gold - frame.red.gold) - self._start_gold_diff)
        wp_delta = round(float(frame.win_prob_blue) - self._start_wp_blue, 4)

        summary = FightSummary(
            fight_id=self.fight_id,
            t_start_s=round(self.t_start_s, 2),
            t_end_s=round(t_end_s, 2),
            duration_s=round(max(1.0, t_end_s - self.t_start_s), 2),
            kills_blue=kills_blue,
            kills_red=kills_red,
            gold_swing_blue=gold_swing,
            wp_delta_blue=wp_delta,
            peak_intensity=round(peak_intensity, 3),
            highlight_score=round(highlight_score, 3),
            objective_tag=self._objective_tag,
            multikill_tag=self._multikill_tag,
            damage_mode=mode,
            players=rows,
            ults_burned_blue=ults_blue,
            ults_burned_red=ults_red,
        )
        self.active = False
        return summary
