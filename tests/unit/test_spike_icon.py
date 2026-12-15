import json

import cv2
import numpy as np
import pytest

from tests.unit.test_shared_game_timeline import obs
from valorant_ai_coach.knowledge.top_bar import CENTRE_BOX, SPIKE_ICON_TRIANGLE
from valorant_ai_coach.temporal import spike_icon as si

RED = (0, 0, 255)


def frame(kind="timer"):
    image = np.full((1080, 1920, 3), 40, np.uint8)
    x0, y0, x1, y1 = CENTRE_BOX
    if kind == "icon":
        cv2.fillPoly(image, [np.array(SPIKE_ICON_TRIANGLE, np.int32)], RED)
    elif kind == "red_box":  # red low-time clock or a red effect fills the box
        image[y0:y1, x0:x1] = RED
    elif kind == "timer":
        cv2.putText(image, "1:23", (x0 + 20, y0 + 55), cv2.FONT_HERSHEY_SIMPLEX, 1.4,
                    (255, 255, 255), 3)
    return image


def sample(i):
    return obs(i * 10)["sample"]


def test_icon_is_measured_and_other_red_is_not():
    assert si.measure_frame(frame("icon"))["icon"] is True
    assert si.measure_frame(frame("red_box"))["icon"] is False
    assert si.measure_frame(frame("timer"))["icon"] is False
    half = cv2.resize(frame("icon"), (960, 540), interpolation=cv2.INTER_AREA)
    assert si.measure_frame(half)["icon"] is True


def test_only_held_runs_give_active_rows():
    kinds = ["timer", "icon", "timer", "icon", "icon", "icon", "timer"]
    measured = [(sample(i), si.measure_frame(frame(k))) for i, k in enumerate(kinds)]
    result = si.spike_rows(measured)
    held = {row["sample"]["sample_sha256"] for row in result["observations"]}
    assert held == {measured[i][0]["sample_sha256"] for i in (3, 4, 5)}
    assert all(row["signals"] == ["active"] for row in result["observations"])
    assert result["counts"] == {"measured": 7, "icon": 4, "held": 3}
    assert result["qualified"] is False and result["formal_outputs"] == 0


def test_a_gap_breaks_a_run():
    first, later = sample(0), sample(5)  # five seconds apart
    measured = [(first, si.measure_frame(frame("icon"))),
                (later, si.measure_frame(frame("icon")))]
    assert si.spike_rows(measured)["observations"] == []


def test_a_recording_without_any_measured_sample_is_refused(tmp_path, monkeypatch):
    video, timeline = tmp_path / "v.mp4", tmp_path / "t.json"
    video.write_bytes(b"video")
    timeline.write_text(json.dumps({"observations": []}), encoding="utf-8")
    monkeypatch.setattr(si, "decode_samples", lambda *args: iter(()))
    output = tmp_path / "out.json"
    with pytest.raises(SystemExit, match="No sample could be measured"):
        si.main(["--video", str(video), "--timeline", str(timeline), "--output", str(output)])
    assert not output.exists()
