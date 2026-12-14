"""Local HTTP + WebSocket broadcast server package."""

from broadcast.server.app import (
    BroadcastServerApp,
    DualHttpWsServer,
    HttpResponse,
    coerce_match_config,
    merge_match_config,
)
from broadcast.server.cli import build_parser, main
from broadcast.server.ws_hub import BroadcastWSHub

__all__ = [
    "BroadcastServerApp",
    "BroadcastWSHub",
    "DualHttpWsServer",
    "HttpResponse",
    "build_parser",
    "coerce_match_config",
    "main",
    "merge_match_config",
]
