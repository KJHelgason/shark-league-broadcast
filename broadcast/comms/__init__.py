"""Discord Team Voice Comms recording, funny-moment detection, and highlight montage builder."""
from .excitement import (
    CommsExcitementDetector,
    CommsPeak,
    apply_radio_comms_eq,
    compute_waveform_peaks,
    read_wav_mono_float,
    rms_dbfs,
    waveform_peaks_from_wav,
    write_wav_mono_16bit,
)
from .montage import DEFAULT_RUNTIME_MONTAGE_DIR, MontageBuilder, MontageResult
from .recorder import DiscordCommsRecorder, ManualFunnyMark, synthesize_sim_comms_wav

__all__ = [
    "CommsExcitementDetector",
    "CommsPeak",
    "DEFAULT_RUNTIME_MONTAGE_DIR",
    "DiscordCommsRecorder",
    "ManualFunnyMark",
    "MontageBuilder",
    "MontageResult",
    "apply_radio_comms_eq",
    "compute_waveform_peaks",
    "read_wav_mono_float",
    "rms_dbfs",
    "synthesize_sim_comms_wav",
    "waveform_peaks_from_wav",
    "write_wav_mono_16bit",
]
