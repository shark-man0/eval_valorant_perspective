"""The colours of the minimap around the starts of Rounds, decoded with FFmpeg."""

from __future__ import annotations

from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np

from valorant_ai_coach.rules.opening import AFTER_SEC, BEFORE_SEC, STEP_SEC, MinimapColours

from .magazine_frames import decode_window

MINIMAP_ROI = (0, 70, 520, 540)  # at 1920x1080
# BGR ranges of the attackers' barriers and of the map's floor.
_RED = ((0, 0, 171), (89, 89, 255))
_GREY = ((105, 105, 105), (135, 135, 135))


def minimap_colours(sec: float, image: np.ndarray) -> MinimapColours:
    red, grey = (cv2.countNonZero(cv2.inRange(image, np.array(low), np.array(high)))
                 for low, high in (_RED, _GREY))
    return MinimapColours(sec, red, grey)


def read_openings(
    video: Path, starts: Iterable[float], *, time_base: Fraction, ffmpeg: str, workers: int = 1,
) -> dict[float, list[MinimapColours]]:
    """The minimap's colours around every start; ``video`` must be 1920x1080."""
    def read(start: float) -> list[MinimapColours]:
        window = (max(0.0, start - BEFORE_SEC), start + AFTER_SEC)
        ticks, images = decode_window(video, window, time_base, ffmpeg, region=MINIMAP_ROI,
                                      colour=True, step_sec=STEP_SEC)
        return [minimap_colours(round(float(tick * time_base), 4), image)
                for tick, image in zip(ticks, images, strict=True)]

    times = sorted(set(starts))
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return dict(zip(times, pool.map(read, times), strict=True))
