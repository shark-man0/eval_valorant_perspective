"""Since when the enemy in view at a first shot had been on the main screen.

Every frame carries one score (``visual.enemy_outline``). An enemy counts as in view at the
shot when the last frames before it agree, and since the earliest frame reached from there
without a gap: a moment behind cover or an unread frame does not restart the time.

Nothing is said when no enemy is found. The recorder may have fired through smoke or at a
wall, but a distant or half-hidden enemy is also missed.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass

LOOKBACK_SEC = 1.5  # how long before the shot the frames are read
FRAME_STEP_SEC = 0.05
MIN_SCORE = 0.5
_AT_SHOT_SEC = 0.16
_MAX_GAP_FRAMES = 3
_MIN_FRAMES = 3
_ROUNDING_SEC = 0.001


@dataclass(frozen=True)
class EnemyFrame:
    sec: float
    score: float  # log-odds that an enemy player is on the screen


@dataclass(frozen=True)
class EnemyInView:
    since_sec: float
    from_first_frame: bool  # already in view on the first frame read: since then or earlier


def enemy_in_view(frames: Sequence[EnemyFrame], shot_sec: float) -> EnemyInView | None:
    """The enemy in view at the shot, or None when none was found."""
    read = [frame for frame in frames
            if shot_sec - LOOKBACK_SEC - _ROUNDING_SEC <= frame.sec <= shot_sec + _ROUNDING_SEC]
    at_shot = [frame.score for frame in read if frame.sec > shot_sec - _AT_SHOT_SEC]
    if not at_shot or statistics.median(at_shot) <= MIN_SCORE:
        return None
    seen: list[EnemyFrame] = []
    missed = 0
    for frame in reversed(read):
        if frame.score > MIN_SCORE:
            seen.append(frame)
            missed = 0
        elif (missed := missed + 1) > _MAX_GAP_FRAMES:
            break
    if len(seen) < _MIN_FRAMES:
        return None
    return EnemyInView(seen[-1].sec, seen[-1] is read[0])
