"""Async WebSocket connection hub for Demon Broadcast (10Hz state fan-out + commands)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlsplit

from websockets.exceptions import ConnectionClosed

try:
    import orjson as _ORJSON

    def _dumps_str(obj: Any) -> str:
        return _ORJSON.dumps(obj, default=str, option=_ORJSON.OPT_NON_STR_KEYS).decode("utf-8")

    def _loads_str(raw: Any) -> Any:
        return _ORJSON.loads(raw)
except Exception:
    _ORJSON = None

    def _dumps_str(obj: Any) -> str:
        return json.dumps(obj, separators=(",", ":"), default=str)

    def _loads_str(raw: Any) -> Any:
        return json.loads(raw)

_PONG_STATIC = '{"type":"pong"}'
_ERR_NO_HANDLER_STATIC = '{"type":"command_ack","ok":false,"error":"command handler unavailable"}'

logger = logging.getLogger("broadcast.ws_hub")

CommandCallback = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass
class ClientInfo:
    """Metadata tracked per connected WebSocket client."""

    ws: Any
    client_type: str = "unknown"
    path: str = "/ws/broadcast"
    connected_at: float = field(default_factory=time.monotonic)
    remote: str = ""
    frames_sent: int = 0
    errors: int = 0


def _serialize_state(state: Any) -> str:
    """Serialize a BroadcastState (Pydantic v2 model, dict, or JSON str) to JSON using fast path."""
    if isinstance(state, str):
        return state
    if isinstance(state, (bytes, bytearray)):
        return state.decode("utf-8")
    if hasattr(state, "model_dump_json"):
        return state.model_dump_json()
    if hasattr(state, "model_dump"):
        return _dumps_str(state.model_dump(mode="json"))
    if hasattr(state, "dict"):
        return _dumps_str(state.dict())
    return _dumps_str(state)


def _infer_client_type(path: str) -> str:
    """Infer client role from query params like `/ws/broadcast?client=overlay`."""
    try:
        parsed = urlsplit(path or "")
        qs = parse_qs(parsed.query)
        for key in ("client", "role", "source", "view"):
            vals = qs.get(key)
            if vals and vals[0]:
                return vals[0].strip().lower()[:32]
    except Exception:
        pass
    return "client"


class BroadcastWSHub:
    """Manages OBS browser source and Companion WebSocket connections.

    - Caches the latest serialized BroadcastState JSON frame and immediately
      pushes it to newly connected clients so OBS overlays render without waiting.
    - Fans out 10Hz state frames concurrently with per-client send timeouts so a
      stalled browser tab never delays live delivery to OBS.
    - Parses inbound JSON CasterCommand messages and dispatches them to an async
      command handler, replying with a structured ack frame.
    """

    def __init__(self, send_timeout_s: float = 0.35) -> None:
        self._clients: dict[Any, ClientInfo] = {}
        self._send_timeout_s = send_timeout_s
        self._last_state_json: str | None = None
        self._frames_broadcast: int = 0
        self._commands_received: int = 0

    @property
    def client_count(self) -> int:
        return len(self._clients)

    @property
    def last_state_json(self) -> str | None:
        return self._last_state_json

    @property
    def frames_broadcast(self) -> int:
        return self._frames_broadcast

    def client_summary(self) -> dict[str, Any]:
        """Return lightweight telemetry for /api/health."""
        by_type: dict[str, int] = {}
        for info in self._clients.values():
            by_type[info.client_type] = by_type.get(info.client_type, 0) + 1
        return {
            "connected": len(self._clients),
            "by_type": by_type,
            "frames_broadcast": self._frames_broadcast,
            "commands_received": self._commands_received,
        }

    async def register(self, ws: Any, path: str = "/ws/broadcast") -> ClientInfo:
        remote = ""
        try:
            addr = getattr(ws, "remote_address", None)
            if addr:
                remote = f"{addr[0]}:{addr[1]}" if len(addr) >= 2 else str(addr)
        except Exception:
            pass

        info = ClientInfo(
            ws=ws,
            client_type=_infer_client_type(path),
            path=path,
            remote=remote,
        )
        self._clients[ws] = info
        logger.info(
            "WS client connected (%s) from %s [total=%d]",
            info.client_type,
            remote or "local",
            len(self._clients),
        )

        # Immediately push the latest cached BroadcastState so OBS paints frame 0.
        if self._last_state_json is not None:
            await self._send_one(info, self._last_state_json)
        return info

    def unregister(self, ws: Any) -> None:
        info = self._clients.pop(ws, None)
        if info is not None:
            logger.info(
                "WS client disconnected (%s) from %s [total=%d]",
                info.client_type,
                info.remote or "local",
                len(self._clients),
            )

    async def _send_one(self, info: ClientInfo, payload: str) -> bool:
        try:
            await asyncio.wait_for(info.ws.send(payload), timeout=self._send_timeout_s)
            info.frames_sent += 1
            return True
        except (ConnectionClosed, asyncio.TimeoutError, OSError, RuntimeError):
            info.errors += 1
            return False
        except Exception:
            info.errors += 1
            logger.debug("Unexpected WS send failure for %s", info.remote, exc_info=True)
            return False

    async def broadcast_json(self, payload_text: str, *, skip_if_unchanged: bool = False) -> int:
        """Broadcast a pre-serialized JSON string to all connected clients (shared frame, zero per-client re-dump)."""
        if skip_if_unchanged and payload_text == self._last_state_json:
            return 0
        self._last_state_json = payload_text
        self._frames_broadcast += 1
        if not self._clients:
            return 0

        snapshot = list(self._clients.values())
        if len(snapshot) == 1:
            results = [await self._send_one(snapshot[0], payload_text)]
        else:
            results = await asyncio.gather(
                *(self._send_one(info, payload_text) for info in snapshot),
                return_exceptions=False,
            )

        delivered = 0
        for info, ok in zip(snapshot, results):
            if ok:
                delivered += 1
            elif info.errors >= 3:
                # Drop persistently wedged / dead clients.
                self.unregister(info.ws)
                try:
                    await info.ws.close(1011, "slow consumer")
                except Exception:
                    pass
        return delivered

    async def broadcast_state(self, state: Any) -> int:
        """Serialize a BroadcastState object or dict and fan it out."""
        return await self.broadcast_json(_serialize_state(state))

    async def handle_connection(
        self,
        ws: Any,
        *,
        path: str = "/ws/broadcast",
        on_command: CommandCallback | None = None,
    ) -> None:
        """Serve a single WebSocket client until disconnect."""
        info = await self.register(ws, path=path)
        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    try:
                        raw = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                text = raw.strip()
                if not text:
                    continue
                if text.lower() == "ping":
                    await self._send_one(info, _PONG_STATIC)
                    continue

                try:
                    msg = _loads_str(text)
                except ValueError as exc:
                    await self._send_one(
                        info,
                        _dumps_str(
                            {
                                "type": "command_ack",
                                "ok": False,
                                "error": f"invalid JSON: {exc}",
                            }
                        ),
                    )
                    continue

                if not isinstance(msg, dict):
                    continue

                msg_type = str(msg.get("type", "")).lower()
                if msg_type == "ping":
                    await self._send_one(
                        info, _dumps_str({"type": "pong", "ts": time.time()})
                    )
                    continue
                if msg_type == "hello":
                    if msg.get("client"):
                        info.client_type = str(msg["client"])[:32]
                    if self._last_state_json is not None:
                        await self._send_one(info, self._last_state_json)
                    continue

                self._commands_received += 1
                if on_command is None:
                    await self._send_one(info, _ERR_NO_HANDLER_STATIC)
                    continue

                # Support both direct CasterCommand payloads and {"type":"command","command":{...}}
                cmd_payload = (
                    msg["command"]
                    if msg_type == "command" and isinstance(msg.get("command"), dict)
                    else msg
                )
                try:
                    result = await on_command(cmd_payload)
                    await self._send_one(
                        info,
                        _dumps_str(
                            {
                                "type": "command_ack",
                                "ok": bool(result.get("ok", True))
                                if isinstance(result, dict)
                                else True,
                                "result": result,
                            }
                        ),
                    )
                except Exception as exc:
                    logger.warning("WS command execution error: %s", exc)
                    await self._send_one(
                        info,
                        _dumps_str(
                            {
                                "type": "command_ack",
                                "ok": False,
                                "error": str(exc),
                            }
                        ),
                    )
        except ConnectionClosed:
            pass
        finally:
            self.unregister(ws)

    async def close_all(self, code: int = 1001, reason: str = "server shutdown") -> None:
        """Close all connected clients cleanly during shutdown."""
        clients = list(self._clients.keys())
        self._clients.clear()
        if not clients:
            return
        await asyncio.gather(
            *(self._safe_close(ws, code, reason) for ws in clients),
            return_exceptions=True,
        )

    @staticmethod
    async def _safe_close(ws: Any, code: int, reason: str) -> None:
        try:
            await asyncio.wait_for(ws.close(code, reason), timeout=1.0)
        except Exception:
            pass
