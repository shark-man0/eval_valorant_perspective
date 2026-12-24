"""Reading frames side by side, and once instead of twice, must not change the result."""

import hashlib
import json
import os
import shutil
import subprocess
from threading import Event

import cv2
import numpy as np
import pytest

from valorant_ai_coach.hud import templates
from valorant_ai_coach.hud.analyzers import RealHudAnalyzer
from valorant_ai_coach.hud.calibrate import create_anchor_profile
from valorant_ai_coach.hud.layout import HudLayout
from valorant_ai_coach.hud.spectator import panel_components
from valorant_ai_coach.parallel import in_order
from valorant_ai_coach.resources import resource_path
from valorant_ai_coach.video import FrameSample
from valorant_ai_coach.video.service import VideoService


@pytest.mark.parametrize("workers", [1, 3])
def test_in_order_keeps_the_order_and_raises_at_the_failing_item(workers):
    assert list(in_order(lambda item: item * 2, range(20), workers)) == list(range(0, 40, 2))

    def fail_at_five(item):
        if item == 5:
            raise ValueError("five")
        return item

    seen = []
    with pytest.raises(ValueError, match="five"):
        for item in in_order(fail_at_five, range(20), workers):
            seen.append(item)
    assert seen == [0, 1, 2, 3, 4]


def test_ocr_calls_use_one_thread_each_and_never_see_the_api_key(monkeypatch):
    seen = {}

    def run(command, **options):
        seen.update(options["env"])
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setattr(templates.subprocess, "run", run)
    templates.run_ocr(["tesseract"], b"")
    assert seen["OMP_THREAD_LIMIT"] == "1" and "OPENAI_API_KEY" not in seen
    assert seen.get("PATH") == os.environ.get("PATH")


def test_decoder_threads_do_not_change_the_presentation_times(tmp_path, monkeypatch):
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg/ffprobe are not installed on this host")
    video = tmp_path / "video.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=4",
         "-c:v", "libx264", "-bf", "3", "-g", "30", "-pix_fmt", "yuv420p", str(video)],
        check=True, stdin=subprocess.DEVNULL,
    )
    results = []
    for threads in (1, 4):
        monkeypatch.setattr("valorant_ai_coach.video.service.default_workers", lambda n=threads: n)
        service = VideoService()
        results.append((service.presentation_times(video), service._tick_cache))
    assert results[0] == results[1] and len(results[0][0]) == 120


