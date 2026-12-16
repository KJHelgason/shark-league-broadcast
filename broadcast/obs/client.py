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
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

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
BREAK_AUDIO_EXCLUDES = ("replay_media", "montage_media", "music", "bgm", "sfx", "league", "game")
MIC_INPUT_KINDS = {
    "wasapi_input_capture",
    "coreaudio_input_capture",
    "pulse_input_capture",
}
CAMERA_INPUT_KINDS = {
    "dshow_input",
    "av_capture_input",
    "v4l2_input",
    "macos-avcapture",
    "ndi_source",
    "decklink-input",
}
CAMERA_NAME_KEYWORDS = ("cam", "webcam", "facecam", "vdo", "caster", "video capture")


def is_camera_obs_input(input_name: str, input_kind: str = "") -> bool:
    """Return True if an OBS input looks like a caster webcam / VDO.Ninja camera feed."""
    low_name = str(input_name or "").strip().lower()
    low_kind = str(input_kind or "").strip().lower()
    if not low_name:
        return False
    if low_name.startswith(("overlay_", "audio_", "replay_", "league_")):
        return False
    if low_kind in CAMERA_INPUT_KINDS:
        return True
    return any(kw in low_name for kw in CAMERA_NAME_KEYWORDS)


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

    async def set_input_volume(self, input_name: str, volume_db: float) -> None:
        await self.request(
            "SetInputVolume",
            {
                "inputName": input_name,
                "inputVolumeDb": float(volume_db),
            },
            timeout=2.0,
        )

    @staticmethod
    def _is_broadcast_collection(name: str, target: str = "Shark Gaming-Ligaen Broadcast") -> bool:
        low = str(name or "").strip().lower()
        t_low = str(target or "Shark Gaming-Ligaen Broadcast").strip().lower()
        if not low:
            return False
        return low == t_low or low.startswith("shark gaming-ligaen") or low.startswith("shark_gaming")

    async def ensure_dedicated_scene_collection(
        self, target_collection: str = "Shark Gaming-Ligaen Broadcast"
    ) -> Dict[str, Any]:
        """Switch to or CREATE the dedicated broadcast Scene Collection; NEVER modify a personal collection."""
        if not self._connected:
            return {"ok": False, "reason": "obs_disconnected"}
        target = str(target_collection or "Shark Gaming-Ligaen Broadcast").strip()
        try:
            col_res = await self.request("GetSceneCollectionList", timeout=2.5)
        except Exception:
            return {"ok": True, "collection": "", "created": False, "switched": False, "skipped_check": True}

        cols = [str(c) for c in (col_res.get("sceneCollections") or []) if c]
        cur_col = str(col_res.get("currentSceneCollectionName") or "").strip()
        if not cur_col and not cols:
            return {"ok": True, "collection": "", "created": False, "switched": False, "skipped_check": True}

        if self._is_broadcast_collection(cur_col, target):
            return {"ok": True, "collection": cur_col, "created": False, "switched": False}

        existing_target = next(
            (c for c in cols if c.strip().lower() == target.lower()),
            None,
        ) or next((c for c in cols if self._is_broadcast_collection(c, target)), None)

        switched = False
        created = False
        if existing_target:
            try:
                await self.request(
                    "SetCurrentSceneCollection",
                    {"sceneCollectionName": existing_target},
                    timeout=4.0,
                )
                switched = True
            except Exception as exc:
                return {"ok": False, "reason": f"switch_failed:{exc}", "collection": cur_col}
        else:
            try:
                await self.request(
                    "CreateSceneCollection",
                    {"sceneCollectionName": target},
                    timeout=4.0,
                )
                created = True
                switched = True
            except Exception as exc:
                return {"ok": False, "reason": f"create_collection_failed:{exc}", "collection": cur_col}

        # Wait up to 5.0s for OBS to finish switching/creating the collection (OBS returns code=207 while reloading!)
        after_col = ""
        for _ in range(20):
            await asyncio.sleep(0.25)
            try:
                verify_res = await self.request("GetSceneCollectionList", timeout=2.5)
                sc_probe = await self.request("GetSceneList", timeout=2.5)
                if isinstance(sc_probe, dict) and "scenes" in sc_probe:
                    after_col = str(verify_res.get("currentSceneCollectionName") or "").strip()
                    if after_col and self._is_broadcast_collection(after_col, target):
                        break
            except Exception:
                continue

        if after_col and not self._is_broadcast_collection(after_col, target):
            return {
                "ok": False,
                "reason": f"refused_personal_collection:{after_col}",
                "collection": after_col,
            }
        return {
            "ok": True,
            "collection": after_col or target,
            "created": created,
            "switched": switched,
        }

    async def ensure_broadcast_audio_sources(self, server_port: int = 8787) -> Dict[str, Any]:
        """Auto-create & attach studio-tuned broadcast audio sources across all 8 OBS scenes.

        Only applies default studio dB volume on FIRST creation so caster adjustments
        to Mic / Discord / League gain are never overwritten on reconnect.
        """
        if not self._connected:
            return {"ok": False, "ready": False, "reason": "obs_disconnected", "sources": {}}

        col_guard = await self.ensure_dedicated_scene_collection()
        if not col_guard.get("ok"):
            return {
                "ok": False,
                "ready": False,
                "reason": str(col_guard.get("reason") or "refused_personal_collection"),
                "sources": {},
            }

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

        # Discover existing scenes & inputs
        existing_scenes: set[str] = set()
        try:
            sc_data = await self.request("GetSceneList", timeout=2.0)
            for sc in sc_data.get("scenes") or []:
                if isinstance(sc, dict) and sc.get("sceneName"):
                    existing_scenes.add(str(sc["sceneName"]))
        except Exception:
            pass

        existing_inputs_map: Dict[str, str] = {}
        try:
            in_data = await self.request("GetInputList", timeout=2.0)
            for item in in_data.get("inputs") or []:
                if isinstance(item, dict) and item.get("inputName"):
                    nm = str(item["inputName"])
                    kd = str(item.get("inputKind") or item.get("unversionedInputKind") or "")
                    existing_inputs_map[nm] = kd
        except Exception:
            pass

        # Reuse any existing user hardware microphone instead of creating a duplicate mic
        mic_name = "Audio_Caster_Mic"
        for ex_name, ex_kind in existing_inputs_map.items():
            if ex_kind.lower() in MIC_INPUT_KINDS:
                mic_name = ex_name
                break

        specs: List[Dict[str, Any]] = [
            {
                "key": "mic",
                "name": mic_name,
                "kind": "wasapi_input_capture",
                "settings": {"device_id": "default"},
                "default_db": 0.0,
                "scenes": casting_scenes,
                "update_url": None,
            },
            {
                "key": "league",
                "name": "Audio_League_Game",
                "kind": "wasapi_process_output_capture",
                "settings": {
                    "window": "League of Legends (TM) Client:RiotWindowClass:League of Legends.exe",
                    "priority": 2,
                },
                "default_db": -14.0,
                "scenes": league_scenes,
                "update_url": None,
            },
            {
                "key": "discord",
                "name": "Audio_Discord_Voice",
                "kind": "wasapi_process_output_capture",
                "settings": {
                    "window": "Discord:Chrome_WidgetWin_1:Discord.exe",
                    "priority": 2,
                },
                "default_db": -3.0,
                "scenes": casting_scenes,
                "update_url": None,
            },
            {
                "key": "music",
                "name": "Audio_Music",
                "kind": "browser_source",
                "settings": {
                    "url": f"http://127.0.0.1:{port}/music",
                    "width": 320,
                    "height": 80,
                    "fps": 15,
                    "fps_custom": True,
                    "reroute_audio": True,
                    "shutdown": False,
                    "restart_when_active": False,
                },
                "default_db": -16.0,
                "scenes": music_scenes,
                "update_url": f"http://127.0.0.1:{port}/music",
            },
            {
                "key": "sfx",
                "name": "Audio_SFX",
                "kind": "browser_source",
                "settings": {
                    "url": f"http://127.0.0.1:{port}/sfx",
                    "width": 320,
                    "height": 80,
                    "fps": 15,
                    "fps_custom": True,
                    "reroute_audio": True,
                    "shutdown": False,
                    "restart_when_active": False,
                },
                "default_db": -9.0,
                "scenes": all_scenes,
                "update_url": f"http://127.0.0.1:{port}/sfx",
            },
        ]

        scene_items_cache: Dict[str, set[str]] = {}
        for sc_name in all_scenes:
            if existing_scenes and sc_name not in existing_scenes:
                continue
            items = await self.get_scene_item_list(sc_name)
            scene_items_cache[sc_name] = {
                str(it.get("sourceName") or "") for it in items if isinstance(it, dict)
            }

        sources_summary: Dict[str, Dict[str, Any]] = {}
        for sp in specs:
            key = sp["key"]
            src_name = sp["name"]
            target_scenes = [s for s in sp["scenes"] if (not existing_scenes or s in existing_scenes)]
            existed = src_name in existing_inputs_map
            created = False
            attached_count = 0

            if not existed and target_scenes:
                first_scene = target_scenes[0]
                try:
                    await self.request(
                        "CreateInput",
                        {
                            "sceneName": first_scene,
                            "inputName": src_name,
                            "inputKind": sp["kind"],
                            "inputSettings": sp["settings"],
                            "sceneItemEnabled": True,
                        },
                        timeout=3.0,
                    )
                    created = True
                    existed = True
                    existing_inputs_map[src_name] = sp["kind"]
                    scene_items_cache.setdefault(first_scene, set()).add(src_name)
                    attached_count += 1
                    try:
                        await self.set_input_volume(src_name, float(sp["default_db"]))
                    except Exception:
                        pass
                except Exception:
                    pass
            elif existed and sp["update_url"]:
                try:
                    await self.set_input_settings(
                        src_name,
                        {"url": sp["update_url"], "reroute_audio": True},
                    )
                except Exception:
                    pass

            if existed and key == "mic":
                # Bluetooth Hands-Free (HFP/AG Audio) guard:
                # On Windows, opening a Bluetooth headset's Hands-Free AG mic via "default"
                # forces the headphones out of Stereo A2DP mode and silences ALL PC audio!
                # If a dedicated non-Bluetooth mic exists alongside a Hands-Free AG device,
                # automatically bind Audio_Caster_Mic to the dedicated mic.
                chosen_mic_label = await self._avoid_bluetooth_handsfree_mic(src_name)
                if chosen_mic_label:
                    sp["_device_name"] = chosen_mic_label

            if existed and key in ("music", "sfx"):
                try:
                    await self.request(
                        "SetInputAudioMonitorType",
                        {
                            "inputName": src_name,
                            "monitorType": "OBS_MONITORING_TYPE_MONITOR_AND_OUTPUT",
                        },
                        timeout=2.0,
                    )
                except Exception:
                    pass

            if existed:
                for sc_name in target_scenes:
                    sc_set = scene_items_cache.setdefault(sc_name, set())
                    if src_name in sc_set:
                        attached_count += 1
                        continue
                    try:
                        await self.request(
                            "CreateSceneItem",
                            {
                                "sceneName": sc_name,
                                "sourceName": src_name,
                                "sceneItemEnabled": True,
                            },
                            timeout=2.0,
                        )
                        sc_set.add(src_name)
                        attached_count += 1
                    except Exception:
                        pass

            sources_summary[key] = {
                "name": src_name,
                "kind": existing_inputs_map.get(src_name, sp["kind"]),
                "ready": bool(existed),
                "created": created,
                "reused": bool(existed and not created),
                "db": float(sp["default_db"]),
                "scenes_attached": attached_count,
                **({"device_name": sp["_device_name"]} if sp.get("_device_name") else {}),
            }

        all_ready = all(v.get("ready") for v in sources_summary.values())
        return {
            "ok": True,
            "ready": all_ready,
            "sources": sources_summary,
        }

    async def _avoid_bluetooth_handsfree_mic(self, input_name: str) -> Optional[str]:
        """Switch ``input_name`` off ``default``/Bluetooth HFP onto a dedicated mic when present.

        Prevents Windows Bluetooth headsets (AirPods, Soundcore, Sony WH, Bose) from dropping
        out of A2DP Stereo Headphones mode into silent Hands-Free AG telephony when OBS launches.
        """
        _BT_HFP_TOKENS = ("hands-free", "hands free", "ag audio", "hfp", "bthhfenum")
        try:
            cur_res = await self.request("GetInputSettings", {"inputName": input_name}, timeout=2.0)
            cur_dev = str((cur_res.get("inputSettings") or {}).get("device_id") or "default").strip()
            props_res = await self.request(
                "GetInputPropertiesListPropertyItems",
                {"inputName": input_name, "propertyName": "device_id"},
                timeout=2.0,
            )
            items = props_res.get("propertyItems") or []
        except Exception:
            return None

        bt_ids: set[str] = set()
        dedicated: List[Tuple[str, str]] = []
        id_to_name: Dict[str, str] = {}
        for it in items:
            if not isinstance(it, dict) or not it.get("itemEnabled", True):
                continue
            val = str(it.get("itemValue") or "").strip()
            name = str(it.get("itemName") or "").strip()
            if not val or val.lower() == "default":
                continue
            id_to_name[val.lower()] = name
            low = name.lower()
            if any(tok in low for tok in _BT_HFP_TOKENS):
                bt_ids.add(val.lower())
            else:
                dedicated.append((val, name))

        # Only override when a Bluetooth HFP mic exists AND at least one dedicated mic is available,
        # and the source is currently on "default" or explicitly pointing at a Bluetooth HFP mic.
        if not bt_ids or not dedicated:
            return id_to_name.get(cur_dev.lower())
        if cur_dev.lower() != "default" and cur_dev.lower() not in bt_ids:
            return id_to_name.get(cur_dev.lower())

        best_val, best_name = dedicated[0]
        try:
            await self.set_input_settings(input_name, {"device_id": best_val})
            return best_name
        except Exception:
            return None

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

    # ------------------------------------------------------------------
    # Automated OBS Camera Positioning, Sizing & Discovery
    # ------------------------------------------------------------------

    async def get_input_list(self) -> List[Dict[str, Any]]:
        """Return all OBS inputs tagged with `is_camera` for Companion picker & auto-discovery."""
        if not self._connected:
            return []
        try:
            data = await self.request("GetInputList", timeout=2.0)
        except Exception:
            return []
        out: List[Dict[str, Any]] = []
        for item in data.get("inputs") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("inputName") or "").strip()
            kind = str(item.get("inputKind") or item.get("unversionedInputKind") or "").strip()
            if not name:
                continue
            out.append(
                {
                    "name": name,
                    "kind": kind,
                    "is_camera": is_camera_obs_input(name, kind),
                }
            )
        return out

    async def discover_camera_source(
        self, preferred: str = "", *, exclude: Tuple[str, ...] = ()
    ) -> Optional[str]:
        """Resolve an OBS camera input: exact preferred match first, else first dshow/webcam input."""
        inputs = await self.get_input_list()
        if not inputs:
            return preferred.strip() or None
        excl = {e.strip().lower() for e in exclude if e}
        pref = str(preferred or "").strip()
        if pref:
            for inp in inputs:
                if inp["name"].lower() == pref.lower():
                    return inp["name"]
        # Prefer native hardware webcam inputs (dshow_input / av_capture_input / v4l2_input)
        for inp in inputs:
            if inp["name"].lower() in excl:
                continue
            if inp["kind"].lower() in CAMERA_INPUT_KINDS:
                return inp["name"]
        # Secondary fallback: any input whose name looks like a webcam/camera
        for inp in inputs:
            if inp["name"].lower() in excl:
                continue
            if inp["is_camera"]:
                return inp["name"]
        return None

    async def get_scene_item_list(self, scene_name: str) -> List[Dict[str, Any]]:
        if not self._connected:
            return []
        try:
            data = await self.request("GetSceneItemList", {"sceneName": scene_name}, timeout=2.0)
            return list(data.get("sceneItems") or [])
        except Exception:
            return []

    async def ensure_scene_item_below_overlay(
        self, scene_name: str, source_name: str, overlay_name: str
    ) -> Optional[int]:
        """Ensure `source_name` exists in `scene_name` and is layered below `overlay_name`."""
        if not self._connected or not source_name:
            return None
        items = await self.get_scene_item_list(scene_name)
        item_id: Optional[int] = None
        src_idx: Optional[int] = None
        ov_idx: Optional[int] = None
        for idx, it in enumerate(items):
            sname = str(it.get("sourceName") or "")
            if sname == source_name:
                item_id = int(it.get("sceneItemId"))
                src_idx = idx
            elif sname == overlay_name:
                ov_idx = idx
        if item_id is None:
            try:
                created = await self.request(
                    "CreateSceneItem",
                    {
                        "sceneName": scene_name,
                        "sourceName": source_name,
                        "sceneItemEnabled": False,
                    },
                    timeout=2.0,
                )
                item_id = int(created.get("sceneItemId"))
                # Newly created scene items sit on top -> move below overlay immediately
                await self.request(
                    "SetSceneItemIndex",
                    {"sceneName": scene_name, "sceneItemId": item_id, "sceneItemIndex": 0},
                    timeout=2.0,
                )
            except Exception:
                return None
        elif ov_idx is not None and src_idx is not None and src_idx >= ov_idx:
            # OBS sceneItemIndex 0 is bottom-most; ensure camera sits strictly below Overlay_*
            try:
                await self.request(
                    "SetSceneItemIndex",
                    {"sceneName": scene_name, "sceneItemId": item_id, "sceneItemIndex": 0},
                    timeout=2.0,
                )
            except Exception:
                pass
        return item_id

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
        await self.request(
            "SetSceneItemTransform",
            {
                "sceneName": scene_name,
                "sceneItemId": int(scene_item_id),
                "sceneItemTransform": {
                    "positionX": float(x),
                    "positionY": float(y),
                    "boundsType": "OBS_BOUNDS_SCALE_OUTER",
                    "boundsAlignment": 0,
                    "boundsWidth": float(w),
                    "boundsHeight": float(h),
                    "cropToBounds": True,
                    "cropLeft": 0,
                    "cropRight": 0,
                    "cropTop": 0,
                    "cropBottom": 0,
                },
            },
            timeout=2.0,
        )

    async def set_scene_item_enabled(
        self, scene_name: str, scene_item_id: int, enabled: bool
    ) -> None:
        await self.request(
            "SetSceneItemEnabled",
            {
                "sceneName": scene_name,
                "sceneItemId": int(scene_item_id),
                "sceneItemEnabled": bool(enabled),
            },
            timeout=2.0,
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
        """Automatically position, size, and toggle Caster 1 & Caster 2 cameras across OBS scenes."""
        if not self._connected:
            return {"ok": False, "reason": "obs_disconnected", "aligned": []}

        from broadcast.config.match_config import CAMERA_CUTOUT_LAYOUTS

        layout_map = layouts or CAMERA_CUTOUT_LAYOUTS
        cam2_name = str(caster2_source or "VDO_CoCaster_Cam").strip() or "VDO_CoCaster_Cam"
        cam1_name = await self.discover_camera_source(caster1_source, exclude=(cam2_name,))

        # Keep VDO_CoCaster_Cam browser URL in sync with Companion's vdo_ninja_room
        if vdo_co_caster_url:
            try:
                await self.set_input_settings(cam2_name, {"url": str(vdo_co_caster_url)})
            except Exception:
                pass

        eff_count = max(0, min(2, int(camera_count))) if caster_cameras_enabled else 0
        key = "2_cam" if eff_count >= 2 else ("1_cam" if eff_count == 1 else "0_cam")

        # Determine active layout for Scene_PostGame based on current post-game sub-phase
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
            slots = [
                (0, cam1_name),
                (1, cam2_name),
            ]
            for slot_idx, src_name in slots:
                if not src_name:
                    continue
                box = next((b for b in boxes if int(b.get("caster_index", -1)) == slot_idx), None)
                item_id = await self.ensure_scene_item_below_overlay(scene_name, src_name, overlay_name)
                if item_id is None:
                    continue
                if box is not None:
                    try:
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
                    except Exception:
                        pass
                else:
                    try:
                        await self.set_scene_item_enabled(scene_name, item_id, False)
                        aligned.append({"scene": scene_name, "source": src_name, "enabled": False})
                    except Exception:
                        pass

        return {
            "ok": True,
            "caster1_source": cam1_name,
            "caster2_source": cam2_name,
            "aligned": aligned,
        }

    async def sync_scenes_from_template(
        self,
        template_path: Any,
        *,
        server_port: int = 8787,
        refresh_overlays: bool = False,
    ) -> Dict[str, Any]:
        """Auto-select/create missing broadcast scenes & managed sources inside live OBS.

        Never touches or deletes the caster's personal sources (webcams, mics, Discord, alerts).
        """
        if not self._connected:
            return {"ok": False, "reason": "obs_disconnected"}

        from pathlib import Path

        tpl_p = Path(template_path)
        if not tpl_p.is_file():
            return {"ok": False, "reason": "template_missing"}

        try:
            tpl = json.loads(tpl_p.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "reason": f"template_parse_error: {exc}"}

        target_collection = str(tpl.get("name") or "Shark Gaming-Ligaen Broadcast").strip()
        sources_list = tpl.get("sources") or []
        input_defs: Dict[str, Dict[str, Any]] = {}
        scene_defs: List[Dict[str, Any]] = []
        for src in sources_list:
            if not isinstance(src, dict):
                continue
            if src.get("id") == "scene":
                scene_defs.append(src)
            else:
                nm = str(src.get("name") or "").strip()
                if nm:
                    input_defs[nm] = src

        def _rewrite_settings(name: str, raw_settings: Dict[str, Any]) -> Dict[str, Any]:
            st = dict(raw_settings or {})
            url = st.get("url")
            if isinstance(url, str) and "127.0.0.1:8787" in url and int(server_port) != 8787:
                st["url"] = url.replace("127.0.0.1:8787", f"127.0.0.1:{int(server_port)}")
            return st

        switched_collection = False
        created_collection = False
        created_scenes: List[str] = []
        created_inputs: List[str] = []
        added_items: List[str] = []

        # 1. HARD ISOLATION: Switch to or CREATE the dedicated "Shark Gaming-Ligaen Broadcast"
        #    Scene Collection — NEVER add scenes/sources to a user's personal collection (e.g. Untitled)!
        col_guard = await self.ensure_dedicated_scene_collection(target_collection)
        if not col_guard.get("ok"):
            return {
                "ok": False,
                "reason": str(col_guard.get("reason") or "refused_personal_collection"),
                "collection": col_guard.get("collection"),
                "switched_collection": False,
                "created_collection": False,
                "created_scenes": [],
                "created_inputs": [],
                "added_items": [],
            }
        switched_collection = bool(col_guard.get("switched"))
        created_collection = bool(col_guard.get("created"))

        try:
            sc_list_res = await self.request("GetSceneList", timeout=2.5)
            existing_scenes = {
                str(s.get("sceneName") or "")
                for s in (sc_list_res.get("scenes") or [])
                if isinstance(s, dict)
            }
        except Exception:
            existing_scenes = set()

        # 2. Create any missing managed scenes (e.g., newly added Scene_Break)
        for sdef in scene_defs:
            sname = str(sdef.get("name") or "").strip()
            if not sname or sname in existing_scenes:
                continue
            try:
                await self.request("CreateScene", {"sceneName": sname}, timeout=2.5)
                existing_scenes.add(sname)
                created_scenes.append(sname)
            except Exception:
                pass

        # 3. Discover existing inputs once
        existing_inputs: set[str] = set()
        for inp in await self.get_input_list():
            nm = str(inp.get("name") or "").strip()
            if nm:
                existing_inputs.add(nm)

        # 4. Ensure every managed source exists & is attached with exact transform in each template scene
        for sdef in scene_defs:
            sname = str(sdef.get("name") or "").strip()
            if not sname or sname not in existing_scenes:
                continue
            items_existing = await self.get_scene_item_list(sname)
            by_name = {
                str(it.get("sourceName") or ""): int(it.get("sceneItemId"))
                for it in items_existing
                if it.get("sourceName") and it.get("sceneItemId") is not None
            }

            tpl_items = (sdef.get("settings") or {}).get("items") or []
            for t_item in tpl_items:
                if not isinstance(t_item, dict):
                    continue
                src_name = str(t_item.get("name") or "").strip()
                if not src_name:
                    continue
                idef = input_defs.get(src_name)
                if idef is None:
                    continue
                item_id = by_name.get(src_name)
                visible = bool(t_item.get("visible", True))

                if item_id is None:
                    if src_name not in existing_inputs:
                        kind = str(idef.get("versioned_id") or idef.get("id") or "browser_source")
                        settings = _rewrite_settings(src_name, idef.get("settings") or {})
                        try:
                            res_ci = await self.request(
                                "CreateInput",
                                {
                                    "sceneName": sname,
                                    "inputName": src_name,
                                    "inputKind": kind,
                                    "inputSettings": settings,
                                    "sceneItemEnabled": visible,
                                },
                                timeout=3.0,
                            )
                            item_id = res_ci.get("sceneItemId")
                            existing_inputs.add(src_name)
                            created_inputs.append(src_name)
                        except Exception:
                            continue
                    else:
                        try:
                            res_si = await self.request(
                                "CreateSceneItem",
                                {
                                    "sceneName": sname,
                                    "sourceName": src_name,
                                    "sceneItemEnabled": visible,
                                },
                                timeout=2.5,
                            )
                            item_id = res_si.get("sceneItemId")
                            added_items.append(f"{sname}:{src_name}")
                        except Exception:
                            continue

                if item_id is None:
                    continue

                is_managed_overlay = src_name.startswith("Overlay_") or src_name in ("Audio_Music", "Audio_SFX")
                is_replay_pip = sname == "Scene_Replay" and src_name == "League_Spectator_Capture"
                if is_managed_overlay or is_replay_pip or (src_name in created_inputs) or (f"{sname}:{src_name}" in added_items):
                    pos = t_item.get("pos") or {}
                    bnds = t_item.get("bounds") or {}
                    bw = float(bnds.get("x") or 0)
                    bh = float(bnds.get("y") or 0)
                    if bw > 0 and bh > 0:
                        try:
                            await self.request(
                                "SetSceneItemTransform",
                                {
                                    "sceneName": sname,
                                    "sceneItemId": int(item_id),
                                    "sceneItemTransform": {
                                        "positionX": float(pos.get("x") or 0.0),
                                        "positionY": float(pos.get("y") or 0.0),
                                        "boundsType": "OBS_BOUNDS_SCALE_INNER",
                                        "boundsAlignment": 0,
                                        "boundsWidth": bw,
                                        "boundsHeight": bh,
                                    },
                                },
                                timeout=2.0,
                            )
                        except Exception:
                            pass

                if is_managed_overlay:
                    try:
                        settings = _rewrite_settings(src_name, idef.get("settings") or {})
                        if "url" in settings:
                            await self.set_input_settings(src_name, {"url": settings["url"]})
                        if refresh_overlays:
                            await self.request(
                                "PressInputPropertiesButton",
                                {"inputName": src_name, "propertyName": "refreshnocache"},
                                timeout=1.5,
                            )
                    except Exception:
                        pass

        # Remove OBS's empty default "Scene" if we just created a brand-new collection
        if created_collection and "Scene" in existing_scenes and self.config.scene_pregame in existing_scenes:
            try:
                await self.set_current_program_scene(self.config.scene_pregame)
                await self.request("RemoveScene", {"sceneName": "Scene"}, timeout=2.0)
            except Exception:
                pass

        return {
            "ok": True,
            "collection": col_guard.get("collection") or target_collection,
            "switched_collection": switched_collection,
            "created_collection": created_collection,
            "created_scenes": created_scenes,
            "created_inputs": created_inputs,
            "added_items": added_items,
        }

    async def _ensure_transition_ready(self, *, use_stinger: bool = True) -> None:
        """Select the best available OBS transition once (cached) with zero wasted failing RPCs."""
        avail: Optional[set[str]] = getattr(self, "_available_transitions", None)
        cur_tr: str = str(getattr(self, "_current_transition", "") or "")
        if avail is None:
            avail = set()
            try:
                res = await self.request("GetSceneTransitionList", timeout=2.0)
                cur_tr = str(res.get("currentSceneTransitionName") or "")
                for t in res.get("transitions") or []:
                    if isinstance(t, dict) and t.get("transitionName"):
                        avail.add(str(t["transitionName"]))
            except Exception:
                pass
            self._available_transitions = avail
            self._current_transition = cur_tr

        stinger = str(self.config.stinger_transition or "").strip()
        default_tr = str(self.config.default_transition or "Fade").strip() or "Fade"
        if use_stinger and stinger and stinger in avail:
            desired = stinger
        elif default_tr in avail:
            desired = default_tr
        elif "Fade" in avail:
            desired = "Fade"
        else:
            desired = default_tr if not avail else ""

        if desired and desired != cur_tr:
            try:
                await self.set_current_scene_transition(desired)
                self._current_transition = desired
                if desired.lower() == "fade":
                    await self.request(
                        "SetCurrentSceneTransitionDuration",
                        {"transitionDuration": 300},
                        timeout=1.5,
                    )
            except Exception:
                pass

    async def ensure_loading_capture_prewarm(
        self,
        *,
        capture_source: str = "League_Spectator_Capture",
        overlay_source: str = "Overlay_Loading",
    ) -> bool:
        """Ensure League_Spectator_Capture sits beneath opaque Overlay_Loading in Scene_Loading.

        OBS game_capture only hooks League of Legends.exe once active in the current scene.
        Keeping it beneath the 100%-opaque 1920x1080 Overlay_Loading lets OBS hook DirectX
        in the background during loading so Scene_Loading -> Scene_Live has ZERO black frames!
        """
        if not self._connected:
            return False
        scene_name = self.config.scene_loading
        try:
            col_res = await self.request("GetSceneCollectionList", timeout=2.0)
            cur_col = str(col_res.get("currentSceneCollectionName") or "")
            if cur_col and not self._is_broadcast_collection(cur_col):
                return False
            items = await self.get_scene_item_list(scene_name)
            names = {str(it.get("sourceName") or "") for it in items}
            if capture_source not in names:
                inputs = await self.get_input_list()
                if not any(str(inp.get("inputName") or "") == capture_source for inp in inputs):
                    return False
                res = await self.request(
                    "CreateSceneItem",
                    {"sceneName": scene_name, "sourceName": capture_source, "sceneItemEnabled": True},
                    timeout=2.5,
                )
                item_id = res.get("sceneItemId")
                if item_id is not None:
                    await self.set_scene_item_transform(
                        scene_name,
                        int(item_id),
                        {
                            "positionX": 0.0,
                            "positionY": 0.0,
                            "boundsType": "OBS_BOUNDS_SCALE_INNER",
                            "boundsWidth": 1920.0,
                            "boundsHeight": 1080.0,
                        },
                    )
                    await self.request(
                        "SetSceneItemIndex",
                        {"sceneName": scene_name, "sceneItemId": int(item_id), "sceneItemIndex": 0},
                        timeout=2.0,
                    )
            else:
                await self.ensure_scene_item_below_overlay(
                    scene_name, capture_source, overlay_source
                )
            return True
        except Exception as exc:
            logger.debug("ensure_loading_capture_prewarm warning: %s", exc)
            return False

    async def is_source_rendering_frame(
        self,
        source_name: str = "League_Spectator_Capture",
        *,
        min_mean_luma: float = 10.0,
        min_nonblack_ratio: float = 0.08,
    ) -> Optional[bool]:
        """Fast 160x90 screenshot probe (~3 KB, <40ms) verifying an OBS source is rendering real pixels.

        Returns:
          - ``True``: confirmed non-black rendered frame
          - ``False``: source is still black / unhooked
          - ``None``: probe unavailable (caller fails open cleanly)
        """
        if not self._connected:
            return None
        try:
            shot = await self.request(
                "GetSourceScreenshot",
                {
                    "sourceName": source_name,
                    "imageFormat": "jpg",
                    "imageWidth": 160,
                    "imageHeight": 90,
                    "imageCompressionQuality": 55,
                },
                timeout=1.6,
            )
            data_uri = str((shot or {}).get("imageData") or "")
            if "," not in data_uri:
                return None
            raw = base64.b64decode(data_uri.split(",", 1)[1])
            from PIL import Image
            import io

            im = Image.open(io.BytesIO(raw)).convert("L")
            pixels = list(im.getdata())
            if not pixels:
                return False
            n = float(len(pixels))
            mean_luma = sum(pixels) / n
            nonblack = sum(1 for v in pixels if v >= 18) / n
            return bool(mean_luma >= min_mean_luma and nonblack >= min_nonblack_ratio)
        except Exception as exc:
            logger.debug("is_source_rendering_frame(%s) fallback: %s", source_name, exc)
            return None

    async def switch_scene(self, scene_name: str, *, use_stinger: bool = True) -> None:
        if self._current_scene and scene_name == self._current_scene:
            return
        await self._ensure_transition_ready(use_stinger=use_stinger)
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
