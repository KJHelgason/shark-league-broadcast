"""Friendly launcher wrapper for 2_START_LIVE.bat and 3_TEST_SIMULATION.bat.

Handles saving/loading the local OBS WebSocket password in ``obs_local.json``
(gitignored), launching ``python -m broadcast``, and automatically opening the
Companion Deck in the caster's default browser once the server is listening.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OBS_LOCAL_PATH = ROOT / "obs_local.json"


def _load_obs_local() -> dict:
    if OBS_LOCAL_PATH.is_file():
        try:
            data = json.loads(OBS_LOCAL_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _save_obs_local(data: dict) -> None:
    OBS_LOCAL_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _prompt_obs_config(reset: bool = False) -> dict:
    cfg = {} if reset else _load_obs_local()
    # Only auto-skip the prompt if OBS was actually configured & enabled;
    # if previously skipped, prompt again so casters can easily paste their password later.
    if not reset and cfg.get("enabled"):
        return cfg

    print()
    print("------------------------------------------------------------------")
    print("  OBS STUDIO WEBSOCKET CONNECTION")
    print("  In OBS: Tools -> WebSocket Server Settings -> Show Connect Info")
    print("  - Paste your OBS Server Password to enable auto-scene switching")
    print("  - Type 'nopass' if OBS WebSocket Authentication is disabled")
    print("  - Press ENTER to run overlays only (no OBS auto-switching)")
    print("------------------------------------------------------------------")
    pw = input("  OBS WebSocket Password [Enter to skip]: ").strip()
    if pw:
        port_raw = input("  OBS WebSocket Port [4455]: ").strip()
        port = int(port_raw) if port_raw.isdigit() else 4455
        actual_pw = "" if pw.lower() in ("nopass", "none", "no") else pw
        cfg = {"configured": True, "enabled": True, "host": "127.0.0.1", "port": port, "password": actual_pw}
        _save_obs_local(cfg)
        print(f"  Saved locally to {OBS_LOCAL_PATH.name} (run with --reset-obs to change).")
    else:
        cfg = {"configured": False, "enabled": False, "host": "127.0.0.1", "port": 4455, "password": ""}
        print("  Running without OBS auto-switching (you'll be asked again next launch).")
    print()
    return cfg


def _open_browser_when_ready(urls: list[str], health_url: str) -> None:
    for _ in range(40):
        try:
            with urllib.request.urlopen(health_url, timeout=1.0) as resp:
                if resp.status == 200:
                    break
        except Exception:
            time.sleep(0.25)
    for u in urls:
        try:
            webbrowser.open(u)
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("live", "sim"), default="live")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--reset-obs", action="store_true")
    parser.add_argument("--no-cv", action="store_true", help="Disable Rust live Screen CV (sidebar HP + minimap)")
    parser.add_argument("--no-update", action="store_true", help="Skip automatic GitHub update check on startup")
    args = parser.parse_args()

    if not args.no_update:
        try:
            if str(ROOT) not in sys.path:
                sys.path.insert(0, str(ROOT))
            from tools.auto_updater import check_and_apply_update, sync_requirements_if_needed

            upd = check_and_apply_update(ROOT, quiet=False, timeout_s=3.0)
            if upd.get("updated") and upd.get("requirements_changed"):
                sync_requirements_if_needed(ROOT, python_exe=sys.executable)
        except Exception:
            pass

    cmd = [
        sys.executable,
        "-m",
        "broadcast",
        "--mode",
        args.mode,
        "--port",
        str(args.port),
    ]

    if args.mode == "live":
        # Quietly keep Riot game.cfg & OBS Scene Collection installed automatically
        try:
            if str(ROOT) not in sys.path:
                sys.path.insert(0, str(ROOT))
            from tools.setup_caster import ensure_enable_replay_api, install_obs_scene_collection

            cfg_msg = ensure_enable_replay_api()
            if not cfg_msg.startswith("ALREADY_CONFIGURED"):
                print(f"  [League Config] {cfg_msg}")
            obs_msg = install_obs_scene_collection()
            if obs_msg.startswith("INSTALLED"):
                print(f"  [OBS Scenes] {obs_msg}")
        except Exception:
            pass
        obs = _prompt_obs_config(reset=args.reset_obs)
        if args.no_cv:
            cmd.append("--no-cv")
        if obs.get("enabled"):
            cmd.extend([
                "--obs-host",
                str(obs.get("host") or "127.0.0.1"),
                "--obs-port",
                str(obs.get("port") or 4455),
                "--obs-password",
                str(obs.get("password") or ""),
            ])
        open_urls = [f"http://127.0.0.1:{args.port}/companion"]
        print("  [Ready] Opening Companion Deck — follow the green NEXT STEP bar at the top!")
        print("          Tip: In OBS, make sure 'Start Replay Buffer' is ON for Instant Replays & Montage.")
    else:
        cmd.extend(["--speed", "1.0"])
        open_urls = [
            f"http://127.0.0.1:{args.port}/companion",
            f"http://127.0.0.1:{args.port}/overlay?preview=1",
        ]

    t = threading.Thread(
        target=_open_browser_when_ready,
        args=(open_urls, f"http://127.0.0.1:{args.port}/api/state"),
        daemon=True,
    )
    t.start()

    try:
        return subprocess.call(cmd, cwd=str(ROOT))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
