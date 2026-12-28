"""The magazine count on every frame around first shots and deaths, decoded with FFmpeg.

The timeline reads one frame per second, so a shot is only known to lie between two
readings. ``rules.engagement_motion.first_shot_frame`` places the first shot of a fight on
its frame, from the count read on every frame of a few seconds. Shots fired just before
the recorder dies leave no lower reading at all; ``magazine_drops`` finds them there.

``scripts/knowledge/extract_engagement_motion.py`` writes these counts together with the
camera motion through PyAV. The camera motion is not used by the formal promotion, and the
application has no further decoder than its FFmpeg, so only the counts are read here.
"""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from math import ceil, floor
from pathlib import Path
from typing import Any

import numpy as np

from valorant_ai_coach.rules.engagement_motion import (
    AFTER_DEATH_SEC,
    BEFORE_DEATH_SEC,
    MotionFrame,
)
from valorant_ai_coach.temporal.media_tools import track_decoder
from valorant_ai_coach.video.native import decoded_source_ticks
from valorant_ai_coach.video.service import _subprocess_environment

from .ammo_reader import AMMO_ROI, AmmoReader

Window = tuple[float, float]

# ``first_shot_frame`` also looks at the half second before the first reading, and the
# promotion looks up to one second after the lower count was read.
BEFORE_SEC, AFTER_SEC = 0.6, 1.1


def fight_windows(packages: Iterable[Mapping[str, Any]]) -> list[Window]:
    """The seconds to read for the first shots and the recorder's deaths in the Round
    Packages, without overlaps."""
    wanted: list[Window] = []
    for event in (event for package in packages for event in package["events"]):
        if event["type"] == "shot" and event["attributes"].get("first_shot"):
            start, end = event["attributes"]["reading_interval_sec"]
            wanted.append((max(0.0, start - BEFORE_SEC), end + AFTER_SEC))
        elif event["type"] == "player_death":
            when = float(event["time_sec"])
            wanted.append((max(0.0, when - BEFORE_DEATH_SEC), when + AFTER_DEATH_SEC))
    windows: list[Window] = []
    for start, end in sorted(wanted):
        if windows and start <= windows[-1][1]:
            windows[-1] = (windows[-1][0], max(windows[-1][1], end))
        else:
            windows.append((start, end))
    return windows


def decode_window(
    video: Path, window: Window, time_base: Fraction, ffmpeg: str, *,
    region: tuple[int, int, int, int], colour: bool = False, step_sec: float = 0.0,
) -> tuple[Sequence[int], np.ndarray]:
    """The source ticks and the cropped gray or BGR images of the window's frames.

    With ``step_sec``, only frames at least that far apart, from the window's first on.
    """
    x0, y0, x1, y1 = region
    width, height, channels = x1 - x0, y1 - y0, 3 if colour else 1
    first, last = ceil(window[0] / time_base), floor(window[1] / time_base)
    command = [ffmpeg, "-hide_banner", "-loglevel", "info", "-nostdin"]
    if first > 0:
        command += ["-noaccurate_seek", "-seek_timestamp", "1", "-ss", str(window[0])]
    chosen = f"between(pts\\,{first}\\,{last})"
    if step_sec:
        step = floor(step_sec / time_base)
        chosen += f"*(isnan(prev_selected_pts)+gte(pts-prev_selected_pts\\,{step}))"
    command += [
        "-copyts", "-i", str(video), "-an", "-sn", "-dn", "-map", "0:v:0",
        "-t", str(window[1] + 1), "-vf",
        f"trim=end_pts={last + 1},select={chosen},showinfo,"
        f"format={'bgr24' if colour else 'gray'},crop={width}:{height}:{x0}:{y0}",
        "-fps_mode", "passthrough", "-f", "rawvideo", "pipe:1"]
    shape = (height, width, channels) if colour else (height, width)
    with tempfile.TemporaryFile() as log:
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=log, env=_subprocess_environment())
        track_decoder(child)
        try:
            data, _ = child.communicate()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=60)
        if child.returncode != 0:
            raise ValueError(f"The frame decode failed ({child.returncode})")
        if not data:
            return [], np.empty((0, *shape), np.uint8)  # the recording ends before the window
        log.seek(0)
        ticks = decoded_source_ticks(log.read().decode("utf-8", "replace"), time_base)
    if len(data) != len(ticks) * width * height * channels:
        raise ValueError("The decoded frames do not match their timestamps")
    return ticks, np.frombuffer(data, np.uint8).reshape(len(ticks), *shape)


def _fill_unread(read: Sequence[int | None], in_place: Sequence[int | None],
                 ) -> list[int | None]:
    """The counts of ``AmmoReader.read``, its gaps filled with ``read_in_place``.

    The second reading can take a digit beside a bright edge for another one (3 for 8). While
    the weapon fires the count only falls, so a filled count must not rise above the reading
    before it nor lie below the one after it.
    """
    following: list[int | None] = []
    after: int | None = None
    for value in reversed(read):
        following.append(after)
        after = after if value is None else value
    following.reverse()
    filled: list[int | None] = []
    before: int | None = None
    for value, candidate, after in zip(read, in_place, following, strict=True):
        if value is not None:
            before = value
        elif (candidate is not None and (before is None or candidate <= before)
                and (after is None or candidate >= after)):
            value = candidate
        filled.append(value)
    return filled


def _read_window(video: Path, window: Window, time_base: Fraction, ffmpeg: str,
                 reader: AmmoReader) -> list[MotionFrame]:
    ticks, images = decode_window(video, window, time_base, ffmpeg, region=AMMO_ROI)
    read = [reader.read(image).value for image in images]
    counts = _fill_unread(read, [
        reader.read_in_place(image) if value is None else None
        for value, image in zip(read, images, strict=True)])
    return [
        MotionFrame(round(float(tick * time_base), 4), 0, 0, None, None, None, None,
                    count, reader.read_reserve(image).value)
        for tick, image, count in zip(ticks, images, counts, strict=True)
    ]


def read_magazine_frames(
    video: Path, windows: Iterable[Window], *, time_base: Fraction, cache: Path, ffmpeg: str,
    workers: int = 1,
) -> list[MotionFrame]:
    """Every frame of the windows, in order; ``video`` must be 1920x1080."""
    reader = AmmoReader.load(cache)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        parts = pool.map(
            lambda window: _read_window(video, window, time_base, ffmpeg, reader), windows)
        return [frame for part in parts for frame in part]
