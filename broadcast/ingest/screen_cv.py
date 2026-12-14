"""100% Vanguard-safe out-of-process Screen Capture & Spectator HUD CV extractor.

Zero memory reads, zero DLL injection: captures the 1920x1080 LoL Spectator
desktop window out-of-process (dxcam -> mss -> PIL.ImageGrab fallback) and reads:
  1. Left & Right Spectator Sidebar HP% and Mana% bar fill ratios (10 Hz)
  2. Ultimate Ready green-orb indicator + Summoner Spell CD wipe edge tracker
  3. Top-Bar Team Gold digits (with temporal outlier clamp)
  4. Optional Minimap portrait tracking via ``demon.vision.positions`` (normalized [0..1])
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

try:
    import cv2  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional in --no-cv standalone mode
    cv2 = None

try:
    import numpy as np  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional in --no-cv standalone mode
    np = None


@dataclass
class SpectatorROIProfile:
    """Fixed ROI boxes for 1920x1080 LoL Spectator Client (100% HUD scale).

    Boxes are (x0, y0, x1, y1) in 1920x1080 source pixels.
    """

    width: int = 1920
    height: int = 1080
    # Left (blue) and Right (red) sidebar 5-champion stacks
    blue_sidebar_x: Tuple[int, int] = (20, 74)
    red_sidebar_x: Tuple[int, int] = (1846, 1900)
    sidebar_y0: int = 186
    sidebar_row_pitch: int = 104
    hp_bar_dy: Tuple[int, int] = (52, 60)
    mana_bar_dy: Tuple[int, int] = (62, 68)
    ult_orb_offset_blue: Tuple[int, int, int, int] = (58, 4, 72, 18)
    ult_orb_offset_red: Tuple[int, int, int, int] = (-18, 4, -4, 18)
    summ_offsets_blue: Tuple[Tuple[int, int, int, int], Tuple[int, int, int, int]] = (
        (56, 20, 72, 36),
        (56, 38, 72, 54),
    )
    summ_offsets_red: Tuple[Tuple[int, int, int, int], Tuple[int, int, int, int]] = (
        (-18, 20, -2, 36),
        (-18, 38, -2, 54),
    )
    # Native Spectator Top-Bar Team Gold boxes
    top_gold_blue: Tuple[int, int, int, int] = (730, 8, 825, 36)
    top_gold_red: Tuple[int, int, int, int] = (1095, 8, 1190, 36)
    # Native Spectator Minimap crop (bottom right)
    minimap_box: Tuple[int, int, int, int] = (1636, 796, 1920, 1080)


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
    """Out-of-process 1080p frame grabber: dxcam -> mss -> PIL.ImageGrab."""

    def __init__(self) -> None:
        self.backend: str = "none"
        self._cam: Any = None
        self._mss: Any = None
        self._init_backend()

    def _init_backend(self) -> None:
        try:
            import dxcam  # type: ignore[import-not-found]

            self._cam = dxcam.create(output_color="BGR")
            self.backend = "dxcam"
            return
        except Exception:
            pass
        try:
            import mss  # type: ignore[import-not-found]

            self._mss = mss.mss()
            self.backend = "mss"
            return
        except Exception:
            pass
        try:
            from PIL import ImageGrab  # noqa: F401

            self.backend = "pil_imagegrab"
        except Exception:
            self.backend = "none"

    def grab_bgr(self) -> Optional[np.ndarray]:
        """Capture primary screen as a HxWx3 uint8 BGR numpy array (or None on error)."""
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
                    return cv2.cvtColor(arr[:, :, :3], cv2.COLOR_RGB2BGR)
            except Exception:
                return None
        return None


def _crop_scaled(frame_bgr: np.ndarray, box: Tuple[int, int, int, int], ref_w: int = 1920, ref_h: int = 1080) -> Optional[np.ndarray]:
    h, w = frame_bgr.shape[:2]
    if h < 100 or w < 100:
        return None
    sx, sy = w / float(ref_w), h / float(ref_h)
    x0 = max(0, min(w - 1, int(round(box[0] * sx))))
    y0 = max(0, min(h - 1, int(round(box[1] * sy))))
    x1 = max(x0 + 1, min(w, int(round(box[2] * sx))))
    y1 = max(y0 + 1, min(h, int(round(box[3] * sy))))
    return frame_bgr[y0:y1, x0:x1]


def measure_bar_fill_ratio(crop_bgr: Optional[Any], mode: str = "hp") -> float:
    """Compute horizontal fill fraction [0.0..1.0] of a LoL HP or Mana/Resource bar."""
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
    if cv2 is None or np is None or crop_bgr is None or crop_bgr.size == 0:
        return False
    hsv = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2HSV)
    green_mask = (hsv[:, :, 0] >= 35) & (hsv[:, :, 0] <= 90) & (hsv[:, :, 1] >= 80) & (hsv[:, :, 2] >= 100)
    return float(green_mask.mean()) >= 0.18


def detect_summoner_ready(crop_bgr: Optional[Any]) -> bool:
    """Detect whether a summoner spell square is colored/bright (ready) vs darkened (cooldown)."""
    if cv2 is None or np is None or crop_bgr is None or crop_bgr.size == 0:
        return True
    hsv = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2HSV)
    mean_v = float(hsv[:, :, 2].mean())
    mean_s = float(hsv[:, :, 1].mean())
    # Cooldown dark wipe drops brightness sharply (< 85) and desaturates icon
    return mean_v >= 85.0 and mean_s >= 40.0


class ScreenCVExtractor:
    """Extracts 10Hz sidebar HP/Mana/Ult/Summoners, Top-Bar Gold, and optional Minimap positions."""

    def __init__(
        self,
        profile: Optional[SpectatorROIProfile] = None,
        minimap_positions_enabled: bool = False,
        capturer: Optional[ScreenCapturer] = None,
    ) -> None:
        self.profile = profile or SpectatorROIProfile()
        self.minimap_positions_enabled = bool(minimap_positions_enabled)
        self.capturer = capturer or ScreenCapturer()
        self._ult_edges: Dict[int, CooldownEdgeState] = {i: CooldownEdgeState(max_cd_s=100.0) for i in range(10)}
        self._summ_edges: Dict[Tuple[int, int], CooldownEdgeState] = {
            (i, s): CooldownEdgeState(max_cd_s=300.0) for i in range(10) for s in (0, 1)
        }
        self._last_gold: Dict[str, Optional[int]] = {"blue": None, "red": None}
        self._last_capture_ok: bool = False
        self._last_read_ts: float = 0.0

    def capture_and_extract(
        self,
        t_game_s: float,
        picks: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Grab desktop frame and run all enabled CV readers."""
        frame = self.capturer.grab_bgr()
        if frame is None:
            self._last_capture_ok = False
            return {"ok": False, "players": {}, "team_gold": None, "backend": self.capturer.backend}
        return self.extract_from_frame(frame, t_game_s=t_game_s, picks=picks)

    def extract_from_frame(
        self,
        frame_bgr: np.ndarray,
        t_game_s: float,
        picks: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Pure CV extraction from an already-captured BGR numpy image (unit-testable offline)."""
        p = self.profile
        players_cv: Dict[int, Dict[str, Any]] = {}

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

        # Optional minimap portrait positions via Demon_Drafter's minimap reader
        minimap_ok = False
        if self.minimap_positions_enabled and picks:
            pos_map = self._read_minimap_positions(frame_bgr, picks)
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

    def _read_top_bar_gold(self, frame_bgr: np.ndarray) -> Optional[Dict[str, int]]:
        """Read team gold via Demon_Drafter's topbar OCR if available, with outlier clamping."""
        try:
            from demon.vision import digits as DG

            # Use top-bar digit OCR only when trained glyph model is present
            model = getattr(DG, "load_fonts", lambda: None)()
            if not model:
                return None
            out: Dict[str, int] = {}
            for side, box in (("blue", self.profile.top_gold_blue), ("red", self.profile.top_gold_red)):
                crop = _crop_scaled(frame_bgr, box, self.profile.width, self.profile.height)
                if crop is None:
                    continue
                val = getattr(DG, "read_gold", lambda _c: None)(crop)
                if isinstance(val, (int, float)) and val >= 2500:
                    prev = self._last_gold.get(side)
                    # Outlier clamp: reject jumps > 8,000g in one tick
                    if prev is not None and abs(int(val) - prev) > 8000:
                        continue
                    self._last_gold[side] = int(val)
                    out[side] = int(val)
            return out if len(out) == 2 else None
        except Exception:
            return None

    def _read_minimap_positions(
        self,
        frame_bgr: np.ndarray,
        picks: Dict[str, Dict[str, str]],
    ) -> Dict[int, Tuple[float, float]]:
        """Lazy hook into demon.vision.positions for normalized [0..1] champion coordinates."""
        try:
            from demon.vision import positions as POS

            map_crop = _crop_scaled(frame_bgr, self.profile.minimap_box, self.profile.width, self.profile.height)
            if map_crop is None:
                return {}
            res = POS.read_frame(map_crop, picks=picks)
            roles = ("top", "jungle", "mid", "bot", "support")
            out: Dict[int, Tuple[float, float]] = {}
            for entry in (res or {}).get("champions") or []:
                team = entry.get("team")
                role = str(entry.get("role") or "").lower()
                x, y = entry.get("x"), entry.get("y")
                if team in ("blue", "red") and role in roles and x is not None and y is not None:
                    slot = (0 if team == "blue" else 5) + roles.index(role)
                    nx = max(0.0, min(1.0, float(x) / 14870.0))
                    ny = max(0.0, min(1.0, float(y) / 14870.0))
                    if math.isfinite(nx) and math.isfinite(ny):
                        out[slot] = (round(nx, 4), round(ny, 4))
            return out
        except Exception:
            return {}
