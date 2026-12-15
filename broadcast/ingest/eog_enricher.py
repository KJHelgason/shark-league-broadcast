"""Vanguard-safe Post-Game Exact Stats Enricher.

Upgrades live Spectator Post-Game summaries with official exact stats
(``damage_dealt``, ``damage_taken``, ``vision_score``, ``wards_placed``,
``wards_killed``, ``gold_earned``) without ever reading process memory:

  - **Tier 1 (Local LCU HTTPS)**: Reads the official local League Client
    ``lockfile`` and queries ``GET /lol-end-of-game/v1/eog-stats-block``
    (short timeout, ``verify=False``).
  - **Tier 2 (Optional Riot Official API)**: If LCU EOG is unavailable and
    ``riot_api_key`` (or ``RIOT_API_KEY`` env var) is configured, looks up
    the most recent match via Account-V1 + Match-V5.

Returns a normalized ``{player_name_lower: {...}}`` dictionary or ``None``
cleanly — guaranteed to NEVER raise an exception.
"""
from __future__ import annotations

import logging
import os
import unicodedata
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger("broadcast.eog_enricher")

_REGION_ROUTING_MAP: Dict[str, str] = {
    "europe": "europe",
    "euw": "europe",
    "euw1": "europe",
    "eune": "europe",
    "eun1": "europe",
    "tr": "europe",
    "tr1": "europe",
    "ru": "europe",
    "me1": "europe",
    "americas": "americas",
    "na": "americas",
    "na1": "americas",
    "br": "americas",
    "br1": "americas",
    "la1": "americas",
    "la2": "americas",
    "lan": "americas",
    "las": "americas",
    "asia": "asia",
    "kr": "asia",
    "jp": "asia",
    "jp1": "asia",
    "sea": "sea",
    "oc1": "sea",
    "oce": "sea",
    "sg2": "sea",
    "tw2": "sea",
    "vn2": "sea",
}


def _norm_name(name: Any) -> str:
    txt = unicodedata.normalize("NFKC", str(name or ""))
    return " ".join(txt.strip().lower().split())


def _strip_tag(name: str) -> str:
    return str(name or "").split("#", 1)[0].strip()


def _normalize_routing(region: str) -> str:
    key = str(region or "europe").strip().lower()
    return _REGION_ROUTING_MAP.get(key, "europe")


def _default_lockfile_paths() -> List[Path]:
    paths: List[Path] = []
    env_lf = os.environ.get("LOL_LOCKFILE")
    if env_lf:
        paths.append(Path(env_lf))
    for drive in ("C:", "D:", "E:"):
        paths.append(Path(f"{drive}/Riot Games/League of Legends/lockfile"))
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        paths.append(Path(local_app) / "Riot Games" / "League of Legends" / "lockfile")
    return paths


def _read_lockfile(lockfile_path: Optional[Path] = None) -> Optional[Tuple[int, str, str]]:
    """Parse ``name:pid:port:password:protocol`` from Riot's local LCU lockfile."""
    candidates = [Path(lockfile_path)] if lockfile_path is not None else _default_lockfile_paths()
    for path in candidates:
        try:
            if not path.is_file():
                continue
            raw = path.read_text(encoding="utf-8", errors="ignore").strip()
            parts = raw.split(":")
            if len(parts) >= 5:
                port = int(parts[2])
                password = parts[3]
                protocol = parts[4].strip() or "https"
                if port > 0 and password:
                    return port, password, protocol
        except Exception:
            continue
    return None


def _pack_stat_row(
    *,
    damage_dealt: Any = 0,
    damage_taken: Any = 0,
    vision_score: Any = 0,
    wards_placed: Any = 0,
    wards_killed: Any = 0,
    gold_earned: Any = 0,
    source: str = "lcu_eog",
) -> Dict[str, Any]:
    def _num(val: Any) -> int:
        try:
            return max(0, int(round(float(val or 0))))
        except Exception:
            return 0

    return {
        "damage_dealt": _num(damage_dealt),
        "damage_taken": _num(damage_taken),
        "vision_score": _num(vision_score),
        "wards_placed": _num(wards_placed),
        "wards_killed": _num(wards_killed),
        "gold_earned": _num(gold_earned),
        "source": source,
    }


