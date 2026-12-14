"""Discord Team Voice Comms Recorder (strictly isolated from Stream Track 1).

NEVER routes team comms to the live broadcast stream! Supports four clean modes:
  - ``obs_track``: watches OBS dedicated Discord recording track / Source Record
    output folder and maintains ``comms_sync.json`` aligning ``wall_clock_start_ms``
    to ``t_game_s = 0.0``.
  - ``wav_folder``: imports Craig Bot / VB-Cable / multi-track WAVs from
    ``recordings/comms/``.
  - ``discord_bot``: consumes per-speaker WAVs + ``speakers.jsonl`` written by
    ``broadcast/comms/discord_bot_template.py``.
  - ``sim``: synthesizes crisp, realistic multi-cadence broadcast-radio voice
    comms WAV clips with ``wave`` + ``numpy``/``scipy`` so offline simulation and
    Chrome montage previews play real synchronized audio with real waveform peaks!
"""
from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

import numpy as np

from broadcast.comms.excitement import (
    CommsExcitementDetector,
    CommsPeak,
    apply_radio_comms_eq,
    compute_waveform_peaks,
    read_wav_mono_float,
    rms_dbfs,
    write_wav_mono_16bit,
)

CommsMode = Literal["obs_track", "wav_folder", "discord_bot", "sim"]


@dataclass
class ManualFunnyMark:
    """Caster F8 hotkey bookmark for a funny or hype Discord comms moment."""

    t_game_s: float
    label: str
    wall_ts_ms: int
    speakers: List[str] = field(default_factory=lambda: ["Whisky Comms"])