@pytest.fixture
def recording(tmp_path, panel_images, monkeypatch):
    """A layout with templates, saved frames of changing screens, and counted OCR calls."""
    layout_path = resource_path("config/hud_layout_1080p_v3.json")
    layout = HudLayout.load(layout_path)
    rng = np.random.default_rng(54)
    image = np.full((1080, 1920, 3), 60, np.uint8)

    def box(name):
        return layout.normalized_roi(name).pixel_bounds(1920, 1080)

    for name in (*(layout.calibration_policy or {})["required_anchors"],
                 "ammo_current_weapon", "spectated_player_panel"):
        x1, y1, x2, y2 = box(name)
        image[y1:y2, x1:x2] = rng.integers(30, 230, (y2 - y1, x2 - x1, 1), dtype=np.uint8)
    x1, y1, x2, y2 = box("spectated_player_panel")
    panel, scene = panel_images(x2 - x1, y2 - y1)
    image[y1:y2, x1:x2] = scene
    reference = tmp_path / "reference.png"
    assert cv2.imwrite(str(reference), image)
    selected = create_anchor_profile(layout_path, reference, tmp_path / "profile")
    sidecar = selected.with_suffix(".templates.json")
    profile = json.loads(sidecar.read_text(encoding="utf-8"))
    profile["signals"] = {}
    for signal, roi in (("hp_hud_structure", "player_hp_armor"),
                        ("ability_bar_structure", "abilities"),
                        ("weapon_ammo_structure", "ammo_current_weapon")):
        x, y, _, _ = box(roi)
        assert cv2.imwrite(str(sidecar.parent / f"{signal}.png"), image[y:y + 32, x:x + 32])
        profile["signals"][signal] = {"roi": roi, "template": f"{signal}.png", "threshold": 0.9}
    labels = panel_components(cv2.cvtColor(panel, cv2.COLOR_BGR2GRAY))
    assert cv2.imwrite(str(sidecar.parent / "panel.png"), labels)
    profile["spectator_panel_detector"] = {"version": 1, "template": "panel.png"}
    sidecar.write_text(json.dumps(profile), encoding="utf-8")

    timer, feed, center = box("round_timer"), box("kill_feed"), box("center_crosshair_area")
    frames = []
    for index in range(14):
        shown = image.copy()
        shown[timer[3] - 6:timer[3], timer[0]:timer[2]] = 20 * (index // 2)  # a new clock
        if index >= 9:
            shown[feed[1]:feed[1] + 22, feed[0]:feed[2]] = rng.integers(
                0, 255, (22, feed[2] - feed[0], 3), dtype=np.uint8)
        if index == 4:
            shown[center[1]:center[3], center[0]:center[2]] = 255  # a flash
        if index == 6:
            shown[:] = 0  # a cut to black hides every anchor
        if index == 7:
            shown[:60], shown[-60:] = 0, 0  # letterbox bars
        path = tmp_path / f"{index:03d}.png"
        assert cv2.imwrite(str(path), shown)
        frames.append(FrameSample(index / 4, path, index, "1/4", "a" * 64,
                                  hashlib.sha256(path.read_bytes()).hexdigest()))

    calls = []

    def read_digits(command, png):
        calls.append(png)
        text = f"1:{int(hashlib.sha256(png).hexdigest(), 16) % 50 + 10}"
        row = f"5\t1\t1\t1\t1\t1\t0\t0\t20\t20\t95\t{text}\n"
        return subprocess.CompletedProcess(command, 0, ("header\n" + row).encode("utf-8"), b"")

    monkeypatch.setattr(templates.shutil, "which", lambda name: name)
    monkeypatch.setattr(templates, "run_ocr", read_digits)
    return selected, frames, calls


def test_side_by_side_and_kept_readings_equal_plain_readings(recording):
    layout, frames, calls = recording
    first, final = frames[::2], frames  # pass A, then all frames
    plain = RealHudAnalyzer(layout)
    expected = [plain.observe_frames(first), plain.observe_frames(final)]
    states = {row["primary_state"] for row in expected[1].observations}
    assert {"live_first_person", "unknown"} <= states
    assert any(row["values"]["round_time_remaining_sec"] for row in expected[1].observations)
    plain_calls = sorted(calls)

    calls.clear()
    fast = RealHudAnalyzer(layout, frame_workers=4)
    assert [fast.observe_frames(first), fast.observe_frames(final)] == expected
    assert sorted(calls) == plain_calls

    for workers in (1, 4):
        calls.clear()
        fast = RealHudAnalyzer(layout, frame_workers=workers)
        with fast.keep_readings():
            assert [fast.observe_frames(first), fast.observe_frames(final)] == expected
        # Only a frame whose neighbours or calibration changed may be read again.
        assert len(calls) < 0.75 * len(plain_calls)
    assert fast._kept is None


def test_a_failed_ocr_call_is_not_kept(recording, monkeypatch):
    layout, frames, calls = recording
    read_digits = templates.run_ocr
    analyzer = RealHudAnalyzer(layout)

    def fail(_command, _png):
        templates._count_ocr_failure()
        raise subprocess.TimeoutExpired("tesseract", 10)

    with analyzer.keep_readings():
        monkeypatch.setattr(templates, "run_ocr", fail)
        failed = analyzer.observe_frames(frames[:2])
        assert all(r["values"]["round_time_remaining_sec"] is None for r in failed.observations)
        monkeypatch.setattr(templates, "run_ocr", read_digits)
        assert analyzer.observe_frames(frames[:2]) == RealHudAnalyzer(layout).observe_frames(
            frames[:2])


def test_a_cancel_stops_reading_ahead(recording):
    layout, frames, _calls = recording
    cancel = Event()
    cancel.set()
    with pytest.raises(InterruptedError):
        RealHudAnalyzer(layout, frame_workers=4).observe_frames(frames, cancel_event=cancel)
