"""When the barriers fell at the start of a Round, read from the defenders' minimap.

The minimap draws the attackers' barriers in red until the buy phase ends. The timeline only
knows the second in which the Round started; where the defenders stand and look is judged at
the moment the barriers fall.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

BEFORE_SEC, AFTER_SEC = 5.0, 3.0
STEP_SEC = 0.05
# The barriers rarely fall earlier than this before the second of the Round's start.
STANDING_UNTIL_SEC = 0.8
_MIN_RED = 60
_STANDING, _FALLEN = 0.6, 0.5  # shares of the red while the barriers stand
_MAP_SHOWN = 0.6  # share of the map's grey: the shop and the large map hide the minimap
_FALLEN_FOR_SEC = 1.0
_EARLIEST_SEC, _LATEST_SEC = 2.0, 1.0  # around the second of the Round's start


@dataclass(frozen=True)
class MinimapColours:
    """How many pixels of one frame's minimap are red barriers and grey map."""

    sec: float
    red: int
    grey: int


def defence_starts(packages: Iterable[Mapping[str, Any]]) -> list[float]:
    """The starts of the Rounds that the recorder defended."""
    return sorted({
        float(event["time_sec"]) for package in packages
        if package["round_meta"]["side"] == "defense"
        for event in package["events"] if event["type"] == "round_start"
    })


def barriers_down(frames: Sequence[MinimapColours], start_sec: float) -> float | None:
    """The first frame without barriers, or None when it cannot be told."""
    # The shop hides the minimap, and with it the barriers, on some of the frames.
    reds = [frame.red for frame in frames
            if frame.sec < start_sec - STANDING_UNTIL_SEC and frame.red >= _MIN_RED]
    if not reds:
        return None
    red = statistics.median(reds)
    standing = [i for i, frame in enumerate(frames) if frame.red >= _STANDING * red]
    grey = statistics.median(frames[i].grey for i in standing)
    after = frames[standing[-1] + 1:]
    if not after or after[-1].sec - after[0].sec < _FALLEN_FOR_SEC:
        return None
    # The barriers must be gone from a minimap that is still shown.
    soon = [frame for frame in after if frame.sec <= after[0].sec + _FALLEN_FOR_SEC]
    if any(frame.red >= _FALLEN * red or frame.grey < _MAP_SHOWN * grey for frame in soon):
        return None
    down = after[0].sec
    return down if start_sec - _EARLIEST_SEC <= down <= start_sec + _LATEST_SEC else None


def add_barriers_down(
    packages: Iterable[Mapping[str, Any]], read: Mapping[float, Sequence[MinimapColours]],
) -> None:
    """Writes ``barriers_down_sec`` into the ``round_start`` Events of the defended Rounds."""
    for package in packages:
        if package["round_meta"]["side"] != "defense":
            continue
        for event in package["events"]:
            if event["type"] != "round_start":
                continue
            start = float(event["time_sec"])
            down = barriers_down(read.get(start, ()), start)
            if down is not None:
                event["attributes"]["barriers_down_sec"] = round(down, 3)