def _index_player_row(
    out: Dict[str, Dict[str, Any]],
    names: Iterable[str],
    row: Dict[str, Any],
) -> None:
    for raw in names:
        nm = _norm_name(raw)
        if not nm:
            continue
        out[nm] = row
        stripped = _norm_name(_strip_tag(nm))
        if stripped and stripped not in out:
            out[stripped] = row


def _matches_requested_players(
    indexed: Dict[str, Dict[str, Any]],
    player_names: Sequence[str],
) -> bool:
    if not indexed:
        return False
    if not player_names:
        return True
    for p in player_names:
        np = _norm_name(p)
        sp = _norm_name(_strip_tag(p))
        if (np and np in indexed) or (sp and sp in indexed):
            return True
    return False


def _fetch_lcu_eog_stats(
    player_names: Sequence[str],
    *,
    timeout_s: float = 2.5,
    lockfile_path: Optional[Path] = None,
) -> Optional[Dict[str, Dict[str, Any]]]:
    """Tier 1: Query local LCU ``/lol-end-of-game/v1/eog-stats-block``."""
    lf = _read_lockfile(lockfile_path)
    if lf is None:
        return None
    port, password, protocol = lf
    url = f"{protocol}://127.0.0.1:{port}/lol-end-of-game/v1/eog-stats-block"
    try:
        resp = requests.get(
            url,
            auth=("riot", password),
            verify=False,
            timeout=(min(1.0, timeout_s), timeout_s),
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict):
            return None

        teams = data.get("teams")
        if not isinstance(teams, list) or not teams:
            return None

        indexed: Dict[str, Dict[str, Any]] = {}
        for team in teams:
            if not isinstance(team, dict):
                continue
            for p in team.get("players") or []:
                if not isinstance(p, dict):
                    continue
                stats = p.get("stats") if isinstance(p.get("stats"), dict) else {}
                dmg_dealt = (
                    stats.get("TOTAL_DAMAGE_DEALT_TO_CHAMPIONS")
                    or stats.get("totalDamageDealtToChampions")
                    or p.get("totalDamageDealtToChampions")
                    or 0
                )
                dmg_taken = (
                    stats.get("TOTAL_DAMAGE_TAKEN")
                    or stats.get("totalDamageTaken")
                    or p.get("totalDamageTaken")
                    or 0
                )
                vision = (
                    stats.get("VISION_SCORE")
                    or stats.get("visionScore")
                    or p.get("visionScore")
                    or 0
                )
                wards_placed = (
                    stats.get("WARD_PLACED")
                    or stats.get("WARDS_PLACED")
                    or stats.get("wardsPlaced")
                    or 0
                )
                wards_killed = (
                    stats.get("WARD_KILLED")
                    or stats.get("WARDS_KILLED")
                    or stats.get("wardsKilled")
                    or 0
                )
                gold = (
                    stats.get("GOLD_EARNED")
                    or stats.get("goldEarned")
                    or p.get("goldEarned")
                    or 0
                )
                row = _pack_stat_row(
                    damage_dealt=dmg_dealt,
                    damage_taken=dmg_taken,
                    vision_score=vision,
                    wards_placed=wards_placed,
                    wards_killed=wards_killed,
                    gold_earned=gold,
                    source="lcu_eog",
                )
                gname = str(p.get("riotIdGameName") or "").strip()
                gtag = str(p.get("riotIdTagLine") or p.get("riotIdTagline") or "").strip()
                sname = str(p.get("summonerName") or "").strip()
                full_riot = f"{gname}#{gtag}" if (gname and gtag) else ""
                _index_player_row(indexed, [full_riot, gname, sname], row)

        if not _matches_requested_players(indexed, player_names):
            return None
        return indexed
    except Exception as exc:
        logger.debug("LCU EOG fetch skipped/failed: %s", exc)
        return None


