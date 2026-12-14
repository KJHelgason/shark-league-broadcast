"""Offline deterministic MockOBSClient for zero-OBS testing and sim mode."""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Dict, List, Optional

from broadcast.obs.client import is_break_mutable_input
from broadcast.schema import OBSConfig, OBSStatus, ShowPhase

EventCallback = Callable[[str, Dict[str, Any]], Awaitable[None] | None]


class MockOBSClient:
    """Records every OBS WebSocket v5 call and simulates ReplayBufferSaved events."""

    def __init__(self, config: Optional[OBSConfig] = None) -> None:
        self.config = config or OBSConfig()
        self.connected: bool = True
        self.current_scene: str = self.config.scene_live
        self.current_transition: str = self.config.default_transition
        self.replay_buffer_active: bool = True
        self.last_saved_path: Optional[str] = None
        self.calls: List[Dict[str, Any]] = []
        self._save_counter: int = 0
        self._event_callbacks: List[EventCallback] = []
        self._input_settings: Dict[str, Dict[str, Any]] = {}
        self._media_cursors: Dict[str, int] = {}
        self.mock_inputs: List[Dict[str, Any]] = [
            {"inputName": "Mic/Aux", "inputKind": "wasapi_input_capture", "muted": False},
            {"inputName": "Discord_Comms", "inputKind": "wasapi_process_output_capture", "muted": False},
            {"inputName": "CoCaster_PreMuted_Mic", "inputKind": "wasapi_input_capture", "muted": True},
            {"inputName": "Break_BGM_Music", "inputKind": "ffmpeg_source", "muted": False},
            {"inputName": "Replay_Media", "inputKind": "ffmpeg_source", "muted": False},
        ]
        self._break_muted_inputs: List[str] = []

    def on_event(self, cb: EventCallback) -> None:
        self._event_callbacks.append(cb)

    def _log(self, request_type: str, data: Optional[Dict[str, Any]] = None) -> None:
        self.calls.append({"request": request_type, "data": data or {}})

    async def _emit(self, ev_type: str, ev_data: Dict[str, Any]) -> None:
        for cb in list(self._event_callbacks):
            res = cb(ev_type, ev_data)
            if asyncio.iscoroutine(res):
                await res

    async def connect(self, timeout: float = 5.0) -> bool:
        self.connected = True
        self._log("Connect", {"mock": True})
        return True

    async def close(self) -> None:
        self.connected = False
        self._log("Close")

    async def start_replay_buffer(self) -> None:
        self.replay_buffer_active = True
        self._log("StartReplayBuffer")

    async def save_replay_buffer(self) -> None:
        self._save_counter += 1
        self.last_saved_path = f"C:/Broadcast/Replays/replay_{self._save_counter:03d}.mkv"
        self._log("SaveReplayBuffer", {"savedReplayPath": self.last_saved_path})
        await self._emit("ReplayBufferSaved", {"savedReplayPath": self.last_saved_path})

    async def get_last_replay_buffer_replay(self) -> Optional[str]:
        self._log("GetLastReplayBufferReplay")
        return self.last_saved_path

    async def set_input_settings(
        self, input_name: str, input_settings: Dict[str, Any], *, overlay: bool = True
    ) -> None:
        self._input_settings.setdefault(input_name, {}).update(input_settings)
        self._log(
            "SetInputSettings",
            {"inputName": input_name, "inputSettings": dict(input_settings), "overlay": overlay},
        )

    async def set_current_scene_transition(self, transition_name: str) -> None:
        self.current_transition = transition_name
        self._log("SetCurrentSceneTransition", {"transitionName": transition_name})

    async def set_current_program_scene(self, scene_name: str) -> None:
        self.current_scene = scene_name
        self._log("SetCurrentProgramScene", {"sceneName": scene_name})
        await self._emit("CurrentProgramSceneChanged", {"sceneName": scene_name})

    async def set_media_input_cursor(self, input_name: str, media_cursor_ms: int) -> None:
        self._media_cursors[input_name] = max(0, int(media_cursor_ms))
        self._log("SetMediaInputCursor", {"inputName": input_name, "mediaCursor": max(0, int(media_cursor_ms))})

    async def trigger_media_input_action(self, input_name: str, action: str) -> None:
        self._log("TriggerMediaInputAction", {"inputName": input_name, "mediaAction": action})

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
        """Mute matching unmuted mock audio/mic/discord inputs and record ONLY the ones we muted."""
        self._log("GetInputList")
        for inp in self.mock_inputs:
            name = str(inp.get("inputName") or "")
            kind = str(inp.get("inputKind") or "")
            if not is_break_mutable_input(name, kind):
                continue
            if name in self._break_muted_inputs:
                continue
            self._log("GetInputMute", {"inputName": name})
            if not bool(inp.get("muted", False)):
                inp["muted"] = True
                self._break_muted_inputs.append(name)
                self._log("SetInputMute", {"inputName": name, "inputMuted": True})
        return list(self._break_muted_inputs)

    async def restore_break_audio(self) -> List[str]:
        """Unmute ONLY the inputs muted by mute_break_audio() and clear the tracked list."""
        to_restore = list(self._break_muted_inputs)
        self._break_muted_inputs.clear()
        restored: List[str] = []
        for name in to_restore:
            for inp in self.mock_inputs:
                if inp.get("inputName") == name:
                    inp["muted"] = False
                    restored.append(name)
                    self._log("SetInputMute", {"inputName": name, "inputMuted": False})
                    break
        return restored

    async def switch_scene(self, scene_name: str, *, use_stinger: bool = True) -> None:
        if scene_name == self.current_scene:
            return
        await self.set_current_scene_transition(
            self.config.stinger_transition if use_stinger else self.config.default_transition
        )
        await self.set_current_program_scene(scene_name)

    async def switch_to_phase(self, phase: ShowPhase, *, use_stinger: bool = True) -> str:
        target = self.scene_for_phase(phase)
        await self.switch_scene(target, use_stinger=use_stinger)
        return target

    def status(self) -> OBSStatus:
        labels = [
            f"{c['request']}({c['data'].get('sceneName') or c['data'].get('transitionName') or c['data'].get('inputName') or ''})".rstrip("()")
            for c in self.calls[-12:]
        ]
        return OBSStatus(
            connected=self.connected,
            mock=True,
            current_scene=self.current_scene,
            replay_buffer_active=self.replay_buffer_active,
            last_saved_path=self.last_saved_path,
            recent_calls=labels,
        )
