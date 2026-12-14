"""Pure-Python OBS Studio WebSocket v5 client built on ``websockets`` + stdlib.

Implements OBS WS v5 protocol OpCodes:
- Op 0: Hello (with optional SHA-256 challenge/salt authentication)
- Op 1: Identify
- Op 2: Identified
- Op 5: Event (dispatches ``ReplayBufferSaved``, ``MediaInputPlaybackEnded``, etc.)
- Op 6: Request
- Op 7: RequestResponse
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional

import websockets

from broadcast.schema import OBSConfig, OBSStatus, ShowPhase

EventCallback = Callable[[str, Dict[str, Any]], Awaitable[None] | None]


def compute_obs_auth(password: str, salt: str, challenge: str) -> str:
    """Compute the OBS WebSocket v5 SHA-256 authentication token."""
    secret_hash = hashlib.sha256((password + salt).encode("utf-8")).digest()
    secret_b64 = base64.b64encode(secret_hash).decode("ascii")
    auth_hash = hashlib.sha256((secret_b64 + challenge).encode("utf-8")).digest()
    return base64.b64encode(auth_hash).decode("ascii")


BREAK_AUDIO_KINDS = {
    "wasapi_input_capture",
    "wasapi_process_output_capture",
    "coreaudio_input_capture",
    "pulse_input_capture",
}
BREAK_AUDIO_KEYWORDS = ("mic", "voice", "discord", "caster", "aux")
BREAK_AUDIO_EXCLUDES = ("replay_media", "montage_media", "music", "bgm")


def is_break_mutable_input(input_name: str, input_kind: str = "") -> bool:
    """Return True if an OBS audio input is a caster mic/voice/discord source to mute on break."""
    low_name = str(input_name or "").strip().lower()
    low_kind = str(input_kind or "").strip().lower()
    if not low_name:
        return False
    if any(ex in low_name for ex in BREAK_AUDIO_EXCLUDES):
        return False
    if low_kind in BREAK_AUDIO_KINDS:
        return True
    return any(kw in low_name for kw in BREAK_AUDIO_KEYWORDS)


class OBSWebSocketClient:
    """Async OBS WebSocket v5 client for scene switching and Replay Buffer automation."""

    def __init__(self, config: Optional[OBSConfig] = None) -> None:
        self.config = config or OBSConfig()
        self._ws: Any = None
        self._reader_task: Optional[asyncio.Task[Any]] = None
        self._pending: Dict[str, asyncio.Future[Dict[str, Any]]] = {}
        self._event_callbacks: List[EventCallback] = []
        self._connected: bool = False
        self._current_scene: str = ""
        self._replay_buffer_active: bool = False
        self._last_saved_path: Optional[str] = None
        self._recent_calls: List[str] = []
        self._break_muted_inputs: List[str] = []

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def current_scene(self) -> str:
        return self._current_scene

    def on_event(self, cb: EventCallback) -> None:
        self._event_callbacks.append(cb)

    def _record_call(self, label: str) -> None:
        self._recent_calls.append(label)
        if len(self._recent_calls) > 25:
            self._recent_calls = self._recent_calls[-25:]

    async def connect(self, timeout: float = 5.0) -> bool:
        uri = f"ws://{self.config.host}:{self.config.port}"
        try:
            self._ws = await asyncio.wait_for(websockets.connect(uri), timeout=timeout)
            raw_hello = await asyncio.wait_for(self._ws.recv(), timeout=timeout)
            hello = json.loads(raw_hello)
            if hello.get("op") != 0:
                raise RuntimeError(f"Expected OBS Hello (op=0), got {hello.get('op')}")

            identify_data: Dict[str, Any] = {
                "rpcVersion": 1,
                # Subscribe to General + Scenes + Transitions + Outputs + MediaInputs
                "eventSubscriptions": 1 | 4 | 16 | 64 | 256,
            }
            auth_info = (hello.get("d") or {}).get("authentication")
            if auth_info:
                identify_data["authentication"] = compute_obs_auth(
                    self.config.password,
                    auth_info["salt"],
                    auth_info["challenge"],
                )

            await self._ws.send(json.dumps({"op": 1, "d": identify_data}))
            raw_ident = await asyncio.wait_for(self._ws.recv(), timeout=timeout)
            ident = json.loads(raw_ident)
            if ident.get("op") != 2:
                raise RuntimeError(f"OBS Identify rejected: {ident}")

            self._connected = True
            self._reader_task = asyncio.create_task(self._read_loop())
            self._record_call(f"Connected ({uri})")
            # Query OBS's real current program scene & replay buffer state so we never skip a switch
            try:
                sc_data = await self.request("GetCurrentProgramScene", timeout=2.0)
                live_scene = sc_data.get("currentProgramSceneName") or sc_data.get("sceneName") or ""
                if live_scene:
                    self._current_scene = str(live_scene)
            except Exception:
                self._current_scene = ""
            try:
                rb_data = await self.request("GetReplayBufferStatus", timeout=2.0)
                if "outputActive" in rb_data:
                    self._replay_buffer_active = bool(rb_data["outputActive"])
            except Exception:
                pass
            return True
        except Exception as exc:
            self._connected = False
            self._record_call(f"Connect failed: {exc}")
            await self.close()
            return False

    async def close(self) -> None:
        self._connected = False
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        for fut in self._pending.values():
            if not fut.done():
                fut.cancel()
        self._pending.clear()

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                msg = json.loads(raw)
                op = msg.get("op")
                data = msg.get("d") or {}
                if op == 7:  # RequestResponse
                    req_id = data.get("requestId")
                    fut = self._pending.pop(req_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(data)
                elif op == 5:  # Event
                    ev_type = str(data.get("eventType", ""))
                    ev_data = data.get("eventData") or {}
                    if ev_type == "ReplayBufferSaved":
                        self._last_saved_path = ev_data.get("savedReplayPath")
                    elif ev_type == "CurrentProgramSceneChanged":
                        self._current_scene = str(ev_data.get("sceneName", self._current_scene))
                    elif ev_type == "ReplayBufferStateChanged":
                        self._replay_buffer_active = bool(ev_data.get("outputActive", False))
                    for cb in list(self._event_callbacks):
                        res = cb(ev_type, ev_data)
                        if asyncio.iscoroutine(res):
                            await res
        except asyncio.CancelledError:
            raise
        except Exception:
            self._connected = False

    async def request(
        self,
        request_type: str,
        request_data: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = 4.0,
    ) -> Dict[str, Any]:
        if not self._connected or self._ws is None:
            raise RuntimeError("OBS WebSocket is not connected")
        req_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut

        payload: Dict[str, Any] = {
            "op": 6,
            "d": {
                "requestType": request_type,
                "requestId": req_id,
            },
        }
        if request_data is not None:
            payload["d"]["requestData"] = request_data

        await self._ws.send(json.dumps(payload))
        self._record_call(request_type)
        resp = await asyncio.wait_for(fut, timeout=timeout)
        status = resp.get("requestStatus") or {}
        if not status.get("result", False):
            raise RuntimeError(
                f"OBS request {request_type} failed (code={status.get('code')}): {status.get('comment', '')}"
            )
        return resp.get("responseData") or {}

    # ------------------------------------------------------------------
    # High-level Broadcast & Replay Buffer Requests
    # ------------------------------------------------------------------

    async def start_replay_buffer(self) -> None:
        try:
            await self.request("StartReplayBuffer")
        except RuntimeError:
            # Already running (code 500) is non-fatal
            pass
        self._replay_buffer_active = True

    async def save_replay_buffer(self) -> None:
        await self.request("SaveReplayBuffer")

    async def get_last_replay_buffer_replay(self) -> Optional[str]:
        data = await self.request("GetLastReplayBufferReplay")
        path = data.get("savedReplayPath")
        if path:
            self._last_saved_path = str(path)
        return self._last_saved_path

    async def set_input_settings(
        self, input_name: str, input_settings: Dict[str, Any], *, overlay: bool = True
    ) -> None:
        await self.request(
            "SetInputSettings",
            {
                "inputName": input_name,
                "inputSettings": input_settings,
                "overlay": overlay,
            },
        )

    async def set_current_scene_transition(self, transition_name: str) -> None:
        if not transition_name:
            return
        try:
            await self.request(
                "SetCurrentSceneTransition",
                {"transitionName": transition_name},
            )
        except Exception:
            # Optional custom stinger/transition may not exist in user's OBS collection;
            # keep OBS's active Fade/Cut transition and never block SetCurrentProgramScene!
            pass

    async def set_current_program_scene(self, scene_name: str) -> None:
        await self.request(
            "SetCurrentProgramScene",
            {"sceneName": scene_name},
        )
        self._current_scene = scene_name

    async def set_media_input_cursor(self, input_name: str, media_cursor_ms: int) -> None:
        await self.request(
            "SetMediaInputCursor",
            {"inputName": input_name, "mediaCursor": max(0, int(media_cursor_ms))},
        )

    async def trigger_media_input_action(self, input_name: str, action: str) -> None:
        await self.request(
            "TriggerMediaInputAction",
            {"inputName": input_name, "mediaAction": action},
        )

    def scene_for_phase(self, phase: ShowPhase) -> str:
        mapping = {
            "pregame": self.config.scene_pregame,
            "draft": self.config.scene_draft,
            "loading": self.config.scene_loading,
            "live": self.config.scene_live,
            "postgame_debrief": self.config.scene_postgame,
            "postgame_montage": self.config.scene_montage,
            "postgame_breakdown": self.config.scene_postgame,
            "awaiting_next_draft": self.config.scene_postgame,
            "break": self.config.scene_break,
        }
        return mapping.get(phase, self.config.scene_live)

    async def mute_break_audio(self) -> List[str]:
        """Mute active caster mic / Discord voice inputs on Break, remembering ONLY inputs we muted."""
        if not self._connected:
            return []
        try:
            data = await self.request("GetInputList", timeout=2.0)
        except Exception:
            return list(self._break_muted_inputs)
        inputs = data.get("inputs") or []
        for item in inputs:
            if not isinstance(item, dict):
                continue
            name = str(item.get("inputName") or "").strip()
            kind = str(item.get("inputKind") or item.get("unversionedInputKind") or "").strip()
            if not is_break_mutable_input(name, kind):
                continue
            if name in self._break_muted_inputs:
                continue
            try:
                m_res = await self.request("GetInputMute", {"inputName": name}, timeout=1.5)
                if not bool(m_res.get("inputMuted", False)):
                    await self.request("SetInputMute", {"inputName": name, "inputMuted": True}, timeout=1.5)
                    self._break_muted_inputs.append(name)
            except Exception:
                continue
        return list(self._break_muted_inputs)

    async def restore_break_audio(self) -> List[str]:
        """Unmute ONLY the audio inputs muted by mute_break_audio() and clear the tracked list."""
        to_restore = list(self._break_muted_inputs)
        self._break_muted_inputs.clear()
        if not self._connected or not to_restore:
            return []
        restored: List[str] = []
        for name in to_restore:
            try:
                await self.request("SetInputMute", {"inputName": name, "inputMuted": False}, timeout=1.5)
                restored.append(name)
            except Exception:
                continue
        return restored

    async def switch_scene(self, scene_name: str, *, use_stinger: bool = True) -> None:
        if self._current_scene and scene_name == self._current_scene:
            return
        if use_stinger and self.config.stinger_transition:
            await self.set_current_scene_transition(self.config.stinger_transition)
        elif self.config.default_transition:
            await self.set_current_scene_transition(self.config.default_transition)
        await self.set_current_program_scene(scene_name)

    async def switch_to_phase(self, phase: ShowPhase, *, use_stinger: bool = True) -> str:
        target = self.scene_for_phase(phase)
        await self.switch_scene(target, use_stinger=use_stinger)
        return target

    def status(self) -> OBSStatus:
        return OBSStatus(
            connected=self._connected,
            mock=False,
            current_scene=self._current_scene,
            replay_buffer_active=self._replay_buffer_active,
            last_saved_path=self._last_saved_path,
            recent_calls=list(self._recent_calls[-12:]),
        )
