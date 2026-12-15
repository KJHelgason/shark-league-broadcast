"""Danish League match configuration loader, validator, persistence, and VDO.Ninja URL helpers.

Produces canonical :class:`broadcast.schema.MatchConfig` models backed by
``whisky_danish_league.json`` (editable on disk or live via the Companion UI).
"""
from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import quote

from broadcast.schema import CasterProfile, MatchConfig

CONFIG_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = CONFIG_DIR / "whisky_danish_league.json"
LEAGUE_TEAMS_PATH = CONFIG_DIR / "shark_s10_div2_teams.json"

SIDE_COLORS: Dict[str, str] = {
    "blue": "#2B7FFF",
    "red": "#EE3E54",
}

ROLES = ("top", "jungle", "mid", "bot", "support")

# Exact 1920x1080 transparent camera cutout frames aligned 1:1 with pregame/draft/postgame overlays
# Unified Post-Game rail (1412, 224/514, 480x270) prevents camera jumps across Debrief / Breakdown / Awaiting!
CAMERA_CUTOUT_LAYOUTS: Dict[str, Dict[str, List[Dict[str, Any]]]] = {
    "pregame": {
        "1_cam": [
            {"caster_index": 0, "id": "caster1", "x": 512, "y": 228, "w": 896, "h": 504},
        ],
        "2_cam": [
            {"caster_index": 0, "id": "caster1", "x": 156, "y": 261, "w": 780, "h": 438},
            {"caster_index": 1, "id": "caster2", "x": 984, "y": 261, "w": 780, "h": 438},
        ],
    },
    "draft": {
        "1_cam": [
            {"caster_index": 0, "id": "caster1", "x": 600, "y": 203, "w": 720, "h": 405},
        ],
        "2_cam": [
            {"caster_index": 0, "id": "caster1", "x": 454, "y": 265, "w": 496, "h": 279},
            {"caster_index": 1, "id": "caster2", "x": 970, "y": 265, "w": 496, "h": 279},
        ],
    },
    "postgame_debrief": {
        "1_cam": [
            {"caster_index": 0, "id": "caster1", "x": 1412, "y": 340, "w": 480, "h": 270},
        ],
        "2_cam": [
            {"caster_index": 0, "id": "caster1", "x": 1412, "y": 224, "w": 480, "h": 270},
            {"caster_index": 1, "id": "caster2", "x": 1412, "y": 514, "w": 480, "h": 270},
        ],
    },
    "postgame_breakdown": {
        "1_cam": [
            {"caster_index": 0, "id": "caster1", "x": 1412, "y": 340, "w": 480, "h": 270},
        ],
        "2_cam": [
            {"caster_index": 0, "id": "caster1", "x": 1412, "y": 224, "w": 480, "h": 270},
            {"caster_index": 1, "id": "caster2", "x": 1412, "y": 514, "w": 480, "h": 270},
        ],
    },
    "awaiting_next_draft": {
        "1_cam": [
            {"caster_index": 0, "id": "caster1", "x": 1412, "y": 340, "w": 480, "h": 270},
        ],
        "2_cam": [
            {"caster_index": 0, "id": "caster1", "x": 1412, "y": 224, "w": 480, "h": 270},
            {"caster_index": 1, "id": "caster2", "x": 1412, "y": 514, "w": 480, "h": 270},
        ],
    },
}


_REPLACE_DICT_KEYS = frozenset({"active_subs"})


def _deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k not in _REPLACE_DICT_KEYS:
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def default_config_dict() -> Dict[str, Any]:
    """Return the bundled Whisky vs Majestics Danish League configuration as a dict."""
    with open(DEFAULT_CONFIG_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def load_config_dict(path: Optional[str | os.PathLike[str]] = None) -> Dict[str, Any]:
    """Load a match config JSON, merging onto defaults for any omitted keys."""
    base = default_config_dict()
    if path is None:
        return base
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Match config file not found: {p}")
    with open(p, encoding="utf-8") as fh:
        user_data = json.load(fh)
    return _deep_merge(base, user_data)


def load_match_config(path: Optional[str | os.PathLike[str]] = None) -> MatchConfig:
    """Load and validate a :class:`MatchConfig` model."""
    return MatchConfig.model_validate(load_config_dict(path))


def update_match_config(current: MatchConfig, patch: Dict[str, Any]) -> MatchConfig:
    """Apply a partial nested update (e.g., from Companion UI) and re-validate."""
    merged = _deep_merge(current.model_dump(), patch or {})
    return MatchConfig.model_validate(merged)


def save_match_config(
    config: MatchConfig | Dict[str, Any],
    path: Optional[str | os.PathLike[str]] = None,
) -> Path:
    """Atomically write a match config to disk."""
    data = config.model_dump() if isinstance(config, MatchConfig) else dict(config)
    target = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, target)
    return target


