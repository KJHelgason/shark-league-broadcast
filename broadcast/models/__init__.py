"""Read-only model & data adapters wrapping Demon_Drafter assets."""
from .adapters import (
    CHAMP_ID_ALIASES,
    OBJECTIVE_TIMERS_2026,
    ROLES,
    BroadcastModels,
    norm_role,
)

__all__ = [
    "BroadcastModels",
    "CHAMP_ID_ALIASES",
    "OBJECTIVE_TIMERS_2026",
    "ROLES",
    "norm_role",
]
