"""One-click caster PC setup helper (run automatically by 1_SETUP.bat).

1. Locates League of Legends ``Config/game.cfg`` and safely sets:
   - ``[General]``: ``EnableReplayApi=1``
   - ``[Replay]``: clean Worlds-broadcast defaults (hides native time controls,
     native scoreboard, help tips, minimap border/options button; disables
     Riot Directed Camera so our Auto-Camera never gets fought; keeps minimap
     100% opaque for viewers and Rust CV).
   Creates a ``.cfg.bak`` backup first and never touches minimap offsets.
2. Syncs Riot Data Dragon metadata (champions, items, summoner spells) so live
   on-demand artwork caching works instantly.
3. Checks whether optional ``ffmpeg`` is available for stitched highlight montages.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
from pathlib import Path
from typing import List, Optional, Set

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from broadcast.server.ddragon_cache import ensure_ddragon_metadata, get_live_ddragon_version


def find_riot_game_cfg() -> Optional[Path]:
    candidates = [
        Path(r"C:\Riot Games\League of Legends\Config\game.cfg"),
        Path(r"D:\Riot Games\League of Legends\Config\game.cfg"),
        Path(r"E:\Riot Games\League of Legends\Config\game.cfg"),
        Path(r"F:\Riot Games\League of Legends\Config\game.cfg"),
        Path(r"C:\Program Files\Riot Games\League of Legends\Config\game.cfg"),
        Path(r"C:\Program Files (x86)\Riot Games\League of Legends\Config\game.cfg"),
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


BROADCAST_GENERAL_SETTINGS = {
    "EnableReplayApi": "1",
}

BROADCAST_HUD_SETTINGS = {
    "MinimapScaleSpectator": "1.0000",
}

BROADCAST_REPLAY_SETTINGS = {
    "ShowReplayTimeControls": "0",
    "ShowReplayScoreboard": "0",
    "EnableDirectedCamera": "0",
    "EnableHelpTip": "0",
    "MinimapFrameEnabled": "0.0000",
    "MinimapOptionsButtonEnabled": "0.0000",
    "MinimapBackgroundOpacity": "1.0000",
    "MinimapMapOpacity": "1.0000",
}


def _upsert_ini_section(raw: str, section: str, values: dict[str, str]) -> tuple[str, int]:
    """Safely insert or update keys inside a specific INI ``[Section]`` preserving all other lines."""
    lines = raw.splitlines()
    header_pat = re.compile(r"^\s*\[([^\]]+)\]\s*$")
    sec_start: Optional[int] = None
    sec_end: int = len(lines)

    for idx, line in enumerate(lines):
        m = header_pat.match(line)
        if not m:
            continue
        if sec_start is None:
            if m.group(1).strip().lower() == section.lower():
                sec_start = idx
        else:
            sec_end = idx
            break

    changes = 0
    if sec_start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[{section}]")
        for k, v in values.items():
            lines.append(f"{k}={v}")
            changes += 1
        return "\n".join(lines) + "\n", changes

    sec_lines = lines[sec_start + 1 : sec_end]
    found_keys: set[str] = set()
    new_sec_lines: List[str] = []
    for line in sec_lines:
        matched_key = None
        for k in values:
            if re.match(rf"^\s*{re.escape(k)}\s*=", line, flags=re.IGNORECASE):
                matched_key = k
                break
        if matched_key is not None:
            found_keys.add(matched_key)
            desired = f"{matched_key}={values[matched_key]}"
            if line.strip() != desired:
                changes += 1
            new_sec_lines.append(desired)
        else:
            new_sec_lines.append(line)

    # Insert any missing keys right before trailing blank lines of this section
    trailing_blanks: List[str] = []
    while new_sec_lines and not new_sec_lines[-1].strip():
        trailing_blanks.insert(0, new_sec_lines.pop())
    for k, v in values.items():
        if k not in found_keys:
            new_sec_lines.append(f"{k}={v}")
            changes += 1
    new_sec_lines.extend(trailing_blanks)

    merged = lines[: sec_start + 1] + new_sec_lines + lines[sec_end:]
    return "\n".join(merged) + "\n", changes


def ensure_enable_replay_api(cfg_path: Optional[Path] = None) -> str:
    """Configure Riot ``game.cfg`` with EnableReplayApi=1, MinimapScaleSpectator=1.0000 & clean [Replay] defaults.

    Safely handles read-only ``game.cfg`` files (common for League players who lock their
    settings): temporarily clears the read-only bit, writes a ``.cfg.bak`` backup + the
    updated settings, and restores the caster's original read-only protection afterward.
    """
    cfg = cfg_path if cfg_path is not None else find_riot_game_cfg()
    if cfg is None or not cfg.is_file():
        return "NOT_FOUND (Set EnableReplayApi=1 manually in League of Legends\\Config\\game.cfg)"
    was_readonly = False
    orig_mode: Optional[int] = None
    try:
        st = cfg.stat()
        orig_mode = st.st_mode
        was_readonly = not bool(st.st_mode & stat.S_IWRITE)
        raw = cfg.read_text(encoding="utf-8", errors="ignore")
        updated, c1 = _upsert_ini_section(raw, "General", BROADCAST_GENERAL_SETTINGS)
        updated, c2 = _upsert_ini_section(updated, "HUD", BROADCAST_HUD_SETTINGS)
        updated, c3 = _upsert_ini_section(updated, "Replay", BROADCAST_REPLAY_SETTINGS)
        total_changes = c1 + c2 + c3
        if total_changes == 0:
            ro_tag = " [read-only locked OK]" if was_readonly else ""
            return f"ALREADY_CONFIGURED ({cfg}){ro_tag}"
        if was_readonly:
            os.chmod(cfg, orig_mode | stat.S_IWRITE)
        bak = cfg.with_suffix(".cfg.bak")
        if not bak.exists():
            shutil.copy2(cfg, bak)
        cfg.write_text(updated, encoding="utf-8")
        if was_readonly and orig_mode is not None:
            try:
                os.chmod(cfg, orig_mode)
            except Exception:
                pass
            return (
                f"UPDATED {total_changes} setting(s) in {cfg} "
                f"(unlocked read-only, backed up to {bak.name}, and restored read-only protection)"
            )
        return f"UPDATED {total_changes} setting(s) in {cfg} (backup saved to {bak.name})"
    except PermissionError as exc:
        return (
            f"READ_ONLY_WARNING ({cfg}: {exc}) — Right-click game.cfg -> Properties -> "
            "uncheck 'Read-only' (or run 1_SETUP.bat as Administrator), then re-run."
        )
    except Exception as exc:
        return f"WARNING ({cfg}: {exc})"


def install_obs_scene_collection(
    source_json: Optional[Path] = None,
    *,
    obs_scenes_dir: Optional[Path] = None,
) -> str:
    """Install Shark Gaming-Ligaen OBS Scene Collection directly into OBS's scenes folder.

    Never overwrites an already-imported collection (so the caster's webcam/mic
    sources stay intact; future scene updates sync live via OBS WebSocket).
    """
    src = source_json if source_json is not None else (ROOT / "obs" / "Shark_Gaming_Ligaen_OBS_Scenes.json")
    if not src.is_file():
        return "MISSING_TEMPLATE"

    if obs_scenes_dir is not None:
        scenes_dir = Path(obs_scenes_dir)
    else:
        appdata = os.environ.get("APPDATA", "")
        if not appdata:
            return "OBS_DIR_NOT_FOUND"
        scenes_dir = Path(appdata) / "obs-studio" / "basic" / "scenes"

    if not scenes_dir.is_dir():
        return f"OBS_NOT_INSTALLED ({scenes_dir} not found — install OBS Studio, then re-run or import manually)"

    try:
        tpl_data = json.loads(src.read_text(encoding="utf-8"))
        target_name = str(tpl_data.get("name") or "Shark Gaming-Ligaen Broadcast").strip()
    except Exception as exc:
        return f"TEMPLATE_ERROR ({exc})"

    # Check if any existing scene collection in OBS already has this name
    for existing in scenes_dir.glob("*.json"):
        try:
            ex_data = json.loads(existing.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(ex_data, dict) and str(ex_data.get("name") or "").strip().lower() == target_name.lower():
                return f"ALREADY_INSTALLED ({existing.name} — live updates auto-sync over OBS WebSocket!)"
        except Exception:
            continue

    dest = scenes_dir / "Shark_GamingLigaen_Broadcast.json"
    if dest.exists():
        return f"ALREADY_INSTALLED ({dest.name} — live updates auto-sync over OBS WebSocket!)"

    try:
        shutil.copy2(src, dest)
        return f"INSTALLED automatically into OBS ({dest}) — select '{target_name}' in OBS Scene Collection!"
    except Exception as exc:
        return f"COPY_WARNING ({exc} — import {src.name} manually in OBS)"


def collect_priority_splash_champs() -> Optional[List[str]]:
    """Pre-download all champions by default (None = all ~170 champions)."""
    # Returning None pre-caches all champions so any draft pick/surprise works offline.
    return None


def main() -> int:
    print()
    print("==================================================================")
    print("  SHARK GAMING-LIGAEN BROADCAST — CASTER PC SETUP")
    print("==================================================================")
    print()

    print("[1/3] Configuring League of Legends Spectator & Replay API (game.cfg)...")
    replay_status = ensure_enable_replay_api()
    print(f"      -> {replay_status}")
    print("      (EnableReplayApi=1, DirectedCamera=0, clean Replay HUD & borderless minimap)")
    print()

    cache_dir = ROOT / "data" / "ddragon_cache"
    live_ver = get_live_ddragon_version(cache_dir)
    print(f"[2/3] Syncing Riot Data Dragon metadata (Patch {live_ver})...")
    print("      (Champion icons, items & HD splashes load live on-demand and auto-cache!)")
    counts = ensure_ddragon_metadata(cache_dir=cache_dir, virtual_ver="16.22.1")
    print(f"      -> Synced {counts['jsons']}/3 Riot data tables (champions, items, summoner spells).")
    print()

    print("[3/3] Checking optional tools...")
    ff = shutil.which("ffmpeg")
    if ff:
        print(f"      -> ffmpeg found ({ff}) — Post-Game highlight montages ready.")
    else:
        print("      -> ffmpeg not installed (optional: live overlays, replays & post-game stats work 100% without it).")

    obs_json = ROOT / "obs" / "Shark_Gaming_Ligaen_OBS_Scenes.json"
    if obs_json.is_file():
        obs_install_msg = install_obs_scene_collection(obs_json)
        print(f"      -> OBS Scene Collection: {obs_install_msg}")
    print()
    print("==================================================================")
    print("  SETUP COMPLETE!")
    print("  Next:")
    print("   1) Open OBS Studio -> Tools -> WebSocket Server Settings -> Enable (Port 4455)")
    print("   2) Double-click 2_START_LIVE.bat (auto-selects & auto-syncs OBS scenes for you!)")
    print("   Tip: Dock Companion inside OBS -> Docks -> Custom Browser Docks -> http://127.0.0.1:8789/companion")
    print("        Single-URL OBS Stage (optional) -> http://127.0.0.1:8789/stage")
    print("==================================================================")
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