def load_league_teams(path: Optional[str | os.PathLike[str]] = None) -> Dict[str, Any]:
    """Load the Shark Gaming-Ligaen Div 2 teams registry and Whisky schedule JSON."""
    p = Path(path) if path is not None else LEAGUE_TEAMS_PATH
    if not p.exists():
        raise FileNotFoundError(f"League teams file not found: {p}")
    with open(p, encoding="utf-8") as fh:
        return json.load(fh)


def find_league_team(
    registry: Optional[Dict[str, Any]],
    tag_or_name: str,
) -> Optional[Dict[str, Any]]:
    """Look up a team record in the league registry by tag or team name (case-insensitive)."""
    key = str(tag_or_name or "").strip().lower()
    if not key or not isinstance(registry, dict):
        return None
    teams = registry.get("teams") or []
    for entry in teams:
        if isinstance(entry, dict) and str(entry.get("tag") or "").strip().lower() == key:
            return entry
    for entry in teams:
        if isinstance(entry, dict) and str(entry.get("name") or "").strip().lower() == key:
            return entry
    return None


def apply_team_preset(
    cfg: MatchConfig,
    side: str,
    tag: str,
    *,
    teams_path: Optional[str | os.PathLike[str]] = None,
) -> MatchConfig:
    """Apply a Shark Gaming-Ligaen team preset onto ``blue_team`` or ``red_team``.

    Looks up ``tag`` case-insensitively in ``shark_s10_div2_teams.json`` and updates
    ``name``, ``tag``, ``logo_url``, and ``roster`` while preserving the broadcast
    side color (``#2B7FFF`` for blue, ``#EE3E54`` for red) and series score.
    """
    side_norm = str(side or "").strip().lower()
    if side_norm not in ("blue", "red"):
        raise ValueError(f"Invalid side {side!r}; expected 'blue' or 'red'")

    tag_key = str(tag or "").strip().lower()
    if not tag_key:
        raise ValueError("Team preset tag must be non-empty")

    registry = load_league_teams(teams_path)
    teams = registry.get("teams") or []
    matched: Optional[Dict[str, Any]] = None
    for entry in teams:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("tag") or "").strip().lower() == tag_key:
            matched = entry
            break
    if matched is None:
        # Secondary fallback: case-insensitive match against full team name
        for entry in teams:
            if isinstance(entry, dict) and str(entry.get("name") or "").strip().lower() == tag_key:
                matched = entry
                break
    if matched is None:
        raise ValueError(f"Unknown league team preset tag: {tag!r}")

    roster = [str(p).strip() for p in (matched.get("roster") or []) if str(p).strip()]
    if not roster and isinstance(matched.get("players"), list):
        roster = [
            str(pl.get("gamertag") or pl.get("name") or "").strip()
            for pl in matched["players"]
            if isinstance(pl, dict) and str(pl.get("gamertag") or pl.get("name") or "").strip()
        ]

    subs = [
        str(s).strip()
        for s in (matched.get("subs") or matched.get("substitutes") or [])
        if str(s).strip()
    ]

    team_field = "blue_team" if side_norm == "blue" else "red_team"
    team_patch: Dict[str, Any] = {
        "name": str(matched.get("name") or matched.get("tag") or tag),
        "tag": str(matched.get("tag") or tag),
        "logo_url": matched.get("logo_url") or None,
        "roster": roster,
        "substitutes": subs,
        "active_subs": {},
        "color": SIDE_COLORS[side_norm],
    }
    patch: Dict[str, Any] = {team_field: team_patch}
    feat_key = "featured_player_blue" if side_norm == "blue" else "featured_player_red"
    cur_feat = str(getattr(cfg, feat_key, "") or "").strip()
    if roster and (not cur_feat or not any(p.lower() == cur_feat.lower() for p in roster)):
        patch[feat_key] = roster[2] if len(roster) > 2 else roster[0]
    return update_match_config(cfg, patch)