def synthesize_sim_comms_wav(
    out_wav_path: str | os.PathLike[str],
    *,
    duration_s: float = 10.0,
    style: str = "teamfight",
    seed: int = 42,
    sample_rate: int = 24000,
) -> Tuple[Path, List[float]]:
    """Synthesize a crisp, multi-speaker radio-cadence team-comms WAV clip for offline sim/demo.

    Produces harmonic formant-modulated speech bursts + subtle headset PTT clicks +
    laughter staccato bursts (for ``funny_comms``) or crescendo hype callouts (for
    ``teamfight`` / ``steal`` / ``ace``) so real audio plays in Chrome & OBS with
    expressive 64-bar waveform peaks.
    """
    rng = np.random.default_rng(int(seed))
    dur = max(2.5, min(25.0, float(duration_s)))
    n = int(round(dur * sample_rate))
    t = np.arange(n, dtype=np.float64) / float(sample_rate)
    audio = np.zeros(n, dtype=np.float64)

    # Subtle voice-channel noise floor (-44 dBFS)
    audio += rng.normal(0.0, 0.004, size=n)

    # Opening / closing headset radio squelch clicks (1.1 kHz short pip)
    for click_t in (0.08, dur - 0.14):
        c0 = max(0, int(click_t * sample_rate))
        c_len = int(0.032 * sample_rate)
        if c0 + c_len < n:
            ct = np.arange(c_len, dtype=np.float64) / float(sample_rate)
            env = np.sin(np.pi * ct / (c_len / sample_rate)) ** 2
            audio[c0 : c0 + c_len] += 0.18 * env * np.sin(2.0 * np.pi * 1120.0 * ct)

    def add_voice_phrase(
        start_s: float,
        length_s: float,
        f0_hz: float,
        gain: float,
        syllable_hz: float,
        excited: bool = False,
    ) -> None:
        i0 = max(0, int(start_s * sample_rate))
        i1 = min(n, int((start_s + length_s) * sample_rate))
        if i1 - i0 < 64:
            return
        lt = t[i0:i1] - start_s
        # Pitch glide + intonation
        pitch = f0_hz * (1.0 + (0.22 if excited else 0.09) * np.sin(2.0 * np.pi * (0.9 + rng.random()) * lt))
        phase = 2.0 * np.pi * np.cumsum(pitch) / float(sample_rate)
        # Vocal tract formant harmonics (1st, 2nd, 3rd, 5th) + breath noise
        voice = (
            0.55 * np.sin(phase)
            + 0.34 * np.sin(2.0 * phase + 0.4)
            + 0.22 * np.sin(3.0 * phase + 1.1)
            + 0.12 * np.sin(5.0 * phase + 0.2)
            + 0.08 * rng.normal(0.0, 1.0, size=lt.size)
        )
        # Syllabic amplitude cadence
        syl = 0.5 + 0.5 * np.sin(2.0 * np.pi * syllable_hz * lt + rng.uniform(0, 6.28))
        syl = np.power(np.clip(syl, 0.0, 1.0), 1.6 if style == "funny_comms" else 1.1)
        # Phrase envelope
        fade = min(int(0.06 * sample_rate), lt.size // 3)
        env = np.ones(lt.size, dtype=np.float64)
        if fade > 1:
            env[:fade] = np.linspace(0.0, 1.0, fade)
            env[-fade:] = np.linspace(1.0, 0.0, fade)
        audio[i0:i1] += gain * env * syl * voice

    # Multi-speaker callout cadence tailored to highlight kind
    if style == "funny_comms":
        # Setup line -> punchline -> overlapping multi-player laughter bursts!
        add_voice_phrase(0.25, 1.6, 148.0, 0.24, 3.8, excited=False)
        add_voice_phrase(1.95, 1.1, 182.0, 0.36, 4.5, excited=True)
        # Overlapping 4-player laughter ("ha-ha-ha" 5-6.5 Hz staccato)
        for spk_f0, delay, dur_l, g in (
            (210.0, 2.9, 3.6, 0.44),
            (162.0, 3.1, 3.4, 0.40),
            (245.0, 3.25, 3.1, 0.38),
            (138.0, 3.5, 2.8, 0.34),
        ):
            add_voice_phrase(delay, min(dur_l, dur - delay - 0.3), spk_f0, g, 5.8 + rng.uniform(-0.5, 0.8), excited=True)
        if dur > 7.2:
            add_voice_phrase(6.7, dur - 7.0, 175.0, 0.30, 4.2, excited=True)
    elif style in ("steal", "ace", "baron"):
        # Quiet tension -> explosive simultaneous hype shouts!
        add_voice_phrase(0.2, 1.8, 140.0, 0.22, 3.4, excited=False)
        add_voice_phrase(1.9, 1.4, 168.0, 0.35, 4.6, excited=True)
        for spk_f0, delay, g in ((220.0, 3.1, 0.52), (175.0, 3.2, 0.48), (255.0, 3.35, 0.45), (150.0, 3.5, 0.40)):
            add_voice_phrase(delay, min(3.8, dur - delay - 0.3), spk_f0, g, 4.8 + rng.uniform(-0.4, 0.9), excited=True)
        if dur > 7.5:
            add_voice_phrase(7.1, dur - 7.4, 190.0, 0.34, 4.0, excited=True)
    else:
        # Classic pro LoL target-calling ("JINX NO FLASH! FOCUS JINX! NICE NICE NICE!")
        phrases = [
            (0.20, 1.5, 152.0, 0.28, 4.2, False),
            (1.55, 1.9, 185.0, 0.40, 5.1, True),
            (2.85, 2.2, 215.0, 0.46, 5.5, True),
            (3.40, 1.9, 142.0, 0.38, 4.4, True),
            (5.10, 2.4, 205.0, 0.48, 5.0, True),
            (5.60, 2.0, 168.0, 0.40, 4.7, True),
        ]
        for st_s, ln_s, f0, g, shz, exc in phrases:
            if st_s + 0.4 < dur:
                add_voice_phrase(st_s, min(ln_s, dur - st_s - 0.25), f0, g, shz, excited=exc)

    processed = apply_radio_comms_eq(audio.astype(np.float32), sample_rate, fade_ms=160.0)
    saved_path = write_wav_mono_16bit(out_wav_path, processed, sample_rate=sample_rate)
    peaks = compute_waveform_peaks(processed, n_bars=64)
    return saved_path, peaks


class DiscordCommsRecorder:
    """Manages off-stream Discord voice comms recording, sync alignment, and clip slicing."""

    def __init__(
        self,
        mode: CommsMode = "obs_track",
        recordings_dir: str | os.PathLike[str] = "recordings/comms",
        *,
        funny_threshold_db: float = 9.0,
        enabled: bool = True,
        funny_enabled: bool = True,
        worktree_root: Optional[Path] = None,
    ) -> None:
        self.root = Path(worktree_root) if worktree_root else Path(__file__).resolve().parents[2]
        self.mode: CommsMode = mode
        rec_p = Path(recordings_dir)
        self.recordings_dir: Path = rec_p if rec_p.is_absolute() else (self.root / rec_p)
        self.funny_threshold_db: float = float(funny_threshold_db)
        self.enabled: bool = bool(enabled)
        self.funny_enabled: bool = bool(funny_enabled)

        self.active: bool = False
        self.match_id: str = ""
        self.t_game_start_wall_ms: int = 0
        self.recording_start_wall_ms: int = 0
        self.manual_marks: List[ManualFunnyMark] = []
        self._last_level_db: float = -60.0
        self._sim_clock_s: float = 0.0
        self._sim_combat_intensity: float = 0.0
        self._detected_funny_count: int = 0
        self._detector = CommsExcitementDetector(funny_threshold_db=self.funny_threshold_db)

    def set_enabled(
        self,
        enabled: bool,
        *,
        funny_enabled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Toggle Discord comms recording and/or funny-moment tracking live."""
        self.enabled = bool(enabled)
        if funny_enabled is not None:
            self.funny_enabled = bool(funny_enabled)
        if not self.enabled:
            self.active = False
            self._last_level_db = -60.0
        if not self.funny_enabled:
            self._detected_funny_count = 0
        return self.status_dict()

    def configure(
        self,
        *,
        mode: Optional[CommsMode] = None,
        recordings_dir: Optional[str | os.PathLike[str]] = None,
        funny_threshold_db: Optional[float] = None,
        enabled: Optional[bool] = None,
        funny_enabled: Optional[bool] = None,
    ) -> None:
        if mode is not None:
            self.mode = mode
        if recordings_dir is not None:
            rec_p = Path(recordings_dir)
            self.recordings_dir = rec_p if rec_p.is_absolute() else (self.root / rec_p)
        if funny_threshold_db is not None:
            self.funny_threshold_db = float(funny_threshold_db)
            self._detector.funny_threshold_db = self.funny_threshold_db
        if enabled is not None or funny_enabled is not None:
            self.set_enabled(
                self.enabled if enabled is None else enabled,
                funny_enabled=funny_enabled,
            )

    def start_match_recording(
        self,
        match_id: str,
        t_game_start_wall_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Arm match comms sync (aligns wall_clock_start_ms <-> t_game_s = 0.0).

        Clean no-op when ``enabled=False`` (``discord_comms`` toggle OFF).
        """
        now_ms = int(time.time() * 1000)
        self.match_id = str(match_id or f"match_{now_ms}")
        self.t_game_start_wall_ms = int(t_game_start_wall_ms or now_ms)
        self.manual_marks = []
        self._detected_funny_count = 0

        if not self.enabled:
            self.active = False
            self._last_level_db = -60.0
            return {
                "match_id": self.match_id,
                "mode": self.mode,
                "active": False,
                "disabled": True,
                "stream_track_isolated": True,
            }

        self.recording_start_wall_ms = now_ms
        self.active = True

        # Persist comms_sync.json inside recordings_dir/<match_id>/ so OBS / Discord bot share sync
        match_dir = self.match_dir()
        match_dir.mkdir(parents=True, exist_ok=True)
        sync_payload = {
            "match_id": self.match_id,
            "mode": self.mode,
            "t_game_start_wall_ms": self.t_game_start_wall_ms,
            "recording_start_wall_ms": self.recording_start_wall_ms,
            "stream_track_isolated": True,
            "note": "Discord team comms are recorded off-stream (Track 2 / isolated WAVs) and NEVER sent live.",
        }
        sync_path = match_dir / "comms_sync.json"
        tmp = sync_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(sync_payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, sync_path)
        return sync_payload

    def stop_recording(self) -> Dict[str, Any]:
        """Mark recording session stopped and finalize sync metadata."""
        self.active = False
        self._last_level_db = -60.0
        return {
            "match_id": self.match_id,
            "active": False,
            "manual_marks": len(self.manual_marks),
            "detected_funny_peaks": self._detected_funny_count,
        }

    def match_dir(self) -> Path:
        safe_id = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in (self.match_id or "default"))
        return self.recordings_dir / safe_id

    def mark_funny_moment(
        self,
        t_game_s: float,
        label: str = "Funny Comms Moment",
        speakers: Optional[Sequence[str]] = None,
    ) -> Optional[ManualFunnyMark]:
        """Record a manual caster F8 bookmark for a funny Discord comms moment.

        Clean no-op returning None when ``funny_enabled=False`` (``funny_moments`` toggle OFF).
        """
        if not self.funny_enabled:
            return None
        mark = ManualFunnyMark(
            t_game_s=round(float(t_game_s), 2),
            label=str(label or "Funny Comms Moment"),
            wall_ts_ms=int(time.time() * 1000),
            speakers=list(speakers) if speakers else ["Whisky Comms"],
        )
        self.manual_marks.append(mark)
        return mark

    def update_live_meter(self, t_game_s: float, combat_intensity: float = 0.0) -> float:
        """Update real-time comms dB meter (reads tail of active WAV or generates smooth sim meter)."""
        self._sim_clock_s = float(t_game_s)
        self._sim_combat_intensity = float(combat_intensity)
        if not self.enabled or not self.active:
            self._last_level_db = -60.0
            return self._last_level_db

        if self.mode == "sim":
            # Realistic live team-comms activity meter correlated with fight intensity
            base = -32.0 + 18.0 * min(1.0, combat_intensity)
            cadence = 6.5 * math.sin(t_game_s * 3.1) + 4.0 * math.cos(t_game_s * 7.3)
            self._last_level_db = round(max(-54.0, min(-3.5, base + cadence)), 1)
            return self._last_level_db

        # Real file modes: read newest WAV tail if present on disk
        wavs = self._discover_source_wavs()
        if wavs:
            try:
                samples, sr = read_wav_mono_float(wavs[-1])
                tail = samples[-int(0.5 * sr) :] if samples.size > int(0.5 * sr) else samples
                self._last_level_db = round(rms_dbfs(tail), 1)
                return self._last_level_db
            except Exception:
                pass
        self._last_level_db = -48.0
        return self._last_level_db

    def current_level_db(self) -> float:
        if not self.enabled:
            return -60.0
        return round(float(self._last_level_db), 1)

    def funny_peaks_count(self) -> int:
        if not self.funny_enabled:
            return 0
        return len(self.manual_marks) + self._detected_funny_count

    def _discover_source_wavs(self) -> List[Path]:
        """Locate recorded comms WAV files in match_dir or root recordings_dir."""
        candidates: List[Path] = []
        for folder in (self.match_dir(), self.recordings_dir):
            if folder.is_dir():
                candidates.extend(sorted(folder.glob("*.wav")))
        # Deduplicate while preserving order
        seen: set[Path] = set()
        out: List[Path] = []
        for c in candidates:
            rc = c.resolve()
            if rc not in seen:
                seen.add(rc)
                out.append(c)
        return out

    def _audio_offset_game_s(self) -> float:
        """Compute game-clock second corresponding to sample 0 of the comms recording."""
        sync_path = self.match_dir() / "comms_sync.json"
        if sync_path.exists():
            try:
                d = json.loads(sync_path.read_text(encoding="utf-8"))
                t_rec = int(d.get("recording_start_wall_ms") or 0)
                t_game = int(d.get("t_game_start_wall_ms") or 0)
                if t_rec and t_game:
                    return (t_rec - t_game) / 1000.0
            except Exception:
                pass
        if self.recording_start_wall_ms and self.t_game_start_wall_ms:
            return (self.recording_start_wall_ms - self.t_game_start_wall_ms) / 1000.0
        return 0.0

    def scan_for_excitement_peaks(
        self,
        combat_intensity_fn: Optional[Any] = None,
    ) -> List[CommsPeak]:
        """Run CommsExcitementDetector over recorded WAVs (or return empty when disabled/sim)."""
        if not self.enabled or self.mode == "sim":
            self._detected_funny_count = 0
            return []
        wavs = self._discover_source_wavs()
        if not wavs:
            return []
        offset_s = self._audio_offset_game_s()
        if len(wavs) == 1:
            peaks = self._detector.analyze_wav(
                wavs[0],
                audio_start_game_s=offset_s,
                combat_intensity_fn=combat_intensity_fn,
            )
        else:
            tracks: Dict[str, Tuple[np.ndarray, int]] = {}
            for wf in wavs:
                try:
                    arr, sr = read_wav_mono_float(wf)
                    if arr.size > 0:
                        tracks[wf.stem] = (arr, sr)
                except Exception:
                    continue
            peaks = self._detector.analyze_tracks(
                tracks,
                audio_start_game_s=offset_s,
                combat_intensity_fn=combat_intensity_fn,
            )
        if not self.funny_enabled:
            peaks = [pk for pk in peaks if not pk.is_funny_candidate]
            self._detected_funny_count = 0
        else:
            self._detected_funny_count = sum(1 for pk in peaks if pk.is_funny_candidate)
        return peaks

    def extract_comms_clip(
        self,
        t_start_s: float,
        t_end_s: float,
        out_wav_path: str | os.PathLike[str],
        *,
        style: str = "teamfight",
        seed: int = 42,
    ) -> Optional[Tuple[Optional[Path], List[float], List[str]]]:
        """Extract [t_start_s, t_end_s] from real Discord comms WAV(s), apply radio EQ, and save.

        Returns ``None`` when ``enabled=False`` (``discord_comms`` toggle OFF).
        In ``sim`` mode (or if no recorded WAV covers the window), synthesizes a crisp
        broadcast-radio comms WAV so the Montage UI always has playable audio & real peaks.
        Returns ``(saved_wav_path, waveform_peaks_64, speakers_heard)``.
        """
        if not self.enabled:
            return None

        duration_s = max(3.0, min(20.0, float(t_end_s) - float(t_start_s)))
        out_p = Path(out_wav_path)

        if self.mode != "sim":
            wavs = self._discover_source_wavs()
            if wavs:
                offset_s = self._audio_offset_game_s()
                rel_start = max(0.0, float(t_start_s) - offset_s)
                rel_end = max(rel_start + 1.0, float(t_end_s) - offset_s)

                mixed: Optional[np.ndarray] = None
                sr_out = 24000
                speakers: List[str] = []

                for wf in wavs:
                    try:
                        samples, sr = read_wav_mono_float(wf)
                        i0 = int(round(rel_start * sr))
                        i1 = int(round(rel_end * sr))
                        if i0 >= samples.size or i1 <= i0:
                            continue
                        seg = samples[i0 : min(samples.size, i1)]
                        if seg.size < int(0.5 * sr):
                            continue
                        if rms_dbfs(seg) >= -42.0 and wf.stem.lower() != "mix":
                            speakers.append(wf.stem)
                        if mixed is None:
                            mixed = seg.astype(np.float64, copy=True)
                            sr_out = sr
                        else:
                            m_len = max(mixed.size, seg.size)
                            buf = np.zeros(m_len, dtype=np.float64)
                            buf[: mixed.size] += mixed
                            buf[: seg.size] += seg
                            mixed = buf
                    except Exception:
                        continue

                if mixed is not None and mixed.size > 0:
                    processed = apply_radio_comms_eq(mixed.astype(np.float32), sr_out)
                    saved = write_wav_mono_16bit(out_p, processed, sample_rate=sr_out)
                    peaks = compute_waveform_peaks(processed, n_bars=64)
                    return saved, peaks, speakers or ["Whisky Comms"]

        # Simulation mode or graceful fallback when no live WAV exists yet
        saved, peaks = synthesize_sim_comms_wav(
            out_p,
            duration_s=duration_s,
            style=style,
            seed=seed,
        )
        return saved, peaks, ["Icelandic", "Sigginn", "Meoki"]

    def status_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "funny_enabled": self.funny_enabled,
            "active": self.active and self.enabled,
            "mode": self.mode,
            "match_id": self.match_id,
            "level_db": self.current_level_db(),
            "funny_peaks": self.funny_peaks_count(),
            "manual_marks": len(self.manual_marks) if self.funny_enabled else 0,
            "recordings_dir": str(self.recordings_dir),
            "source_wavs": len(self._discover_source_wavs()),
        }
