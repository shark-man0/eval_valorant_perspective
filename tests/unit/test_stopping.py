"""Whether the recorder stood still at the first shot, from the background's shift."""

from __future__ import annotations

import subprocess
from dataclasses import replace
from fractions import Fraction

import cv2
import numpy as np
import pytest

from valorant_ai_coach.knowledge.stopping_frames import read_movement
from valorant_ai_coach.rules.stopping import STEP_SEC, MovementStep, movement_at_shot
from valorant_ai_coach.visual.camera_translation import HEIGHT, WIDTH, Translation, measure

FOCAL = WIDTH / 2 / np.tan(np.radians(103 / 2))
SHOT = 100.0


def _wall(seed: int) -> np.ndarray:
    grain = np.random.default_rng(seed).integers(0, 256, (90, 160), np.uint8)
    return cv2.resize(grain, (2 * WIDTH, 2 * HEIGHT), interpolation=cv2.INTER_CUBIC)


FAR, NEAR = _wall(1), _wall(2)


def _view(*, turn: float = 0.0, step: float = 0.0) -> np.ndarray:
    """A far wall with a near one on the left, seen after a turn (degrees) and a side step (m)."""
    rotation, _ = cv2.Rodrigues(np.array([0.0, np.radians(turn), 0.0]))
    camera = np.array([[FOCAL, 0, WIDTH / 2], [0, FOCAL, HEIGHT / 2], [0, 0, 1]])
    image = None
    for texture, depth, right in ((FAR, 20.0, 2 * WIDTH), (NEAR, 3.0, 0.9 * WIDTH)):
        # The texture lies at ``depth``: its pixel (u, v) is the view's own (u - W/2, v - H/2).
        place = camera @ rotation @ np.array(
            [[1 / FOCAL, 0, -WIDTH / FOCAL - step / depth],
             [0, 1 / FOCAL, -HEIGHT / FOCAL], [0, 0, 1]])
        shown = cv2.warpPerspective(texture, place, (WIDTH, HEIGHT))
        inside = np.zeros_like(texture)
        inside[:, :int(right)] = 255
        mask = cv2.warpPerspective(inside, place, (WIDTH, HEIGHT)) > 127
        image = shown if image is None else np.where(mask, shown, image)
    assert image is not None
    return image


def test_a_turn_leaves_nothing_over_and_a_step_does():
    turned = measure(_view(), _view(turn=1.5))
    assert turned is not None and turned.corners > 100
    assert turned.median < 0.15
    stepped = measure(_view(), _view(turn=1.5, step=0.2))
    assert stepped is not None and stepped.median > 1.0
    assert stepped.vertical < 0.3  # to the side
    assert measure(np.full((HEIGHT, WIDTH), 90, np.uint8), _view()) is None


def _steps(*shifts: float | None, **other: float) -> list[MovementStep]:
    """Steps up to the frame just before the shot, the last one last."""
    last = SHOT - 1 / 60
    return [
        MovementStep(last - STEP_SEC * (len(shifts) - 1 - index), STEP_SEC,
                     None if shift is None else replace(
                         Translation(200, shift, 1.5 * shift, shift, 0.1, 0.0), **other))
        for index, shift in enumerate(shifts)]


@pytest.mark.parametrize(("steps", "expected"), [
    (_steps(3.0, 2.0, 0.5, 0.05), "still"),  # stopped just in time
    (_steps(None, None, None, 0.05), "still"),
    (_steps(3.0, 3.0, 3.0, 2.5), "moving"),
    (_steps(6.0, 5.0, 4.0, 1.5), None),  # slowing down
    (_steps(0.5, 0.5, 0.5, 0.5), None),  # too little to tell
    (_steps(3.0, 3.0, 3.0, 2.5, with_zoom=0.1), None),  # aiming down sights
    (_steps(3.0, 3.0, 3.0, 2.5, vertical=0.9), None),  # crouching or jumping
    (_steps(3.0, 3.0, 3.0, 2.5, on_screen=0.5), None),  # a scope's own rim
    (_steps(0.05, 0.05, 0.05, 0.05, corners=30), None),  # smoke
    (_steps(3.0, 3.0, 3.0, None), None),
    (_steps(0.05, upper_quartile=0.9), None),  # near things did shift
    ([], None),
])
def test_only_the_clear_cases_are_named(steps, expected):
    assert movement_at_shot(steps, SHOT) == expected


def test_movement_after_or_long_before_the_shot_is_not_used():
    assert movement_at_shot(_steps(3.0, 3.0, 3.0, 2.5), SHOT + 0.2) is None
    assert movement_at_shot(_steps(0.05, 0.05), SHOT - 0.2) is None


def test_the_frames_before_every_shot_are_read(tmp_path):
    video = tmp_path / "video.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "testsrc2=size=1920x1080:rate=60:duration=2", "-c:v", "libx264",
         "-preset", "ultrafast", "-g", "30", "-pix_fmt", "yuv420p",
         "-video_track_timescale", "15360", str(video)], check=True)
    read = read_movement(video, [1.5, 0.005, 1.0, 1.5], time_base=Fraction(1, 15360),
                         ffmpeg="ffmpeg", workers=2)
    assert list(read) == [0.005, 1.0, 1.5]
    assert read[0.005] == []
    for shot in (1.0, 1.5):
        assert [round((step.sec - shot) * 60) for step in read[shot]] == [-10, -7, -4, -1]
        assert all(step.seconds == pytest.approx(0.05, abs=0.001) for step in read[shot])