def sub_in_player(
    cfg: MatchConfig,
    side: str,
    role_idx: int,
    player_name: str,
    *,
    teams_path: Optional[str | os.PathLike[str]] = None,
) -> MatchConfig:
    """Substitute a player into ``side`` ('blue'|'red') at ``role_idx`` (0=TOP..4=SUP).

    Tracks the replaced starter in ``active_subs[str(role_idx)]`` so overlays can display
    a clean ``SUB`` badge and casters can restore default starters in one click.
    """
    side_norm = str(side or "").strip().lower()
    if side_norm not in ("blue", "red"):
        raise ValueError(f"Invalid side {side!r}; expected 'blue' or 'red'")
    idx = int(role_idx)
    if idx < 0 or idx > 4:
        raise ValueError(f"Invalid role_idx {role_idx!r}; expected 0..4")
    new_name = str(player_name or "").strip()
    if not new_name:
        raise ValueError("Substitute player_name must be non-empty")

    team_field = "blue_team" if side_norm == "blue" else "red_team"
    team = cfg.blue_team if side_norm == "blue" else cfg.red_team
    roster = list(team.roster or [])
    defaults = ["Top", "Jungle", "Mid", "Bot", "Support"]
    while len(roster) < 5:
        roster.append(defaults[len(roster)])
    roster = roster[:5]

    old_name = roster[idx]
    active_subs = dict(team.active_subs or {})
    subs_list = [str(s).strip() for s in (team.substitutes or []) if str(s).strip()]

    # Determine official starter for this slot from registry (if known) or prior active_subs
    starter_name = active_subs.get(str(idx)) or old_name
    reg_roster: List[str] = []
    try:
        reg = load_league_teams(teams_path)
        entry = find_league_team(reg, team.tag) or find_league_team(reg, team.name)
        if entry:
            reg_roster = [str(p).strip() for p in (entry.get("roster") or []) if str(p).strip()]
            if idx < len(reg_roster) and reg_roster[idx]:
                starter_name = reg_roster[idx]
            for s in entry.get("subs") or entry.get("substitutes") or []:
                s_clean = str(s).strip()
                if s_clean and not any(x.lower() == s_clean.lower() for x in subs_list):
                    subs_list.append(s_clean)
    except Exception:
        pass

    roster[idx] = new_name
    if new_name.lower() == str(starter_name).lower():
        active_subs.pop(str(idx), None)
    else:
        active_subs[str(idx)] = str(starter_name)
        # Keep custom/emergency stand-ins selectable in substitutes list if not a starter
        is_starter = any(p.lower() == new_name.lower() for p in reg_roster)
        if not is_starter and not any(s.lower() == new_name.lower() for s in subs_list):
            subs_list.append(new_name)

    patch: Dict[str, Any] = {
        team_field: {
            "roster": roster,
            "substitutes": subs_list,
            "active_subs": active_subs,
        }
    }
    feat_key = "featured_player_blue" if side_norm == "blue" else "featured_player_red"
    cur_feat = str(getattr(cfg, feat_key, "") or "").strip()
    if cur_feat and cur_feat.lower() == str(old_name).lower():
        patch[feat_key] = new_name
    return update_match_config(cfg, patch)


def reset_team_roster(
    cfg: MatchConfig,
    side: str,
    *,
    teams_path: Optional[str | os.PathLike[str]] = None,
) -> MatchConfig:
    """Restore a team's default 5-player starting lineup and clear ``active_subs``."""
    side_norm = str(side or "").strip().lower()
    if side_norm not in ("blue", "red"):
        raise ValueError(f"Invalid side {side!r}; expected 'blue' or 'red'")
    team_field = "blue_team" if side_norm == "blue" else "red_team"
    team = cfg.blue_team if side_norm == "blue" else cfg.red_team

    restored: Optional[List[str]] = None
    subs_list = list(team.substitutes or [])
    try:
        reg = load_league_teams(teams_path)
        entry = find_league_team(reg, team.tag) or find_league_team(reg, team.name)
        if entry:
            reg_roster = [str(p).strip() for p in (entry.get("roster") or []) if str(p).strip()]
            if len(reg_roster) >= 5:
                restored = reg_roster[:5]
            subs_list = [
                str(s).strip()
                for s in (entry.get("subs") or entry.get("substitutes") or [])
                if str(s).strip()
            ]
    except Exception:
        pass

    if restored is None:
        restored = list(team.roster or [])
        for k, orig in (team.active_subs or {}).items():
            try:
                idx = int(k)
                if 0 <= idx < len(restored) and orig:
                    restored[idx] = orig
            except Exception:
                pass

    patch: Dict[str, Any] = {
        team_field: {
            "roster": restored,
            "substitutes": subs_list,
            "active_subs": {},
        }
    }
    feat_key = "featured_player_blue" if side_norm == "blue" else "featured_player_red"
    cur_feat = str(getattr(cfg, feat_key, "") or "").strip()
    if restored and cur_feat and not any(p.lower() == cur_feat.lower() for p in restored):
        patch[feat_key] = restored[2] if len(restored) > 2 else restored[0]
    return update_match_config(cfg, patch)


