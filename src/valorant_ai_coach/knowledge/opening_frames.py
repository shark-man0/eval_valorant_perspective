"""The colours of the minimap around the starts of Rounds, decoded with FFmpeg."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np

from valorant_ai_coach.rules.opening import (
    AFTER_SEC,
    BEFORE_SEC,
    STANDING_UNTIL_SEC,
    STEP_SEC,
    MinimapColours,
)

from .magazine_frames import decode_window

MINIMAP_ROI = (0, 70, 520, 540)  # at 1920x1080
# BGR ranges of the attackers' barriers and of the map's floor.
_RED = ((0, 0, 171), (89, 89, 255))
_GREY = ((105, 105, 105), (135, 135, 135))


# Other red marks on the minimap blink or come and go; the barriers stay red.
_ALWAYS_RED = 0.75
_MAP_SHOWN = 0.4  # share of the map's grey: the shop and the large map hide the minimap
_MIN_SHOWN = 10  # frames


def _in_range(image: np.ndarray, colour: tuple[tuple[int, ...], tuple[int, ...]]) -> np.ndarray:
    return cv2.inRange(image, np.array(colour[0]), np.array(colour[1])) > 0


def minimap_colours(
    frames: Sequence[tuple[float, np.ndarray]], start: float,
) -> list[MinimapColours]:
    """Counts, on every frame, the red of the places that are red until the Round starts."""
    if not frames:
        return []
    red = np.stack([_in_range(image, _RED) for _, image in frames])
    grey = np.array([np.count_nonzero(_in_range(image, _GREY)) for _, image in frames])
    # The map is shown at least from the Round's start on, for more than a quarter of the frames.
    shown = grey >= _MAP_SHOWN * np.percentile(grey, 75)
    before = shown & np.array([sec < start - STANDING_UNTIL_SEC for sec, _ in frames])
    if np.count_nonzero(before) < _MIN_SHOWN:
        barriers = np.zeros(red.shape[1:], bool)
    else:
        barriers = red[before].mean(axis=0) >= _ALWAYS_RED
    return [MinimapColours(sec, int(np.count_nonzero(mask & barriers)), int(count))
            for (sec, _), mask, count in zip(frames, red, grey, strict=True)]


def read_openings(
    video: Path, starts: Iterable[float], *, time_base: Fraction, ffmpeg: str, workers: int = 1,
) -> dict[float, list[MinimapColours]]:
    """The minimap's colours around every start; ``video`` must be 1920x1080."""
    def read(start: float) -> list[MinimapColours]:
        window = (max(0.0, start - BEFORE_SEC), start + AFTER_SEC)
        ticks, images = decode_window(video, window, time_base, ffmpeg, region=MINIMAP_ROI,
                                      colour=True, step_sec=STEP_SEC)
        return minimap_colours([(round(float(tick * time_base), 4), image)
                                for tick, image in zip(ticks, images, strict=True)], start)

    times = sorted(set(starts))
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return dict(zip(times, pool.map(read, times), strict=True))
