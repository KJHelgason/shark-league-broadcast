"""Optional Twitch Helix Channel Points Predictions bridge.

Strictly opt-in and safe no-op whenever unconfigured or disabled.
Reads credentials from environment variables by default:
- ``TWITCH_CLIENT_ID``
- ``TWITCH_ACCESS_TOKEN`` (OAuth user token with ``channel:manage:predictions``)
- ``TWITCH_BROADCASTER_ID``

Never logs or exposes access tokens.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Sequence

import httpx

logger = logging.getLogger("broadcast.integrations.twitch_predictions")

HELIX_PREDICTIONS_URL = "https://api.twitch.tv/helix/predictions"


class TwitchPredictionsBridge:
    """Async Twitch Helix Predictions lifecycle manager (create / resolve / cancel)."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        client_id: Optional[str] = None,
        access_token: Optional[str] = None,
        broadcaster_id: Optional[str] = None,
        timeout_s: float = 5.0,
    ) -> None:
        self.enabled: bool = bool(enabled)
        self._client_id: str = str(client_id if client_id is not None else os.environ.get("TWITCH_CLIENT_ID", "")).strip()
        self._access_token: str = str(
            access_token if access_token is not None else os.environ.get("TWITCH_ACCESS_TOKEN", "")
        ).strip()
        self._broadcaster_id: str = str(
            broadcaster_id if broadcaster_id is not None else os.environ.get("TWITCH_BROADCASTER_ID", "")
        ).strip()
        self.timeout_s: float = float(timeout_s)

        self.active_prediction_id: Optional[str] = None
        self.active_title: str = ""
        self.active_status: str = "IDLE"
        self.active_outcomes: List[Dict[str, str]] = []
        self.last_error: Optional[str] = None

    def configure(
        self,
        *,
        enabled: Optional[bool] = None,
        client_id: Optional[str] = None,
        access_token: Optional[str] = None,
        broadcaster_id: Optional[str] = None,
    ) -> None:
        if enabled is not None:
            self.enabled = bool(enabled)
        if client_id is not None:
            self._client_id = str(client_id).strip()
        if access_token is not None:
            self._access_token = str(access_token).strip()
        if broadcaster_id is not None:
            self._broadcaster_id = str(broadcaster_id).strip()

    @property
    def configured(self) -> bool:
        return bool(self._client_id and self._access_token and self._broadcaster_id)

    def is_ready(self) -> bool:
        return self.enabled and self.configured

    def status(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "configured": self.configured,
            "active_prediction_id": self.active_prediction_id,
            "title": self.active_title,
            "status": self.active_status,
            "outcomes": list(self.active_outcomes),
            "last_error": self.last_error,
        }

    def _headers(self) -> Dict[str, str]:
        return {
            "Client-Id": self._client_id,
            "Authorization": f"Bearer {self._access_token}",
            "Content-Type": "application/json",
        }

    async def create_prediction(
        self,
        title: str,
        outcomes: Sequence[str],
        *,
        prediction_window_s: int = 120,
    ) -> Dict[str, Any]:
        """Create a live Twitch Channel Points prediction (safe no-op if unconfigured/disabled)."""
        if not self.enabled:
            return {"ok": False, "skipped": True, "reason": "twitch_predictions_disabled"}
        if not self.configured:
            return {"ok": False, "skipped": True, "reason": "twitch_credentials_unconfigured"}

        clean_title = str(title or "Who wins this game?").strip()[:45]
        clean_outcomes = [str(o).strip()[:25] for o in outcomes if str(o).strip()][:2]
        if len(clean_outcomes) < 2:
            clean_outcomes = ["Blue Team", "Red Team"]

        body = {
            "broadcaster_id": self._broadcaster_id,
            "title": clean_title,
            "outcomes": [{"title": o} for o in clean_outcomes],
            "prediction_window": max(30, min(1800, int(prediction_window_s))),
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                resp = await client.post(HELIX_PREDICTIONS_URL, headers=self._headers(), json=body)
                if resp.status_code not in (200, 201):
                    self.last_error = f"Twitch Helix HTTP {resp.status_code}"
                    logger.warning("Twitch create_prediction failed: HTTP %s", resp.status_code)
                    return {"ok": False, "error": self.last_error, "status_code": resp.status_code}
                data = resp.json()
                rows = data.get("data") or []
                if not rows:
                    self.last_error = "Empty Twitch response"
                    return {"ok": False, "error": self.last_error}
                pred = rows[0]
                self.active_prediction_id = str(pred.get("id") or "") or None
                self.active_title = str(pred.get("title") or clean_title)
                self.active_status = str(pred.get("status") or "ACTIVE")
                self.active_outcomes = [
                    {"id": str(o.get("id") or ""), "title": str(o.get("title") or "")}
                    for o in (pred.get("outcomes") or [])
                ]
                self.last_error = None
                return {"ok": True, "prediction": self.status()}
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.debug("Twitch create_prediction error: %s", self.last_error)
            return {"ok": False, "error": self.last_error}

    async def resolve_prediction(
        self,
        *,
        winner_index: Optional[int] = None,
        winner_side: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resolve the active Twitch prediction for Blue (0) or Red (1)."""
        if not self.enabled:
            return {"ok": False, "skipped": True, "reason": "twitch_predictions_disabled"}
        if not self.configured:
            return {"ok": False, "skipped": True, "reason": "twitch_credentials_unconfigured"}
        if not self.active_prediction_id or len(self.active_outcomes) < 2:
            return {"ok": False, "skipped": True, "reason": "no_active_prediction"}

        idx = winner_index
        if idx is None and winner_side in ("blue", "red"):
            idx = 0 if winner_side == "blue" else 1
        if idx is None or idx < 0 or idx >= len(self.active_outcomes):
            return {"ok": False, "error": "invalid_winner_outcome"}

        winning_outcome_id = self.active_outcomes[idx].get("id")
        if not winning_outcome_id:
            return {"ok": False, "error": "missing_winning_outcome_id"}

        body = {
            "broadcaster_id": self._broadcaster_id,
            "id": self.active_prediction_id,
            "status": "RESOLVED",
            "winning_outcome_id": winning_outcome_id,
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                resp = await client.patch(HELIX_PREDICTIONS_URL, headers=self._headers(), json=body)
                if resp.status_code != 200:
                    self.last_error = f"Twitch Helix HTTP {resp.status_code}"
                    return {"ok": False, "error": self.last_error, "status_code": resp.status_code}
                self.active_status = "RESOLVED"
                self.active_prediction_id = None
                self.last_error = None
                return {"ok": True, "prediction": self.status(), "winning_outcome_id": winning_outcome_id}
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return {"ok": False, "error": self.last_error}

    async def cancel_prediction(self) -> Dict[str, Any]:
        """Cancel and refund the active Twitch prediction cleanly."""
        if not self.configured or not self.active_prediction_id:
            self.active_prediction_id = None
            self.active_status = "IDLE"
            return {"ok": False, "skipped": True, "reason": "no_active_prediction"}
        body = {
            "broadcaster_id": self._broadcaster_id,
            "id": self.active_prediction_id,
            "status": "CANCELED",
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                resp = await client.patch(HELIX_PREDICTIONS_URL, headers=self._headers(), json=body)
                if resp.status_code != 200:
                    self.last_error = f"Twitch Helix HTTP {resp.status_code}"
                    return {"ok": False, "error": self.last_error}
                self.active_status = "CANCELED"
                self.active_prediction_id = None
                self.last_error = None
                return {"ok": True, "prediction": self.status()}
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return {"ok": False, "error": self.last_error}