def extract_lineup(team_cfg: Any) -> List[str]:
    """Extract ordered 5-player list [top, jungle, mid, bot, support] for XElo."""
    roster = team_cfg.roster if hasattr(team_cfg, "roster") else (team_cfg or {}).get("roster") or []
    out: List[str] = []
    for entry in roster:
        if isinstance(entry, str):
            out.append(entry.strip())
        elif isinstance(entry, dict):
            out.append(str(entry.get("name") or entry.get("riot_id") or "").strip())
    while len(out) < 5:
        out.append("")
    return out[:5]


def best_of_int(config: MatchConfig) -> int:
    """Return numeric Best-Of count (1, 3, or 5) from series_format."""
    return {"BO1": 1, "BO3": 3, "BO5": 5}.get(config.series_format, 3)


def to_schema_match_config(data: Dict[str, Any]) -> MatchConfig:
    """Validate an arbitrary dictionary into :class:`MatchConfig`."""
    return MatchConfig.model_validate(_deep_merge(default_config_dict(), data))


def _slug_vdo(text: str, fallback: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(text or "").strip())
    return clean or fallback


def build_vdo_ninja_urls(
    room: str,
    casters: Optional[Sequence[CasterProfile | Dict[str, Any]]] = None,
    camera_count: int = 1,
) -> Dict[str, Any]:
    """Build ready-to-paste VDO.Ninja Push Invite URLs & OBS Clean View URLs.

    Works for 1 local caster or 2 casters (local + remote co-caster over low-latency
    peer-to-peer WebRTC) and includes exact 1920x1080 cutout coordinates for OBS layering.
    """
    room_slug = _slug_vdo(room, "whisky-dk-cast")
    raw_casters = list(casters or [])
    if not raw_casters:
        raw_casters = [
            CasterProfile(name="Caster 1", handle="@whiskycast", role="Play-by-Play", vdo_push_id="caster1"),
            CasterProfile(name="Co-Caster", handle="@cocaster", role="Color Analyst", vdo_push_id="caster2"),
        ]

    entries: List[Dict[str, Any]] = []
    for idx, c in enumerate(raw_casters[:2]):
        if isinstance(c, CasterProfile):
            name, handle, role, push_id = c.name, c.handle, c.role, c.vdo_push_id
        else:
            name = str(c.get("name") or f"Caster {idx + 1}")
            handle = str(c.get("handle") or f"@caster{idx + 1}")
            role = str(c.get("role") or ("Play-by-Play" if idx == 0 else "Color Analyst"))
            push_id = str(c.get("vdo_push_id") or f"caster{idx + 1}")

        pid = _slug_vdo(push_id, f"caster{idx + 1}")
        label_q = quote(name)
        push_url = (
            f"https://vdo.ninja/?room={room_slug}&push={pid}&label={label_q}"
            f"&quality=2&autostart&noaudio=0&webcam"
        )
        obs_view_url = (
            f"https://vdo.ninja/?room={room_slug}&view={pid}"
            f"&cleanoutput&transparent&autostart&bitrate=4000&codec=h264"
        )
        entries.append(
            {
                "index": idx,
                "name": name,
                "handle": handle,
                "role": role,
                "vdo_push_id": pid,
                "invite_push_url": push_url,
                "obs_view_url": obs_view_url,
            }
        )

    director_url = f"https://vdo.ninja/?director={room_slug}&cleanoutput"
    layout_key = "2_cam" if int(camera_count) >= 2 else "1_cam"
    return {
        "room": room_slug,
        "camera_count": max(0, min(2, int(camera_count))),
        "director_url": director_url,
        "casters": entries,
        "cutout_boxes_1080p": {
            scene: boxes.get(layout_key, [])
            for scene, boxes in CAMERA_CUTOUT_LAYOUTS.items()
        },
        "all_cutout_layouts": CAMERA_CUTOUT_LAYOUTS,
    }
