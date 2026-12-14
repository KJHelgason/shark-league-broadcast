"""One-click caster PC setup helper (run automatically by 1_SETUP.bat).

1. Locates League of Legends ``Config/game.cfg`` and safely sets
   ``EnableReplayApi=1`` under ``[General]`` (creating a ``.bak`` backup first).
2. Pre-downloads official Riot Data Dragon metadata, champion icons, summoner
   spell icons, and champion splash art into ``data/ddragon_cache/`` so live
   match day works 100% offline with zero stutter.
3. Checks whether optional ``ffmpeg`` is available for stitched highlight montages.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path
from typing import List, Optional, Set

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from broadcast.server.ddragon_cache import get_live_ddragon_version, prefetch_all_ddragon_assets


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


def ensure_enable_replay_api() -> str:
    cfg = find_riot_game_cfg()
    if cfg is None:
        return "NOT_FOUND (Set EnableReplayApi=1 manually in League of Legends\\Config\\game.cfg)"
    try:
        raw = cfg.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"^\s*EnableReplayApi\s*=\s*1\s*$", raw, re.MULTILINE):
            return f"ALREADY_ENABLED ({cfg})"
        bak = cfg.with_suffix(".cfg.bak")
        if not bak.exists():
            shutil.copy2(cfg, bak)
        if re.search(r"^\s*EnableReplayApi\s*=", raw, re.MULTILINE):
            updated = re.sub(r"^\s*EnableReplayApi\s*=.*$", "EnableReplayApi=1", raw, flags=re.MULTILINE)
        elif re.search(r"^\s*\[General\]\s*$", raw, re.MULTILINE):
            updated = re.sub(
                r"(^\s*\[General\]\s*$)",
                r"\1\nEnableReplayApi=1",
                raw,
                count=1,
                flags=re.MULTILINE,
            )
        else:
            updated = "[General]\nEnableReplayApi=1\n\n" + raw
        cfg.write_text(updated, encoding="utf-8")
        return f"ENABLED ({cfg}, backup saved to {bak.name})"
    except Exception as exc:
        return f"WARNING ({cfg}: {exc})"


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

    print("[1/3] Checking League of Legends Replay API (EnableReplayApi=1)...")
    replay_status = ensure_enable_replay_api()
    print(f"      -> {replay_status}")
    print()

    cache_dir = ROOT / "data" / "ddragon_cache"
    live_ver = get_live_ddragon_version(cache_dir)
    print(f"[2/3] Pre-caching official Riot League icons & splash art (Patch {live_ver})...")
    print("      (Takes ~10-20 seconds once; makes match day 100% offline-safe!)")
    counts = prefetch_all_ddragon_assets(
        cache_dir=cache_dir,
        virtual_ver="16.22.1",
        splash_champs=collect_priority_splash_champs(),
        max_workers=14,
    )
    print(
        f"      -> Cached {counts['champions']} champion icons, "
        f"{counts['spells']} summoner spells, "
        f"{counts['splashes']} HD splash arts, "
        f"{counts['jsons']} data tables."
    )
    if counts["failed"]:
        print(f"      -> Note: {counts['failed']} optional assets skipped (will auto-retry on demand).")
    print()

    print("[3/3] Checking optional tools...")
    ff = shutil.which("ffmpeg")
    if ff:
        print(f"      -> ffmpeg found ({ff}) — Post-Game highlight montages ready.")
    else:
        print("      -> ffmpeg not installed (optional: live overlays, replays & post-game stats work 100% without it).")

    obs_json = ROOT / "obs" / "Shark_Gaming_Ligaen_OBS_Scenes.json"
    if obs_json.is_file():
        print(f"      -> 1-click OBS Scene Collection ready: {obs_json.name}")
    print()
    print("==================================================================")
    print("  SETUP COMPLETE!")
    print("  Next:")
    print("   1) In OBS Studio: Scene Collection -> Import -> select")
    print("      obs\\Shark_Gaming_Ligaen_OBS_Scenes.json")
    print("   2) In OBS Studio: Tools -> WebSocket Server Settings -> Enable (Port 4455)")
    print("   3) Double-click 3_TEST_SIMULATION.bat to test, or 2_START_LIVE.bat on game day!")
    print("==================================================================")
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
