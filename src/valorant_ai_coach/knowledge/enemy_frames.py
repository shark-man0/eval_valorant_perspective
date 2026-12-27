"""The enemy outline on the frames before first shots and of whole Rounds, decoded with FFmpeg."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from typing import Any

from valorant_ai_coach.rules.enemy_in_view import (
    FRAME_STEP_SEC,
    LOOKBACK_SEC,
    ROUND_STEP_SEC,
    EnemyFrame,
)
from valorant_ai_coach.visual.enemy_outline import REGION, EnemyOutlineReader

from .magazine_frames import decode_window

_PART_SEC = 10.0  # a Round is read in parts this long, side by side


def first_shot_times(packages: Iterable[Mapping[str, Any]]) -> list[float]:
    """The first shots whose frame is known, in the Round Packages."""
    return sorted({
        float(event["attributes"]["first_shot_frame_sec"])
        for package in packages for event in package["events"]
        if event["type"] == "shot" and event["attributes"].get("first_shot")
        and event["attributes"].get("first_shot_frame_sec") is not None
    })


def played_windows(packages: Iterable[Mapping[str, Any]]) -> list[tuple[float, float]]:
    """From the start of every Round to the recorder's death or the Round's end."""
    windows = []
    for package in packages:
        times: dict[str, list[float]] = {}
        for event in package["events"]:
            times.setdefault(str(event["type"]), []).append(float(event["time_sec"]))
        if "round_start" not in times or "round_end" not in times:
            continue
        start, end = min(times["round_start"]), max(times["round_end"])
        deaths = times.get("player_death", [])
        # Shots after a death mean that the player was revived.
        if deaths and max(deaths) >= max(times.get("shot", [start])):
            end = min(end, max(deaths) + 1.0)  # a death carries its whole second
        if end > start:
            windows.append((start, end))
    return windows


def read_enemy_frames(
    video: Path, shots: Iterable[float], *, time_base: Fraction, reader: EnemyOutlineReader,
    ffmpeg: str, workers: int = 1,
) -> list[EnemyFrame]:
    """Scores of about 20 frames per second before every shot; ``video`` must be 1920x1080."""
    # Half a frame of margin: the shot's time is rounded and must stay inside.
    windows = [(max(0.0, shot - LOOKBACK_SEC), shot + 0.004) for shot in shots]
    return _read(video, windows, FRAME_STEP_SEC, time_base, reader, ffmpeg, workers)


def read_round_enemies(
    video: Path, windows: Iterable[tuple[float, float]], *, time_base: Fraction,
    reader: EnemyOutlineReader, ffmpeg: str, workers: int = 1,
) -> list[EnemyFrame]:
    """Scores of about 10 frames per second of whole Rounds; ``video`` must be 1920x1080."""
    parts = []
    for start, end in windows:
        while end - start > 1.5 * _PART_SEC:
            parts.append((start, start + _PART_SEC - 0.001))
            start += _PART_SEC
        parts.append((start, end))
    return _read(video, parts, ROUND_STEP_SEC, time_base, reader, ffmpeg, workers)


def _read(
    video: Path, windows: Iterable[tuple[float, float]], step_sec: float, time_base: Fraction,
    reader: EnemyOutlineReader, ffmpeg: str, workers: int,
) -> list[EnemyFrame]:
    def read(window: tuple[float, float]) -> list[EnemyFrame]:
        ticks, images = decode_window(
            video, window, time_base, ffmpeg, region=REGION, colour=True, step_sec=step_sec)
        return [EnemyFrame(round(float(tick * time_base), 4), reader.score(image))
                for tick, image in zip(ticks, images, strict=True)]

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return sorted((frame for part in pool.map(read, windows) for frame in part),
                      key=lambda frame: frame.sec)
