"""Pure Python (wave + numpy + scipy) Discord Voice Comms Excitement & Funny-Moment Detector.

Analyzes single-mix or multi-speaker team voice comms WAV recordings to find:
  1. High-energy fight comms surges (for scoring highlight moments)
  2. Non-fight "Funny Moments" (laughter/burst cadence + multi-speaker overlap
     occurring while ``combat_intensity < 0.25``)
  3. Normalized 64-bar ``waveform_peaks`` arrays for the Worlds Montage UI visualizer

Zero external audio libraries required: uses stdlib ``wave`` + ``numpy`` + ``scipy.signal``.
"""
from __future__ import annotations

import math
import os
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

try:
    from scipy import signal as scipy_signal
except Exception:  # pragma: no cover
    scipy_signal = None


@dataclass
class CommsPeak:
    """A detected high-energy or funny-comms window aligned to game clock seconds."""

    t_start_s: float
    t_end_s: float
    t_peak_s: float
    peak_db: float
    contrast_db: float
    laughter_score: float
    overlap_speakers: int
    funny_score: float
    is_funny_candidate: bool
    speakers: List[str] = field(default_factory=list)


def read_wav_mono_float(wav_path: str | os.PathLike[str]) -> Tuple[np.ndarray, int]:
    """Read a PCM WAV file (8/16/24/32-bit, mono or stereo) into float32 [-1..1] mono array."""
    p = Path(wav_path)
    with wave.open(str(p), "rb") as wf:
        n_channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    if n_frames == 0 or not raw:
        return np.zeros(0, dtype=np.float32), sample_rate

    if sampwidth == 1:
        arr = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sampwidth == 2:
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sampwidth == 3:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        signed = (b[:, 0].astype(np.int32) | (b[:, 1].astype(np.int32) << 8) | (b[:, 2].astype(np.int32) << 16))
        signed = np.where(signed >= 0x800000, signed - 0x1000000, signed)
        arr = signed.astype(np.float32) / 8388608.0
    elif sampwidth == 4:
        arr = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth} bytes")

    if n_channels > 1:
        arr = arr.reshape(-1, n_channels).mean(axis=1)
    return arr.astype(np.float32, copy=False), int(sample_rate)


