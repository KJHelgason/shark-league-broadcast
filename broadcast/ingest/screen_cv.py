"""100% Vanguard-safe out-of-process Screen Capture & Spectator HUD CV extractor.

Zero memory reads, zero DLL injection: captures the 1920x1080 LoL Spectator
desktop window out-of-process (mss partial-ROI -> dxcam -> PIL.ImageGrab) and
accelerates all pixel extraction in Rust (``_cv_native``, PyO3 ``abi3-py310``):
  1. Left & Right Spectator Sidebar HP% and Mana% bar fill ratios (~40 us in Rust)
  2. Ultimate Ready green-orb indicator + Summoner Spell CD wipe edge tracker
  3. Standalone Rust Minimap champion portrait tracker (normalized [0..1], ~350 us)
  4. Optional Top-Bar Team Gold digits (when external OCR module is installed)

Falls back seamlessly to pure-Python / OpenCV if running on a non-Windows platform
without the prebuilt ``_cv_native.pyd`` accelerator.
"""
from __future__ import annotations

import ctypes
import math
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def is_league_window_unobstructed() -> Tuple[bool, str]:
    """Win32 Alt-Tab / occlusion guard: verify League of Legends is visible & unobstructed.

    Returns ``(True, reason)`` when:
      - ``League of Legends`` is the foreground window, OR
      - The user clicked an app on a secondary monitor whose rectangle does not
        overlap the League client viewport (so dual-monitor casters keep live CV!).
    Returns ``(False, reason)`` when the user Alt-Tabbed on the same monitor,
    minimized League, or another window covers >5% of the League viewport.
    """
    if sys.platform != "win32":
        return True, "non_windows"
    try:
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        fg_hwnd = user32.GetForegroundWindow()
        fg_title = ""
        if fg_hwnd:
            buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(fg_hwnd, buf, 256)
            fg_title = buf.value or ""
            if "league of legends" in fg_title.lower():
                return True, "league_foreground"

        lol_hwnd = user32.FindWindowW(None, "League of Legends (TM) Client")
        if not lol_hwnd:
            return False, "league_window_missing"
        if user32.IsIconic(lol_hwnd) or not user32.IsWindowVisible(lol_hwnd):
            return False, "league_minimized"

        lol_r = wt.RECT()
        if not user32.GetWindowRect(lol_hwnd, ctypes.byref(lol_r)):
            return False, "league_rect_unavailable"
        lol_w = max(0, lol_r.right - lol_r.left)
        lol_h = max(0, lol_r.bottom - lol_r.top)
        lol_area = lol_w * lol_h
        if lol_area < 640 * 360:
            return False, "league_window_too_small"

        if fg_hwnd and fg_hwnd != lol_hwnd:
            fg_r = wt.RECT()
            if user32.GetWindowRect(fg_hwnd, ctypes.byref(fg_r)):
                ix = max(0, min(lol_r.right, fg_r.right) - max(lol_r.left, fg_r.left))
                iy = max(0, min(lol_r.bottom, fg_r.bottom) - max(lol_r.top, fg_r.top))
                if (ix * iy) > int(0.05 * lol_area):
                    return False, f"window_not_focused:{fg_title[:40]}"
        return True, "league_visible_unobstructed"
    except Exception:
        return True, "win32_guard_unavailable"

try:
    from broadcast.ingest import _cv_native  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - fallback when native pyd unavailable
    _cv_native = None

try:
    import cv2  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional when Rust _cv_native is active
    cv2 = None

try:
    import numpy as np  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional in minimal environments
    np = None

_ROOT_DIR = Path(__file__).resolve().parents[2]
_DEFAULT_CACHE_DIR = _ROOT_DIR / "data" / "ddragon_cache"
_ROLES_ORDER = ("top", "jungle", "mid", "bot", "support")


@dataclass
class SpectatorROIProfile:
    """Fixed ROI boxes for 1920x1080 LoL Spectator Client (100% HUD scale).

    Boxes are (x0, y0, x1, y1) in 1920x1080 source pixels.
    """

    width: int = 1920
    height: int = 1080
    # Left (blue) and Right (red) sidebar 5-champion stacks (calibrated live on 1920x1080 Patch 16.24)
    # Row HP bars sit at y = 206..212, 309..315, 412..418, 515..521, 618..624 (pitch = 103 px)
    blue_sidebar_x: Tuple[int, int] = (31, 60)
    red_sidebar_x: Tuple[int, int] = (1847, 1888)
    sidebar_y0: int = 154
    sidebar_row_pitch: int = 103
    hp_bar_dy: Tuple[int, int] = (52, 58)
    mana_bar_dy: Tuple[int, int] = (61, 67)
    ult_orb_offset_blue: Tuple[int, int, int, int] = (-26, 4, -12, 18)
    ult_orb_offset_red: Tuple[int, int, int, int] = (12, 4, 26, 18)
    summ_offsets_blue: Tuple[Tuple[int, int, int, int], Tuple[int, int, int, int]] = (
        (-28, 20, -12, 36),
        (-28, 38, -12, 54),
    )
    summ_offsets_red: Tuple[Tuple[int, int, int, int], Tuple[int, int, int, int]] = (
        (12, 20, 28, 36),
        (12, 38, 28, 54),
    )
    # Lightweight partial capture strips (12.5% of 1080p pixels -> ~8x less bandwidth)
    left_strip_box: Tuple[int, int, int, int] = (0, 160, 160, 720)
    right_strip_box: Tuple[int, int, int, int] = (1760, 160, 1920, 720)
    # Native Spectator Top-Bar Team Gold boxes
    top_gold_blue: Tuple[int, int, int, int] = (730, 8, 825, 36)
    top_gold_red: Tuple[int, int, int, int] = (1095, 8, 1190, 36)
    # Exact pixel-calibrated Spectator Minimap square at 1920x1080 (MinimapScaleSpectator=1.0000 -> 255x255)
    minimap_box: Tuple[int, int, int, int] = (1654, 812, 1909, 1067)


