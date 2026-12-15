"""Simulate yesterday's real AaB CDEFG vs Whisky drafts (from drafter.lol/draft/u-jcPjza)
live against a running 2_START_LIVE.bat server (:8787) so you can test the FULL flow
with your real .rofl replays in OBS:

  Pre-Game -> Animated Live Draft (with VO + SFX + Fearless) -> Auto Loading Screen ->
  Open your .rofl replay -> Auto Live HUD + Auto-Cam + Replays -> Post-Game!

Usage:
  .venv\\Scripts\\python.exe tools\\simulate_live_draft.py --game 1
  .venv\\Scripts\\python.exe tools\\simulate_live_draft.py --game 2 --step-s 1.8
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Tuple

# Exact picks & bans from yesterday's live match (https://drafter.lol/draft/u-jcPjza)
# Game 1: AaB CDEFG (Blue, 1st pick) vs Whisky (Red)
# Game 2: Whisky vs AaB CDEFG (exact 10 picks recovered from u-jcPjza fearlessPickHistory)
YESTERDAY_GAMES: Dict[int, Dict[str, Any]] = {
    1: {
        "blue_tag": "AaB",
        "red_tag": "WHSK",
        "first_pick": "blue",
        "fearless_prior": [],
        "steps": [
            # Ban Phase 1 (B1, R1, B2, R2, B3, R3)
            ("ban", "blue", "Lillia", None),
            ("ban", "red", "Jayce", None),
            ("ban", "blue", "Rumble", None),
            ("ban", "red", "Volibear", None),
            ("ban", "blue", "LeeSin", None),
            ("ban", "red", "Corki", None),
            # Pick Phase 1 (B1, R1, R2, B2, B3, R3)
            ("pick", "blue", "Syndra", 0),
            ("pick", "red", "Vi", 0),
            ("pick", "red", "Ahri", 1),
            ("pick", "blue", "MonkeyKing", 1),
            ("pick", "blue", "Gwen", 2),
            ("pick", "red", "Olaf", 2),
            # Ban Phase 2 (R4, B4, R5, B5)
            ("ban", "red", "Smolder", None),
            ("ban", "blue", "Yunara", None),
            ("ban", "red", "Rell", None),
            ("ban", "blue", "Kaisa", None),
            # Pick Phase 2 (R4, B4, B5, R5)
            ("pick", "red", "Zeri", 3),
            ("pick", "blue", "Lucian", 3),
            ("pick", "blue", "Yuumi", 4),
            ("pick", "red", "Lulu", 4),
        ],
    },
    2: {
        "blue_tag": "AaB",
        "red_tag": "WHSK",
        "first_pick": "blue",
        "fearless_prior": [
            "Syndra", "MonkeyKing", "Gwen", "Lucian", "Yuumi",
            "Vi", "Ahri", "Olaf", "Zeri", "Lulu",
        ],
        "steps": [
            # Ban Phase 1
            ("ban", "blue", "Rumble", None),
            ("ban", "red", "Jayce", None),
            ("ban", "blue", "LeeSin", None),
            ("ban", "red", "Corki", None),
            ("ban", "blue", "Kaisa", None),
            ("ban", "red", "Rell", None),
            # Pick Phase 1 (exact Game 2 picks from u-jcPjza)
            ("pick", "blue", "Varus", 0),
            ("pick", "red", "Nocturne", 0),
            ("pick", "red", "Jhin", 1),
            ("pick", "blue", "Skarner", 1),
            ("pick", "blue", "Akali", 2),
            ("pick", "red", "Orianna", 2),
            # Ban Phase 2
            ("ban", "red", "Nautilus", None),
            ("ban", "blue", "Ambessa", None),
            ("ban", "red", "Rakan", None),
            ("ban", "blue", "Sion", None),
            # Pick Phase 2
            ("pick", "red", "Alistar", 3),
            ("pick", "blue", "DrMundo", 3),
            ("pick", "blue", "Braum", 4),
            ("pick", "red", "Yone", 4),
        ],
    },
}


def post_cmd(base_url: str, action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    body = json.dumps({"action": action, "payload": payload}).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/command",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_simulation(base_url: str, game_num: int, step_s: float, swap_sides: bool = False) -> int:
    spec = YESTERDAY_GAMES[game_num]
    blue_tag = spec["red_tag"] if swap_sides else spec["blue_tag"]
    red_tag = spec["blue_tag"] if swap_sides else spec["red_tag"]

    print(f"[+] Connecting to live broadcast server at {base_url} ...")
    try:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/api/health", timeout=3.0) as r:
            if r.status != 200:
                print(f"[!] Server returned HTTP {r.status}. Start 2_START_LIVE.bat first!")
                return 1
    except Exception as exc:
        print(f"[!] Could not reach {base_url} ({exc}). Start 2_START_LIVE.bat first!")
        return 1

    print(f"[+] Setting up Game {game_num}: {blue_tag} (Blue) vs {red_tag} (Red)")
    post_cmd(base_url, "load_team_preset", {"side": "blue", "tag": blue_tag, "persist": False})
    post_cmd(base_url, "load_team_preset", {"side": "red", "tag": red_tag, "persist": False})
    post_cmd(
        base_url,
        "update_config",
        {
            "config": {
                "game_number": game_num,
                "first_pick_side": spec["first_pick"],
                "fearless_burned": list(spec["fearless_prior"]),
                "draft_source": {"mode": "manual", "drafter_lol_url": ""},
            },
            "persist": False,
        },
    )
    post_cmd(base_url, "draft_action", {"op": "reset"})
    post_cmd(base_url, "set_show_phase", {"phase": "draft"})
    time.sleep(max(0.8, step_s * 0.6))

    steps: List[Tuple[str, str, str, Any]] = spec["steps"]
    for idx, (op, side, champ, slot_idx) in enumerate(steps, start=1):
        eff_side = ("red" if side == "blue" else "blue") if swap_sides else side
        if op == "pick":
            # Hover briefly first, then lock in for authentic Worlds broadcast pacing!
            hover_payload: Dict[str, Any] = {"op": "hover", "side": eff_side, "champion": champ}
            if slot_idx is not None:
                hover_payload["slot_idx"] = slot_idx
            post_cmd(base_url, "draft_action", hover_payload)
            time.sleep(max(0.4, step_s * 0.45))

        lock_payload: Dict[str, Any] = {"op": op, "side": eff_side, "champion": champ}
        if slot_idx is not None:
            lock_payload["slot_idx"] = slot_idx
        post_cmd(base_url, "draft_action", lock_payload)
        print(f"  [{idx:02d}/20] {eff_side.upper():4s} {op.upper():4s} -> {champ}")
        time.sleep(max(0.5, step_s * (0.55 if op == "pick" else 0.85)))

    print("[+] Draft complete -> triggering COMPLETE + auto-cut to Loading Screen!")
    post_cmd(base_url, "draft_action", {"op": "set_phase", "phase": "COMPLETE", "countdown_s": 5.0})
    print("[+] Done! Open your League .rofl replay now — OBS will auto-cut to Scene_Live when the game loads.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Simulate yesterday's AaB vs Whisky draft against live server.")
    parser.add_argument("--game", type=int, choices=(1, 2), default=1, help="Game 1 or Game 2 from u-jcPjza")
    parser.add_argument("--port", type=int, default=8787, help="Running broadcast server port (default: 8787)")
    parser.add_argument("--step-s", type=float, default=2.0, help="Seconds per pick/ban step (default: 2.0)")
    parser.add_argument("--swap-sides", action="store_true", help="Swap Blue/Red sides if Whisky was Blue in Game 2")
    args = parser.parse_args()
    return run_simulation(f"http://127.0.0.1:{args.port}", args.game, args.step_s, swap_sides=args.swap_sides)


if __name__ == "__main__":
    raise SystemExit(main())
