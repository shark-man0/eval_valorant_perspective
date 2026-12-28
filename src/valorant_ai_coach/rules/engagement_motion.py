"""Movement, stops and peeks around engagement starts from native-rate frames.

Input rows come from ``scripts/knowledge/extract_engagement_motion.py``: every
frame (60 fps) inside the engagement windows, with background feature motion
measured on the 480x270 view and the magazine count read on the frame.

- Shot frame: the first frame whose magazine count drops below the previous
  reading and stays there for ``CONFIRM_FRAMES`` frames. This places the first
  shot of an engagement to 1/60 s instead of the one-second keyframe interval.
- Moving: turning the view moves the whole playfield by one homography; moving
  the camera adds parallax, and moving past near cover makes background tracks
  die fast. Over ``MOVING_SPAN_SEC`` an interval is moving when the median
  homography residual over ``LAG`` frames exceeds ``MOVING_H_ERR_PX`` and the
  fewest surviving 0.2 s tracks fall below ``MOVING_MAX_TRACKS``.
- Peek: the recorder was stationary, started moving, and fired within
  ``PEEK_TO_SHOT_SEC`` of starting to move.

Review (frame strips judged by eye, 0.45 s before random times in engagement
windows): the moving rule was chosen on set A (10 of 11 moving, 0 of 20
stationary called moving) and checked on a held-out set B, where it found only
1 of 5 moving intervals (0 of 19 stationary called moving). Among first shots it
calls "moving" (256 of 1,088), a random 8 were mostly smokes, flashes and
round-end effects (1 or 2 really moving): screen-filling effects kill tracks and
raise the residual just as movement does. Movement facts and peeks therefore
stay gated off in the readiness path (``include_movement``). The first-shot
frame is the part that holds: 11 of 12 reviewed frames showed the count drop
between the frame before and the frame found.

Everything here is a development candidate (``dev-`` in the readiness path);
no state is kept and nothing is promoted. Rounds, spectating and gaps are the
shared timeline's: the caller passes only windows inside one round of own live
view.
"""

from __future__ import annotations

import itertools
import json
import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

CONFIRM_FRAMES = 3
MOVING_SPAN_SEC = 0.45
MOVING_H_ERR_PX = 0.6
MOVING_MAX_TRACKS = 60
PEEK_TO_SHOT_SEC = 1.0
# A death is dated by the second; the frames read around it for its last shots.
BEFORE_DEATH_SEC, AFTER_DEATH_SEC = 3.5, 1.1
# The HUD goes with the recorder's death and returns seconds later as a teammate's.
SAME_HUD_GAP_SEC = 0.25


@dataclass(frozen=True)
class MotionFrame:
    sec: float
    tracks: int
    lag_tracks: int
    h_err: float | None
    f_err: float | None
    dx: float | None
    dy: float | None
    magazine: int | None
    reserve: int | None = None


def load_motion_frames(path: Path) -> list[MotionFrame]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    frames = [MotionFrame(float(r["sec"]), int(r.get("tracks", 0)), int(r.get("lag_tracks", 0)),
                          r.get("h_err"), r.get("f_err"), r.get("dx"), r.get("dy"),
                          r.get("magazine")) for r in rows]
    frames.sort(key=lambda f: f.sec)
    return frames


def between(frames: Sequence[MotionFrame], start: float, end: float) -> list[MotionFrame]:
    return [f for f in frames if start <= f.sec <= end]


def first_shot_frame(frames: Sequence[MotionFrame], start: float, end: float) -> float | None:
    """Time of the first confirmed magazine drop in ``[start, end]``.

    The readings after it must not rise again. They may fall further: an automatic weapon
    fires its next round after about six frames, of which some may be unread.
    """
    window = between(frames, start - 0.5, end)
    reads = [(f.sec, f.magazine) for f in window if f.magazine is not None]
    for k in range(1, len(reads)):
        sec, value = reads[k]
        if sec < start:
            continue
        previous = reads[k - 1][1]
        assert value is not None and previous is not None
        if 0 < previous - value <= 3:
            following = [v for _, v in reads[k:k + CONFIRM_FRAMES] if v is not None]
            if len(following) == CONFIRM_FRAMES and value - following[-1] < CONFIRM_FRAMES \
                    and all(a >= b for a, b in itertools.pairwise(following)):
                return sec
    return None


@dataclass(frozen=True)
class MagazineDrop:
    previous_sec: float  # last frame with the higher count
    sec: float  # first frame with the lower count
    before: int
    after: int


def magazine_drops(frames: Sequence[MotionFrame], own: Callable[[int], bool],
                   max_fire_rate: float) -> list[MagazineDrop]:
    """Rounds fired, seen as the count falling from frame to frame in the recorder's HUD.

    ``own`` tells whether the one-per-second sample at a second shows the recorder's own
    live view. A second between two such samples is the recorder's. Past the last one a
    frame counts only while the readings go on without a gap longer than
    ``SAME_HUD_GAP_SEC``. A count needs ``CONFIRM_FRAMES`` equal readings in a row, and a
    fall with another reserve or faster than ``max_fire_rate`` is not a shot.
    """
    drops: list[MagazineDrop] = []
    run: list[MotionFrame] = []  # equal readings in a row
    held: MotionFrame | None = None  # last reading of the last confirmed count
    last: float | None = None  # last reading in the recorder's HUD
    for frame in frames:
        if frame.magazine is None:
            continue
        second = int(frame.sec)
        if (last is None or frame.sec - last > SAME_HUD_GAP_SEC) \
                and not (own(second) and own(second + 1)):
            run, held, last = [], None, None  # may be a teammate's HUD
            continue
        last = frame.sec
        if run and run[-1].magazine != frame.magazine:
            run = []
        run.append(frame)
        if len(run) < CONFIRM_FRAMES:
            continue
        if held is not None and held.magazine != frame.magazine:
            assert held.magazine is not None
            fired = held.magazine - frame.magazine
            same_weapon = None in (held.reserve, frame.reserve) or held.reserve == frame.reserve
            if same_weapon and 0 < fired <= max_fire_rate * (run[0].sec - held.sec) + 1:
                drops.append(MagazineDrop(held.sec, run[0].sec, held.magazine, frame.magazine))
        held = frame
    return drops


def moving_over(frames: Sequence[MotionFrame], end: float,
                span: float = MOVING_SPAN_SEC) -> bool | None:
    """True when the interval before ``end`` shows camera movement; None when
    the rule does not fire or there are too few frames (it never says
    stationary)."""
    window = between(frames, end - span, end)
    residuals = [f.h_err for f in window if f.h_err is not None]
    if len(window) < span * 60 * 0.5 or not residuals:
        return None
    if statistics.median(residuals) > MOVING_H_ERR_PX \
            and min(f.lag_tracks for f in window) < MOVING_MAX_TRACKS:
        return True
    return None


@dataclass(frozen=True)
class EngagementMotion:
    shot_sec: float  # first shot frame
    moving_before_shot: bool | None  # True, or None when not shown


def engagement_motion(frames: Sequence[MotionFrame], start: float,
                      end: float) -> EngagementMotion | None:
    """Motion before the first shot fired in ``[start, end]`` (None if no frame
    shows the drop)."""
    shot = first_shot_frame(frames, start, end)
    if shot is None:
        return None
    return EngagementMotion(shot, moving_over(frames, shot))
