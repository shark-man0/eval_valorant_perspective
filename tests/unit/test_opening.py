"""When the barriers fell at the start of a defended Round, from the minimap's colours."""

from __future__ import annotations

import subprocess
from fractions import Fraction

import cv2
import numpy as np
import pytest

from valorant_ai_coach.knowledge.opening_frames import (
    MINIMAP_ROI,
    minimap_colours,
    read_openings,
)
from valorant_ai_coach.rules.opening import (
    MinimapColours,
    add_barriers_down,
    barriers_down,
    defence_starts,
)

START = 100.0
STANDING, FALLEN, HIDDEN = (360, 40000), (0, 41000), (8, 3500)


def _frames(down: float, *, hidden: tuple[float, float] = (0.0, 0.0),
            last: float = START + 3) -> list[MinimapColours]:
    seconds = np.arange(START - 5, last, 0.05)
    return [MinimapColours(round(float(sec), 3), *(
        HIDDEN if hidden[0] <= sec < hidden[1] else STANDING if sec < down else FALLEN))
        for sec in seconds]


@pytest.mark.parametrize("down", [START - 1.25, START - 0.3, START + 0.15])
def test_the_first_frame_without_barriers_is_found(down):
    assert barriers_down(_frames(down), START) == pytest.approx(down, abs=0.051)


def test_a_shop_that_closes_in_time_changes_nothing():
    # Even when it was open most of the time.
    frames = _frames(START - 0.3, hidden=(START - 4.8, START - 2.2))
    assert barriers_down(frames, START) == pytest.approx(START - 0.3, abs=0.051)


@pytest.mark.parametrize("frames", [
    [],
    _frames(START - 0.3, hidden=(START - 1, START + 0.5)),  # the shop hides the moment
    _frames(START - 3),  # too far from the Round's start
    _frames(START + 2),
    _frames(START + 0.5, last=START + 1),  # may come back
    _frames(START - 10),  # never seen
])
def test_an_unclear_moment_is_left_out(frames):
    assert barriers_down(frames, START) is None


def _package(side: str, start: float) -> dict:
    return {"round_meta": {"side": side}, "events": [
        {"type": "round_start", "time_sec": start, "attributes": {}},
        {"type": "kill", "time_sec": start + 9, "attributes": {}}]}


def test_only_the_starts_of_defended_rounds_get_the_moment():
    packages = [_package("defense", START), _package("attack", 300.0),
                _package("defense", 500.0)]
    assert defence_starts(packages) == [START, 500.0]
    add_barriers_down(packages, {START: _frames(START - 0.3), 300.0: _frames(START - 0.3)})
    first, attack, unread = (package["events"][0]["attributes"] for package in packages)
    assert first == {"barriers_down_sec": pytest.approx(START - 0.3, abs=0.051)}
    assert attack == unread == {}


def test_the_minimap_is_read_around_every_start(tmp_path):
    x0, y0, x1, y1 = MINIMAP_ROI
    image = np.zeros((y1 - y0, x1 - x0, 3), np.uint8)
    cv2.rectangle(image, (50, 50), (249, 249), (118, 118, 118), -1)
    cv2.rectangle(image, (60, 60), (99, 69), (60, 50, 200), -1)
    plain = image.copy()
    cv2.rectangle(plain, (60, 60), (99, 69), (118, 118, 118), -1)
    # Another red mark that blinks, also after the barriers fell.
    frames = [(round(95 + 0.05 * i, 2), (image if i < 94 else plain).copy()) for i in range(160)]
    for i, (_, frame) in enumerate(frames):
        if i // 8 % 2:
            cv2.rectangle(frame, (200, 200), (229, 219), (60, 50, 200), -1)
    colours = minimap_colours(frames, START)
    assert colours[0] == MinimapColours(95.0, 400, 39600)
    assert {frame.red for frame in colours[:94]} == {400}
    assert {frame.red for frame in colours[94:]} == {0}
    assert barriers_down(colours, START) == pytest.approx(99.7, abs=0.051)
    assert minimap_colours([], START) == []
    # Without the map before the start, no red can be told to be the barriers.
    hidden = [(sec, frame if sec > START - 1 else np.zeros_like(frame)) for sec, frame in frames]
    assert {frame.red for frame in minimap_colours(hidden, START)} == {0}

    video = tmp_path / "video.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "color=0x767676:size=1920x1080:rate=60:duration=8,"
         "drawbox=x=100:y=200:w=40:h=20:color=0xc83232:t=fill:enable='lt(t,5)'",
         "-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-g", "60",
         "-pix_fmt", "yuv444p", "-video_track_timescale", "15360", str(video)], check=True)
    read = read_openings(video, [5.4, 5.4], time_base=Fraction(1, 15360), ffmpeg="ffmpeg")
    assert list(read) == [5.4]
    assert barriers_down(read[5.4], 5.4) == pytest.approx(5.0, abs=0.051)