@dataclass
class CooldownEdgeState:
    """Tracks falling-edge cooldown triggers so CV can count down exact seconds."""

    ready: bool = True
    cast_at_s: Optional[float] = None
    max_cd_s: float = 300.0

    def update(self, is_ready_now: bool, t_game_s: float, max_cd_s: Optional[float] = None) -> Tuple[bool, float]:
        if max_cd_s is not None and max_cd_s > 0:
            self.max_cd_s = float(max_cd_s)
        if is_ready_now:
            self.ready = True
            self.cast_at_s = None
            return True, 0.0
        # Transition ready -> cooldown
        if self.ready:
            self.ready = False
            self.cast_at_s = float(t_game_s)
        if self.cast_at_s is None:
            self.cast_at_s = float(t_game_s)
        rem = max(0.0, self.max_cd_s - max(0.0, float(t_game_s) - self.cast_at_s))
        return False, round(rem, 1)


class ScreenCapturer:
    """Out-of-process frame grabber: mss partial-ROI -> dxcam -> PIL.ImageGrab."""

    def __init__(self) -> None:
        self.backend: str = "none"
        self._cam: Any = None
        self._mss: Any = None
        self._init_backend()

    def _init_backend(self) -> None:
        # Prefer mss when Rust native is active because partial-ROI capture grabs
        # only 12.5% of 1080p pixels with zero numpy copy!
        if _cv_native is not None:
            try:
                import mss  # type: ignore[import-not-found]

                self._mss = getattr(mss, "MSS", mss.mss)()
                self.backend = "mss"
                return
            except Exception:
                pass
        try:
            import dxcam  # type: ignore[import-not-found]

            self._cam = dxcam.create(output_color="BGR")
            self.backend = "dxcam"
            return
        except Exception:
            pass
        try:
            import mss  # type: ignore[import-not-found]

            self._mss = getattr(mss, "MSS", mss.mss)()
            self.backend = "mss"
            return
        except Exception:
            pass
        try:
            from PIL import ImageGrab  # noqa: F401

            self.backend = "pil_imagegrab"
        except Exception:
            self.backend = "none"

    def grab_region_bgra(
        self,
        box_ref: Tuple[int, int, int, int],
        ref_w: int = 1920,
        ref_h: int = 1080,
    ) -> Optional[Tuple[bytes, int, int, int, int, int, int, int]]:
        """Grab a single scaled screen sub-region as raw BGRA bytes (zero numpy copy).

        Returns ``(raw_bytes, w, h, channels, origin_x, origin_y, screen_w, screen_h)``.
        """
        if self.backend != "mss" or self._mss is None:
            return None
        try:
            mon = self._mss.monitors[1]
            mon_left = int(mon["left"])
            mon_top = int(mon["top"])
            mon_w = int(mon["width"])
            mon_h = int(mon["height"])
            if mon_w < 100 or mon_h < 100:
                return None
            sx, sy = mon_w / float(ref_w), mon_h / float(ref_h)
            rx0 = max(0, min(mon_w - 1, int(round(box_ref[0] * sx))))
            ry0 = max(0, min(mon_h - 1, int(round(box_ref[1] * sy))))
            rx1 = max(rx0 + 1, min(mon_w, int(round(box_ref[2] * sx))))
            ry1 = max(ry0 + 1, min(mon_h, int(round(box_ref[3] * sy))))
            region = {
                "left": mon_left + rx0,
                "top": mon_top + ry0,
                "width": rx1 - rx0,
                "height": ry1 - ry0,
            }
            shot = self._mss.grab(region)
            raw_bytes = shot.raw if isinstance(shot.raw, bytes) else bytes(shot.raw)
            return (raw_bytes, int(shot.width), int(shot.height), 4, rx0, ry0, mon_w, mon_h)
        except Exception:
            return None

    def grab_bgr(self) -> Optional[Any]:
        """Capture primary screen as a HxWx3 uint8 BGR numpy array (or None on error)."""
        if np is None:
            return None
        if self.backend == "dxcam" and self._cam is not None:
            frame = self._cam.grab()
            return frame if isinstance(frame, np.ndarray) else None
        if self.backend == "mss" and self._mss is not None:
            mon = self._mss.monitors[1]
            shot = np.asarray(self._mss.grab(mon))
            return shot[:, :, :3].copy()
        if self.backend == "pil_imagegrab":
            try:
                from PIL import ImageGrab

                img = ImageGrab.grab()
                arr = np.asarray(img)
                if arr.ndim == 3 and arr.shape[2] >= 3:
                    return arr[:, :, [2, 1, 0]].copy()
            except Exception:
                return None
        return None


def _crop_scaled(frame_bgr: Any, box: Tuple[int, int, int, int], ref_w: int = 1920, ref_h: int = 1080) -> Optional[Any]:
    h, w = frame_bgr.shape[:2]
    if h < 100 or w < 100:
        return None
    sx, sy = w / float(ref_w), h / float(ref_h)
    x0 = max(0, min(w - 1, int(round(box[0] * sx))))
    y0 = max(0, min(h - 1, int(round(box[1] * sy))))
    x1 = max(x0 + 1, min(w, int(round(box[2] * sx))))
    y1 = max(y0 + 1, min(h, int(round(box[3] * sy))))
    return frame_bgr[y0:y1, x0:x1]


def _arr_to_raw(arr: Any) -> Optional[Tuple[bytes, int, int, int]]:
    if arr is None or np is None:
        return None
    if not hasattr(arr, "shape") or len(arr.shape) != 3 or arr.size == 0:
        return None
    h, w, c = int(arr.shape[0]), int(arr.shape[1]), int(arr.shape[2])
    if c < 3:
        return None
    contig = np.ascontiguousarray(arr, dtype=np.uint8)
    return (contig.tobytes(), w, h, c)


