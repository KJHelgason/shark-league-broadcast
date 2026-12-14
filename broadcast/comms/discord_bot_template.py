"""Standalone Discord Team Voice Comms Recorder Bot Template (py-cord WaveSink).

PURPOSE:
    Joins Whisky's private Discord voice channel **server-muted** (never speaks,
    never leaks audio to the live stream!) and records per-speaker WAV files +
    ``comms_sync.json`` directly into ``recordings/comms/<match_id>/`` so
    :class:`broadcast.comms.recorder.DiscordCommsRecorder` (``mode="discord_bot"``)
    automatically slices fight & funny-moment comms into the post-game montage!

SETUP ON STREAMING PC:
    1. Create a Discord Bot at https://discord.com/developers/applications
       - Enable Voice permissions (Connect, Speak=off/muted) + Message Content Intent.
       - Invite it to Whisky's team Discord server.
    2. Install py-cord with voice support in a dedicated env (NOT needed for offline sim):
           pip install "py-cord[voice]" PyNaCl
    3. Set environment variables:
           set DISCORD_BOT_TOKEN=your_bot_token_here
           set COMMS_OUTPUT_DIR=recordings\\comms
           set BROADCAST_API_URL=http://127.0.0.1:8789
    4. Run:
           python broadcast/comms/discord_bot_template.py
    5. In Discord, type:
           !comms join <match_id>   -> bot joins your VC muted & starts per-speaker WAV recording
           !comms funny [note]      -> bookmarks a funny moment at current game clock
           !comms stop              -> finalizes per-speaker WAVs for MontageBuilder

PRIVACY & STREAM SAFETY:
    - Always inform all 5 players before recording voice comms!
    - Recorded audio stays 100% local on disk and is ONLY played after the game
      ends during the Post-Game Highlights + Comms Montage.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional

try:
    import discord
    from discord.ext import commands
    from discord.sinks import WaveSink
except ImportError:  # pragma: no cover - optional runtime dependency on streaming PC
    discord = None  # type: ignore[assignment]
    commands = None  # type: ignore[assignment]
    WaveSink = None  # type: ignore[assignment]


OUTPUT_ROOT = Path(os.environ.get("COMMS_OUTPUT_DIR", "recordings/comms"))
BROADCAST_API_URL = os.environ.get("BROADCAST_API_URL", "http://127.0.0.1:8789").rstrip("/")


def write_sync_manifest(
    match_dir: Path,
    match_id: str,
    recording_start_wall_ms: int,
    t_game_start_wall_ms: Optional[int] = None,
    speakers: Optional[Dict[str, str]] = None,
) -> Path:
    """Write comms_sync.json aligning per-speaker WAV files to game clock."""
    match_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "match_id": match_id,
        "mode": "discord_bot",
        "recording_start_wall_ms": recording_start_wall_ms,
        "t_game_start_wall_ms": t_game_start_wall_ms or recording_start_wall_ms,
        "speakers": speakers or {},
        "stream_track_isolated": True,
    }
    sync_path = match_dir / "comms_sync.json"
    tmp = sync_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, sync_path)
    return sync_path


def _sanitize_filename(name: str) -> str:
    clean = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(name or "speaker"))
    return clean.strip("_") or "speaker"


def build_bot() -> Any:
    """Construct the py-cord Discord voice recorder bot instance."""
    if discord is None or commands is None or WaveSink is None:
        raise RuntimeError(
            "py-cord with voice support is required to run the Discord comms bot. "
            'Install it on your streaming PC via: pip install "py-cord[voice]" PyNaCl'
        )

    intents = discord.Intents.default()
    intents.message_content = True
    intents.voice_states = True
    bot = commands.Bot(command_prefix="!", intents=intents)

    active_sessions: Dict[int, Dict[str, Any]] = {}

    async def on_recording_finished(sink: Any, channel: Any, *args: Any) -> None:
        guild_id = channel.guild.id
        meta = active_sessions.pop(guild_id, None) or {}
        match_id = str(meta.get("match_id") or f"match_{int(time.time())}")
        match_dir = OUTPUT_ROOT / _sanitize_filename(match_id)
        match_dir.mkdir(parents=True, exist_ok=True)

        speaker_map: Dict[str, str] = {}
        saved_count = 0
        for user_id, audio_data in sink.audio_data.items():
            member = channel.guild.get_member(user_id)
            display = member.display_name if member else f"player_{user_id}"
            fname = f"{_sanitize_filename(display)}.wav"
            out_path = match_dir / fname
            audio_data.file.seek(0)
            out_path.write_bytes(audio_data.file.read())
            speaker_map[str(user_id)] = display
            saved_count += 1

        write_sync_manifest(
            match_dir=match_dir,
            match_id=match_id,
            recording_start_wall_ms=int(meta.get("recording_start_wall_ms") or int(time.time() * 1000)),
            t_game_start_wall_ms=meta.get("t_game_start_wall_ms"),
            speakers=speaker_map,
        )
        await channel.send(
            f"Saved **{saved_count}** isolated per-speaker comms WAVs to `{match_dir}` for post-game montage."
        )

    @bot.group(name="comms", invoke_without_command=True)
    async def comms_group(ctx: Any) -> None:
        await ctx.send("Usage: `!comms join <match_id>` | `!comms funny [label]` | `!comms stop`")

    @comms_group.command(name="join")
    async def comms_join(ctx: Any, match_id: str = "whisky_game") -> None:
        if not ctx.author.voice or not ctx.author.voice.channel:
            await ctx.send("Join Whisky's voice channel first before running `!comms join`.")
            return
        vc = await ctx.author.voice.channel.connect()
        # Self-mute immediately so the bot NEVER transmits audio
        await ctx.guild.change_voice_state(channel=ctx.author.voice.channel, self_mute=True, self_deaf=False)
        now_ms = int(time.time() * 1000)
        active_sessions[ctx.guild.id] = {
            "match_id": match_id,
            "recording_start_wall_ms": now_ms,
            "t_game_start_wall_ms": now_ms,
        }
        write_sync_manifest(OUTPUT_ROOT / _sanitize_filename(match_id), match_id, now_ms)
        vc.start_recording(WaveSink(), on_recording_finished, ctx.channel)
        await ctx.send(
            f"Recording isolated per-speaker comms for `{match_id}` (OFF-STREAM ONLY). "
            "Use `!comms funny` to mark funny moments and `!comms stop` after Nexus."
        )

    @comms_group.command(name="funny")
    async def comms_funny(ctx: Any, *, label: str = "Funny Discord Comms") -> None:
        try:
            import requests

            requests.post(
                f"{BROADCAST_API_URL}/api/command",
                json={"action": "mark_funny_moment", "payload": {"label": label}},
                timeout=1.0,
            )
            await ctx.send(f"Bookmarked funny comms moment: **{label}**")
        except Exception as exc:
            await ctx.send(f"Could not reach Broadcast Director API ({exc}).")

    @comms_group.command(name="stop")
    async def comms_stop(ctx: Any) -> None:
        vc = ctx.guild.voice_client
        if not vc:
            await ctx.send("Not currently recording in a voice channel.")
            return
        vc.stop_recording()
        await vc.disconnect()

    return bot


def main() -> None:
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Set DISCORD_BOT_TOKEN environment variable before starting the comms bot.")
    bot = build_bot()
    bot.run(token)


if __name__ == "__main__":
    main()