def write_wav_mono_16bit(wav_path: str | os.PathLike[str], samples: np.ndarray, sample_rate: int = 24000) -> Path:
    """Write mono float32 [-1..1] samples atomically to a 16-bit PCM WAV file."""
    p = Path(wav_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype(np.int16)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with wave.open(str(tmp), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm.tobytes())
    os.replace(tmp, p)
    return p


def rms_dbfs(samples: np.ndarray, floor_db: float = -60.0) -> float:
    """Compute RMS amplitude in dBFS clamped at floor_db."""
    if samples.size == 0:
        return floor_db
    rms = float(np.sqrt(np.mean(np.square(samples, dtype=np.float64))))
    if rms <= 1e-7:
        return floor_db
    return max(floor_db, 20.0 * math.log10(rms))


def compute_waveform_peaks(
    samples: np.ndarray,
    n_bars: int = 64,
    floor: float = 0.08,
) -> List[float]:
    """Downsample audio into `n_bars` normalized [0.0..1.0] visualizer bar heights."""
    n_bars = max(4, int(n_bars))
    if samples.size == 0:
        return [round(floor, 3)] * n_bars
    chunks = np.array_split(np.abs(samples), n_bars)
    raw = np.array([float(np.percentile(c, 92)) if c.size else 0.0 for c in chunks], dtype=np.float64)
    peak = float(raw.max()) if raw.size else 0.0
    if peak <= 1e-6:
        return [round(floor, 3)] * n_bars
    norm = raw / peak
    # Gentle perceptual curve so quiet speech stays visibly alive without pegging
    shaped = np.clip(floor + (1.0 - floor) * np.power(norm, 0.72), 0.0, 1.0)
    return [round(float(v), 3) for v in shaped]


def waveform_peaks_from_wav(wav_path: str | os.PathLike[str], n_bars: int = 64) -> List[float]:
    """Compute 64-bar normalized waveform peaks directly from a WAV file."""
    samples, _ = read_wav_mono_float(wav_path)
    return compute_waveform_peaks(samples, n_bars=n_bars)


def apply_radio_comms_eq(
    samples: np.ndarray,
    sample_rate: int,
    *,
    fade_ms: float = 180.0,
    target_peak: float = 0.88,
) -> np.ndarray:
    """Apply subtle broadcast team-comms radio EQ (220 Hz - 4.2 kHz presence) + normalize + fade."""
    if samples.size == 0:
        return samples.astype(np.float32, copy=True)

    y = samples.astype(np.float64, copy=True)
    if scipy_signal is not None and sample_rate >= 10000 and y.size >= 64:
        nyq = 0.5 * sample_rate
        lo = max(0.005, min(0.45, 220.0 / nyq))
        hi = max(lo + 0.05, min(0.95, 4200.0 / nyq))
        sos = scipy_signal.butter(3, [lo, hi], btype="bandpass", output="sos")
        filtered = scipy_signal.sosfiltfilt(sos, y)
        # Blend 75% radio-clarity bandpass + 25% dry warmth
        y = 0.75 * filtered + 0.25 * y

    # Soft limiter + peak normalization
    peak = float(np.max(np.abs(y)))
    if peak > 1e-6:
        y = y * (target_peak / peak)
    y = np.tanh(y * 1.15) / math.tanh(1.15)

    # Smooth fade-in & fade-out
    n_fade = min(int(round((fade_ms / 1000.0) * sample_rate)), y.size // 4)
    if n_fade > 1:
        ramp = np.linspace(0.0, 1.0, n_fade, dtype=np.float64)
        y[:n_fade] *= ramp
        y[-n_fade:] *= ramp[::-1]

    return np.clip(y, -1.0, 1.0).astype(np.float32)


class CommsExcitementDetector:
    """Sliding-window RMS + burst-contrast + laughter-cadence + multi-speaker overlap detector."""

    def __init__(
        self,
        *,
        window_s: float = 0.5,
        hop_s: float = 0.25,
        baseline_window_s: float = 30.0,
        funny_threshold_db: float = 9.0,
        min_peak_db: float = -26.0,
        min_gap_s: float = 15.0,
        clip_pad_before_s: float = 3.5,
        clip_pad_after_s: float = 4.5,
    ) -> None:
        self.window_s = float(window_s)
        self.hop_s = float(hop_s)
        self.baseline_window_s = float(baseline_window_s)
        self.funny_threshold_db = float(funny_threshold_db)
        self.min_peak_db = float(min_peak_db)
        self.min_gap_s = float(min_gap_s)
        self.clip_pad_before_s = float(clip_pad_before_s)
        self.clip_pad_after_s = float(clip_pad_after_s)

    def _envelope_series(self, samples: np.ndarray, sr: int) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Return (frame_times_s, rms_db_series, laughter_mod_series)."""
        win_n = max(1, int(round(self.window_s * sr)))
        hop_n = max(1, int(round(self.hop_s * sr)))
        if samples.size < win_n:
            db = rms_dbfs(samples)
            return np.array([0.0], dtype=np.float64), np.array([db], dtype=np.float64), np.array([0.0], dtype=np.float64)

        n_frames = 1 + (samples.size - win_n) // hop_n
        times = np.arange(n_frames, dtype=np.float64) * self.hop_s + 0.5 * self.window_s
        dbs = np.empty(n_frames, dtype=np.float64)
        mod_scores = np.empty(n_frames, dtype=np.float64)

        # Sub-frame step (40ms) inside each 0.5s window to detect 3-7 Hz laughter syllabic modulation
        sub_n = max(1, int(round(0.04 * sr)))
        for idx in range(n_frames):
            s0 = idx * hop_n
            seg = samples[s0 : s0 + win_n]
            dbs[idx] = rms_dbfs(seg)
            # Envelope cadence: coefficient of variation + zero-mean peak flips across 40ms chunks
            n_sub = max(1, seg.size // sub_n)
            trimmed = seg[: n_sub * sub_n].reshape(n_sub, sub_n)
            env = np.sqrt(np.mean(np.square(trimmed, dtype=np.float64), axis=1))
            mu = float(env.mean())
            if mu > 1e-4 and n_sub >= 4:
                cv = float(env.std() / mu)
                # Count up-down syllables (classic "ha-ha-ha" 3-7 Hz bursts)
                centered = env - mu
                flips = int(np.sum((centered[:-1] * centered[1:]) < 0))
                syllable_norm = min(1.0, flips / 6.0)
                mod_scores[idx] = min(1.0, 0.55 * min(1.0, cv / 0.85) + 0.45 * syllable_norm)
            else:
                mod_scores[idx] = 0.0

        return times, dbs, mod_scores

    def analyze_tracks(
        self,
        tracks: Dict[str, Tuple[np.ndarray, int]],
        *,
        audio_start_game_s: float = 0.0,
        combat_intensity_fn: Optional[Callable[[float], float]] = None,
    ) -> List[CommsPeak]:
        """Analyze one ('mix') or multiple per-speaker tracks and return ranked CommsPeaks."""
        if not tracks:
            return []

        # Build aligned mix & per-speaker activity tracks
        first_samples, sr = next(iter(tracks.values()))
        max_len = max(len(arr) for arr, _ in tracks.values())
        if max_len == 0:
            return []

        mix = np.zeros(max_len, dtype=np.float64)
        speaker_names = list(tracks.keys())
        speaker_dbs: Dict[str, np.ndarray] = {}
        times_ref: Optional[np.ndarray] = None

        for spk, (arr, _spk_sr) in tracks.items():
            padded = np.zeros(max_len, dtype=np.float32)
            padded[: len(arr)] = arr
            mix += padded
            t_s, db_s, _ = self._envelope_series(padded, sr)
            speaker_dbs[spk] = db_s
            if times_ref is None:
                times_ref = t_s

        mix = (mix / max(1, len(tracks))).astype(np.float32)
        times, mix_db, mod_scores = self._envelope_series(mix, sr)
        if times.size == 0:
            return []

        # Rolling baseline (30s median dBFS) so gradual room-volume changes don't bias contrast
        half_w = max(2, int(round((self.baseline_window_s * 0.5) / self.hop_s)))
        baseline = np.empty_like(mix_db)
        for i in range(mix_db.size):
            lo = max(0, i - half_w)
            hi = min(mix_db.size, i + half_w + 1)
            # Use 35th percentile so loud bursts don't pull the baseline up
            baseline[i] = float(np.percentile(mix_db[lo:hi], 35))

        contrast = mix_db - baseline

        # Multi-speaker overlap count per frame (active if >= baseline + 6 dB and >= -34 dBFS)
        active_per_frame = np.zeros(mix_db.size, dtype=np.int32)
        for spk, sdb in speaker_dbs.items():
            spk_base = float(np.percentile(sdb, 35)) if sdb.size else -60.0
            active_per_frame += ((sdb >= max(-34.0, spk_base + 6.0))).astype(np.int32)

        # Find candidate local peaks exceeding threshold
        cand_indices = [
            i
            for i in range(mix_db.size)
            if contrast[i] >= self.funny_threshold_db and mix_db[i] >= self.min_peak_db
        ]
        if not cand_indices:
            return []

        # Cluster adjacent candidate indices into distinct burst regions
        clusters: List[List[int]] = []
        max_step_gap = max(2, int(round(3.0 / self.hop_s)))
        for idx in cand_indices:
            if not clusters or (idx - clusters[-1][-1]) > max_step_gap:
                clusters.append([idx])
            else:
                clusters[-1].append(idx)

        peaks: List[CommsPeak] = []
        for cl in clusters:
            best_i = max(cl, key=lambda i: float(contrast[i] + 4.0 * mod_scores[i] + 2.0 * active_per_frame[i]))
            t_peak = float(audio_start_game_s + times[best_i])
            t_start = max(0.0, float(audio_start_game_s + times[cl[0]] - self.clip_pad_before_s))
            t_end = float(audio_start_game_s + times[cl[-1]] + self.clip_pad_after_s)
            c_db = float(contrast[best_i])
            p_db = float(mix_db[best_i])
            laugh = float(np.mean(mod_scores[cl]))
            overlap = int(np.max(active_per_frame[cl]))

            active_speakers = [
                spk
                for spk in speaker_names
                if spk != "mix" and float(np.max(speaker_dbs[spk][cl])) >= -32.0
            ]

            # Combat intensity gate for non-fight funny comms
            combat_i = float(combat_intensity_fn(t_peak)) if combat_intensity_fn else 0.0
            is_non_fight = combat_i < 0.25

            # Composite funny/excitement score (0..100)
            score = (
                min(45.0, max(0.0, c_db - 4.0) * 3.2)
                + laugh * 30.0
                + min(25.0, max(0, overlap - 1) * 12.5)
            )
            if is_non_fight:
                score += 10.0

            peaks.append(
                CommsPeak(
                    t_start_s=round(t_start, 2),
                    t_end_s=round(t_end, 2),
                    t_peak_s=round(t_peak, 2),
                    peak_db=round(p_db, 2),
                    contrast_db=round(c_db, 2),
                    laughter_score=round(laugh, 3),
                    overlap_speakers=overlap,
                    funny_score=round(min(100.0, score), 1),
                    is_funny_candidate=bool(is_non_fight and (c_db >= self.funny_threshold_db)),
                    speakers=active_speakers or ["Whisky Comms"],
                )
            )

        # Deduplicate peaks within min_gap_s keeping highest score
        peaks.sort(key=lambda pk: pk.funny_score, reverse=True)
        selected: List[CommsPeak] = []
        for pk in peaks:
            if all(abs(pk.t_peak_s - ex.t_peak_s) >= self.min_gap_s for ex in selected):
                selected.append(pk)
        selected.sort(key=lambda pk: pk.t_peak_s)
        return selected

    def analyze_wav(
        self,
        wav_path: str | os.PathLike[str],
        *,
        audio_start_game_s: float = 0.0,
        combat_intensity_fn: Optional[Callable[[float], float]] = None,
    ) -> List[CommsPeak]:
        """Analyze a single mixed WAV file."""
        samples, sr = read_wav_mono_float(wav_path)
        return self.analyze_tracks(
            {"mix": (samples, sr)},
            audio_start_game_s=audio_start_game_s,
            combat_intensity_fn=combat_intensity_fn,
        )

    def analyze_wav_folder(
        self,
        folder: str | os.PathLike[str],
        *,
        audio_start_game_s: float = 0.0,
        combat_intensity_fn: Optional[Callable[[float], float]] = None,
    ) -> List[CommsPeak]:
        """Analyze all per-speaker WAV files inside a folder (Craig Bot / Discord Bot)."""
        d = Path(folder)
        if not d.is_dir():
            return []
        tracks: Dict[str, Tuple[np.ndarray, int]] = {}
        for wf in sorted(d.glob("*.wav")):
            try:
                samples, sr = read_wav_mono_float(wf)
                if samples.size > 0:
                    tracks[wf.stem] = (samples, sr)
            except Exception:
                continue
        return self.analyze_tracks(
            tracks,
            audio_start_game_s=audio_start_game_s,
            combat_intensity_fn=combat_intensity_fn,
        )
