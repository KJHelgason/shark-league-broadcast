"""Thin read-only facade wrapping Demon_Drafter models and domain data for live broadcast.

Strictly read-only: NEVER writes to Demon_Drafter data/, research/, pricing/, or bot/.
Every model import is wrapped in graceful try/except fallbacks so unit tests and offline
demos continue working even if an optional pickle or external DRAFTER asset is missing.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# Ensure worktree root is importable for pricing/*, demon/*, research/*
WORKTREE_ROOT = Path(__file__).resolve().parents[2]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

ROLES: Tuple[str, ...] = ("top", "jungle", "mid", "bot", "support")
ROLE_NORM = {
    "top": "top",
    "jungle": "jungle",
    "jng": "jungle",
    "jg": "jungle",
    "mid": "mid",
    "middle": "mid",
    "bot": "bot",
    "bottom": "bot",
    "adc": "bot",
    "support": "support",
    "sup": "support",
    "utility": "support",
}
CHAMP_ID_ALIASES = {
    "wukong": "MonkeyKing",
    "monkeyking": "MonkeyKing",
    "nunuwillump": "Nunu",
    "nunu": "Nunu",
    "renataglasc": "Renata",
    "renata": "Renata",
    "ksante": "KSante",
    "kaisa": "Kaisa",
    "khazix": "Khazix",
    "chogath": "Chogath",
    "velkoz": "Velkoz",
    "reksai": "RekSai",
    "kogmaw": "KogMaw",
    "belveth": "Belveth",
    "leblanc": "Leblanc",
    "jarvaniv": "JarvanIV",
    "leesin": "LeeSin",
    "masteryi": "MasterYi",
    "missfortune": "MissFortune",
    "tahmkench": "TahmKench",
    "twistedfate": "TwistedFate",
    "xinzhao": "XinZhao",
    "drmundo": "DrMundo",
    "aurelionsol": "AurelionSol",
}

# 2026 Patch 26.22 objective spawn/respawn constants (S074/S075: NO Atakhan!)
OBJECTIVE_TIMERS_2026: Dict[str, Dict[str, Any]] = {
    "dragon": {"first_spawn_s": 300.0, "respawn_s": 300.0, "pit": (9866.0, 4414.0)},
    "elder": {"first_spawn_s": None, "respawn_s": 360.0, "pit": (9866.0, 4414.0)},
    "grubs": {"first_spawn_s": 480.0, "despawn_s": 885.0, "pit": (5007.0, 10471.0)},
    "herald": {"first_spawn_s": 900.0, "despawn_s": 1185.0, "pit": (5007.0, 10471.0)},
    "baron": {"first_spawn_s": 1200.0, "respawn_s": 360.0, "buff_s": 180.0, "pit": (5007.0, 10471.0)},
}


def _norm_key(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def norm_role(role: Optional[str]) -> str:
    return ROLE_NORM.get(str(role or "").strip().lower(), "mid")


class BroadcastModels:
    """Unified read-only adapter over Demon_Drafter's statistical & domain stack."""

    def __init__(
        self,
        ddragon_version: str = "16.22.1",
        resources_patch: str = "16.20",
        coachless_patch: str = "16.22",
        worktree_root: Optional[Path] = None,
    ) -> None:
        self.root = Path(worktree_root) if worktree_root else WORKTREE_ROOT
        self.ddragon_version = ddragon_version
        self.resources_patch = resources_patch
        self.coachless_patch = coachless_patch

        self.assets_dir = self.root / "data" / "vision_assets" / ddragon_version
        self._wp_tracker: Any = None
        self._xelo_logit: Optional[float] = None
        self._pre_game_wp_blue: float = 0.5
        self._prev_wp: Optional[float] = None
        self._prev_wp_clock: Optional[float] = None

        self._champ_id_map: Dict[str, str] = {}
        self._champ_stats_by_id: Dict[str, Dict[str, float]] = {}
        self._champ_partype_by_id: Dict[str, str] = {}
        self._item_name_by_id: Dict[int, str] = {}
        self._item_id_by_norm: Dict[str, int] = {}
        self._item_price_by_id: Dict[int, int] = {}
        self._item_stats_by_id: Dict[int, Dict[str, float]] = {}
        self._item_ah_by_id: Dict[int, float] = {}
        self._item_spikes: Dict[str, List[str]] = {}
        self._champion_curves: Dict[str, Any] = {}
        self._spell_icon_map: Dict[str, str] = {}
        self._champ_asym_table: Optional[Dict[str, Any]] = None
        self._splash_dir: Optional[Path] = None
        self._teams_assets_dir: Path = self.root / "broadcast" / "assets" / "teams"
        self._status: Dict[str, str] = {}

        self._load_static_tables()
        self._load_champ_asym_table()
        self._init_wp_tracker()

    # ------------------------------------------------------------------ init / status
    def _load_static_tables(self) -> None:
        # 1. Data Dragon champion / item / summoner tables from local vision_assets or on-demand ddragon_cache
        cache_ver_dir = self.root / "data" / "ddragon_cache" / self.ddragon_version
        if not (self.assets_dir / "item.json").exists() and not (cache_ver_dir / "item.json").exists():
            try:
                from broadcast.server.ddragon_cache import ensure_ddragon_metadata
                ensure_ddragon_metadata(self.root / "data" / "ddragon_cache", self.ddragon_version)
            except Exception:
                pass
        champ_json = self.assets_dir / "champion.json"
        if not champ_json.exists() and (cache_ver_dir / "champion.json").exists():
            champ_json = cache_ver_dir / "champion.json"
        if champ_json.exists():
            try:
                data = json.loads(champ_json.read_text(encoding="utf-8")).get("data", {})
                for cid, entry in data.items():
                    self._champ_id_map[_norm_key(cid)] = cid
                    self._champ_id_map[_norm_key(entry.get("name", cid))] = cid
                    raw_cstats = entry.get("stats")
                    if isinstance(raw_cstats, dict):
                        self._champ_stats_by_id[cid] = {
                            str(k): float(v)
                            for k, v in raw_cstats.items()
                            if isinstance(v, (int, float))
                        }
                    self._champ_partype_by_id[cid] = str(entry.get("partype") or "")
                self._status["ddragon_champions"] = f"ok ({len(data)})"
            except Exception as exc:
                self._status["ddragon_champions"] = f"error: {exc}"
        else:
            self._status["ddragon_champions"] = "missing"

        item_json = self.assets_dir / "item.json"
        if not item_json.exists() and (cache_ver_dir / "item.json").exists():
            item_json = cache_ver_dir / "item.json"
        if not item_json.exists():
            alt = self.root / "data" / "ddragon" / f"item_{self.ddragon_version}.json"
            if alt.exists():
                item_json = alt
        if item_json.exists():
            try:
                data = json.loads(item_json.read_text(encoding="utf-8")).get("data", {})
                for iid_str, entry in data.items():
                    iid = int(iid_str)
                    nm = str(entry.get("name") or "")
                    self._item_name_by_id[iid] = nm
                    self._item_id_by_norm[_norm_key(nm)] = iid
                    gold = (entry.get("gold") or {}).get("total", 0)
                    self._item_price_by_id[iid] = int(gold or 0)
                    raw_istats = entry.get("stats")
                    if isinstance(raw_istats, dict):
                        self._item_stats_by_id[iid] = {
                            str(k): float(v)
                            for k, v in raw_istats.items()
                            if isinstance(v, (int, float))
                        }
                    else:
                        self._item_stats_by_id[iid] = {}
                    # Parse Ability Haste from Data Dragon <stats> block when absent from stats dict
                    ah_val = float(
                        self._item_stats_by_id[iid].get("AbilityHasteMod", 0.0)
                        or self._item_stats_by_id[iid].get("FlatAbilityHasteMod", 0.0)
                    )
                    if ah_val == 0.0:
                        desc = str(entry.get("description") or "")
                        if "Ability Haste" in desc:
                            stats_m = re.search(
                                r"<stats>(.*?)</stats>", desc, flags=re.IGNORECASE | re.DOTALL
                            )
                            stats_txt = stats_m.group(1) if stats_m else desc
                            for m in re.finditer(
                                r"<attention>\s*([+-]?\d+(?:\.\d+)?)\s*</attention>\s*Ability\s+Haste\b",
                                stats_txt,
                                flags=re.IGNORECASE,
                            ):
                                ah_val += float(m.group(1))
                    self._item_ah_by_id[iid] = ah_val
                self._status["ddragon_items"] = f"ok ({len(data)})"
            except Exception as exc:
                self._status["ddragon_items"] = f"error: {exc}"
        else:
            self._status["ddragon_items"] = "missing"

        summ_json = self.assets_dir / "summoner.json"
        if not summ_json.exists() and (cache_ver_dir / "summoner.json").exists():
            summ_json = cache_ver_dir / "summoner.json"
        if summ_json.exists():
            try:
                data = json.loads(summ_json.read_text(encoding="utf-8")).get("data", {})
                # Two-pass load: register canonical Summoner's Rift spell IDs first so
                # retro/mode variants (e.g. SummonerBarrier_Jade, SummonerBoost_Jade)
                # NEVER overwrite modern Barrier/Cleanse/Flash/Teleport display names!
                for sid, entry in data.items():
                    self._spell_icon_map[_norm_key(sid)] = sid
                    if "_" not in sid:
                        self._spell_icon_map[_norm_key(entry.get("name", sid))] = sid
                for sid, entry in data.items():
                    nk_name = _norm_key(entry.get("name", sid))
                    if nk_name not in self._spell_icon_map:
                        self._spell_icon_map[nk_name] = sid
                self._status["ddragon_spells"] = f"ok ({len(data)})"
            except Exception as exc:
                self._status["ddragon_spells"] = f"error: {exc}"

        # 2. Item powerspikes table (broadcast/data/item_spikes.json or legacy demon/item_spikes.json)
        for spikes_path in (
            self.root / "broadcast" / "data" / "item_spikes.json",
            self.root / "demon" / "item_spikes.json",
        ):
            if spikes_path.exists():
                try:
                    raw = json.loads(spikes_path.read_text(encoding="utf-8"))
                    self._item_spikes = {
                        k: list(v) for k, v in raw.items() if not k.startswith("_") and isinstance(v, list)
                    }
                    self._status["item_spikes"] = f"ok ({len(self._item_spikes)} champs)"
                    break
                except Exception as exc:
                    self._status["item_spikes"] = f"error: {exc}"

        # 3. Fitted champion power curves (data/demon_knowledge/champion_curves.json)
        curves_path = self.root / "data" / "demon_knowledge" / "champion_curves.json"
        if curves_path.exists():
            try:
                self._champion_curves = json.loads(curves_path.read_text(encoding="utf-8"))
                self._status["champion_curves"] = "ok"
            except Exception as exc:
                self._status["champion_curves"] = f"error: {exc}"

        # 4. Local high-res champion splash art (drafter/assets, data/ddragon_cache/splash, or vision_assets)
        for cand in (
            self.root / "data" / "ddragon_cache" / "splash",
            self.root.parent / "drafter" / "assets" / "ddragon" / "splash",
            self.root / "data" / "ddragon" / "splash",
            self.assets_dir / "splash",
        ):
            if cand.is_dir():
                self._splash_dir = cand
                self._status["splash_art"] = f"ok ({cand})"
                break
        if self._splash_dir is None:
            self._status["splash_art"] = "ddragon_ondemand"

    def _load_champ_asym_table(self) -> None:
        """Load the upgraded Champion-Asymmetric Gold/XP Live-WP curvature table."""
        candidates = (
            self.root / "broadcast" / "data" / "champ_asymmetric_gold_xp.json",
            self.root.parent / "Drafting_Demon" / "packages" / "sports" / "lol" / "data" / "models" / "champ_asymmetric_gold_xp.json",
            self.root / "data" / "models" / "champ_asymmetric_gold_xp.json",
        )
        for cand in candidates:
            if cand.is_file():
                try:
                    self._champ_asym_table = json.loads(cand.read_text(encoding="utf-8-sig"))
                    n_ch = len(self._champ_asym_table.get("champions") or {})
                    self._status["champ_asym_wp"] = f"ok ({n_ch} champs)"
                    return
                except Exception as exc:
                    self._status["champ_asym_wp"] = f"error: {exc}"
                    return
        self._status["champ_asym_wp"] = "not_found"

    def _champ_asym_logit_shift(
        self,
        blue_champs: Sequence[str],
        red_champs: Sequence[str],
        gold_diff: float,
        xp_diff: float,
        clock_s: float,
    ) -> float:
        """Side-antisymmetric champion gold/XP curvature logit shift from Drafting_Demon."""
        tbl = self._champ_asym_table
        if not tbl or not blue_champs or not red_champs:
            return 0.0
        t = float(clock_s)
        if t <= 120.0:
            return 0.0
        ramp = 1.0 if t >= 480.0 else (t - 120.0) / 360.0
        champs_map = tbl.get("champions") or {}
        wf = tbl.get("stack_weights_full") or {}
        w_sym = float(wf.get("sym", 0.0))
        w_ag = float(wf.get("asym_gold", 0.0))
        w_ax = float(wf.get("asym_xp", 0.0))
        cap = float(tbl.get("max_abs_logit_shift", 0.85))
        aliases = {"monkeyking": "wukong", "renataglasc": "renata"}

        def _get(c: str) -> Dict[str, Any]:
            k = _norm_key(c)
            k = aliases.get(k, k)
            return champs_map.get(k, {})

        b_rows = [_get(c) for c in blue_champs]
        r_rows = [_get(c) for c in red_champs]
        gk = float(gold_diff) / 1000.0
        ld = float(xp_diff)
        gp, gn = max(0.0, gk), max(0.0, -gk)
        lp, ln = max(0.0, ld), max(0.0, -ld)

        b_ag = sum(float(r.get("ahead_gold_slope", 0.0)) for r in b_rows)
        b_bg = sum(float(r.get("behind_gold_resilience_slope", 0.0)) for r in b_rows)
        r_ag = sum(float(r.get("ahead_gold_slope", 0.0)) for r in r_rows)
        r_bg = sum(float(r.get("behind_gold_resilience_slope", 0.0)) for r in r_rows)
        b_ax = sum(float(r.get("ahead_xp_slope", 0.0)) for r in b_rows)
        b_bx = sum(float(r.get("behind_xp_resilience_slope", 0.0)) for r in b_rows)
        r_ax = sum(float(r.get("ahead_xp_slope", 0.0)) for r in r_rows)
        r_bx = sum(float(r.get("behind_xp_resilience_slope", 0.0)) for r in r_rows)

        asym_g = gp * (b_ag - r_bg) + gn * (b_bg - r_ag)
        asym_x = lp * (b_ax - r_bx) + ln * (b_bx - r_ax)
        sym_d = sum(float(r.get("sym_eb_resid", 0.0)) for r in b_rows) - sum(
            float(r.get("sym_eb_resid", 0.0)) for r in r_rows
        )
        raw = ramp * (w_sym * sym_d + w_ag * asym_g + w_ax * asym_x)
        return float(max(-cap, min(cap, raw)))

    def resolve_splash_path(self, champ_name_or_key: str) -> Optional[Path]:
        """Resolve a local high-res champion splash art file (.jpg/.png)."""
        if not self._splash_dir or not champ_name_or_key:
            return None
        cid = self.canonical_champion_id(champ_name_or_key)
        for stem in (cid, champ_name_or_key):
            for ext in (".jpg", ".png", ".webp"):
                cand = self._splash_dir / f"{stem}{ext}"
                if cand.is_file():
                    return cand
        low = _norm_key(cid or champ_name_or_key)
        for p in self._splash_dir.iterdir():
            if p.is_file() and _norm_key(p.stem) == low:
                return p
        return None

    def resolve_team_asset(self, filename: str) -> Optional[Path]:
        """Safely resolve a local team or league logo inside broadcast/assets/teams/."""
        if not filename or ".." in filename or "/" in filename or "\\" in filename:
            return None
        base = self._teams_assets_dir.resolve()
        cand = (base / filename).resolve()
        if cand.parent == base and cand.is_file():
            return cand
        return None

    def _init_wp_tracker(self, xelo_logit: Optional[float] = None) -> None:
        self._xelo_logit = xelo_logit
        try:
            from pricing.wp_v2_live import LiveV2

            self._wp_tracker = LiveV2(xelo=xelo_logit, full=True)
            self._status["wp_v2_live"] = "ok (win_model_v2.1.1)"
        except Exception as exc:
            self._wp_tracker = None
            self._status["wp_v2_live"] = f"fallback: {exc}"

    def reset_game(self, xelo_logit: Optional[float] = None, pre_game_wp_blue: float = 0.5) -> None:
        """Reset stateful per-game trackers (LiveV2 WP tracker)."""
        self._pre_game_wp_blue = max(0.05, min(0.95, float(pre_game_wp_blue)))
        self._prev_wp = self._pre_game_wp_blue
        self._prev_wp_clock = 0.0
        self._init_wp_tracker(xelo_logit=xelo_logit)

    def health(self) -> Dict[str, Any]:
        """Return adapter readiness summary for /api/health."""
        return {
            "ddragon_version": self.ddragon_version,
            "assets_available": self.assets_dir.exists(),
            "modules": dict(self._status),
        }

    # ------------------------------------------------------------------ name & asset helpers
    def canonical_champion_id(self, name: Optional[str]) -> str:
        """Normalize display name ('Kai'Sa', 'Wukong', 'Lee Sin') to Data Dragon ID ('Kaisa', 'MonkeyKing', 'LeeSin')."""
        if not name:
            return ""
        nk = _norm_key(name)
        if nk in CHAMP_ID_ALIASES:
            return CHAMP_ID_ALIASES[nk]
        if nk in self._champ_id_map:
            return self._champ_id_map[nk]
        # Strip spaces/punctuation fallback
        return re.sub(r"[^A-Za-z0-9]", "", str(name))

    def champion_icon_url(self, champion: str) -> str:
        cid = self.canonical_champion_id(champion)
        if cid and (self.assets_dir / "champion" / f"{cid}.png").exists():
            return f"/assets/{self.ddragon_version}/champion/{cid}.png"
        return f"/assets/{self.ddragon_version}/champion/{cid}.png" if cid else ""

    def ult_icon_url(self, champion: str) -> str:
        cid = self.canonical_champion_id(champion)
        if cid and (self.assets_dir / "ult" / f"{cid}.png").exists():
            return f"/assets/{self.ddragon_version}/ult/{cid}.png"
        return ""

    def item_icon_url(self, item_id: int) -> str:
        if item_id and (self.assets_dir / "item" / f"{int(item_id)}.png").exists():
            return f"/assets/{self.ddragon_version}/item/{int(item_id)}.png"
        return f"/assets/{self.ddragon_version}/item/{int(item_id)}.png" if item_id else ""

    def spell_icon_url(self, spell_name: str) -> str:
        nk = _norm_key(spell_name)
        sid = self._spell_icon_map.get(nk)
        if not sid:
            if "flash" in nk:
                sid = "SummonerFlash"
            elif "teleport" in nk or nk == "tp":
                sid = "SummonerTeleport"
            elif "smite" in nk:
                sid = "SummonerSmite"
            elif "ignite" in nk or "dot" in nk:
                sid = "SummonerDot"
            elif "exhaust" in nk:
                sid = "SummonerExhaust"
            elif "heal" in nk:
                sid = "SummonerHeal"
            elif "barrier" in nk:
                sid = "SummonerBarrier"
            elif "ghost" in nk or "haste" in nk:
                sid = "SummonerHaste"
            elif "cleanse" in nk or "boost" in nk:
                sid = "SummonerBoost"
        if sid and (
            (self.assets_dir / "spell" / f"{sid}.png").exists()
            or (self.root / "data" / "ddragon_cache" / self.ddragon_version / "spell" / f"{sid}.png").exists()
        ):
            return f"/assets/{self.ddragon_version}/spell/{sid}.png"
        return ""

    def item_name(self, item_id: int) -> str:
        return self._item_name_by_id.get(int(item_id), f"Item {item_id}")

    def item_price(self, item_id: int) -> int:
        return self._item_price_by_id.get(int(item_id), 0)

    def resolve_local_asset(self, subpath: str) -> Optional[Path]:
        """Safely resolve a relative path under data/vision_assets or data/ddragon_cache."""
        clean = Path(subpath.lstrip("/\\"))
        if ".." in clean.parts:
            return None
        for base_dir in (
            self.assets_dir,
            self.root / "data" / "ddragon_cache" / self.ddragon_version,
        ):
            candidate = (base_dir / clean).resolve()
            try:
                candidate.relative_to(base_dir.resolve())
            except ValueError:
                continue
            if candidate.is_file():
                return candidate
        return None

    # ------------------------------------------------------------------ 1. XElo & Series Shape
    def pregame_xelo(
        self,
        blue_team: str,
        red_team: str,
        *,
        bo: int = 3,
        lineup_blue: Optional[Sequence[str]] = None,
        lineup_red: Optional[Sequence[str]] = None,
        league: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Compute pre-draft win odds and Elo gap using Demon_Drafter's XElo service."""
        try:
            from research.elo_xleague import service as XS

            res = XS.p_game(
                blue_team,
                red_team,
                bo=int(bo),
                lineup_a=list(lineup_blue) if lineup_blue else None,
                lineup_b=list(lineup_red) if lineup_red else None,
                league=league,
                allow_refresh=False,
            )
            p_blue = float(res.get("p_game_blue", res.get("p_game", 0.5)))
            p_blue_clamped = max(0.02, min(0.98, p_blue))
            xelo_logit = math.log(p_blue_clamped / (1.0 - p_blue_clamped))
            self._status["xelo"] = "ok"
            return {
                "source": "xelo",
                "model": res.get("model", "XElo"),
                "data_end": res.get("data_end"),
                "p_game": float(res.get("p_game", 0.5)),
                "p_game_blue": p_blue,
                "p_game_red": float(res.get("p_game_red", 1.0 - p_blue)),
                "p_series": float(res.get("p_series", 0.5)),
                "p_game_80": res.get("p_game_80"),
                "elo_gap": int(res.get("elo_gap", 0)),
                "xelo_logit": round(xelo_logit, 4),
                "blue": res.get("a"),
                "red": res.get("b"),
                "notes": res.get("notes", []),
            }
        except Exception as exc:
            self._status["xelo"] = f"fallback: {exc}"
            return {
                "source": "fallback",
                "model": "even_prior",
                "p_game": 0.5,
                "p_game_blue": 0.52,
                "p_game_red": 0.48,
                "p_series": 0.5,
                "elo_gap": 0,
                "xelo_logit": 0.0,
                "notes": [f"Pre-match rating unavailable: {exc}"],
            }

    def series_probabilities(
        self,
        p_series_blue: float,
        best_of: int = 3,
        blue_wins: int = 0,
        red_wins: int = 0,
    ) -> Dict[str, Any]:
        """Bo3/Bo5 score distribution & next-game win prob via pricing/series_shape.py."""
        need = max(1, (int(best_of) + 1) // 2)
        p_clamped = max(0.02, min(0.98, float(p_series_blue)))
        try:
            from pricing.series_shape import Shape

            sh = Shape.load(need=need)
            dist = sh.dist(p_clamped, need, a=int(blue_wins), b=int(red_wins))
            next_p = sh.p_game(p_clamped, need, a=int(blue_wins), b=int(red_wins))
            self._status["series_shape"] = "ok"
            return {
                "source": "series_shape",
                "next_game_p_blue": round(float(next_p), 4),
                "score_dist": {f"{a}-{b}": round(float(pr), 4) for (a, b), pr in sorted(dist.items())},
            }
        except Exception as exc:
            self._status["series_shape"] = f"fallback: {exc}"
            # Exact binomial BoN score distribution from current (blue_wins, red_wins)
            dist: Dict[Tuple[int, int], float] = {}
            def _walk(a: int, b: int, prob: float) -> None:
                if a >= need or b >= need:
                    dist[(a, b)] = dist.get((a, b), 0.0) + prob
                    return
                _walk(a + 1, b, prob * p_clamped)
                _walk(a, b + 1, prob * (1.0 - p_clamped))
            _walk(int(blue_wins), int(red_wins), 1.0)
            return {
                "source": "fallback",
                "next_game_p_blue": round(p_clamped, 4),
                "score_dist": {f"{a}-{b}": round(float(pr), 4) for (a, b), pr in sorted(dist.items())},
            }

    # ------------------------------------------------------------------ 2. Live Win Probability (LiveV2)
    def update_live_wp(
        self,
        clock_s: float,
        blue_team: Dict[str, Any],
        red_team: Dict[str, Any],
        players: Optional[Dict[str, List[List[Any]]]] = None,
        anchor: Optional[float] = None,
        blue_champs: Optional[Sequence[str]] = None,
        red_champs: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Update LiveV2 win probability with the latest frame and return WP + driver note.

        blue_team / red_team keys: gold, kills, towers, inhib, barons, dragons (list[str]).
        players (optional, for full 32-input form):
            {'blue': [[level, K, D, A, gold, cs, hp, max_hp], ...5 in role order], 'red': [...]}
        """
        b_counts = {
            "gold": float(blue_team.get("gold", 0.0)),
            "kills": int(blue_team.get("kills", 0)),
            "towers": int(blue_team.get("towers", 0)),
            "inhib": int(blue_team.get("inhib", blue_team.get("inhibitors", 0))),
            "barons": int(blue_team.get("barons", 0)),
            "dragons": list(blue_team.get("dragons") or []),
        }
        r_counts = {
            "gold": float(red_team.get("gold", 0.0)),
            "kills": int(red_team.get("kills", 0)),
            "towers": int(red_team.get("towers", 0)),
            "inhib": int(red_team.get("inhib", red_team.get("inhibitors", 0))),
            "barons": int(red_team.get("barons", 0)),
            "dragons": list(red_team.get("dragons") or []),
        }

        wp_blue: float
        form = "fallback"
        version = "fallback"
        if self._wp_tracker is not None:
            try:
                self._wp_tracker.add(float(clock_s), b_counts, r_counts, players=players)
                if anchor is not None:
                    p_val, meta = self._wp_tracker.anchored(anchor)
                else:
                    meta = self._wp_tracker.value()
                    p_val = meta["p"] if meta else self._pre_game_wp_blue
                wp_blue = float(p_val)
                form = (meta or {}).get("form", "team_only")
                version = (meta or {}).get("version", "win_model_v2.1.1")
            except Exception:
                wp_blue = self._heuristic_wp(clock_s, b_counts, r_counts)
        else:
            wp_blue = self._heuristic_wp(clock_s, b_counts, r_counts)

        # Apply Dec 9 Champion-Asymmetric Gold/XP Live-WP logit shift when champions are provided
        asym_shift = 0.0
        if blue_champs and red_champs and self._champ_asym_table is not None:
            xp_diff = 0.0
            if players and players.get("blue") and players.get("red"):
                xp_diff = sum(float(r[0]) for r in players["blue"] if r) - sum(
                    float(r[0]) for r in players["red"] if r
                )
            asym_shift = self._champ_asym_logit_shift(
                blue_champs,
                red_champs,
                b_counts["gold"] - r_counts["gold"],
                xp_diff,
                clock_s,
            )
            if abs(asym_shift) > 1e-6:
                p_c = max(0.01, min(0.99, wp_blue))
                z_base = math.log(p_c / (1.0 - p_c))
                wp_blue = 1.0 / (1.0 + math.exp(-max(-8.0, min(8.0, z_base + asym_shift))))
                if "asym" not in version:
                    version = f"{version}+champ_asym"

        delta_wp = 0.0 if self._prev_wp is None else (wp_blue - self._prev_wp)
        self._prev_wp = wp_blue
        self._prev_wp_clock = float(clock_s)

        driver = self._wp_driver_label(b_counts, r_counts, clock_s)
        return {
            "wp_blue": round(max(0.01, min(0.99, wp_blue)), 4),
            "wp_red": round(max(0.01, min(0.99, 1.0 - wp_blue)), 4),
            "delta_wp": round(delta_wp, 4),
            "form": form,
            "version": version,
            "driver": driver,
        }

    def _heuristic_wp(self, clock_s: float, b: Dict[str, Any], r: Dict[str, Any]) -> float:
        gd_k = (b["gold"] - r["gold"]) / 1000.0
        drg = len(b["dragons"]) - len(r["dragons"])
        tow = b["towers"] - r["towers"]
        inh = b["inhib"] - r["inhib"]
        bar = b["barons"] - r["barons"]
        scale = 0.35 + 0.15 * min(clock_s / 1800.0, 1.5)
        z = (self._xelo_logit or 0.0) + scale * gd_k + 0.25 * drg + 0.18 * tow + 0.6 * inh + 0.55 * bar
        return 1.0 / (1.0 + math.exp(-max(-8.0, min(8.0, z))))

    @staticmethod
    def _wp_driver_label(b: Dict[str, Any], r: Dict[str, Any], clock_s: float) -> str:
        gd = b["gold"] - r["gold"]
        b_drg = len([d for d in b["dragons"] if str(d).lower() != "elder"])
        r_drg = len([d for d in r["dragons"] if str(d).lower() != "elder"])
        if b["barons"] > r["barons"] and clock_s >= 1200:
            return "Blue Baron Control"
        if r["barons"] > b["barons"] and clock_s >= 1200:
            return "Red Baron Control"
        if b_drg == 3 and r_drg < 3:
            return "Blue Soul Point"
        if r_drg == 3 and b_drg < 3:
            return "Red Soul Point"
        if b_drg >= 4:
            return "Blue Dragon Soul"
        if r_drg >= 4:
            return "Red Dragon Soul"
        if abs(gd) >= 2500:
            leader = "Blue" if gd > 0 else "Red"
            return f"{leader} +{abs(gd) / 1000.0:.1f}k Gold Lead"
        tow_d = b["towers"] - r["towers"]
        if abs(tow_d) >= 2:
            leader = "Blue" if tow_d > 0 else "Red"
            return f"{leader} +{abs(tow_d)} Tower Edge"
        return "Even Game State"

    # ------------------------------------------------------------------ 3. Coachless WPA & Item Spikes
    def item_spike_info(
        self,
        champion: str,
        role: str,
        item_id: int,
    ) -> Optional[Dict[str, Any]]:
        """Check whether completing `item_id` is a broadcast-worthy spike + Coachless WPA."""
        cid = self.canonical_champion_id(champion)
        r = norm_role(role)
        iname = self.item_name(item_id)
        price = self.item_price(item_id)

        # Check Demon_Drafter curated spikes list (demon/item_spikes.json)
        curated_names = self._item_spikes.get(cid) or self._item_spikes.get(champion) or []
        is_curated = any(_norm_key(n) == _norm_key(iname) for n in curated_names)

        wpa: Optional[float] = None
        pick_rate: Optional[float] = None
        buys: Optional[int] = None
        try:
            from pricing import coachless_wpa as CW

            table = CW.for_patch(self.coachless_patch)
            wpa = CW.item_wpa(cid, r, int(item_id), table=table)
            raw = CW.row("item", cid, r, int(item_id), table=table)
            if raw is not None and len(raw) >= 3:
                buys = int(raw[2])
            self._status["coachless_wpa"] = f"ok ({(table or {}).get('_used', {}).get('patch', self.coachless_patch)})"
        except Exception as exc:
            self._status["coachless_wpa"] = f"fallback: {exc}"

        # Broadcast-worthy if curated powerspike OR full legendary (>= 2500g)
        if not is_curated and price < 2500:
            return None
        return {
            "champion": cid or champion,
            "role": r,
            "item_id": int(item_id),
            "item_name": iname,
            "price": price,
            "is_key_spike": is_curated,
            "wpa_pp": round(float(wpa), 2) if wpa is not None else None,
            "buys": buys,
            "pick_rate": pick_rate,
            "icon_url": self.item_icon_url(int(item_id)),
        }

    def keystone_matchup_edge(
        self,
        champion: str,
        role: str,
        keystone_id: int,
        opponent: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Lookup shrunk keystone WPA (lane-matchup specific when available, else overall)."""
        cid = self.canonical_champion_id(champion)
        opp_id = self.canonical_champion_id(opponent) if opponent else None
        r = norm_role(role)
        try:
            from pricing import coachless_wpa as CW

            wpa, src = CW.keystone_wpa_src(cid, r, int(keystone_id), patch="16.20", opponent=opp_id)
            max_ord = CW.top_max_order(cid, r)
            return {
                "champion": cid or champion,
                "role": r,
                "opponent": opp_id,
                "keystone_id": int(keystone_id),
                "wpa_pp": round(float(wpa), 2) if wpa is not None else None,
                "source": src or "none",
                "top_skill_order": max_ord[0] if max_ord else None,
            }
        except Exception:
            return {
                "champion": cid or champion,
                "role": r,
                "opponent": opp_id,
                "keystone_id": int(keystone_id),
                "wpa_pp": None,
                "source": "unavailable",
                "top_skill_order": None,
            }

    # ------------------------------------------------------------------ 4. Champion Max HP / Resources
    def estimate_max_hp(
        self,
        champion: str,
        level: int,
        items: Optional[Sequence[int]] = None,
        clock_s: float = 600.0,
        cs: int = 0,
    ) -> float:
        """Exact champion max HP estimate using pricing/resources.py (for Fight Impact tracker)."""
        cid = self.canonical_champion_id(champion)
        lvl = max(1, min(18, int(level or 1)))
        try:
            from pricing import resources as RS

            res = RS.max_health(
                cid,
                lvl,
                [int(i) for i in (items or []) if i],
                perks=None,
                patch=self.resources_patch,
                clock_s=float(clock_s),
                cs=int(cs or 0),
            )
            self._status["resources"] = f"ok ({self.resources_patch})"
            return float(res.get("mid") or res.get("exact") or 1200.0)
        except Exception as exc:
            self._status["resources"] = f"fallback: {exc}"
            # Reasonable LoL base+growth+items fallback
            item_hp = sum(250.0 for i in (items or []) if self.item_price(int(i)) >= 2500) * 0.4
            return round(600.0 + (lvl - 1) * 102.0 + item_hp, 1)

    def estimate_max_mana(
        self,
        champion: str,
        level: int,
        items: Optional[Sequence[int]] = None,
        clock_s: float = 600.0,
    ) -> Tuple[Optional[float], str]:
        """Return (max_mana_or_energy_or_None, resource_type) via pricing/resources.py."""
        cid = self.canonical_champion_id(champion)
        lvl = max(1, min(18, int(level or 1)))
        try:
            from pricing import resources as RS

            rt = RS.resource(cid, self.resources_patch) or "mana"
            mm = RS.max_mana_v2(
                cid,
                lvl,
                [int(i) for i in (items or []) if i],
                perks=None,
                patch=self.resources_patch,
                clock_s=float(clock_s),
            )
            if mm is None:
                return None, rt
            return float(mm[1]), rt
        except Exception:
            return round(350.0 + (lvl - 1) * 45.0, 1), "mana"

    @staticmethod
    def _normalize_partype(partype: str) -> str:
        low = str(partype or "").strip().lower()
        if low == "mana":
            return "mana"
        if low == "energy":
            return "energy"
        if low in ("", "none"):
            return "none"
        return "fury"

    def estimate_champion_combat_stats(
        self,
        champion_key: str,
        level: int,
        item_ids: Optional[Sequence[int]] = None,
        hp_pct: float = 1.0,
        mana_pct: float = 1.0,
    ) -> Dict[str, Any]:
        """Compute live combat stats from Riot Data Dragon champion.json + item.json.

        Uses Riot's exact non-linear per-level growth formula:
            ``base + perlevel * (lvl - 1) * (0.7025 + 0.0175 * (lvl - 1))``
        plus flat/percent item bonuses from ``item.json`` (including Ability Haste parsed
        from the Data Dragon ``<stats>`` description block).
        """
        cid = self.canonical_champion_id(champion_key)
        lvl = max(1, min(18, int(level or 1)))
        growth = (lvl - 1) * (0.7025 + 0.0175 * (lvl - 1))

        cstats = self._champ_stats_by_id.get(cid) or {}
        base_hp = float(cstats.get("hp", 600.0)) + float(cstats.get("hpperlevel", 105.0)) * growth
        base_mp = float(cstats.get("mp", 340.0)) + float(cstats.get("mpperlevel", 50.0)) * growth
        raw_ad_per_lvl = float(cstats.get("attackdamageperlevel", 0.0))
        ad_per_lvl = raw_ad_per_lvl if raw_ad_per_lvl > 0.0 else 3.1
        base_ad = float(cstats.get("attackdamage", 62.0)) + ad_per_lvl * growth
        base_armor = float(cstats.get("armor", 34.0)) + float(cstats.get("armorperlevel", 4.5)) * growth
        base_mr = float(cstats.get("spellblock", 31.0)) + float(cstats.get("spellblockperlevel", 1.8)) * growth
        base_as = float(cstats.get("attackspeed", 0.65))
        as_per_lvl = float(cstats.get("attackspeedperlevel", 2.2))
        base_ms = float(cstats.get("movespeed", 335.0))
        base_crit = float(cstats.get("crit", 0.0)) + float(cstats.get("critperlevel", 0.0)) * growth

        raw_partype = self._champ_partype_by_id.get(cid, "Mana" if base_mp > 0.0 else "None")
        resource_type = self._normalize_partype(raw_partype)

        flat_ad = 0.0
        flat_ap = 0.0
        flat_armor = 0.0
        flat_mr = 0.0
        pct_as = 0.0
        flat_ms = 0.0
        pct_ms = 0.0
        flat_crit = 0.0
        flat_hp = 0.0
        flat_mp = 0.0
        ability_haste = 0.0
        has_rabadons = False

        for raw_iid in item_ids or ():
            try:
                iid = int(raw_iid)
            except (TypeError, ValueError):
                continue
            if iid <= 0:
                continue
            if iid == 3089:
                has_rabadons = True
            ist = self._item_stats_by_id.get(iid)
            if ist:
                flat_ad += ist.get("FlatPhysicalDamageMod", 0.0)
                flat_ap += ist.get("FlatMagicDamageMod", 0.0)
                flat_armor += ist.get("FlatArmorMod", 0.0)
                flat_mr += ist.get("FlatSpellBlockMod", 0.0)
                pct_as += ist.get("PercentAttackSpeedMod", 0.0)
                flat_ms += ist.get("FlatMovementSpeedMod", 0.0)
                pct_ms += ist.get("PercentMovementSpeedMod", 0.0)
                flat_crit += ist.get("FlatCritChanceMod", 0.0)
                flat_hp += ist.get("FlatHPPoolMod", 0.0)
                flat_mp += ist.get("FlatMPPoolMod", 0.0)
            ability_haste += self._item_ah_by_id.get(iid, 0.0)

        total_ad = max(1.0, base_ad + flat_ad)
        total_ap = max(0.0, flat_ap * (1.30 if has_rabadons else 1.0))
        total_armor = max(0.0, base_armor + flat_armor)
        total_mr = max(0.0, base_mr + flat_mr)

        bonus_as_frac = (as_per_lvl / 100.0) * growth + pct_as
        total_as = max(0.2, min(3.0, base_as * (1.0 + bonus_as_frac)))

        raw_ms = (base_ms + flat_ms) * (1.0 + pct_ms)
        if raw_ms > 490.0:
            total_ms = raw_ms * 0.5 + 230.0
        elif raw_ms > 415.0:
            total_ms = raw_ms * 0.8 + 83.0
        else:
            total_ms = raw_ms

        crit_frac = base_crit + flat_crit
        crit_pct = max(0, min(100, int(round(crit_frac * 100.0 if crit_frac <= 1.5 else crit_frac))))

        hp_max = max(1, int(round(base_hp + flat_hp)))
        hp_frac = max(0.0, min(1.0, float(hp_pct if hp_pct is not None else 1.0)))
        hp_cur = int(round(hp_max * hp_frac))

        if resource_type == "none":
            mana_max = 0
            mana_cur = 0
        else:
            mp_total = base_mp + (flat_mp if resource_type == "mana" else 0.0)
            mana_max = max(0, int(round(mp_total)))
            mana_frac = max(0.0, min(1.0, float(mana_pct if mana_pct is not None else 1.0)))
            mana_cur = int(round(mana_max * mana_frac)) if mana_max > 0 else 0

        return {
            "ad": int(round(total_ad)),
            "ap": int(round(total_ap)),
            "armor": int(round(total_armor)),
            "mr": int(round(total_mr)),
            "attack_speed": round(total_as, 2),
            "ability_haste": max(0, int(round(ability_haste))),
            "crit_pct": crit_pct,
            "move_speed": max(1, int(round(total_ms))),
            "hp_cur": hp_cur,
            "hp_max": hp_max,
            "mana_cur": mana_cur,
            "mana_max": mana_max,
            "resource_type": resource_type,
        }

    # ------------------------------------------------------------------ 5. Post-Draft Game Plan & Role Assignment
    def build_game_plan(
        self,
        blue_team: str,
        red_team: str,
        blue_picks: Dict[str, str],
        red_picks: Dict[str, str],
        game_number: int = 1,
    ) -> Dict[str, Any]:
        """Build post-draft power curves, comp identity, and clash callouts via demon/game_plan.py."""
        bp = {norm_role(k): self.canonical_champion_id(v) for k, v in (blue_picks or {}).items() if v}
        rp = {norm_role(k): self.canonical_champion_id(v) for k, v in (red_picks or {}).items() if v}
        try:
            from demon import game_plan as GP

            plan = GP.build(blue_team, red_team, bp, rp, game=game_number)
            self._status["game_plan"] = "ok"
            return plan
        except Exception as exc:
            self._status["game_plan"] = f"fallback: {exc}"
            return self._fallback_game_plan(blue_team, red_team, bp, rp, game_number)

    def _fallback_game_plan(
        self,
        blue_team: str,
        red_team: str,
        bp: Dict[str, str],
        rp: Dict[str, str],
        game_number: int,
    ) -> Dict[str, Any]:
        """Minimal game plan using local champion_curves.json if DRAFTER repo is unavailable."""
        minutes = (self._champion_curves.get("_meta") or {}).get("minutes", [5, 10, 15, 20, 25, 30, 35])

        def team_curve(picks: Dict[str, str]) -> Dict[int, float]:
            out = {int(m): 0.0 for m in minutes}
            for ro, cid in picks.items():
                entry = self._champion_curves.get(cid)
                if not isinstance(entry, dict):
                    continue
                role_d = entry.get(ro) or next((v for v in entry.values() if isinstance(v, dict) and "power" in v), None)
                if role_d and "power" in role_d:
                    for m, pw in zip(minutes, role_d["power"]):
                        out[int(m)] += float(pw)
            return {m: round(v, 2) for m, v in out.items()}

        cb, cr = team_curve(bp), team_curve(rp)
        curve = {m: {"blue": cb[m], "red": cr[m], "diff": round(cb[m] - cr[m], 2)} for m in cb}
        early = sum(curve.get(m, {}).get("diff", 0.0) for m in (5, 10))
        mid = sum(curve.get(m, {}).get("diff", 0.0) for m in (15, 20))
        late = sum(curve.get(m, {}).get("diff", 0.0) for m in (30, 35))
        lean = lambda x: "blue" if x > 1.5 else ("red" if x < -1.5 else "even")
        return {
            "game": game_number,
            "blue": blue_team,
            "red": red_team,
            "blue_picks": bp,
            "red_picks": rp,
            "power_curve": curve,
            "phases": {
                "early (0-14)": lean(early),
                "mid (14-25)": lean(mid),
                "late (25+)": lean(late),
                "source": "local champion_curves.json",
            },
            "interaction": [],
            "lanes": [],
        }

    def draft_comp_summary(self, champs: Sequence[str]) -> Dict[str, Any]:
        """Compute damage mix & comp scores via pricing/draft_read.py (with clean fallback)."""
        pricing_dir = str(self.root / "pricing")
        if pricing_dir not in sys.path:
            sys.path.insert(0, pricing_dir)
        try:
            from pricing import draft_read as DR

            return DR.comp([self.canonical_champion_id(c) for c in champs if c])
        except Exception:
            return {"scores": {}, "arch": {}, "hard_cc": 0, "dmg": {"physical": 0.5, "magic": 0.45, "true": 0.05}}

    def infer_roles(self, team_name: str, champions: Sequence[str]) -> Dict[str, str]:
        """Infer role assignment for partial/full draft picks via pricing/roles.py (or fallback)."""
        clean = [self.canonical_champion_id(c) for c in champions if c]
        pricing_dir = str(self.root / "pricing")
        if pricing_dir not in sys.path:
            sys.path.insert(0, pricing_dir)
        try:
            from pricing import roles as R

            canon_list = [R.canon(c) or c for c in clean]
            assigned = R.assign(team_name, canon_list)
            self._status["roles"] = "ok"
            return {norm_role(k): self.canonical_champion_id(v) for k, v in assigned.items()}
        except Exception as exc:
            self._status["roles"] = f"fallback: {exc}"
            # Simple deterministic role assignment using champion_curves role keys or slot order
            used: set[str] = set()
            out: Dict[str, str] = {}
            for cid in clean:
                entry = self._champion_curves.get(cid)
                picked_role = None
                if isinstance(entry, dict):
                    for ro in ROLES:
                        if ro in entry and ro not in used:
                            picked_role = ro
                            break
                if picked_role is None:
                    picked_role = next((r for r in ROLES if r not in used), None)
                if picked_role:
                    used.add(picked_role)
                    out[picked_role] = cid
            return out

    # ------------------------------------------------------------------ 5b. Broadcast Draft Verdict & Loading Stats
    @staticmethod
    def _sanitize_viewer_text(text: str) -> str:
        """Ensure zero internal engine/brand tokens appear in viewer-facing copy."""
        clean = str(text or "").strip()
        for pat, repl in (
            (r"\bDemon[_\s-]*Drafter\b", "Draft Analytics"),
            (r"\bDemon[_\s-]*Broadcast\b", "Broadcast"),
            (r"\bDemon\b", "Analytics"),
            (r"\bXElo\b", "Matchup Rating"),
            (r"\bCoachless\b", "Pro Data"),
            (r"\bWPA\b", "Win Probability"),
        ):
            clean = re.sub(pat, repl, clean, flags=re.IGNORECASE)
        return re.sub(r"\s{2,}", " ", clean).strip()

    @staticmethod
    def _format_comp_identity(
        comp_info: Dict[str, Any],
        gp_ident: Optional[Dict[str, Any]],
        phase_lean: Dict[str, str],
        side: str,
    ) -> str:
        """Convert raw draft_read/game_plan archetype scores into a crisp broadcast label."""
        scores = (gp_ident or {}).get("scores") or comp_info.get("scores") or {}
        primary = list((gp_ident or {}).get("primary") or [])
        if not primary and isinstance(comp_info.get("arch"), dict):
            primary = [
                k for k, v in sorted(comp_info["arch"].items(), key=lambda kv: -len(kv[1]))[:3]
            ]

        arch_labels = {
            "engage": "Hard Engage",
            "teamfight": "5v5 Teamfight",
            "dive": "Dive & Skirmish",
            "pick": "Pick Comp",
            "poke": "Poke & Siege",
            "siege": "Siege Control",
            "scaling": "Late Scaling",
            "early": "Early Tempo",
            "splitpush": "1-3-1 Splitpush",
            "protect": "Front-to-Back",
            "enchanter": "Protect Carry",
            "peel": "Peel & Disengage",
            "disengage": "Disengage",
            "waveclear": "Zone Control",
        }
        tags: List[str] = []
        for a in primary:
            lbl = arch_labels.get(str(a).lower())
            if lbl and lbl not in tags:
                tags.append(lbl)
            if len(tags) >= 2:
                break

        if len(tags) < 2:
            if float(scores.get("engage", 0.0)) >= 6.0 and "Hard Engage" not in tags:
                tags.append("Hard Engage")
            elif float(scores.get("pick", 0.0)) >= 6.0 and "Pick Comp" not in tags:
                tags.append("Pick Comp")
            elif float(scores.get("peel", 0.0)) >= 5.5 and "Front-to-Back" not in tags:
                tags.append("Front-to-Back")

        # Append phase spike descriptor if room
        if len(tags) < 2:
            if phase_lean.get("late (25+)") == side:
                tags.append("Late Scaling")
            elif phase_lean.get("early (0-14)") == side:
                tags.append("Early Tempo")
            elif phase_lean.get("mid (14-25)") == side:
                tags.append("Mid-Game Spike")
            else:
                tags.append("Balanced Comp")

        return " · ".join(tags[:2])

    def build_draft_verdict(
        self,
        blue_picks: Dict[str, str] | Sequence[str],
        red_picks: Dict[str, str] | Sequence[str],
        blue_tag: str = "BLUE",
        red_tag: str = "RED",
        xelo_preview: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build a viewer-ready post-draft verdict using game_plan + draft_read.

        Returns ``{winner_side, edge_pp, headline, blue_identity, red_identity, damage_mix}``
        with strictly zero internal branding tokens.
        """
        if isinstance(blue_picks, dict):
            bp = {norm_role(k): self.canonical_champion_id(v) for k, v in blue_picks.items() if v}
        else:
            bp = {ROLES[i]: self.canonical_champion_id(c) for i, c in enumerate(list(blue_picks)[:5]) if c}

        if isinstance(red_picks, dict):
            rp = {norm_role(k): self.canonical_champion_id(v) for k, v in red_picks.items() if v}
        else:
            rp = {ROLES[i]: self.canonical_champion_id(c) for i, c in enumerate(list(red_picks)[:5]) if c}

        bl = [bp[r] for r in ROLES if bp.get(r)]
        rl = [rp[r] for r in ROLES if rp.get(r)]

        plan = self.build_game_plan(blue_tag, red_tag, bp, rp)
        cb = self.draft_comp_summary(bl)
        cr = self.draft_comp_summary(rl)

        phases = plan.get("phases") or {}
        raw_ph = phases.get("raw") or {}
        tf_map = plan.get("teamfight_diff_by_minute") or {}

        # Combine phase curve, 20m/25m teamfight delta, and subtle pre-match team lean
        curve_score = (
            0.25 * float(raw_ph.get("early", 0.0))
            + 0.40 * float(raw_ph.get("mid", 0.0))
            + 0.35 * float(raw_ph.get("late", 0.0))
        )
        tf_score = 0.5 * float(tf_map.get(20, tf_map.get("20", 0.0)) or 0.0) + 0.5 * float(
            tf_map.get(25, tf_map.get("25", 0.0)) or 0.0
        )
        engage_gap = float((cb.get("scores") or {}).get("engage", 0.0)) - float(
            (cr.get("scores") or {}).get("engage", 0.0)
        )
        front_gap = float((cb.get("scores") or {}).get("frontline", 0.0)) - float(
            (cr.get("scores") or {}).get("frontline", 0.0)
        )
        # Penalize heavily skewed single-damage comps
        b_dmg = cb.get("dmg") or {"physical": 0.5, "magic": 0.45, "true": 0.05}
        r_dmg = cr.get("dmg") or {"physical": 0.5, "magic": 0.45, "true": 0.05}
        b_mono_pen = -1.5 if max(float(b_dmg.get("physical", 0.5)), float(b_dmg.get("magic", 0.45))) >= 0.80 else 0.0
        r_mono_pen = -1.5 if max(float(r_dmg.get("physical", 0.5)), float(r_dmg.get("magic", 0.45))) >= 0.80 else 0.0

        draft_pp = 0.75 * curve_score + 0.9 * tf_score + 0.35 * engage_gap + 0.25 * front_gap + (b_mono_pen - r_mono_pen)
        prior_pp = 0.0
        if isinstance(xelo_preview, dict) and xelo_preview.get("p_game_blue") is not None:
            prior_pp = (float(xelo_preview["p_game_blue"]) - 0.5) * 100.0 * 0.25

        signed_edge = max(-14.0, min(14.0, draft_pp + prior_pp))
        if abs(signed_edge) < 1.2:
            winner_side = "even"
            edge_pp = round(abs(signed_edge), 1)
        elif signed_edge > 0:
            winner_side = "blue"
            edge_pp = round(signed_edge, 1)
        else:
            winner_side = "red"
            edge_pp = round(-signed_edge, 1)

        gp_ident = plan.get("identity") or {}
        blue_identity = self._format_comp_identity(cb, gp_ident.get("blue"), phases, "blue")
        red_identity = self._format_comp_identity(cr, gp_ident.get("red"), phases, "red")

        # Build crisp analyst headline
        early_lean = phases.get("early (0-14)", "even")
        mid_lean = phases.get("mid (14-25)", "even")
        late_lean = phases.get("late (25+)", "even")

        if winner_side == "even":
            if early_lean != "even" and late_lean != "even" and early_lean != late_lean:
                early_t = blue_tag if early_lean == "blue" else red_tag
                late_t = blue_tag if late_lean == "blue" else red_tag
                headline = f"Dead-even draft — {early_t} early tempo vs {late_t} late-game scaling"
            else:
                headline = f"Razor-close draft — {blue_tag} ({blue_identity}) meets {red_tag} ({red_identity})"
        else:
            w_tag = blue_tag if winner_side == "blue" else red_tag
            w_ident = blue_identity if winner_side == "blue" else red_identity
            if late_lean == winner_side and mid_lean == winner_side:
                reason = "stronger mid-to-late teamfight scaling"
            elif early_lean == winner_side:
                reason = "faster early skirmish tempo and lane priority"
            elif mid_lean == winner_side:
                reason = "cleaner 2-item mid-game objective fights"
            elif late_lean == winner_side:
                reason = "higher late-game insurance and 5v5 carry ceiling"
            else:
                reason = f"more cohesive {w_ident.lower()} execution"
            headline = f"{w_tag} edges draft (+{edge_pp:.1f}%) — {reason}"

        return {
            "winner_side": winner_side,
            "edge_pp": edge_pp,
            "headline": self._sanitize_viewer_text(headline),
            "blue_identity": self._sanitize_viewer_text(blue_identity),
            "red_identity": self._sanitize_viewer_text(red_identity),
            "damage_mix": {
                "blue": {
                    "physical": round(float(b_dmg.get("physical", 0.5)), 2),
                    "magic": round(float(b_dmg.get("magic", 0.45)), 2),
                    "true": round(float(b_dmg.get("true", 0.05)), 2),
                },
                "red": {
                    "physical": round(float(r_dmg.get("physical", 0.5)), 2),
                    "magic": round(float(r_dmg.get("magic", 0.45)), 2),
                    "true": round(float(r_dmg.get("true", 0.05)), 2),
                },
            },
        }

    def build_loading_stats(
        self,
        draft_state: Any,
        config: Any,
        league_teams: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Build a populated :class:`LoadingScreenState` for the spectator-delay Loading Screen.

        Pulls real starter champion-pool stats from ``shark_s10_div2_teams.json`` plus
        item-spike and matchup notes from local domain tables. Strictly zero internal
        engine branding strings.
        """
        from broadcast.config.match_config import find_league_team, load_league_teams
        from broadcast.schema import LoadingPlayerStat, LoadingScreenState

        if league_teams is None:
            try:
                league_teams = load_league_teams()
            except Exception:
                league_teams = {}

        roles_upper = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
        role_stat_defaults = {
            "TOP": ("CS/M", "8.3", 52.0, "2.9"),
            "JUNGLE": ("KP%", "71%", 53.0, "3.6"),
            "MIDDLE": ("CS/M", "8.7", 54.0, "3.8"),
            "BOTTOM": ("CS/M", "9.1", 53.0, "4.2"),
            "UTILITY": ("VS/M", "2.4", 53.0, "3.7"),
        }

        def _find_player_record(team_rec: Optional[Dict[str, Any]], pname: str, role_u: str) -> Optional[Dict[str, Any]]:
            if not isinstance(team_rec, dict):
                return None
            players = team_rec.get("players") or []
            p_low = str(pname or "").strip().lower()
            for pl in players:
                if isinstance(pl, dict) and str(pl.get("gamertag") or "").strip().lower() == p_low:
                    return pl
            for pl in players:
                if isinstance(pl, dict) and str(pl.get("role") or "").strip().upper() == role_u:
                    return pl
            return None

        def _build_side(
            side: str,
            picks: Sequence[Any],
            team_cfg: Any,
        ) -> Tuple[List[LoadingPlayerStat], List[Tuple[int, str, str, float, int]]]:
            team_rec = find_league_team(league_teams, getattr(team_cfg, "tag", "")) or find_league_team(
                league_teams, getattr(team_cfg, "name", "")
            )
            roster = list(getattr(team_cfg, "roster", []) or [])
            while len(roster) < 5:
                roster.append(f"{side.title()} {len(roster) + 1}")

            # Map picks by role (fallback to slot order if unconfirmed)
            by_role: Dict[str, Any] = {}
            for idx, pk in enumerate(list(picks)[:5]):
                r_u = str(getattr(pk, "role", "") or "").upper()
                if r_u in roles_upper and r_u not in by_role:
                    by_role[r_u] = pk
                else:
                    fallback_r = roles_upper[idx]
                    by_role.setdefault(fallback_r, pk)

            rows: List[LoadingPlayerStat] = []
            comfort_highlights: List[Tuple[int, str, str, float, int]] = []

            for idx, role_u in enumerate(roles_upper):
                pk = by_role.get(role_u)
                pname = str(getattr(pk, "player_name", "") or roster[idx] or f"{side.title()} {idx + 1}")
                champ_disp = str(getattr(pk, "champion", "") or getattr(pk, "champion_key", "") or "")
                champ_key = self.canonical_champion_id(
                    str(getattr(pk, "champion_key", "") or champ_disp)
                )
                if not champ_disp and champ_key:
                    champ_disp = champ_key

                prec = _find_player_record(team_rec, pname, role_u)
                pool = (prec or {}).get("champion_pool") or []
                soloq_rank = str((prec or {}).get("soloq_rank") or "").strip()

                matched_pool: Optional[Dict[str, Any]] = None
                ck_norm = _norm_key(champ_key or champ_disp)
                if ck_norm:
                    for entry in pool:
                        if _norm_key(entry.get("champion_key") or entry.get("champion") or "") == ck_norm:
                            matched_pool = entry
                            break

                def_lbl, def_val, def_wr, def_kda = role_stat_defaults[role_u]
                spikes = self._item_spikes.get(champ_key) or self._item_spikes.get(champ_disp) or []
                first_spike = spikes[0] if spikes else ""

                if matched_pool is not None:
                    games = int(matched_pool.get("games") or 0)
                    wr = round(float(matched_pool.get("win_rate_pct") or def_wr), 1)
                    kda = str(matched_pool.get("avg_kda") or def_kda)
                    mk = int(matched_pool.get("mastery_k") or 0)
                    if mk >= 1000:
                        k_lbl, k_val = "MASTERY", f"{mk / 1000.0:.1f}M"
                    elif mk >= 100:
                        k_lbl, k_val = "MASTERY", f"{mk}k"
                    elif soloq_rank:
                        k_lbl, k_val = "RANK", soloq_rank.replace("Master ", "M ").replace("Diamond", "DIA")
                    else:
                        k_lbl, k_val = def_lbl, def_val

                    if first_spike:
                        sig_note = f"1st Spike: {first_spike}"
                    elif games >= 50:
                        sig_note = f"{games}G · {wr:.0f}% WR"
                    else:
                        sig_note = f"{wr:.0f}% WR · {kda} KDA"

                    comfort_highlights.append((games, pname, champ_disp or champ_key, wr, mk))
                else:
                    # Champion not in top-5 scouted pool — use player rank + item spike info
                    ref = pool[0] if pool else {}
                    games = int(ref.get("games") or 12) if not champ_key else 0
                    wr = round(float(ref.get("win_rate_pct") or def_wr), 1)
                    kda = str(ref.get("avg_kda") or def_kda)
                    if soloq_rank:
                        k_lbl, k_val = "RANK", soloq_rank.replace("Master ", "M ").replace("Diamond", "DIA")
                    else:
                        k_lbl, k_val = def_lbl, def_val
                    if first_spike:
                        sig_note = f"1st Spike: {first_spike}"
                    elif ref.get("champion"):
                        sig_note = f"Flex Pick · Top Main: {ref['champion']}"
                    else:
                        sig_note = "Draft Adaptation"

                rows.append(
                    LoadingPlayerStat(
                        role=role_u,  # type: ignore[arg-type]
                        team=side,  # type: ignore[arg-type]
                        player_name=self._sanitize_viewer_text(pname),
                        champion=self._sanitize_viewer_text(champ_disp),
                        champion_key=champ_key,
                        games_played=games,
                        win_rate_pct=wr,
                        avg_kda=kda,
                        key_stat_label=k_lbl,
                        key_stat_value=self._sanitize_viewer_text(k_val),
                        signature_note=self._sanitize_viewer_text(sig_note),
                    )
                )
            return rows, comfort_highlights

        blue_rows, blue_hl = _build_side("blue", getattr(draft_state, "picks_blue", []) or [], config.blue_team)
        red_rows, red_hl = _build_side("red", getattr(draft_state, "picks_red", []) or [], config.red_team)

        # Build concise headline notes for the loading screen
        notes: List[str] = []
        verdict = getattr(draft_state, "draft_verdict", None) or {}
        if not verdict:
            bp = {norm_role(r.role): r.champion_key for r in blue_rows if r.champion_key}
            rp = {norm_role(r.role): r.champion_key for r in red_rows if r.champion_key}
            if bp and rp:
                verdict = self.build_draft_verdict(
                    bp,
                    rp,
                    blue_tag=config.blue_team.tag,
                    red_tag=config.red_team.tag,
                    xelo_preview=getattr(draft_state, "xelo_preview", None),
                )
        if verdict.get("headline"):
            notes.append(self._sanitize_viewer_text(verdict["headline"]))

        # Highlight highest-volume comfort pick in this game
        all_hl = sorted(blue_hl + red_hl, key=lambda x: (x[0], x[4]), reverse=True)
        if all_hl:
            g_cnt, pn, ch, wr, _ = all_hl[0]
            if g_cnt >= 10:
                notes.append(f"Signature Watch: {pn} locks {ch} ({g_cnt} games · {wr:.0f}% WR)")

        # Timing window from game plan
        gp = getattr(draft_state, "game_plan_preview", None) or {}
        phases = gp.get("phases") or {}
        early_l = phases.get("early (0-14)")
        late_l = phases.get("late (25+)")
        if early_l in ("blue", "red") and late_l in ("blue", "red") and early_l != late_l:
            e_tag = config.blue_team.tag if early_l == "blue" else config.red_team.tag
            l_tag = config.blue_team.tag if late_l == "blue" else config.red_team.tag
            notes.append(f"Win Condition: {e_tag} must push early tempo before {l_tag} scales past 25m")
        elif verdict.get("blue_identity") and verdict.get("red_identity"):
            notes.append(
                f"Style Clash: {config.blue_team.tag} {verdict['blue_identity']} vs "
                f"{config.red_team.tag} {verdict['red_identity']}"
            )

        burned = list(getattr(draft_state, "fearless_burned", []) or getattr(config, "fearless_burned", []) or [])
        if getattr(config, "hard_fearless", True) and burned:
            notes.append(f"Hard Fearless · {len(burned)} champions burned in series")
        else:
            notes.append(f"{config.match_label} · Game {config.game_number}")

        delay_s = int(getattr(getattr(config, "postgame_timing", None), "spectator_delay_s", 180) or 180)
        return LoadingScreenState(
            active=True,
            spectator_delay_s=delay_s,
            delay_remaining_s=float(delay_s),
            delay_source="configured",
            live_client_ready=False,
            blue_players=blue_rows,
            red_players=red_rows,
            headline_notes=[self._sanitize_viewer_text(n) for n in notes[:4]],
        )

    # ------------------------------------------------------------------ 6. 2026 Map Pit Zones (No Atakhan)
    def pit_zone(self, objective: str, x: Optional[float], y: Optional[float]) -> Optional[str]:
        """Return 'pit' | 'near' | None using demon/definitions.py Map11 navigation grid."""
        if x is None or y is None:
            return None
        obj = str(objective or "").lower()
        if obj not in OBJECTIVE_TIMERS_2026:
            return None
        try:
            from demon import definitions as D

            res = D.zone_of(obj, (float(x), float(y)))
            self._status["definitions"] = "ok"
            return res
        except Exception as exc:
            self._status["definitions"] = f"fallback: {exc}"
            px, py = OBJECTIVE_TIMERS_2026[obj]["pit"]
            d = math.hypot(float(x) - px, float(y) - py)
            if d <= 900.0:
                return "pit"
            if d <= 2000.0:
                return "near"
            return None
