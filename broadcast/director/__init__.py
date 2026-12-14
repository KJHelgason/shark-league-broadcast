"""Automatic Broadcast Director engine: teamfight detection, impact tracking,
statistical graphic scheduling, and full-series show flow automation.
"""

from broadcast.director.damage_tracker import FightImpactTracker
from broadcast.director.engine import BroadcastDirectorEngine
from broadcast.director.scheduler import BroadcastScheduler
from broadcast.director.show_flow import BREAKDOWN_SLIDES, ShowFlowController
from broadcast.director.teamfight import FightEvent, TeamfightDetector

__all__ = [
    "BREAKDOWN_SLIDES",
    "BroadcastDirectorEngine",
    "BroadcastScheduler",
    "FightEvent",
    "FightImpactTracker",
    "ShowFlowController",
    "TeamfightDetector",
]
