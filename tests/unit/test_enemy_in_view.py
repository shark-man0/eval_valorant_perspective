"""Since when the enemy of a first shot had been on the screen."""

from __future__ import annotations

import hashlib
import json
import subprocess
from fractions import Fraction
from types import SimpleNamespace

import numpy as np
import pytest

from valorant_ai_coach.knowledge.enemy_frames import first_shot_times, read_enemy_frames
from valorant_ai_coach.rules.enemy_in_view import EnemyFrame, EnemyInView, enemy_in_view
from valorant_ai_coach.visual import enemy_outline
from valorant_ai_coach.visual.enemy_outline import (
    PATCH,
    REGION,
    EnemyOutlineModelUnavailable,
    EnemyOutlineReader,
    candidates,
    features,
    patch,
)

SHOT = 100.0


def _frames(shown: str) -> list[EnemyFrame]:
    """One character per frame of 0.05 s up to the shot: ``x`` shows an enemy."""
    first = SHOT - 0.05 * (len(shown) - 1)
    return [EnemyFrame(round(first + 0.05 * index, 4), 3.0 if mark == "x" else -4.0)
            for index, mark in enumerate(shown)]


def test_the_enemy_is_in_view_since_the_first_frame_reached_without_a_gap():
    found = enemy_in_view(_frames("." * 20 + "x" * 11), SHOT)
    assert found == EnemyInView(pytest.approx(99.5), False)
    # Three unread frames do not restart the time; four do.
    assert enemy_in_view(_frames("." * 13 + "xxx...x..xxxxxx"), SHOT).since_sec == \
        pytest.approx(SHOT - 0.7)
    assert enemy_in_view(_frames("." * 10 + "xxxxx....xxxxxxx"), SHOT).since_sec == \
        pytest.approx(SHOT - 0.3)
    # Seen on the first frame read, so perhaps earlier too; older frames are not used.
    assert enemy_in_view(_frames("x" * 40), SHOT) == EnemyInView(pytest.approx(98.5), True)


def test_an_enemy_that_is_gone_at_the_shot_or_flickers_is_not_in_view():
    assert enemy_in_view([], SHOT) is None
    assert enemy_in_view(_frames("." * 31), SHOT) is None
    assert enemy_in_view(_frames("." * 11 + "x" * 16 + "...."), SHOT) is None
    assert enemy_in_view(_frames("." * 29 + "xx"), SHOT) is None
    # The frames after the shot say nothing about it.
    later = [EnemyFrame(SHOT + 0.05 * index, 5.0) for index in range(1, 9)]
    assert enemy_in_view(_frames("." * 31) + later, SHOT) is None


def _region() -> np.ndarray:
    x0, y0, x1, y1 = REGION
    return np.full((y1 - y0, x1 - x0, 3), 90, np.uint8)


def _outline(region: np.ndarray, x: int, y: int, width: int = 40, height: int = 90) -> None:
    """A thin red rectangle at frame coordinates, as the game draws around an enemy."""
    x, y = x - REGION[0], y - REGION[1]
    red = (40, 40, 240)
    region[y:y + 2, x:x + width] = region[y + height - 2:y + height, x:x + width] = red
    region[y:y + height, x:x + 2] = region[y:y + height, x + width - 2:x + width] = red


def test_thin_red_lines_are_candidates_and_wide_red_or_hud_parts_are_not():
    region = _region()
    assert candidates(region) == []
    region[300:400, 300:440] = (40, 40, 240)  # a red wall
    _outline(region, 320, 200)  # over the minimap
    _outline(region, 1400, 200)  # in the kill feed
    _outline(region, 1300, 700)  # on the own weapon
    assert candidates(region) == []
    _outline(region, 900, 500)
    assert candidates(region) == [(600, 370, 640, 460)]
    with pytest.raises(ValueError, match="REGION"):
        candidates(np.zeros((1080, 1920, 3), np.uint8))


