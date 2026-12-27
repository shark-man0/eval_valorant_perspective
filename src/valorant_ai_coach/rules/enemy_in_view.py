"""When an enemy was on the main screen: at a first shot, and anywhere in a Round.

Every frame carries one score (``visual.enemy_outline``). An enemy counts as in view at the
shot when the last frames before it agree, and since the earliest frame reached from there
without a gap: a moment behind cover or an unread frame does not restart the time.

Away from shots nothing else says that an enemy is there, so ``enemy_sightings`` asks for a
higher score.

Nothing is said when no enemy is found. The recorder may have fired through smoke or at a
wall, but a distant or half-hidden enemy is also missed.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

LOOKBACK_SEC = 1.5  # how long before the shot the frames are read
FRAME_STEP_SEC = 0.05
MIN_SCORE = -1.5  # someone is being shot at: a weaker look is enough
_AT_SHOT_SEC = 0.16
_MAX_GAP_FRAMES = 3
_MIN_FRAMES = 3
_ROUNDING_SEC = 0.001

ROUND_STEP_SEC = 0.1  # how far apart the frames of a whole Round are read
SIGHTING_MIN_SCORE = 0.5
_SIGHTING_MIN_FRAMES = 3
_SIGHTING_MAX_GAP_SEC = 0.35  # up to two unread or unclear frames in between
_SAME_SIGHTING_SEC = 3.0  # an enemy back in view this soon is the same sighting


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


@dataclass(frozen=True)
class EnemySighting:
    from_sec: float
    to_sec: float  # the last frame that shows an enemy: killed, hidden or not followed
    frames: int


def enemy_sightings(frames: Iterable[EnemyFrame]) -> list[EnemySighting]:
    """The times an enemy was on the screen, from the frames of a Round.

    Who it was and whether it was the same enemy is not known."""
    looks: list[list[float]] = []
    for sec in sorted(frame.sec for frame in frames if frame.score > SIGHTING_MIN_SCORE):
        if looks and sec - looks[-1][-1] <= _SIGHTING_MAX_GAP_SEC:
            looks[-1].append(sec)
        else:
            looks.append([sec])
    found: list[EnemySighting] = []
    for look in looks:
        if len(look) < _SIGHTING_MIN_FRAMES:
            continue
        if found and look[0] - found[-1].to_sec < _SAME_SIGHTING_SEC:
            last = found.pop()
            found.append(EnemySighting(last.from_sec, look[-1], last.frames + len(look)))
        else:
            found.append(EnemySighting(look[0], look[-1], len(look)))
    return found
