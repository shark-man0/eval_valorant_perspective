"""The magazine counts on every frame around the first shots."""

from __future__ import annotations

import subprocess
from fractions import Fraction
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from valorant_ai_coach.knowledge import magazine_frames
from valorant_ai_coach.knowledge.ammo_reader import (
    AMMO_ROI,
    CELL_CENTRES,
    CELL_SIZE,
    CELL_TOP,
    GLYPH_SIZE,
    MAGAZINE_WINDOW,
    AmmoReader,
)
from valorant_ai_coach.rules.engagement_motion import (
    MotionFrame,
    first_shot_frame,
    magazine_drops,
)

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
    # ``read_in_place`` is only asked for the counts that ``read`` cannot give.
    frames = magazine_frames.read_magazine_frames(
        path, [(0.0, 0.5), (1.55, 2.1), (3.5, 9.0), (20.0, 21.0)], time_base=TIME_BASE,
        cache=tmp_path, ffmpeg="ffmpeg", workers=2)
    expected = [*range(0, 16), *range(47, 64), *range(105, 120)]
    assert [round(frame.sec * 30) for frame in frames] == expected
    assert [frame.magazine for frame in frames] == [sums[index] for index in expected]


def _digit(number, size):
    """One bright digit that fills a picture of ``size`` (width, height)."""
    big = np.zeros((90, 80), np.uint8)
    cv2.putText(big, str(number), (12, 75), cv2.FONT_HERSHEY_DUPLEX, 2.6, 255, 8, cv2.LINE_AA)
    x, y, w, h = cv2.boundingRect(big)
    return cv2.resize(big[y:y + h, x:x + w], size, interpolation=cv2.INTER_AREA)


def _ammo_crop(number, *, edge=False):
    """The ammo HUD over a dark scene; ``edge`` lays a bright weapon edge on the last digit."""
    x0, y0, x1, y1 = AMMO_ROI
    crop = np.full((y1 - y0, x1 - x0), 60, np.uint8)
    width, height = 17, CELL_SIZE[1]
    left, top = MAGAZINE_WINDOW[:2]
    for digit, centre in zip(f"{number:>2}", CELL_CENTRES, strict=True):
        if digit != " ":
            x, y = left + centre - width // 2, top + CELL_TOP
            area = crop[y:y + height, x:x + width]
            np.maximum(area, _digit(digit, (width, height)), out=area)
    if edge:
        # Thin lines along the digit's foot and from there down: with the digit one shape.
        foot, centre = top + CELL_TOP + height, left + CELL_CENTRES[1]
        crop[foot - 1:foot + 1, centre - 9:centre + 9] = 255
        crop[foot:, centre:centre + 3] = 255
    return crop


@pytest.fixture(scope="module")
def ammo_reader():
    # As ``normalise`` leaves a digit: 14 px wide at 20 px high for a 23x33 cell.
    glyphs = np.zeros((10, GLYPH_SIZE[1], GLYPH_SIZE[0]), np.float32)
    for number in range(10):
        glyphs[number, :, 2:12] = _digit(number, (10, GLYPH_SIZE[1]))
    return AmmoReader(glyphs)


def test_a_count_touched_by_a_bright_edge_is_read_in_place(ammo_reader):
    for number in (7, 18, 24, 31):
        assert ammo_reader.read_in_place(_ammo_crop(number)) == number
        crop = _ammo_crop(number, edge=True)
        assert ammo_reader.read(crop).value is None
        assert ammo_reader.read_in_place(crop) == number


def test_no_count_is_read_in_place_without_digits(ammo_reader):
    crop = _ammo_crop(24)
    left, top = MAGAZINE_WINDOW[:2]
    crop[:, left + 38:left + 62] = 60  # the last digit is hidden
    assert ammo_reader.read_in_place(crop) is None
    assert ammo_reader.read_in_place(np.full_like(crop, 60)) is None
    assert ammo_reader.read_in_place(np.full_like(crop, 255)) is None
    # A bright bar in the place of the tens is no digit.
    crop = _ammo_crop(4)
    crop[:, left + CELL_CENTRES[0] + 4:left + CELL_CENTRES[0] + 9] = 255
    assert ammo_reader.read_in_place(crop) is None


def test_unread_counts_are_filled_only_between_the_readings_around_them():
    fill = magazine_frames._fill_unread
    assert fill([25, None, None, 23], [None, 25, 24, None]) == [25, 25, 24, 23]
    # 85 for 25, and 14 for 24, are misreads. After the last reading only a rise shows one.
    assert fill([25, None, None, 23, None, None], [None, 85, 14, None, 24, 22]) == [
        25, None, None, 23, None, 22]
    assert fill([None, None, 20], [19, 21, None]) == [None, 21, 20]
    assert fill([None, None], [None, 12]) == [None, 12]


def test_the_first_shot_is_the_first_lower_count_also_in_rapid_fire():
    def first(*counts):
        frames = [MotionFrame(10 + k / 60, 0, 0, None, None, None, None, count, 50)
                  for k, count in enumerate(counts)]
        shot = first_shot_frame(frames, 10.0, 11.0)
        return None if shot is None else round((shot - 10) * 60)

    assert first(25, 25, 24, 24, 24) == 2
    # The next round is fired while the count cannot be read.
    assert first(25, 25, 24, None, None, None, 23, 23, 22, 22, 22) == 2
    # A count that rises again, or falls too fast, was a misread.
    assert first(25, 25, 24, 25, 25, 24, 24, 24) == 5
    assert first(25, 25, 24, 20, 20, 20) is None
    assert first(25, 25, 24, 24) is None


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
