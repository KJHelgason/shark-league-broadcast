"""Offline deterministic MockOBSClient for zero-OBS testing and sim mode."""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from broadcast.obs.client import (
    CAMERA_INPUT_KINDS,
    MIC_INPUT_KINDS,
    is_break_mutable_input,
    is_camera_obs_input,
)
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
        self._input_volumes_db: Dict[str, float] = {}
        self._media_cursors: Dict[str, int] = {}
        self.mock_inputs: List[Dict[str, Any]] = [
            {"inputName": "Caster1_Webcam", "inputKind": "dshow_input", "muted": False},
            {"inputName": "VDO_CoCaster_Cam", "inputKind": "browser_source", "muted": False},
            {"inputName": "Mic/Aux", "inputKind": "wasapi_input_capture", "muted": False},
            {"inputName": "Discord_Comms", "inputKind": "wasapi_process_output_capture", "muted": False},
            {"inputName": "CoCaster_PreMuted_Mic", "inputKind": "wasapi_input_capture", "muted": True},
            {"inputName": "Break_BGM_Music", "inputKind": "ffmpeg_source", "muted": False},
            {"inputName": "Replay_Media", "inputKind": "ffmpeg_source", "muted": False},
        ]
        self._break_muted_inputs: List[str] = []
        self._scene_items: Dict[str, List[Dict[str, Any]]] = {}
        self._next_scene_item_id: int = 100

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

    async def set_input_volume(self, input_name: str, volume_db: float) -> None:
        self._input_volumes_db[input_name] = float(volume_db)
        self._log("SetInputVolume", {"inputName": input_name, "inputVolumeDb": float(volume_db)})

    async def ensure_broadcast_audio_sources(self, server_port: int = 8787) -> Dict[str, Any]:
        """Mock parity for OBSWebSocketClient.ensure_broadcast_audio_sources()."""
        if not self.connected:
            return {"ok": False, "ready": False, "reason": "obs_disconnected", "sources": {}}

        port = int(server_port or 8787)
        casting_scenes = [
            self.config.scene_pregame,
            self.config.scene_draft,
            self.config.scene_loading,
            self.config.scene_live,
            self.config.scene_replay,
            self.config.scene_postgame,
            self.config.scene_montage,
        ]
        all_scenes = casting_scenes + [self.config.scene_break]
        league_scenes = [
            self.config.scene_live,
            self.config.scene_replay,
            self.config.scene_loading,
        ]
        music_scenes = [
            self.config.scene_pregame,
            self.config.scene_draft,
            self.config.scene_loading,
            self.config.scene_postgame,
            self.config.scene_break,
        ]

        existing_map = {
            str(inp.get("inputName") or ""): str(inp.get("inputKind") or "")
            for inp in self.mock_inputs
        }
        mic_name = "Audio_Caster_Mic"
        for ex_name, ex_kind in existing_map.items():
            if ex_kind.lower() in MIC_INPUT_KINDS:
                mic_name = ex_name
                break

        specs = [
            ("mic", mic_name, "wasapi_input_capture", {"device_id": "default"}, 0.0, casting_scenes, None),
            (
                "league",
                "Audio_League_Game",
                "wasapi_process_output_capture",
                {"window": "League of Legends (TM) Client:RiotWindowClass:League of Legends.exe", "priority": 2},
                -14.0,
                league_scenes,
                None,
            ),
            (
                "discord",
                "Audio_Discord_Voice",
                "wasapi_process_output_capture",
                {"window": "Discord:Chrome_WidgetWin_1:Discord.exe", "priority": 2},
                -3.0,
                casting_scenes,
                None,
            ),
            (
                "music",
                "Audio_Music",
                "browser_source",
                {"url": f"http://127.0.0.1:{port}/music", "width": 320, "height": 80, "reroute_audio": True},
                -16.0,
                music_scenes,
                f"http://127.0.0.1:{port}/music",
            ),
            (
                "sfx",
                "Audio_SFX",
                "browser_source",
                {"url": f"http://127.0.0.1:{port}/sfx", "width": 320, "height": 80, "reroute_audio": True},
                -9.0,
                all_scenes,
                f"http://127.0.0.1:{port}/sfx",
            ),
        ]

        sources_summary: Dict[str, Dict[str, Any]] = {}
        for key, src_name, kind, settings, default_db, scenes, update_url in specs:
            existed = src_name in existing_map
            created = False
            if not existed:
                self.mock_inputs.append({"inputName": src_name, "inputKind": kind, "muted": False})
                existing_map[src_name] = kind
                self._input_settings[src_name] = dict(settings)
                self._log("CreateInput", {"sceneName": scenes[0], "inputName": src_name, "inputKind": kind, "inputSettings": settings})
                await self.set_input_volume(src_name, default_db)
                created = True
            elif update_url:
                await self.set_input_settings(src_name, {"url": update_url, "reroute_audio": True})

            attached = 0
            for sc in scenes:
                items = self._scene_items.setdefault(sc, [])
                if not any(it.get("sourceName") == src_name for it in items):
                    self._next_scene_item_id += 1
                    items.append({"sourceName": src_name, "sceneItemId": self._next_scene_item_id, "enabled": True, "transform": {}})
                    self._log("CreateSceneItem", {"sceneName": sc, "sourceName": src_name})
                attached += 1

            sources_summary[key] = {
                "name": src_name,
                "kind": existing_map.get(src_name, kind),
                "ready": True,
                "created": created,
                "reused": not created,
                "db": float(default_db),
                "scenes_attached": attached,
            }

        return {"ok": True, "ready": True, "sources": sources_summary}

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

    async def get_input_list(self) -> List[Dict[str, Any]]:
        self._log("GetInputList")
        return [
            {
                "name": str(inp.get("inputName") or ""),
                "kind": str(inp.get("inputKind") or ""),
                "is_camera": is_camera_obs_input(
                    str(inp.get("inputName") or ""), str(inp.get("inputKind") or "")
                ),
            }
            for inp in self.mock_inputs
        ]

    async def discover_camera_source(
        self, preferred: str = "", *, exclude: Tuple[str, ...] = ()
    ) -> Optional[str]:
        inputs = await self.get_input_list()
        excl = {e.strip().lower() for e in exclude if e}
        pref = str(preferred or "").strip()
        if pref:
            for inp in inputs:
                if inp["name"].lower() == pref.lower():
                    return inp["name"]
        for inp in inputs:
            if inp["name"].lower() not in excl and inp["kind"].lower() in CAMERA_INPUT_KINDS:
                return inp["name"]
        for inp in inputs:
            if inp["name"].lower() not in excl and inp["is_camera"]:
                return inp["name"]
        return None

    async def ensure_scene_item_below_overlay(
        self, scene_name: str, source_name: str, overlay_name: str
    ) -> Optional[int]:
        items = self._scene_items.setdefault(
            scene_name,
            [{"sourceName": overlay_name, "sceneItemId": 1, "enabled": True, "transform": {}}],
        )
        for it in items:
            if it["sourceName"] == source_name:
                return int(it["sceneItemId"])
        self._next_scene_item_id += 1
        new_id = self._next_scene_item_id
        items.insert(
            0,
            {"sourceName": source_name, "sceneItemId": new_id, "enabled": False, "transform": {}},
        )
        self._log(
            "CreateSceneItem",
            {"sceneName": scene_name, "sourceName": source_name, "sceneItemId": new_id},
        )
        return new_id

    async def set_scene_item_transform(
        self,
        scene_name: str,
        scene_item_id: int,
        *,
        x: float,
        y: float,
        w: float,
        h: float,
    ) -> None:
        tr = {
            "positionX": float(x),
            "positionY": float(y),
            "boundsType": "OBS_BOUNDS_SCALE_OUTER",
            "boundsAlignment": 0,
            "boundsWidth": float(w),
            "boundsHeight": float(h),
        }
        for it in self._scene_items.get(scene_name, []):
            if it["sceneItemId"] == int(scene_item_id):
                it["transform"] = tr
        self._log(
            "SetSceneItemTransform",
            {"sceneName": scene_name, "sceneItemId": int(scene_item_id), "sceneItemTransform": tr},
        )

    async def set_scene_item_enabled(
        self, scene_name: str, scene_item_id: int, enabled: bool
    ) -> None:
        for it in self._scene_items.get(scene_name, []):
            if it["sceneItemId"] == int(scene_item_id):
                it["enabled"] = bool(enabled)
        self._log(
            "SetSceneItemEnabled",
            {"sceneName": scene_name, "sceneItemId": int(scene_item_id), "sceneItemEnabled": bool(enabled)},
        )

    async def align_cameras_for_layout(
        self,
        *,
        camera_count: int,
        caster1_source: str = "",
        caster2_source: str = "VDO_CoCaster_Cam",
        show_cams_in_draft: bool = True,
        show_cams_in_breakdown: bool = True,
        caster_cameras_enabled: bool = True,
        pregame_spotlight: str = "desk",
        active_phase: str = "pregame",
        vdo_co_caster_url: Optional[str] = None,
        layouts: Optional[Dict[str, Dict[str, List[Dict[str, Any]]]]] = None,
    ) -> Dict[str, Any]:
        from broadcast.config.match_config import CAMERA_CUTOUT_LAYOUTS

        layout_map = layouts or CAMERA_CUTOUT_LAYOUTS
        cam2_name = str(caster2_source or "VDO_CoCaster_Cam").strip() or "VDO_CoCaster_Cam"
        cam1_name = await self.discover_camera_source(caster1_source, exclude=(cam2_name,))

        if vdo_co_caster_url:
            await self.set_input_settings(cam2_name, {"url": str(vdo_co_caster_url)})

        eff_count = max(0, min(2, int(camera_count))) if caster_cameras_enabled else 0
        key = "2_cam" if eff_count >= 2 else ("1_cam" if eff_count == 1 else "0_cam")
        pg_layout_key = (
            active_phase
            if active_phase in ("postgame_debrief", "postgame_breakdown", "awaiting_next_draft")
            else "postgame_debrief"
        )
        pg_show = eff_count > 0 and not (
            active_phase == "postgame_breakdown" and not show_cams_in_breakdown
        )

        scene_specs = [
            (
                self.config.scene_pregame,
                "Overlay_PreGame",
                "pregame",
                eff_count > 0 and str(pregame_spotlight or "desk") == "desk",
            ),
            (
                self.config.scene_draft,
                "Overlay_Draft",
                "draft",
                eff_count > 0 and bool(show_cams_in_draft),
            ),
            (
                self.config.scene_postgame,
                "Overlay_PostGame",
                pg_layout_key,
                pg_show,
            ),
        ]

        aligned: List[Dict[str, Any]] = []
        for scene_name, overlay_name, layout_key, scene_cams_visible in scene_specs:
            boxes = list((layout_map.get(layout_key) or {}).get(key) or []) if scene_cams_visible else []
            for slot_idx, src_name in ((0, cam1_name), (1, cam2_name)):
                if not src_name:
                    continue
                box = next((b for b in boxes if int(b.get("caster_index", -1)) == slot_idx), None)
                item_id = await self.ensure_scene_item_below_overlay(scene_name, src_name, overlay_name)
                if item_id is None:
                    continue
                if box is not None:
                    await self.set_scene_item_transform(
                        scene_name,
                        item_id,
                        x=float(box["x"]),
                        y=float(box["y"]),
                        w=float(box["w"]),
                        h=float(box["h"]),
                    )
                    await self.set_scene_item_enabled(scene_name, item_id, True)
                    aligned.append(
                        {
                            "scene": scene_name,
                            "source": src_name,
                            "enabled": True,
                            "x": box["x"],
                            "y": box["y"],
                            "w": box["w"],
                            "h": box["h"],
                        }
                    )
                else:
                    await self.set_scene_item_enabled(scene_name, item_id, False)
                    aligned.append({"scene": scene_name, "source": src_name, "enabled": False})

        return {
            "ok": True,
            "caster1_source": cam1_name,
            "caster2_source": cam2_name,
            "aligned": aligned,
        }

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
