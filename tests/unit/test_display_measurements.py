"""One decode pass gives the same supplement files as the three separate commands."""

from __future__ import annotations

import json
import shutil
import subprocess

import cv2
import numpy as np
import pytest

from tests.unit.test_camera_panel import LABEL
from tests.unit.test_spike_icon import frame
from valorant_ai_coach.temporal import (
    camera_panel,
    decimal_timer,
    display_measurements,
    spike_icon,
)
from valorant_ai_coach.temporal.evidence import freeze_native_sample
from valorant_ai_coach.temporal.replay import file_sha

RATE, SECONDS, TICK = 4, 20, 15360


@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("native decode test needs FFmpeg")
    folder = tmp_path_factory.mktemp("display")
    video = folder / "match.mp4"
    images = {kind: frame(kind) for kind in ("timer", "icon")}
    x, y, w, h = camera_panel.LABEL_BOX
    images["label"] = images["timer"].copy()
    images["label"][y:y + h, x:x + w] = LABEL[..., None]
    kinds = ["timer"] * 5 + ["icon"] * 8 + ["label"] * 7
    raw = b"".join(images[kind].tobytes() for kind in kinds for _ in range(RATE))
    subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", "1920x1080", "-r", str(RATE), "-i", "-", "-c:v", "mpeg4", "-q:v", "2", "-g", "4",
        "-threads", "1", "-video_track_timescale", str(TICK), str(video),
    ], input=raw, check=True, capture_output=True)

    source = file_sha(video)
    ticks = [second * TICK for second in range(SECONDS)]

    def sample(tick: int, pixels: str) -> dict:
        return freeze_native_sample({
            "source_id": "s", "source_sha256": source, "acquisition_id": "a",
            "native_epoch": "a", "native_pts_tick": tick, "native_time_base": f"1/{TICK}",
            "acquired_frame_sha256": "e" * 64, "native_pixel_sha256": pixels,
            "frame_size_px": [1920, 1080]})

    seen: dict[int, str] = {}
    original = camera_panel.hashlib.sha256

    class Recorded:
        """Learn each frame's pixel digest from the decode itself."""

        def __init__(self, data: bytes) -> None:
            self.value = original(data).hexdigest()
            seen[len(seen)] = self.value

        def hexdigest(self) -> str:
            return self.value

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(camera_panel, "hashlib", type("H", (), {"sha256": Recorded}))
        list(camera_panel.decode_samples(video, [sample(t, "0" * 64) for t in ticks], []))
    assert len(seen) == SECONDS
    samples = [sample(tick, seen[i]) for i, tick in enumerate(ticks)]
    samples.append(sample(ticks[3], "0" * 64))  # the same frame with other pixels
    samples.append(sample(ticks[4] + 7, "0" * 64))  # no frame at this time
    timeline = folder / "timeline.json"
    timeline.write_text(json.dumps({"observations": [
        {"sample": s} for s in reversed(samples)]}), encoding="utf-8")

    rng = np.random.default_rng(3)
    references = {}
    for name, image in {
        "label_reference": LABEL,
        "remote_hint": rng.integers(0, 256, (60, 200)).astype(np.uint8),
        "remote_duration": rng.integers(0, 256, (30, 40)).astype(np.uint8),
        "camera_hint": rng.integers(0, 256, (50, 200)).astype(np.uint8),
    }.items():
        references[name] = folder / f"{name}.png"
        cv2.imwrite(str(references[name]), image)
    return video, timeline, references


@pytest.mark.parametrize("workers", [1, 3])
def test_the_files_equal_those_of_the_separate_commands(recording, tmp_path, workers):
    video, timeline, references = recording
    common = ["--video", str(video), "--timeline", str(timeline), "--output"]
    separate = {name: tmp_path / f"{name}_alone.json"
                for name in ("camera_panel", "spike_icon", "decimal_timer")}
    camera_panel.main([
        *common, str(separate["camera_panel"]),
        *(part for name, path in references.items()
          for part in ("--" + name.replace("_", "-"), str(path)))])
    spike_icon.main([*common, str(separate["spike_icon"])])
    decimal_timer.main([*common, str(separate["decimal_timer"])])

    outputs = {name: tmp_path / f"{name}.json" for name in separate}
    results = display_measurements.write_supplements(
        video=video, timeline=timeline, references=references, outputs=outputs, workers=workers)
    for name, path in separate.items():
        assert outputs[name].read_bytes() == path.read_bytes(), name
    assert results["spike_icon"]["counts"] == {"measured": 20, "icon": 8, "held": 8}
    assert results["camera_panel"]["counts"]["spectator_label"] == 7
    assert results["camera_panel"]["samples_not_pixel_identical"] == 2


def test_existing_outputs_and_unmeasured_recordings_are_refused(recording, tmp_path):
    video, timeline, references = recording
    output = tmp_path / "spike.json"
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"observations": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="No sample could be measured"):
        display_measurements.write_supplements(
            video=video, timeline=empty, references=references, outputs={"spike_icon": output})
    assert not output.exists()
    output.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="New output"):
        display_measurements.write_supplements(
            video=video, timeline=timeline, references=references,
            outputs={"spike_icon": output})
