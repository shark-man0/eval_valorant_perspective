"""The enemy outline on the frames before first shots, decoded with FFmpeg."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from typing import Any

from valorant_ai_coach.rules.enemy_in_view import FRAME_STEP_SEC, LOOKBACK_SEC, EnemyFrame
from valorant_ai_coach.visual.enemy_outline import REGION, EnemyOutlineReader

from .magazine_frames import decode_window


def first_shot_times(packages: Iterable[Mapping[str, Any]]) -> list[float]:
    """The first shots whose frame is known, in the Round Packages."""
    return sorted({
        float(event["attributes"]["first_shot_frame_sec"])
        for package in packages for event in package["events"]
        if event["type"] == "shot" and event["attributes"].get("first_shot")
        and event["attributes"].get("first_shot_frame_sec") is not None
    })


def read_enemy_frames(
    video: Path, shots: Iterable[float], *, time_base: Fraction, reader: EnemyOutlineReader,
    ffmpeg: str, workers: int = 1,
) -> list[EnemyFrame]:
    """Scores of about 20 frames per second before every shot; ``video`` must be 1920x1080."""

    def read(shot: float) -> list[EnemyFrame]:
        # Half a frame of margin: the shot's time is rounded and must stay inside.
        ticks, images = decode_window(
            video, (max(0.0, shot - LOOKBACK_SEC), shot + 0.004), time_base, ffmpeg,
            region=REGION, colour=True, step_sec=FRAME_STEP_SEC)
        return [EnemyFrame(round(float(tick * time_base), 4), reader.score(image))
                for tick, image in zip(ticks, images, strict=True)]

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return sorted((frame for part in pool.map(read, shots) for frame in part),
                      key=lambda frame: frame.sec)