def measure_bar_fill_ratio(crop_bgr: Optional[Any], mode: str = "hp") -> float:
    """Compute horizontal fill fraction [0.0..1.0] of a LoL HP or Mana/Resource bar."""
    if _cv_native is not None and crop_bgr is not None:
        raw_info = _arr_to_raw(crop_bgr)
        if raw_info is not None:
            buf, w, h, c = raw_info
            return float(_cv_native.measure_bar_fill_ratio_raw(buf, w, h, c, mode == "hp"))
    if cv2 is None or np is None or crop_bgr is None or crop_bgr.size == 0:
        return 1.0
    hsv = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2HSV)
    h_ch, s_ch, v_ch = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]

    if mode == "hp":
        # LoL spectator HP bars: bright green (blue/ally), cyan/teal (colorblind), or red/orange
        filled = (s_ch >= 65) & (v_ch >= 75) & (
            ((h_ch >= 32) & (h_ch <= 105)) | (h_ch <= 16) | (h_ch >= 165)
        )
    else:
        # Mana (blue), Energy (yellow), Fury (red/orange), White shield/secondary
        filled = (s_ch >= 55) & (v_ch >= 70)

    col_active = filled.mean(axis=0) >= 0.30
    if not np.any(col_active):
        return 0.0
    # Rightmost active pixel defines fill extent cleanly even with tick dividers
    rightmost = int(np.max(np.nonzero(col_active)[0])) + 1
    return max(0.0, min(1.0, rightmost / float(crop_bgr.shape[1])))


def detect_ult_orb_ready(crop_bgr: Optional[Any]) -> bool:
    """Detect glowing green Ultimate Ready orb on native Spectator sidebar."""
    if _cv_native is not None and crop_bgr is not None:
        raw_info = _arr_to_raw(crop_bgr)
        if raw_info is not None:
            buf, w, h, c = raw_info
            return bool(_cv_native.detect_ult_orb_ready_raw(buf, w, h, c))
    if cv2 is None or np is None or crop_bgr is None or crop_bgr.size == 0:
        return False
    hsv = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2HSV)
    green_mask = (hsv[:, :, 0] >= 35) & (hsv[:, :, 0] <= 90) & (hsv[:, :, 1] >= 80) & (hsv[:, :, 2] >= 100)
    return float(green_mask.mean()) >= 0.18


def detect_summoner_ready(crop_bgr: Optional[Any]) -> bool:
    """Detect whether a summoner spell square is colored/bright (ready) vs darkened (cooldown)."""
    if _cv_native is not None and crop_bgr is not None:
        raw_info = _arr_to_raw(crop_bgr)
        if raw_info is not None:
            buf, w, h, c = raw_info
            return bool(_cv_native.detect_summoner_ready_raw(buf, w, h, c))
    if cv2 is None or np is None or crop_bgr is None or crop_bgr.size == 0:
        return True
    hsv = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2HSV)
    mean_v = float(hsv[:, :, 2].mean())
    mean_s = float(hsv[:, :, 1].mean())
    # Cooldown dark wipe drops brightness sharply (< 85) and desaturates icon
    return mean_v >= 85.0 and mean_s >= 40.0


# ---------------------------------------------------------------------------
# Self-Contained Top-Bar Team Gold Bitmap Digit OCR (Rust + Pure-Python)
# ---------------------------------------------------------------------------

_GOLD_GLYPH_TEMPLATES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    (
        "0",
        (
            ".#####.",
            "##...##",
            "##...##",
            "##...##",
            "##...##",
            "##...##",
            "##...##",
            "##...##",
            "##...##",
            ".#####.",
        ),
    ),
    (
        "1",
        (
            "...##..",
            "..###..",
            ".####..",
            "...##..",
            "...##..",
            "...##..",
            "...##..",
            "...##..",
            "...##..",
            ".######",
        ),
    ),
    (
        "1",
        (
            "...###.",
            ".#####.",
            "######.",
            "....##.",
            "....##.",
            "....##.",
            "....##.",
            "....##.",
            "....##.",
            "....##.",
        ),
    ),
    (
        "1",
        (
            "..###..",
            ".####..",
            "...##..",
            "...##..",
            "...##..",
            "...##..",
            "...##..",
            "...##..",
            "...##..",
            "...##..",
        ),
    ),
    (
        "2",
        (
            ".#####.",
            "##...##",
            ".....##",
            "....##.",
            "...##..",
            "..##...",
            ".##....",
            "##.....",
            "##.....",
            "#######",
        ),
    ),
    (
        "3",
        (
            ".#####.",
            "##...##",
            ".....##",
            ".....##",
            "..####.",
            ".....##",
            ".....##",
            ".....##",
            "##...##",
            ".#####.",
        ),
    ),
    (
        "4",
        (
            "....##.",
            "...###.",
            "..####.",
            ".##.##.",
            "##..##.",
            "#######",
            "....##.",
            "....##.",
            "....##.",
            "....##.",
        ),
    ),
    (
        "5",
        (
            "#######",
            "##.....",
            "##.....",
            "######.",
            ".....##",
            ".....##",
            ".....##",
            ".....##",
            "##...##",
            ".#####.",
        ),
    ),
    (
        "6",
        (
            "..####.",
            ".##....",
            "##.....",
            "######.",
            "##...##",
            "##...##",
            "##...##",
            "##...##",
            "##...##",
            ".#####.",
        ),
    ),
    (
        "7",
        (
            "#######",
            ".....##",
            "....##.",
            "....##.",
            "...##..",
            "...##..",
            "..##...",
            "..##...",
            "..##...",
            "..##...",
        ),
    ),
    (
        "8",
        (
            ".#####.",
            "##...##",
            "##...##",
            "##...##",
            ".#####.",
            "##...##",
            "##...##",
            "##...##",
            "##...##",
            ".#####.",
        ),
    ),
    (
        "9",
        (
            ".#####.",
            "##...##",
            "##...##",
            "##...##",
            ".######",
            ".....##",
            ".....##",
            ".....##",
            "##...##",
            ".#####.",
        ),
    ),
    (
        "9",
        (
            ".#####.",
            "##...##",
            "##...##",
            "##...##",
            "##...##",
            ".######",
            ".....##",
            ".....##",
            "##..##.",
            ".####..",
        ),
    ),
    (
        "k",
        (
            "##.....",
            "##.....",
            "##.....",
            "##..##.",
            "##.##..",
            "####...",
            "####...",
            "##.##..",
            "##..##.",
            "##...##",
        ),
    ),
    (
        "K",
        (
            "##...##",
            "##..##.",
            "##.##..",
            "####...",
            "###....",
            "####...",
            "##.##..",
            "##..##.",
            "##..##.",
            "##...##",
        ),
    ),
)

