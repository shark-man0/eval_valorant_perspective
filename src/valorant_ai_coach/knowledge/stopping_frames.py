"""The recorder's movement on the frames just before first shots, decoded with FFmpeg."""

from __future__ import annotations

from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from itertools import pairwise
from pathlib import Path

from valorant_ai_coach.rules.stopping import LOOKBACK_SEC, STEP_SEC, MovementStep
from valorant_ai_coach.visual.camera_translation import measure, reduce

from .magazine_frames import decode_window


def read_movement(
    video: Path, shots: Iterable[float], *, time_base: Fraction, ffmpeg: str, workers: int = 1,
) -> dict[float, list[MovementStep]]:
    """The steps before every shot, by the shot's time; ``video`` must be 1920x1080."""
    def read(shot: float) -> list[MovementStep]:
        window = (max(0.0, shot - LOOKBACK_SEC), shot - 0.01)  # without the muzzle flash
        if window[1] <= window[0]:
            return []
        ticks, images = decode_window(
            video, window, time_base, ffmpeg, region=(0, 0, 1920, 1080), step_sec=STEP_SEC)
        frames = [(float(tick * time_base), reduce(image))
                  for tick, image in zip(ticks, images, strict=True)]
        return [MovementStep(round(after, 4), after - before, measure(first, second))
                for (before, first), (after, second) in pairwise(frames)]

    times = sorted(set(shots))
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return dict(zip(times, pool.map(read, times), strict=True))
