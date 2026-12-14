"""CLI entrypoint for Demon Broadcast (`python -m broadcast`)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import Optional, Sequence

from broadcast.server.app import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_SIM_PATH,
    BroadcastServerApp,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m broadcast",
        description="Demon Broadcast — Worlds-level LoL spectator overlay, auto-director & OBS replay server",
    )
    parser.add_argument(
        "--mode",
        choices=("sim", "live"),
        default="sim",
        help="Run mode: 'sim' (deterministic JSONL replay) or 'live' (local Spectator API + Screen CV)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8789,
        help="Single HTTP + WebSocket port (default: 8789)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Match config JSON path (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--sim-file",
        type=Path,
        default=DEFAULT_SIM_PATH,
        help=f"Simulation JSONL path for --mode sim (default: {DEFAULT_SIM_PATH})",
    )
    parser.add_argument(
        "--speed",
        type=float,
        default=1.0,
        help="Initial playback speed multiplier for --mode sim (default: 1.0)",
    )
    parser.add_argument(
        "--obs-host",
        default=None,
        help="Enable live OBS WebSocket v5 connection on this host (default: MockOBSClient)",
    )
    parser.add_argument(
        "--obs-port",
        type=int,
        default=None,
        help="OBS WebSocket v5 port (default: 4455)",
    )
    parser.add_argument(
        "--obs-password",
        default=None,
        help="OBS WebSocket v5 password",
    )
    parser.add_argument(
        "--no-cv",
        action="store_true",
        help="Disable screen-capture CV in --mode live (Live Client Data API only)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity (default: INFO)",
    )
    return parser


def _print_banner(app: BroadcastServerApp) -> None:
    base = f"http://{app.host}:{app.bound_port}"
    ws_url = f"ws://{app.host}:{app.bound_port}/ws/broadcast"
    obs_label = (
        f"OBS WS ws://{app.config.obs.host}:{app.config.obs.port}"
        if app.config.obs.enabled
        else "MockOBSClient (offline-safe)"
    )
    lines = [
        "",
        "==================================================================",
        f"  SHARK GAMING-LIGAEN BROADCAST  |  MODE: {app.mode.upper()}  |  {app.config.blue_team.tag} vs {app.config.red_team.tag}",
        "==================================================================",
        f"  Companion Deck : {base}/companion",
        f"  Pre-Game Desk  : {base}/pregame  (preview: {base}/pregame?preview=1)",
        f"  Draft Overlay  : {base}/draft    (skins: ?skin=frame | ?skin=bottom)",
        f"  Loading Screen : {base}/loading  (preview: {base}/loading?preview=1)",
        f"  Live Overlay   : {base}/overlay  (preview: {base}/overlay?preview=1)",
        f"  Replay HUD     : {base}/replay-hud",
        f"  Post-Game Flow : {base}/postgame (preview: {base}/postgame?preview=1)",
        f"  WebSocket Bus  : {ws_url}",
        f"  OBS Automation : {obs_label}",
        "  Press Ctrl+C to stop.",
        "==================================================================",
        "",
    ]
    print("\n".join(lines), flush=True)


async def _run_async(args: argparse.Namespace) -> int:
    app = BroadcastServerApp(
        mode=args.mode,
        host=args.host,
        port=args.port,
        config_path=args.config,
        sim_file=args.sim_file,
        obs_host=args.obs_host,
        obs_port=args.obs_port,
        obs_password=args.obs_password,
        speed=args.speed,
        enable_cv=not args.no_cv,
    )

    await app.start()
    _print_banner(app)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except (NotImplementedError, RuntimeError):
                # Windows event loops do not support add_signal_handler; KeyboardInterrupt handles Ctrl+C.
                pass

    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await app.stop()
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        return asyncio.run(_run_async(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