_PREPARED_GOLD_GLYPHS: Optional[List[Tuple[str, Any]]] = None


def _get_prepared_gold_glyphs() -> List[Tuple[str, Any]]:
    global _PREPARED_GOLD_GLYPHS
    if _PREPARED_GOLD_GLYPHS is not None:
        return _PREPARED_GOLD_GLYPHS
    if np is None:
        return []
    out: List[Tuple[str, Any]] = []
    for ch, rows in _GOLD_GLYPH_TEMPLATES:
        vec = np.array([1.0 if c == "#" else 0.0 for r in rows for c in r], dtype=np.float32)
        vec -= vec.mean()
        norm = float(np.linalg.norm(vec))
        if norm > 1e-5:
            out.append((ch, vec / norm))
    _PREPARED_GOLD_GLYPHS = out
    return out


def _match_gold_glyph_py(mask: Any, x0: int, y0: int, x1: int, y1: int) -> Optional[Tuple[str, float]]:
    gw = x1 - x0
    gh = y1 - y0
    if gw <= 0 or gh <= 0 or np is None:
        return None
    sub = mask[y0:y1, x0:x1]
    density = float(sub.mean())
    aspect = float(gw) / float(gh)
    if aspect <= 0.42 and density >= 0.45:
        return ("1", 0.92)

    sample = np.zeros(70, dtype=np.float32)
    for ty in range(10):
        sy0 = min(y1 - 1, y0 + int(math.floor(ty * gh / 10.0)))
        sy1 = min(y1, y0 + max(1, int(math.ceil((ty + 1) * gh / 10.0))))
        for tx in range(7):
            sx0 = min(x1 - 1, x0 + int(math.floor(tx * gw / 7.0)))
            sx1 = min(x1, x0 + max(1, int(math.ceil((tx + 1) * gw / 7.0))))
            sample[ty * 7 + tx] = float(mask[sy0:sy1, sx0:sx1].mean())

    s_norm = sample - sample.mean()
    s_den = float(np.linalg.norm(s_norm))
    if s_den < 1e-4:
        return ("1", 0.85) if (aspect <= 0.55 and density >= 0.65) else None
    s_unit = s_norm / s_den

    best_ch = "?"
    best_score = -1.0
    for ch, t_unit in _get_prepared_gold_glyphs():
        score = float(np.dot(s_unit, t_unit))
        if ch == "1" and aspect > 0.62:
            score -= 0.15
        if score > best_score:
            best_score = score
            best_ch = ch
    return (best_ch, best_score) if best_score >= 0.42 else None


def _parse_gold_text(txt: str) -> Optional[int]:
    s = str(txt or "").strip().lower()
    if not s:
        return None
    is_k = s.endswith("k")
    num_s = s[:-1] if is_k else s
    if not num_s or "k" in num_s or num_s.count(".") > 1:
        return None
    if not all(c.isdigit() or c == "." for c in num_s):
        return None
    try:
        val = float(num_s)
    except ValueError:
        return None
    gold = int(round(val * 1000.0)) if (is_k or "." in num_s) else int(round(val))
    return gold if 500 <= gold <= 250_000 else None


