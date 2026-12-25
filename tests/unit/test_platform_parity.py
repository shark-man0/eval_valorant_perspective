"""How two platforms' analysis results are compared (scripts/e2e/platform_parity_compare.py)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from scripts.e2e import platform_parity_compare as parity


def kinds(left: Any, right: Any) -> list[tuple[str, str]]:
    return [(item.kind, item.path) for item in parity.differences(left, right)]


def test_equal_results_have_no_difference() -> None:
    value = {"rows": [{"timer": 99, "score": 0.5, "state": None}], "ok": True}
    assert kinds(value, json.loads(json.dumps(value))) == []


@pytest.mark.parametrize(("left", "right", "kind"), [
    (12, 13, "meaning"), ("live", "unknown", "meaning"), (True, False, "meaning"),
    (None, 0, "meaning"), (1, True, "meaning"), (0.0, None, "meaning"),
    (0.91, 0.94, "number"), (100.0, 100.05, "rounding"), (0.91, 0.9105, "rounding"),
    (1, 1.0004, "rounding"),
])
def test_a_reading_that_changed_is_told_apart_from_rounding(left, right, kind) -> None:
    assert kinds({"value": left}, {"value": right}) == [(kind, "value")]


def test_a_value_that_only_one_side_has_is_a_difference_in_meaning() -> None:
    assert kinds({"a": 1, "b": None}, {"a": 1}) == [("meaning", "b")]
    assert kinds({"events": [1, 2]}, {"events": [1]}) == [("meaning", "events.length")]


def test_content_hashes_are_listed_but_do_not_fail() -> None:
    left = {"native_pixel_sha256": "a", "source_image_sha256": "a", "timer": 5}
    right = {"native_pixel_sha256": "b", "source_image_sha256": "b", "timer": 5}
    assert kinds(left, right) == [("pixels", "native_pixel_sha256"),
                                  ("encoded", "source_image_sha256")]
    # A hash that one side lacks is a missing observation, not other pixels.
    assert kinds({"pixel_sha256": "a"}, {"pixel_sha256": None}) == [("meaning", "pixel_sha256")]


def test_a_fingerprint_of_one_machine_and_a_count_of_points_are_no_readings() -> None:
    assert kinds({"config_fingerprint": "a"}, {"config_fingerprint": "b"}) == [
        ("identity", "config_fingerprint")]
    assert kinds({"implementation_sha256": "a"}, {"implementation_sha256": "b"}) == [
        ("meaning", "implementation_sha256")]
    assert kinds({"tracked": 178}, {"tracked": 174}) == [("number", "tracked")]


def test_random_identifiers_count_but_their_value_does_not() -> None:
    assert kinds({"evidence_refs": ["a", "b"]}, {"evidence_refs": ["c", "d"]}) == []
    assert kinds({"evidence_refs": ["a", "b"]}, {"evidence_refs": ["c"]}) == [
        ("meaning", "evidence_refs.length")]


def result(folder: Path, *, timer: float = 5, digest: str = "0" * 64,
           skip: str | None = None) -> Path:
    folder.mkdir()
    environment = dict.fromkeys(("system", "machine", "python", "packages", "ffmpeg",
                                 "opencv_threads"))
    (folder / "environment.json").write_text(json.dumps(
        {"input": {"video.mp4": digest}, "environment": environment}), encoding="utf-8")
    for stage in parity.STAGES:
        if stage != skip:
            (folder / f"{stage}.json").write_text(json.dumps(
                {"seconds": 1.0, "values": [{"timer": timer}]}), encoding="utf-8")
    return folder


def test_the_report_fails_on_a_reading_and_names_where_it_is(tmp_path: Path) -> None:
    left = result(tmp_path / "linux")
    assert not parity.compare(left, result(tmp_path / "same"))["failed"]
    report = parity.compare(left, result(tmp_path / "windows", timer=6))
    assert report["failed"]
    text = parity.markdown(report, ("linux", "windows"))
    assert "**読み取り・判定に差あり**" in text
    assert "| rules | meaning | [].timer | 1 |  | 5 | 6 |" in text


def replace(folder: Path, stage: str, values: Any) -> Path:
    (folder / f"{stage}.json").write_text(json.dumps(
        {"seconds": 1.0, "values": values}), encoding="utf-8")
    return folder


@pytest.mark.parametrize(("value", "words"), [
    (0.7, "読み取り・判定は一致、**測定値に差あり**"), (None, "**読み取り・判定に差あり**")])
def test_what_other_pixels_lead_to_is_reported_and_never_called_a_match(
        tmp_path: Path, value: Any, words: str) -> None:
    left = result(tmp_path / "linux", timer=0.5)
    right = replace(result(tmp_path / "arm", timer=0.5), "application", [{"timer": value}])
    assert parity.compare(left, right)["failed"]
    report = parity.compare(left, right, video_differs=True)
    assert not report["failed"]
    assert parity.verdict(report) == words


@pytest.mark.parametrize("stage", ["same_pixels", "rules"])
def test_a_difference_without_video_fails_on_every_machine(tmp_path: Path, stage: str) -> None:
    left = result(tmp_path / "linux")
    right = replace(result(tmp_path / "arm"), stage, [{"timer": 6}])
    assert parity.compare(left, right, video_differs=True)["failed"]


def test_another_decoded_picture_fails_on_every_machine(tmp_path: Path) -> None:
    left, right = (replace(result(tmp_path / name), "ffmpeg_frames", {"steps": {
        "decoded_pixel_sha256": name}}) for name in ("linux", "arm"))
    report = parity.compare(left, right, video_differs=True)
    assert report["failed"] and parity.verdict(report) == "**動画の復号に差あり**"


def test_differences_of_one_value_are_put_together_with_the_largest_as_example() -> None:
    found = [{"kind": "number", "path": f"rows[{i}].score", "left": 0.5, "right": value}
             for i, value in enumerate((0.6, 0.9, 0.4))]
    assert parity.places(found) == [{"kind": "number", "place": "rows[].score", "count": 3,
                                     "largest": 0.4, "left": 0.5, "right": 0.9}]


def test_a_stage_that_stopped_or_another_input_is_never_a_match(tmp_path: Path) -> None:
    left = result(tmp_path / "linux")
    report = parity.compare(left, result(tmp_path / "stopped", skip="timeline"), video_differs=True)
    assert parity.verdict(report) == "**比較できない段階あり**"
    assert report["failed"] and report["stages"]["timeline"]["compared"] == 0
    assert "| timeline | 0 | 途中で止まった |" in parity.markdown(report, ("a", "b"))
    with pytest.raises(ValueError, match="different inputs"):
        parity.compare(left, result(tmp_path / "other", digest="1" * 64))


def test_differing_pictures_are_measured_in_levels(tmp_path: Path) -> None:
    left, right = result(tmp_path / "linux"), result(tmp_path / "arm")
    image = np.full((10, 10, 3), 100, np.uint8)
    cv2.imwrite(str(left / "frame.png"), image)
    image[0, 0, 0] = 102
    cv2.imwrite(str(right / "frame.png"), image)
    assert parity.compare(left, right)["pictures"] == [{
        "picture": "frame.png", "comparable": True, "largest": 2, "mean": 0.00667,
        "changed_share": 0.00333}]
