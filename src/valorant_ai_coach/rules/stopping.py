"""Whether the recorder stood still or kept moving when the first shot was fired.

Read from the movement between the last frames before the shot
(``visual.camera_translation``). The measure has no scale, so only the two clear cases are
named: next to nothing is left of the background's shift, or it goes on without falling off.
Someone who is slowing down, crouching, jumping or aiming through a scope stays unknown.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass

from valorant_ai_coach.visual.camera_translation import Translation

STEP_SEC = 0.05
STEPS = 4
LOOKBACK_SEC = STEPS * STEP_SEC + 0.02  # the last frame lies just before the shot's own
_MIN_CORNERS = 40
STILL_MAX_PX = 0.15
_STILL_UPPER_MAX_PX = 0.4
MOVING_MIN_PX = 1.0
_MOVING_WITH_ZOOM_MIN_PX = 0.3
_MOVING_KEEPS = 0.5  # share of the earlier movement that the last step must still show
_VERTICAL_MAX = 0.6
_ON_SCREEN_MAX = 0.2


@dataclass(frozen=True)
class MovementStep:
    """The movement between two frames; ``sec`` is the later one's time."""

    sec: float
    seconds: float
    translation: Translation | None


def movement_at_shot(steps: Sequence[MovementStep], shot_sec: float) -> str | None:
    """"still", "moving", or None when neither is clear."""
    read = [step for step in steps
            if shot_sec - LOOKBACK_SEC <= step.sec < shot_sec - 0.001 and step.seconds > 0]
    if not read or read[-1].sec < shot_sec - 1.5 * STEP_SEC:
        return None
    last = read[-1].translation
    if last is None or last.corners < _MIN_CORNERS:
        return None
    if last.median <= STILL_MAX_PX and last.upper_quartile <= _STILL_UPPER_MAX_PX:
        return "still"
    speeds = [step.translation.median * STEP_SEC / step.seconds
              for step in read if step.translation is not None]
    if len(speeds) < STEPS - 1 or speeds[-1] < MOVING_MIN_PX \
            or speeds[-1] < _MOVING_KEEPS * statistics.median(speeds[:-1]) \
            or last.with_zoom < _MOVING_WITH_ZOOM_MIN_PX \
            or last.vertical > _VERTICAL_MAX or last.on_screen > _ON_SCREEN_MAX:
        return None
    return "moving"
