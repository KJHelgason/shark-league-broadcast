"""Automated Post-Game Highlights + Discord Comms Montage Builder.

Selects and deduplicates the top 3-5 moments from a completed game (combining
``FightSummary`` teamfights, solo/objective highlights, ``CommsExcitementDetector``
funny-comms bursts, and manual ``F8`` caster marks — always reserving at least
one funny comms moment when present).

For every selected moment:
  - Slices (or synthesizes in ``sim`` mode) the aligned Discord team-comms audio
    with broadcast radio EQ & fade-in/out into:
        ``broadcast/.runtime/montage/<match_id>/<moment_id>.wav``
  - Populates ``HighlightMoment.comms_audio_url = "/api/comms/clip/<moment_id>.wav"``
    and 64-bar ``waveform_peaks`` for the ``/postgame`` montage UI visualizer.
  - If ``ffmpeg`` is available on PATH AND real archived video clip files exist
    for the moments, also stitches ``montage_game<N>.mp4`` (1080p, game audio
    ducked ``-12 dB`` beneath boosted team comms) for OBS ``Scene_Montage``.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

from broadcast.comms.excitement import CommsPeak
from broadcast.comms.recorder import DiscordCommsRecorder, ManualFunnyMark
from broadcast.schema import FightSummary, HighlightMoment

WORKTREE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RUNTIME_MONTAGE_DIR = WORKTREE_ROOT / "broadcast" / ".runtime" / "montage"

# Realistic default comms transcripts for offline sim / untagged highlights
_DEFAULT_TRANSCRIPTS: Dict[str, List[str]] = {
    "funny_comms": [
        '"Wait did he just Flash into the raptor pit?! BRO NO WAY!" [4 players laughing]',
        '"Hold on I got the cannon... OK WORTH! TOTALLY WORTH!" [voice channel erupts]',
        '"Who pinged Baron at 14 minutes?! Oh wait that was me—" [team cracking up]',
    ],
    "steal": [
        '"GOING IN! SMITE READY— 1400! I GOT IT! I STOLE IT! RUN RUN RUN!"',
        '"NO WAY HE STOLE THAT! LET\'S GO!!"',
    ],
    "ace": [
        '"CLEAN ACE! END THE GAME! HIT NEXUS, HIT NEXUS! GG BOYS!"',
        '"FIVE FOR ZERO! PUSH MID RIGHT NOW— WE WIN!"',
    ],
    "baron": [
        '"BURN IT! BURN BARON! ZONE JUNGLER— SECURED! TURN ON THEM!"',
    ],
    "solo_kill": [
        '"SOLO KILL MID! HE\'S DEAD! NO FLASH, NO TP!"',
    ],
    "teamfight": [
        '"JINX NO FLASH! FOCUS BACKLINE— HUGE ENGAGE! NICE NICE NICE!"',
        '"LOOK AT THE FLANK! KILL CARRY, KILL CARRY— WE WIN THIS FIGHT!"',
    ],
}


def _safe_id(text: str) -> str:
    clean = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(text or "clip"))
    return clean.strip("_") or "clip"


def _fmt_mmss(sec: float) -> str:
    s = max(0, int(round(sec)))
    return f"{s // 60}:{s % 60:02d}"


@dataclass
class MontageResult:
    """Output of MontageBuilder.build()."""

    match_id: str
    game_number: int
    output_dir: Path
    highlights: List[HighlightMoment]
    manifest_path: Path
    montage_video_path: Optional[Path] = None
    montage_video_url: Optional[str] = None
    montage_clips: List[Dict[str, Any]] = field(default_factory=list)
    ffmpeg_used: bool = False


class MontageBuilder:
    """Builds playable Highlights + Synced Discord Comms reels during post-game debrief."""

    def __init__(
        self,
        recorder: DiscordCommsRecorder,
        *,
        runtime_root: Optional[str | os.PathLike[str]] = None,
        duck_game_db: float = -12.0,
        default_clip_duration_s: float = 12.0,
        max_clips: int = 5,
        min_gap_s: float = 18.0,
    ) -> None:
        self.recorder = recorder
        self.runtime_root = Path(runtime_root) if runtime_root else DEFAULT_RUNTIME_MONTAGE_DIR
        self.duck_game_db = float(duck_game_db)
        self.default_clip_duration_s = float(default_clip_duration_s)
        self.max_clips = max(1, int(max_clips))
        self.min_gap_s = float(min_gap_s)
        self.ffmpeg_path: Optional[str] = shutil.which("ffmpeg")
        self.ffprobe_path: Optional[str] = shutil.which("ffprobe")

    def build(
        self,
        *,
        match_id: str,
        game_number: int = 1,
        fights: Optional[Sequence[FightSummary]] = None,
        extra_highlights: Optional[Sequence[HighlightMoment]] = None,
        archived_clips: Optional[Dict[str, str]] = None,
        detected_peaks: Optional[Sequence[CommsPeak]] = None,
        manual_marks: Optional[Sequence[ManualFunnyMark]] = None,
        combat_intensity_fn: Optional[Callable[[float], float]] = None,
        clip_duration_s: Optional[float] = None,
        include_comms: bool = True,
        include_funny: bool = True,
    ) -> MontageResult:
        """Select top moments, optionally compile EQ'd comms WAVs + waveforms, and stitch MP4."""
        clip_dur = float(clip_duration_s or self.default_clip_duration_s)
        out_dir = self.runtime_root / _safe_id(match_id)
        out_dir.mkdir(parents=True, exist_ok=True)
        use_comms = bool(include_comms) and bool(getattr(self.recorder, "enabled", True))
        use_funny = bool(include_funny) and bool(getattr(self.recorder, "funny_enabled", True))
        arch_lookup = dict(archived_clips or {})

        # 1. Gather all candidate HighlightMoments
        candidates: List[HighlightMoment] = []
        extra_by_id: Dict[str, HighlightMoment] = {}

        # 1a. Existing/extra highlights (e.g., from ShowFlowController or sim FunnyComms events)
        for h in extra_highlights or []:
            if not use_funny and h.kind == "funny_comms":
                continue
            hm = h.model_copy(deep=True)
            if not hm.video_clip_path and hm.moment_id in arch_lookup:
                hm.video_clip_path = arch_lookup[hm.moment_id]
            candidates.append(hm)
            extra_by_id[hm.moment_id] = hm

        # 1b. Recorded FightSummary objects (attach matching archived clip if available)
        for idx, f in enumerate(fights or []):
            raw_fid = str(f.fight_id or f"fight_{idx+1}")
            # Avoid duplicating a fight already present in extra_highlights with the same fight_id
            if raw_fid in extra_by_id:
                continue
            kind: Any = "teamfight"
            tag = (f.objective_tag or "").upper()
            mk = (f.multikill_tag or "").upper()
            if "STEAL" in tag:
                kind = "steal"
            elif "ACE" in mk or (f.kills_blue >= 5 or f.kills_red >= 5):
                kind = "ace"
            elif "BARON" in tag:
                kind = "baron"
            elif (f.kills_blue + f.kills_red) <= 1 and f.duration_s <= 8.0:
                kind = "solo_kill"

            title = self._fight_title(f, kind)
            subtitle = f"{_fmt_mmss(f.t_start_s)} · {f.kills_blue}-{f.kills_red} kills · {f.gold_swing_blue:+,}g"
            dur = max(8.0, min(max(clip_dur, 14.0), float(f.duration_s) + 5.0))
            fight_speakers = [
                r.display_name for r in (f.players or []) if getattr(r, "display_name", "")
            ][:3]
            vpath = arch_lookup.get(raw_fid)
            candidates.append(
                HighlightMoment(
                    moment_id=_safe_id(f"g{game_number}_{raw_fid}"),
                    t_start_s=max(0.0, float(f.t_start_s) - 1.5),
                    t_end_s=float(f.t_start_s) - 1.5 + dur,
                    kind=kind,
                    title=title,
                    subtitle=subtitle,
                    score=round(max(0.1, float(f.highlight_score or 0.75)), 3),
                    duration_s=round(dur, 1),
                    video_clip_path=vpath,
                    comms_speakers=fight_speakers if use_comms else [],
                    comms_transcript="",
                )
            )

        # 1c. Automatic excitement/funny-comms scan from DiscordCommsRecorder
        if use_funny:
            peaks = (
                list(detected_peaks)
                if detected_peaks is not None
                else (
                    self.recorder.scan_for_excitement_peaks(combat_intensity_fn=combat_intensity_fn)
                    if use_comms
                    else []
                )
            )
            for idx, pk in enumerate(peaks):
                if not pk.is_funny_candidate:
                    continue
                dur = max(6.0, min(clip_dur, pk.t_end_s - pk.t_start_s))
                candidates.append(
                    HighlightMoment(
                        moment_id=_safe_id(f"g{game_number}_funny_auto_{idx+1}"),
                        t_start_s=pk.t_start_s,
                        t_end_s=pk.t_start_s + dur,
                        kind="funny_comms",
                        title="FUNNY COMMS MOMENT",
                        subtitle=f"{_fmt_mmss(pk.t_peak_s)} · +{pk.contrast_db:.1f} dB burst · {pk.overlap_speakers} speakers",
                        score=round(0.65 + 0.35 * (pk.funny_score / 100.0), 3),
                        duration_s=round(dur, 1),
                        comms_speakers=list(pk.speakers) if use_comms else [],
                        comms_transcript="",
                    )
                )

            # 1d. Manual F8 caster funny marks (always high priority when funny_moments ON!)
            marks = list(manual_marks) if manual_marks is not None else list(self.recorder.manual_marks)
            for idx, mk in enumerate(marks):
                t0 = max(0.0, mk.t_game_s - 4.0)
                dur = min(clip_dur, 10.0)
                candidates.append(
                    HighlightMoment(
                        moment_id=_safe_id(f"g{game_number}_funny_mark_{idx+1}"),
                        t_start_s=t0,
                        t_end_s=t0 + dur,
                        kind="funny_comms",
                        title=mk.label.upper() if mk.label else "FUNNY COMMS MOMENT",
                        subtitle=f"{_fmt_mmss(mk.t_game_s)} · Caster F8 Bookmark",
                        score=0.96,
                        duration_s=round(dur, 1),
                        comms_speakers=list(mk.speakers) if use_comms else [],
                        comms_transcript="",
                    )
                )

        # 2. Select & deduplicate top 3-5 moments (reserving >= 1 funny_comms only when use_funny=True)
        selected = self._select_top_moments(candidates, reserve_funny=use_funny)

        # 3. Ensure unique moment_ids, optionally slice/synthesize EQ'd comms WAVs & 64-bar waveforms
        compiled: List[HighlightMoment] = []
        used_ids: set[str] = set()

        for idx, mom in enumerate(selected):
            base_id = _safe_id(mom.moment_id or f"g{game_number}_clip_{idx+1}")
            mid = base_id
            suffix = 2
            while mid in used_ids:
                mid = f"{base_id}_{suffix}"
                suffix += 1
            used_ids.add(mid)
            mom.moment_id = mid

            if use_comms:
                wav_path = out_dir / f"{mid}.wav"
                extracted = self.recorder.extract_comms_clip(
                    mom.t_start_s,
                    mom.t_end_s,
                    wav_path,
                    style=mom.kind,
                    seed=100 + game_number * 31 + idx * 17,
                )
                if extracted is not None:
                    saved_wav, peaks_64, heard_speakers = extracted
                    if saved_wav is not None and saved_wav.exists():
                        mom.comms_audio_url = f"/api/comms/clip/{mid}.wav"
                    mom.waveform_peaks = peaks_64
                    if not mom.comms_speakers:
                        mom.comms_speakers = heard_speakers
                    if not mom.comms_transcript:
                        pool = _DEFAULT_TRANSCRIPTS.get(mom.kind, _DEFAULT_TRANSCRIPTS["teamfight"])
                        mom.comms_transcript = pool[idx % len(pool)]
                else:
                    mom.comms_audio_url = None
                    mom.waveform_peaks = []
                    mom.comms_speakers = []
                    mom.comms_transcript = ""
            else:
                # No-Comms Mode: pure gameplay highlight reel with zero audio/waveform clutter
                mom.comms_audio_url = None
                mom.waveform_peaks = []
                mom.comms_speakers = []
                mom.comms_transcript = ""

            # Populate browser-playable HTTP /api/clips/<filename> URL whenever a real archived clip exists
            if mom.video_clip_path and not mom.video_url:
                try:
                    cp = Path(str(mom.video_clip_path))
                    if cp.is_file() and cp.stat().st_size > 1024:
                        mom.video_url = f"/api/clips/{quote(cp.name, safe='')}"
                except OSError:
                    pass

            mom.duration_s = round(max(6.0, min(20.0, mom.t_end_s - mom.t_start_s if mom.t_end_s > mom.t_start_s else mom.duration_s)), 1)
            compiled.append(mom)

        # 4. Optional ffmpeg action-tail trim & stitch (ONLY when ffmpeg is available AND real OBS clips exist)
        mp4_path: Optional[Path] = None
        mp4_url: Optional[str] = None
        ffmpeg_used = False
        trimmed_urls: Dict[str, str] = {}
        video_clips = [
            m
            for m in compiled
            if m.video_clip_path
            and Path(m.video_clip_path).is_file()
            and Path(m.video_clip_path).stat().st_size > 1024
        ]
        ffmpeg_bin = self.ffmpeg_path
        build_tag = int(time.time())
        if ffmpeg_bin and video_clips:
            # Remove stale clips/montage MP4s from previous builds of the same match_id
            for old_f in list(out_dir.glob("*.mp4")):
                try:
                    old_f.unlink()
                except OSError:
                    pass
            target_mp4 = out_dir / f"montage_game{game_number}_{build_tag}.mp4"
            stitched_ok, seg_map = self._stitch_ffmpeg_montage(
                ffmpeg_bin,
                video_clips,
                out_dir,
                target_mp4,
                include_comms=use_comms,
                build_tag=build_tag,
            )
            for mid, seg_path in seg_map.items():
                if seg_path.is_file() and seg_path.stat().st_size > 1024:
                    trimmed_urls[mid] = f"/api/montage/{quote(seg_path.name, safe='')}"
            if trimmed_urls:
                for m in compiled:
                    if m.moment_id in trimmed_urls:
                        m.video_url = trimmed_urls[m.moment_id]
                ffmpeg_used = True
            if stitched_ok and target_mp4.is_file() and target_mp4.stat().st_size > 1024:
                mp4_path = target_mp4
                mp4_url = f"/api/montage/{quote(target_mp4.name, safe='')}"
                ffmpeg_used = True
            else:
                try:
                    if target_mp4.exists():
                        target_mp4.unlink()
                except Exception:
                    pass

        # Build sequential HTTP clip playlist (trimmed /api/montage/clip_*.mp4 when ffmpeg ran,
        # or /api/clips/<file> + seek_from_end_s fallback when ffmpeg is unavailable)
        montage_clips: List[Dict[str, Any]] = [
            {
                "moment_id": m.moment_id,
                "url": m.video_url,
                "title": m.title,
                "subtitle": m.subtitle,
                "t_start_s": m.t_start_s,
                "duration_s": m.duration_s,
                "seek_from_end_s": m.duration_s,
                "is_trimmed_segment": m.moment_id in trimmed_urls,
                "kind": m.kind,
                "comms_audio_url": m.comms_audio_url,
            }
            for m in compiled
            if m.video_url
        ]

        # 5. Write manifest.json for server/UI inspection
        manifest_path = out_dir / "manifest.json"
        manifest = {
            "match_id": match_id,
            "game_number": game_number,
            "include_comms": use_comms,
            "include_funny": use_funny,
            "ffmpeg_used": ffmpeg_used,
            "montage_video_url": mp4_url,
            "montage_clips": montage_clips,
            "highlights": [m.model_dump() for m in compiled],
        }
        tmp = manifest_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, manifest_path)

        return MontageResult(
            match_id=match_id,
            game_number=game_number,
            output_dir=out_dir,
            highlights=compiled,
            manifest_path=manifest_path,
            montage_video_path=mp4_path,
            montage_video_url=mp4_url,
            montage_clips=montage_clips,
            ffmpeg_used=ffmpeg_used,
        )

    def resolve_clip_wav(self, moment_id: str, match_id: Optional[str] = None) -> Optional[Path]:
        """Safely resolve a compiled comms WAV path for `GET /api/comms/clip/<moment_id>.wav`."""
        clean_name = _safe_id(moment_id.removesuffix(".wav"))
        if not clean_name:
            return None
        search_dirs: List[Path] = []
        if match_id:
            search_dirs.append(self.runtime_root / _safe_id(match_id))
        if self.runtime_root.is_dir():
            # Search newest montage folders first
            subdirs = sorted(
                (p for p in self.runtime_root.iterdir() if p.is_dir()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for sd in subdirs:
                if sd not in search_dirs:
                    search_dirs.append(sd)

        for d in search_dirs:
            candidate = (d / f"{clean_name}.wav").resolve()
            try:
                candidate.relative_to(self.runtime_root.resolve())
            except ValueError:
                continue
            if candidate.is_file():
                return candidate
        return None

    def resolve_montage_video(self, filename: str, match_id: Optional[str] = None) -> Optional[Path]:
        """Safely resolve a stitched MP4 path for `GET /api/montage/<filename>`."""
        clean_base = Path(filename).name
        if not clean_base or ".." in filename or not clean_base.lower().endswith(".mp4"):
            return None
        search_dirs: List[Path] = []
        if match_id:
            search_dirs.append(self.runtime_root / _safe_id(match_id))
        if self.runtime_root.is_dir():
            for sd in sorted(self.runtime_root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
                if sd.is_dir() and sd not in search_dirs:
                    search_dirs.append(sd)
        for d in search_dirs:
            candidate = (d / clean_base).resolve()
            try:
                candidate.relative_to(self.runtime_root.resolve())
            except ValueError:
                continue
            if candidate.is_file():
                return candidate
        return None

    @staticmethod
    def _has_real_video(mom: HighlightMoment) -> bool:
        if not mom.video_clip_path:
            return False
        try:
            p = Path(str(mom.video_clip_path))
            return p.is_file() and p.stat().st_size > 1024
        except OSError:
            return False

    def _select_top_moments(
        self,
        candidates: List[HighlightMoment],
        *,
        reserve_funny: bool = True,
    ) -> List[HighlightMoment]:
        """Select up to `max_clips` non-overlapping moments, preferring real video-backed plays."""
        if not candidates:
            return []

        has_any_video = any(self._has_real_video(c) for c in candidates)

        def sort_key(m: HighlightMoment) -> Tuple[int, float]:
            # When real OBS replay video clips exist, always prioritize recorded plays over clip-less entries
            vid_rank = 1 if (has_any_video and self._has_real_video(m)) else 0
            return (vid_rank, float(m.score))

        funny_cands = sorted(
            [c for c in candidates if c.kind == "funny_comms"],
            key=sort_key,
            reverse=True,
        )
        other_cands = sorted(
            [c for c in candidates if c.kind != "funny_comms"],
            key=sort_key,
            reverse=True,
        )

        chosen: List[HighlightMoment] = []

        def overlaps_chosen(mom: HighlightMoment) -> bool:
            for ex in chosen:
                if abs(mom.t_start_s - ex.t_start_s) < self.min_gap_s:
                    return True
            return False

        # Reserve top funny comms slot first when funny moments are enabled
        if reserve_funny and funny_cands:
            chosen.append(funny_cands[0])
            remaining_funny = funny_cands[1:]
        else:
            remaining_funny = funny_cands if reserve_funny else []

        # Fill remaining slots from highest-scoring action/funny highlights
        merged = sorted(other_cands + remaining_funny, key=sort_key, reverse=True)
        for cand in merged:
            if len(chosen) >= self.max_clips:
                break
            if not overlaps_chosen(cand):
                chosen.append(cand)

        # Present highlights in chronological game order (with funny moments woven naturally)
        chosen.sort(key=lambda m: m.t_start_s)
        return chosen

    @staticmethod
    def _fight_title(f: FightSummary, kind: str) -> str:
        if kind == "ace":
            return "GAME-WINNING ACE" if f.t_start_s >= 1500 else "CLEAN TEAM ACE"
        if kind == "steal":
            return f"{(f.objective_tag or 'OBJECTIVE').upper()} STEAL"
        if kind == "baron":
            return "BARON PIT CLASH"
        if kind == "solo_kill":
            return "SOLO OUTPLAY"
        if f.objective_tag:
            return f"{f.objective_tag.upper()} TEAMFIGHT"
        return "DECISIVE TEAMFIGHT"

    def _probe_video_duration_s(self, vid: Path) -> Optional[float]:
        """Probe exact media duration in seconds via ffprobe so rolling replay buffers seek to the action tail."""
        probe_bin = self.ffprobe_path or shutil.which("ffprobe")
        if not probe_bin:
            return None
        try:
            proc = subprocess.run(
                [
                    probe_bin,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "json",
                    str(vid),
                ],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                dur = float(json.loads(proc.stdout).get("format", {}).get("duration", 0.0) or 0.0)
                if dur > 0.5:
                    return dur
        except Exception:
            pass
        return None

    @staticmethod
    def compute_action_tail_trim(file_dur_s: Optional[float], clip_dur_s: float) -> Tuple[float, float]:
        """Compute (seek_start_s, window_s) capturing the END of a rolling OBS replay buffer.

        OBS saves the LAST 45s of live gameplay at ``t_end + 3s``. The actual kill/teamfight
        lives in the final ``window_s`` seconds of the MP4 — NEVER at ``t = 0.0s`` (which is
        35-45 seconds before the play started).
        """
        win_s = max(7.0, min(18.0, float(clip_dur_s or 12.0)))
        if file_dur_s is None or file_dur_s <= 0.5:
            return 0.0, win_s
        if file_dur_s <= win_s + 1.0:
            return 0.0, round(file_dur_s, 2)
        seek_s = max(0.0, round(file_dur_s - win_s, 2))
        return seek_s, round(win_s, 2)

    def _stitch_ffmpeg_montage(
        self,
        ffmpeg_bin: str,
        clips: Sequence[HighlightMoment],
        out_dir: Path,
        target_mp4: Path,
        *,
        include_comms: bool = True,
        build_tag: int = 0,
    ) -> Tuple[bool, Dict[str, Path]]:
        """Trim each OBS replay buffer to its action tail and stitch into a 1080p MP4.

        Returns ``(stitched_ok, seg_map)`` where ``seg_map[moment_id]`` is the standalone
        trimmed MP4 segment for synchronized per-clip playback in ``/postgame``.
        """
        segment_paths: List[Path] = []
        seg_map: Dict[str, Path] = {}
        duck_factor = 10.0 ** (self.duck_game_db / 20.0)
        tag = build_tag or int(time.time())
        try:
            for idx, clip in enumerate(clips):
                vid = Path(str(clip.video_clip_path))
                wav = out_dir / f"{clip.moment_id}.wav"
                seg_out = out_dir / f"clip_{idx}_{_safe_id(clip.moment_id)}_{tag}.mp4"
                file_dur = self._probe_video_duration_s(vid)
                seek_s, win_s = self.compute_action_tail_trim(file_dur, clip.duration_s)
                seek_args = ["-ss", f"{seek_s:.2f}"] if seek_s > 0.25 else []
                if include_comms and wav.is_file():
                    cmd = [
                        ffmpeg_bin,
                        "-y",
                        *seek_args,
                        "-i",
                        str(vid),
                        "-i",
                        str(wav),
                        "-filter_complex",
                        f"[0:a]volume={duck_factor:.3f}[ga];[1:a]volume=1.35[ca];[ga][ca]amix=inputs=2:duration=shortest[aout]",
                        "-map",
                        "0:v:0",
                        "-map",
                        "[aout]",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "veryfast",
                        "-s",
                        "1920x1080",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "192k",
                        "-t",
                        f"{win_s:.2f}",
                        "-movflags",
                        "+faststart",
                        str(seg_out),
                    ]
                else:
                    cmd = [
                        ffmpeg_bin,
                        "-y",
                        *seek_args,
                        "-i",
                        str(vid),
                        "-c:v",
                        "libx264",
                        "-preset",
                        "veryfast",
                        "-s",
                        "1920x1080",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "192k",
                        "-t",
                        f"{win_s:.2f}",
                        "-movflags",
                        "+faststart",
                        str(seg_out),
                    ]
                proc = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
                if proc.returncode == 0 and seg_out.is_file() and seg_out.stat().st_size > 1024:
                    segment_paths.append(seg_out)
                    seg_map[clip.moment_id] = seg_out
                    clip.duration_s = round(win_s, 1)

            if not segment_paths:
                return False, seg_map

            concat_list = out_dir / "_concat.txt"
            concat_list.write_text(
                "\n".join(f"file '{p.resolve().as_posix()}'" for p in segment_paths) + "\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(concat_list),
                    "-c",
                    "copy",
                    "-movflags",
                    "+faststart",
                    str(target_mp4),
                ],
                capture_output=True,
                timeout=60,
                check=False,
            )
            ok = proc.returncode == 0 and target_mp4.is_file() and target_mp4.stat().st_size > 1024
            return ok, seg_map
        except Exception:
            return False, seg_map
