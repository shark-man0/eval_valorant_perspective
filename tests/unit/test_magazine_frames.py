"""The magazine counts on every frame around the first shots."""

from __future__ import annotations

import subprocess
from fractions import Fraction
from types import SimpleNamespace

import numpy as np
import pytest

from valorant_ai_coach.knowledge import magazine_frames
from valorant_ai_coach.knowledge.ammo_reader import AMMO_ROI
from valorant_ai_coach.rules.engagement_motion import MotionFrame, magazine_drops

TIME_BASE = Fraction(1, 15360)


@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    path = tmp_path_factory.mktemp("magazine") / "video.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "color=white:size=1920x1080:rate=30:duration=4,fade=in:0:120",
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "30",
         "-pix_fmt", "yuv420p", "-video_track_timescale", "15360", str(path)],
        check=True)
    x0, y0, x1, y1 = AMMO_ROI
    data = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vf", "format=gray", "-f", "rawvideo",
         "pipe:1"], check=True, capture_output=True).stdout
    frames = np.frombuffer(data, np.uint8).reshape(-1, 1080, 1920)[:, y0:y1, x0:x1]
    return path, [int(frame.sum()) for frame in frames]


def test_every_frame_of_the_windows_is_read_at_its_own_time(recording, tmp_path, monkeypatch):
    path, sums = recording
    assert len(set(sums)) > 100  # the pictures differ, so a wrong frame would be seen
    reader = SimpleNamespace(
        read=lambda image: SimpleNamespace(value=int(image.sum())),
        read_reserve=lambda image: SimpleNamespace(value=int(image.max())))
    monkeypatch.setattr(magazine_frames.AmmoReader, "load", lambda _cache: reader)
    frames = magazine_frames.read_magazine_frames(
        path, [(0.0, 0.5), (1.55, 2.1), (3.5, 9.0), (20.0, 21.0)], time_base=TIME_BASE,
        cache=tmp_path, ffmpeg="ffmpeg", workers=2)
    expected = [*range(0, 16), *range(47, 64), *range(105, 120)]
    assert [round(frame.sec * 30) for frame in frames] == expected
    assert [frame.magazine for frame in frames] == [sums[index] for index in expected]


def test_first_shots_and_deaths_are_read_and_near_ones_share_a_window():
    def shot(before, after, **attributes):
        return {"type": "shot", "attributes": {
            "reading_interval_sec": [before, after], **attributes}}

    packages = [
        {"events": [shot(50, 51, first_shot=True), shot(90, 91, first_shot=False)]},
        {"events": [{"type": "kill", "attributes": {}}, shot(0, 1, first_shot=True),
                    {"type": "player_death", "time_sec": 56.0, "attributes": {}},
                    {"type": "player_death", "time_sec": 70.0, "attributes": {}}]},
    ]
    assert magazine_frames.fight_windows(packages) == [
        (0.0, pytest.approx(2.1)), (pytest.approx(49.4), pytest.approx(52.1)),
        (pytest.approx(52.5), pytest.approx(57.1)), (pytest.approx(66.5), pytest.approx(71.1))]


def _drops(*parts, own=range(100)):
    """Parts of ``(start, count, magazine, reserve)`` at 60 fps, as found drops."""
    frames = [MotionFrame(start + k / 60, 0, 0, None, None, None, None, magazine, reserve)
              for start, count, magazine, reserve in parts for k in range(count)]
    return [(round(d.sec, 2), d.before, d.after)
            for d in magazine_drops(frames, own.__contains__, 16.0)]


def test_a_count_that_falls_from_frame_to_frame_shows_the_rounds():
    assert _drops((10, 60, 25, 50), (11, 6, 24, None), (11.1, 6, 23, 50)) == [
        (11.0, 25, 24), (11.1, 24, 23)]
    # Two frames are a misread, a rise is a reload, another reserve is another weapon,
    # and no weapon fires ten rounds between two frames.
    assert _drops((10, 60, 25, 50), (11, 2, 22, 50), (11.05, 20, 25, 50)) == []
    assert _drops((10, 60, 5, 50), (11, 20, 25, 30)) == []
    assert _drops((10, 60, 14, 50), (11, 20, 12, 36)) == []
    assert _drops((10, 60, 25, 50), (11, 20, 15, 50)) == []


def test_a_teammates_hud_after_the_death_shows_no_shot():
    # The last sample in the recorder's own live view is second 10; they die at 10.5.
    last = range(11)
    assert _drops((9, 90, 25, 50), (10.5, 5, 24, 50), own=last) == [(10.5, 25, 24)]
    assert _drops((9, 90, 25, 50), (10.9, 30, 24, 50), own=last) == []
    # The HUD goes on into the next second without a break: still the recorder's.
    assert _drops((9, 120, 25, 50), (11, 9, 24, 50), own=last) == [(11.0, 25, 24)]
    # Between two samples of the own view the count may be hidden for longer.
    assert _drops((9, 60, 25, 50), (10.5, 9, 24, 50), own=range(12)) == [(10.5, 25, 24)]