def test_a_patch_shows_the_candidate_with_its_surroundings():
    region = _region()
    region[370:460, 600:640] = 255
    image = patch(region, (600, 370, 640, 460))
    assert image.shape == (PATCH, PATCH, 3)
    white = image[..., 0] > 170
    # 90 px of the 135 px high square, 40 of its 135 px width.
    assert white[:, PATCH // 2].sum() == pytest.approx(PATCH * 90 / 135, abs=2)
    assert white[PATCH // 2].sum() == pytest.approx(PATCH * 40 / 135, abs=2)


def _write_model(cache, weight_index: int, weight: float, **changes) -> None:
    inputs = features(np.zeros((PATCH, PATCH, 3), np.uint8)).size
    hidden = np.zeros((inputs, 2), np.float32)
    hidden[weight_index, 0] = weight
    arrays = {"mean": np.zeros(inputs), "scale": np.ones(inputs), "hidden": hidden,
              "hidden_bias": np.zeros(2), "output": np.array([1.0, 0.0]),
              "output_bias": np.array(-1.0), **changes}
    path = cache / enemy_outline.WEIGHTS_NAME
    np.savez_compressed(path, **arrays)
    (cache / enemy_outline.MANIFEST_NAME).write_text(json.dumps(
        {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}), encoding="utf-8")


def test_the_network_judges_every_candidate_and_the_best_one_counts(tmp_path):
    with pytest.raises(EnemyOutlineModelUnavailable):
        EnemyOutlineReader.load(tmp_path)
    # The first colour value of the 8x8 grid is the lightness at the top left.
    colour = features(np.zeros((PATCH, PATCH, 3), np.uint8)).size - 8 * 8 * 3
    _write_model(tmp_path, colour, 1.0)
    reader = EnemyOutlineReader.load(tmp_path)
    dark, light = _region(), _region()
    assert reader.score(dark) < -5  # nothing red
    _outline(dark, 900, 500)
    light[:] = 200
    _outline(light, 900, 500)
    assert -5 < reader.score(dark) < reader.score(light)
    both = dark.copy()
    both[:, :450] = light[:, :450]
    _outline(both, 600, 500)
    assert reader.score(both) == pytest.approx(reader.score(light), abs=0.05)

    _write_model(tmp_path, 0, 1.0, mean=np.zeros(5))
    with pytest.raises(ValueError, match="other features"):
        EnemyOutlineReader.load(tmp_path)
    (tmp_path / enemy_outline.MANIFEST_NAME).write_text('{"sha256": "0"}', encoding="utf-8")
    with pytest.raises(ValueError, match="manifest"):
        EnemyOutlineReader.load(tmp_path)


def test_only_first_shots_with_a_known_frame_are_read():
    def shot(**attributes):
        return {"type": "shot", "attributes": attributes}

    packages = [{"events": [
        shot(first_shot=True, first_shot_frame_sec=52.5), shot(first_shot=True),
        shot(first_shot=False, first_shot_frame_sec=60.0), {"type": "kill", "attributes": {}},
    ]}, {"events": [shot(first_shot=True, first_shot_frame_sec=12.0)]}]
    assert first_shot_times(packages) == [12.0, 52.5]


def test_about_twenty_frames_per_second_are_read_up_to_the_frame_of_the_shot(tmp_path):
    path = tmp_path / "video.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "color=red:size=1920x1080:rate=60:duration=4,fade=in:0:240",
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "60",
         "-pix_fmt", "yuv420p", "-video_track_timescale", "15360", str(path)], check=True)
    shapes = []

    def score(image):
        shapes.append(image.shape)
        assert image[..., 2].mean() >= image[..., 0].mean()  # BGR
        return float(image[..., 2].mean())

    shot = round(150 / 60, 4)
    frames = read_enemy_frames(
        path, [0.5, shot], time_base=Fraction(1, 15360), reader=SimpleNamespace(score=score),
        ffmpeg="ffmpeg", workers=2)
    assert set(shapes) == {(REGION[3] - REGION[1], REGION[2] - REGION[0], 3)}
    assert [round(frame.sec * 60) for frame in frames] == [
        *range(0, 31, 3), *range(60, 151, 3)]
    # The picture brightens: every score belongs to its own frame.
    assert [frame.score for frame in frames] == sorted(frame.score for frame in frames)
    assert frames[-1].score > frames[0].score + 100