def _read_top_bar_gold_py(crop_bgr: Any) -> Optional[int]:
    """Pure-Python/NumPy fallback bitmap digit OCR for Riot Spectator top-bar team gold."""
    if np is None or crop_bgr is None or not hasattr(crop_bgr, "shape"):
        return None
    if len(crop_bgr.shape) != 3 or crop_bgr.shape[0] < 8 or crop_bgr.shape[1] < 12 or crop_bgr.shape[2] < 3:
        return None
    h, w = int(crop_bgr.shape[0]), int(crop_bgr.shape[1])
    b = crop_bgr[:, :, 0].astype(np.int32)
    g = crop_bgr[:, :, 1].astype(np.int32)
    r = crop_bgr[:, :, 2].astype(np.int32)

    luma = (r * 30 + g * 59 + b * 11) // 100
    max_c = np.maximum(np.maximum(r, g), b)
    min_c = np.minimum(np.minimum(r, g), b)
    low_sat = (max_c - min_c) <= 78

    if not np.any(low_sat):
        return None
    max_luma = int(luma[low_sat].max())
    mean_luma = float(luma.mean())
    if max_luma < 140 or (max_luma - mean_luma) < 45.0:
        return None

    thresh = int(max(max_luma * 0.58, mean_luma + 38.0, 125.0))
    mask = (low_sat & (luma >= thresh)).astype(np.uint8)
    total_fg = int(mask.sum())
    if total_fg < 8 or (total_fg / float(w * h)) > 0.60:
        return None

    col_counts = mask.sum(axis=0)
    spans: List[Tuple[int, int, int, int]] = []
    x = 0
    while x < w:
        if col_counts[x] == 0:
            x += 1
            continue
        sx0 = x
        while x < w and col_counts[x] > 0:
            x += 1
        sx1 = x
        ys = np.nonzero(mask[:, sx0:sx1].any(axis=1))[0]
        if ys.size > 0:
            spans.append((sx0, int(ys[0]), sx1, int(ys[-1]) + 1))

    if not spans or len(spans) > 10:
        return None

    heights = sorted(y1 - y0 for _, y0, _, y1 in spans)
    ref_h = max(6, heights[len(heights) // 2])
    tall = [sp for sp in spans if (sp[3] - sp[1]) * 10 >= ref_h * 6]
    if not tall:
        return None
    ref_y0 = sorted(sp[1] for sp in tall)[len(tall) // 2]

    chars: List[str] = []
    for sx0, sy0, sx1, sy1 in spans:
        gw = sx1 - sx0
        gh = sy1 - sy0
        if gw * gh <= 1 and gh < 3:
            continue
        if (
            gh <= max(4, int(math.ceil(ref_h * 0.40)))
            and gw <= max(5, int(math.ceil(ref_h * 0.45)))
            and sy0 >= ref_y0 + int(ref_h * 0.52)
        ):
            chars.append(".")
            continue
        if gh * 2 < ref_h:
            continue
        if gw > ref_h * 1.35 and gw >= 8:
            lo = max(sx0 + 2, sx0 + gw // 3)
            hi = min(sx1 - 2, sx1 - gw // 3)
            best_split = sx0 + gw // 2
            best_cnt = 10**9
            for cx in range(lo, hi + 1):
                if int(col_counts[cx]) < best_cnt:
                    best_cnt = int(col_counts[cx])
                    best_split = cx
            for ax0, ax1 in ((sx0, best_split), (best_split, sx1)):
                if ax1 > ax0:
                    m = _match_gold_glyph_py(mask, ax0, sy0, ax1, sy1)
                    if m is None:
                        return None
                    chars.append(m[0])
            continue
        m = _match_gold_glyph_py(mask, sx0, sy0, sx1, sy1)
        if m is None:
            return None
        chars.append(m[0])

    return _parse_gold_text("".join(chars))


def read_top_bar_gold_raw_bytes(
    buf: bytes,
    width: int,
    height: int,
    channels: int = 4,
    *,
    force_python: bool = False,
) -> Optional[int]:
    """Read team gold integer from raw BGR/BGRA crop bytes (Rust native -> pure-Python)."""
    if not force_python and _cv_native is not None and hasattr(_cv_native, "read_top_bar_gold_raw"):
        try:
            res = _cv_native.read_top_bar_gold_raw(buf, int(width), int(height), int(channels))
            return int(res) if res is not None else None
        except Exception:
            pass
    if np is None or width < 12 or height < 8 or channels < 3:
        return None
    try:
        arr = np.frombuffer(buf, dtype=np.uint8).reshape((int(height), int(width), int(channels)))
        return _read_top_bar_gold_py(arr)
    except Exception:
        return None


def read_top_bar_gold_crop(crop_bgr: Any, *, force_python: bool = False) -> Optional[int]:
    """Read team gold integer (e.g. 45800 for '45.8k') from a BGR/BGRA numpy ROI crop."""
    if crop_bgr is None:
        return None
    if not force_python and _cv_native is not None and hasattr(_cv_native, "read_top_bar_gold_raw"):
        raw_info = _arr_to_raw(crop_bgr)
        if raw_info is not None:
            buf, w, h, c = raw_info
            try:
                res = _cv_native.read_top_bar_gold_raw(buf, w, h, c)
                return int(res) if res is not None else None
            except Exception:
                pass
    return _read_top_bar_gold_py(crop_bgr)


def _build_slot_descriptors(
    p: SpectatorROIProfile,
) -> Tuple[
    List[Tuple[int, List[int], List[int], List[int], List[int], List[int]]],
    List[Tuple[int, List[int], List[int], List[int], List[int], List[int]]],
]:
    blue_desc: List[Tuple[int, List[int], List[int], List[int], List[int], List[int]]] = []
    red_desc: List[Tuple[int, List[int], List[int], List[int], List[int], List[int]]] = []
    for side_idx, side in enumerate(("blue", "red")):
        x0, x1 = p.blue_sidebar_x if side == "blue" else p.red_sidebar_x
        ult_off = p.ult_orb_offset_blue if side == "blue" else p.ult_orb_offset_red
        summ_offs = p.summ_offsets_blue if side == "blue" else p.summ_offsets_red
        anchor_x = x0 if side == "blue" else x1
        target = blue_desc if side == "blue" else red_desc
        for row in range(5):
            slot = side_idx * 5 + row
            ry = p.sidebar_y0 + row * p.sidebar_row_pitch
            hp_box = [x0, ry + p.hp_bar_dy[0], x1, ry + p.hp_bar_dy[1]]
            mp_box = [x0, ry + p.mana_bar_dy[0], x1, ry + p.mana_bar_dy[1]]
            ult_box = [anchor_x + ult_off[0], ry + ult_off[1], anchor_x + ult_off[2], ry + ult_off[3]]
            s0_box = [anchor_x + summ_offs[0][0], ry + summ_offs[0][1], anchor_x + summ_offs[0][2], ry + summ_offs[0][3]]
            s1_box = [anchor_x + summ_offs[1][0], ry + summ_offs[1][1], anchor_x + summ_offs[1][2], ry + summ_offs[1][3]]
            target.append((slot, hp_box, mp_box, ult_box, s0_box, s1_box))
    return blue_desc, red_desc


class ScreenCVExtractor:
    """Extracts 10Hz sidebar HP/Mana/Ult/Summoners and standalone Minimap positions.

    Powered by the zero-copy Rust ``_cv_native`` accelerator (<0.5 ms/frame total)
    with partial-ROI ``mss`` capture (~0.5% total CPU at 10 Hz).
    """

    def __init__(
        self,
        profile: Optional[SpectatorROIProfile] = None,
        minimap_positions_enabled: bool = True,
        sidebar_cv_enabled: bool = True,
        capturer: Optional[ScreenCapturer] = None,
        cache_dir: Optional[Path] = None,
        require_league_foreground: bool = True,
    ) -> None:
        self.profile = profile or SpectatorROIProfile()
        self.minimap_positions_enabled = bool(minimap_positions_enabled)
        self.sidebar_cv_enabled = bool(sidebar_cv_enabled)
        self._custom_capturer = capturer is not None
        self.capturer = capturer or ScreenCapturer()
        self.cache_dir = Path(cache_dir) if cache_dir is not None else _DEFAULT_CACHE_DIR
        self.require_league_foreground = bool(require_league_foreground)
        self.native_available: bool = _cv_native is not None
        self.last_skip_reason: Optional[str] = None

        self._blue_slots, self._red_slots = _build_slot_descriptors(self.profile)
        self._all_slots = self._blue_slots + self._red_slots

        self._ult_edges: Dict[int, CooldownEdgeState] = {i: CooldownEdgeState(max_cd_s=100.0) for i in range(10)}
        self._summ_edges: Dict[Tuple[int, int], CooldownEdgeState] = {
            (i, s): CooldownEdgeState(max_cd_s=300.0) for i in range(10) for s in (0, 1)
        }
        self._champ_templates_cache: Dict[str, Optional[bytes]] = {}
        self._last_positions: Dict[int, Tuple[float, float]] = {}
        self._last_gold: Dict[str, Optional[int]] = {"blue": None, "red": None}
        self._last_capture_ok: bool = False
        self._last_read_ts: float = 0.0

    def _get_champ_template_16x16_rgb(self, champ_key: str) -> Optional[bytes]:
        clean = str(champ_key or "").strip().replace("'", "").replace(" ", "").replace(".", "")
        if not clean:
            return None
        if clean in self._champ_templates_cache:
            return self._champ_templates_cache[clean]
        rgb_bytes: Optional[bytes] = None
        try:
            from PIL import Image

            from broadcast.server.ddragon_cache import fetch_and_cache_icon

            icon_path = fetch_and_cache_icon(self.cache_dir, "16.22.1", "champion", f"{clean}.png")
            if icon_path is not None and icon_path.is_file():
                with Image.open(icon_path) as im:
                    # 22x22 matches Riot's 1080p circular minimap portrait scale (ZNCC 0.70-0.91)
                    resized = im.convert("RGB").resize((22, 22), Image.Resampling.BILINEAR)
                    rgb_bytes = resized.tobytes()
        except Exception:
            rgb_bytes = None
        self._champ_templates_cache[clean] = rgb_bytes
        return rgb_bytes

    def _build_minimap_templates(
        self,
        picks: Optional[Dict[str, Dict[str, str]]],
    ) -> List[Tuple[int, int, bytes]]:
        if not picks:
            return []
        out: List[Tuple[int, int, bytes]] = []
        for side_idx, side in enumerate(("blue", "red")):
            side_picks = picks.get(side) or {}
            for role_idx, role in enumerate(_ROLES_ORDER):
                ckey = side_picks.get(role) or side_picks.get(role.upper())
                if not ckey:
                    continue
                tmpl = self._get_champ_template_16x16_rgb(str(ckey))
                if tmpl is not None:
                    slot = side_idx * 5 + role_idx
                    out.append((slot, side_idx, tmpl))
        return out

    def _pack_native_rows(
        self,
        rows: List[Tuple[int, float, float, bool, bool, bool]],
        t_game_s: float,
    ) -> Dict[int, Dict[str, Any]]:
        players_cv: Dict[int, Dict[str, Any]] = {}
        for slot, hp_pct, mana_pct, ult_raw, s0_raw, s1_raw in rows:
            ult_ready, ult_cd_s = self._ult_edges[slot].update(bool(ult_raw), t_game_s)
            s0_ready, s0_cd = self._summ_edges[(slot, 0)].update(bool(s0_raw), t_game_s)
            s1_ready, s1_cd = self._summ_edges[(slot, 1)].update(bool(s1_raw), t_game_s)
            players_cv[int(slot)] = {
                "hp_pct": round(float(hp_pct), 3),
                "mana_pct": round(float(mana_pct), 3),
                "ult_ready": ult_ready,
                "ult_cd_s": ult_cd_s,
                "summs": [
                    {"ready": s0_ready, "cd_s": s0_cd},
                    {"ready": s1_ready, "cd_s": s1_cd},
                ],
                "pos_norm": None,
            }
        return players_cv

    def set_sidebar_cv_enabled(self, enabled: bool) -> None:
        """Toggle sidebar HP/Mana/Ult/Summ pixel extraction (disable when interfaceFrames=False)."""
        self.sidebar_cv_enabled = bool(enabled)

    def _empty_players_cv(self) -> Dict[int, Dict[str, Any]]:
        return {
            slot: {
                "hp_pct": None,
                "mana_pct": None,
                "ult_ready": None,
                "summ_ready": None,
                "summ_cd_s": None,
                "pos_norm": None,
            }
            for slot in range(10)
        }

    def capture_and_extract(
        self,
        t_game_s: float,
        picks: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Grab desktop frame (or lightweight partial ROIs) and run all enabled CV readers."""
        p = self.profile

        # Alt-Tab / occlusion guard: never read Chrome/Discord/VSCode pixels if user tabbed out
        if self.require_league_foreground and not self._custom_capturer and self.capturer.backend != "none":
            ok_win, win_reason = is_league_window_unobstructed()
            if not ok_win:
                self._last_capture_ok = False
                self.last_skip_reason = win_reason
                return {
                    "ok": False,
                    "reason": win_reason,
                    "players": {},
                    "team_gold": None,
                    "minimap_ok": False,
                    "backend": "paused_alt_tab",
                }
        self.last_skip_reason = None

        # Ultra-fast zero-copy path: mss partial ROIs -> Rust _cv_native
        if _cv_native is not None and self.capturer.backend == "mss":
            try:
                if self.sidebar_cv_enabled:
                    left_cap = self.capturer.grab_region_bgra(p.left_strip_box, p.width, p.height)
                    right_cap = self.capturer.grab_region_bgra(p.right_strip_box, p.width, p.height)
                    if left_cap is None or right_cap is None:
                        players_cv = None
                    else:
                        l_raw, l_w, l_h, l_c, l_ox, l_oy, sw, sh = left_cap
                        r_raw, r_w, r_h, r_c, r_ox, r_oy, _, _ = right_cap
                        rows_blue = _cv_native.extract_sidebar_metrics(
                            l_raw, l_w, l_h, l_c, l_ox, l_oy, sw, sh, float(p.width), float(p.height), self._blue_slots
                        )
                        rows_red = _cv_native.extract_sidebar_metrics(
                            r_raw, r_w, r_h, r_c, r_ox, r_oy, sw, sh, float(p.width), float(p.height), self._red_slots
                        )
                        players_cv = self._pack_native_rows(list(rows_blue) + list(rows_red), t_game_s)
                else:
                    # Pure-Worlds clean screen (interfaceFrames=False): never read map edges as fake HP!
                    players_cv = self._empty_players_cv()

                if players_cv is not None:
                    minimap_ok = False
                    if self.minimap_positions_enabled and picks:
                        templates = self._build_minimap_templates(picks)
                        if templates:
                            mm_cap = self.capturer.grab_region_bgra(p.minimap_box, p.width, p.height)
                            if mm_cap is not None:
                                mm_raw, mm_w, mm_h, mm_c, _, _, _, _ = mm_cap
                                prev_list = [(s, xy[0], xy[1]) for s, xy in self._last_positions.items()]
                                found = _cv_native.locate_minimap_champions(
                                    mm_raw, mm_w, mm_h, mm_c, templates, prev_list, 0.50
                                )
                                if found:
                                    minimap_ok = True
                                    for slot, nx, ny, _score in found:
                                        xy = (round(float(nx), 4), round(float(ny), 4))
                                        self._last_positions[int(slot)] = xy
                                        if int(slot) in players_cv:
                                            players_cv[int(slot)]["pos_norm"] = xy

                    team_gold = self._read_top_bar_gold_mss()
                    self._last_capture_ok = True
                    self._last_read_ts = time.time()
                    return {
                        "ok": True,
                        "players": players_cv,
                        "team_gold": team_gold,
                        "minimap_ok": minimap_ok,
                        "backend": "mss+rust" if self.sidebar_cv_enabled else "mss+rust_minimap_only",
                    }
            except Exception:
                pass

        frame = self.capturer.grab_bgr()
        if frame is None:
            self._last_capture_ok = False
            return {"ok": False, "players": {}, "team_gold": None, "backend": self.capturer.backend}
        return self.extract_from_frame(frame, t_game_s=t_game_s, picks=picks)

    def reset(self) -> None:
        """Clear cached minimap positions, top-bar gold history, and cooldown edges for a new game."""
        self._last_positions.clear()
        self._last_gold = {"blue": None, "red": None}
        self._ult_edges = {i: CooldownEdgeState(max_cd_s=100.0) for i in range(10)}
        self._summ_edges = {(i, s): CooldownEdgeState(max_cd_s=300.0) for i in range(10) for s in (0, 1)}

    def extract_from_frame(
        self,
        frame_bgr: Any,
        t_game_s: float,
        picks: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Pure CV extraction from an already-captured BGR numpy image (unit-testable offline)."""
        p = self.profile

        # Fast Rust single-pass path on full frame
        if _cv_native is not None and frame_bgr is not None:
            raw_info = _arr_to_raw(frame_bgr)
            if raw_info is not None:
                raw_buf, w, h, c = raw_info
                if self.sidebar_cv_enabled:
                    rows = _cv_native.extract_sidebar_metrics(
                        raw_buf, w, h, c, 0, 0, w, h, float(p.width), float(p.height), self._all_slots
                    )
                    players_cv = self._pack_native_rows(list(rows), t_game_s)
                else:
                    players_cv = self._empty_players_cv()

                minimap_ok = False
                if self.minimap_positions_enabled and picks:
                    pos_map = self._read_minimap_positions_rust(frame_bgr, picks)
                    if not pos_map:
                        pos_map = self._read_minimap_positions_external(frame_bgr, picks)
                    if pos_map:
                        minimap_ok = True
                        for slot, xy_norm in pos_map.items():
                            if slot in players_cv:
                                players_cv[slot]["pos_norm"] = xy_norm

                team_gold = self._read_top_bar_gold(frame_bgr)
                self._last_capture_ok = True
                self._last_read_ts = time.time()
                return {
                    "ok": True,
                    "players": players_cv,
                    "team_gold": team_gold,
                    "minimap_ok": minimap_ok,
                    "backend": f"{self.capturer.backend}+rust",
                }

        # Pure-Python / OpenCV fallback path
        players_cv = {}
        for side_idx, side in enumerate(("blue", "red")):
            x0, x1 = p.blue_sidebar_x if side == "blue" else p.red_sidebar_x
            ult_off = p.ult_orb_offset_blue if side == "blue" else p.ult_orb_offset_red
            summ_offs = p.summ_offsets_blue if side == "blue" else p.summ_offsets_red
            anchor_x = x0 if side == "blue" else x1

            for row in range(5):
                slot = side_idx * 5 + row
                ry = p.sidebar_y0 + row * p.sidebar_row_pitch

                hp_crop = _crop_scaled(frame_bgr, (x0, ry + p.hp_bar_dy[0], x1, ry + p.hp_bar_dy[1]), p.width, p.height)
                mp_crop = _crop_scaled(frame_bgr, (x0, ry + p.mana_bar_dy[0], x1, ry + p.mana_bar_dy[1]), p.width, p.height)
                ult_crop = _crop_scaled(
                    frame_bgr,
                    (anchor_x + ult_off[0], ry + ult_off[1], anchor_x + ult_off[2], ry + ult_off[3]),
                    p.width,
                    p.height,
                )

                hp_pct = measure_bar_fill_ratio(hp_crop, mode="hp")
                mana_pct = measure_bar_fill_ratio(mp_crop, mode="mana")
                ult_raw_ready = detect_ult_orb_ready(ult_crop)
                ult_ready, ult_cd_s = self._ult_edges[slot].update(ult_raw_ready, t_game_s)

                summs_out: List[Dict[str, Any]] = []
                for s_idx, soff in enumerate(summ_offs):
                    scrop = _crop_scaled(
                        frame_bgr,
                        (anchor_x + soff[0], ry + soff[1], anchor_x + soff[2], ry + soff[3]),
                        p.width,
                        p.height,
                    )
                    s_raw_ready = detect_summoner_ready(scrop)
                    s_ready, s_cd = self._summ_edges[(slot, s_idx)].update(s_raw_ready, t_game_s)
                    summs_out.append({"ready": s_ready, "cd_s": s_cd})

                players_cv[slot] = {
                    "hp_pct": round(hp_pct, 3),
                    "mana_pct": round(mana_pct, 3),
                    "ult_ready": ult_ready,
                    "ult_cd_s": ult_cd_s,
                    "summs": summs_out,
                    "pos_norm": None,
                }

        minimap_ok = False
        if self.minimap_positions_enabled and picks:
            pos_map = self._read_minimap_positions_external(frame_bgr, picks)
            if pos_map:
                minimap_ok = True
                for slot, xy_norm in pos_map.items():
                    if slot in players_cv:
                        players_cv[slot]["pos_norm"] = xy_norm

        team_gold = self._read_top_bar_gold(frame_bgr)
        self._last_capture_ok = True
        self._last_read_ts = time.time()
        return {
            "ok": True,
            "players": players_cv,
            "team_gold": team_gold,
            "minimap_ok": minimap_ok,
            "backend": self.capturer.backend,
        }

    def _read_minimap_positions_rust(
        self,
        frame_bgr: Any,
        picks: Dict[str, Dict[str, str]],
    ) -> Dict[int, Tuple[float, float]]:
        if _cv_native is None:
            return {}
        templates = self._build_minimap_templates(picks)
        if not templates:
            return {}
        map_crop = _crop_scaled(frame_bgr, self.profile.minimap_box, self.profile.width, self.profile.height)
        raw_info = _arr_to_raw(map_crop)
        if raw_info is None:
            return {}
        raw_buf, mw, mh, mc = raw_info
        prev_list = [(s, xy[0], xy[1]) for s, xy in self._last_positions.items()]
        found = _cv_native.locate_minimap_champions(raw_buf, mw, mh, mc, templates, prev_list, 0.50)
        out: Dict[int, Tuple[float, float]] = {}
        for slot, nx, ny, _score in found:
            xy = (round(float(nx), 4), round(float(ny), 4))
            self._last_positions[int(slot)] = xy
            out[int(slot)] = xy
        return out

    def _read_top_bar_gold_mss(self) -> Optional[Dict[str, int]]:
        """Grab top-bar blue & red team gold ROIs via mss and run bitmap digit OCR."""
        p = self.profile
        out: Dict[str, int] = {}
        for side, box in (("blue", p.top_gold_blue), ("red", p.top_gold_red)):
            cap = self.capturer.grab_region_bgra(box, p.width, p.height)
            if cap is None:
                continue
            raw_bytes, cw, ch, cc, _, _, _, _ = cap
            val = read_top_bar_gold_raw_bytes(raw_bytes, cw, ch, cc)
            if val is not None and 500 <= val <= 250_000:
                prev = self._last_gold.get(side)
                if prev is not None and abs(val - prev) > 12_000:
                    continue
                self._last_gold[side] = val
                out[side] = val
        return out if len(out) == 2 else None

    def _read_top_bar_gold(self, frame_bgr: Any) -> Optional[Dict[str, int]]:
        """Read exact team gold via self-contained top-bar bitmap digit OCR with outlier clamping."""
        try:
            out: Dict[str, int] = {}
            for side, box in (("blue", self.profile.top_gold_blue), ("red", self.profile.top_gold_red)):
                crop = _crop_scaled(frame_bgr, box, self.profile.width, self.profile.height)
                if crop is None:
                    continue
                val = read_top_bar_gold_crop(crop)
                if isinstance(val, int) and 500 <= val <= 250_000:
                    prev = self._last_gold.get(side)
                    if prev is not None and abs(val - prev) > 12_000:
                        continue
                    self._last_gold[side] = val
                    out[side] = val
            return out if len(out) == 2 else None
        except Exception:
            return None

    def _read_minimap_positions_external(
        self,
        frame_bgr: Any,
        picks: Dict[str, Dict[str, str]],
    ) -> Dict[int, Tuple[float, float]]:
        """Optional fallback hook into external minimap reader when present."""
        try:
            from demon.vision import positions as POS

            map_crop = _crop_scaled(frame_bgr, self.profile.minimap_box, self.profile.width, self.profile.height)
            if map_crop is None:
                return {}
            res = POS.read_frame(map_crop, picks=picks)
            out: Dict[int, Tuple[float, float]] = {}
            for entry in (res or {}).get("champions") or []:
                team = entry.get("team")
                role = str(entry.get("role") or "").lower()
                x, y = entry.get("x"), entry.get("y")
                if team in ("blue", "red") and role in _ROLES_ORDER and x is not None and y is not None:
                    slot = (0 if team == "blue" else 5) + _ROLES_ORDER.index(role)
                    nx = max(0.0, min(1.0, float(x) / 14870.0))
                    ny = max(0.0, min(1.0, float(y) / 14870.0))
                    if math.isfinite(nx) and math.isfinite(ny):
                        out[slot] = (round(nx, 4), round(ny, 4))
            return out
        except Exception:
            return {}