def _fetch_riot_match_v5_stats(
    player_names: Sequence[str],
    *,
    riot_api_key: str,
    region: str = "europe",
    timeout_s: float = 2.5,
) -> Optional[Dict[str, Dict[str, Any]]]:
    """Tier 2: Optional official Riot Account-V1 + Match-V5 lookup."""
    api_key = str(riot_api_key or "").strip()
    if not api_key:
        return None

    routing = _normalize_routing(region)
    headers = {"X-Riot-Token": api_key}
    per_req_timeout = (min(1.0, timeout_s), timeout_s)

    # Find a player with gameName#tagLine to resolve PUUID via Account-V1
    puuid: Optional[str] = None
    for raw_name in player_names:
        txt = str(raw_name or "").strip()
        if "#" not in txt:
            continue
        game_name, tag_line = txt.split("#", 1)
        game_name = game_name.strip()
        tag_line = tag_line.strip()
        if not game_name or not tag_line:
            continue
        try:
            acc_url = (
                f"https://{routing}.api.riotgames.com/riot/account/v1/accounts/by-riot-id/"
                f"{urllib.parse.quote(game_name, safe='')}/{urllib.parse.quote(tag_line, safe='')}"
            )
            r_acc = requests.get(acc_url, headers=headers, timeout=per_req_timeout)
            if r_acc.status_code == 200:
                acc_data = r_acc.json()
                if isinstance(acc_data, dict) and acc_data.get("puuid"):
                    puuid = str(acc_data["puuid"]).strip()
                    break
        except Exception:
            continue

    if not puuid:
        return None

    try:
        ids_url = (
            f"https://{routing}.api.riotgames.com/lol/match/v5/matches/by-puuid/"
            f"{urllib.parse.quote(puuid, safe='')}/ids"
        )
        r_ids = requests.get(ids_url, headers=headers, params={"start": 0, "count": 1}, timeout=per_req_timeout)
        if r_ids.status_code != 200:
            return None
        match_ids = r_ids.json()
        if not isinstance(match_ids, list) or not match_ids:
            return None
        match_id = str(match_ids[0]).strip()
        if not match_id:
            return None

        match_url = (
            f"https://{routing}.api.riotgames.com/lol/match/v5/matches/"
            f"{urllib.parse.quote(match_id, safe='')}"
        )
        r_match = requests.get(match_url, headers=headers, timeout=per_req_timeout)
        if r_match.status_code != 200:
            return None
        match_data = r_match.json()
        participants = ((match_data or {}).get("info") or {}).get("participants")
        if not isinstance(participants, list) or not participants:
            return None

        indexed: Dict[str, Dict[str, Any]] = {}
        for p in participants:
            if not isinstance(p, dict):
                continue
            row = _pack_stat_row(
                damage_dealt=p.get("totalDamageDealtToChampions", 0),
                damage_taken=p.get("totalDamageTaken", 0),
                vision_score=p.get("visionScore", 0),
                wards_placed=p.get("wardsPlaced", 0),
                wards_killed=p.get("wardsKilled", 0),
                gold_earned=p.get("goldEarned", 0),
                source="match_v5",
            )
            gname = str(p.get("riotIdGameName") or "").strip()
            gtag = str(p.get("riotIdTagline") or p.get("riotIdTagLine") or "").strip()
            sname = str(p.get("summonerName") or "").strip()
            full_riot = f"{gname}#{gtag}" if (gname and gtag) else ""
            _index_player_row(indexed, [full_riot, gname, sname], row)

        if not _matches_requested_players(indexed, player_names):
            return None
        return indexed
    except Exception as exc:
        logger.debug("Riot Match-V5 fetch skipped/failed: %s", exc)
        return None


def fetch_postgame_exact_stats(
    player_names: Sequence[str],
    *,
    riot_api_key: Optional[str] = None,
    region: str = "europe",
    timeout_s: float = 2.5,
    lockfile_path: Optional[Path] = None,
) -> Optional[Dict[str, Dict[str, Any]]]:
    """Fetch exact post-game damage/vision/gold stats (LCU EOG -> optional Riot Match-V5).

    Returns ``{player_name_lower: {damage_dealt, damage_taken, vision_score,
    wards_placed, wards_killed, gold_earned, source}}`` or ``None`` if neither
    source is available. Strictly Vanguard-safe and never raises.
    """
    try:
        names = [str(n).strip() for n in (player_names or []) if str(n or "").strip()]
        t_lim = max(0.3, float(timeout_s))

        lcu_res = _fetch_lcu_eog_stats(names, timeout_s=t_lim, lockfile_path=lockfile_path)
        if lcu_res:
            return lcu_res

        api_key = str(riot_api_key or os.environ.get("RIOT_API_KEY") or "").strip()
        if api_key and names:
            v5_res = _fetch_riot_match_v5_stats(
                names,
                riot_api_key=api_key,
                region=region,
                timeout_s=t_lim,
            )
            if v5_res:
                return v5_res
        return None
    except Exception as exc:
        logger.debug("fetch_postgame_exact_stats suppressed error: %s", exc)
        return None
