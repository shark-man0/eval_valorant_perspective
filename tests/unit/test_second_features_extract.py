"""Per-second features decoded with FFmpeg: the frames, their identity and the parts."""

from __future__ import annotations

import hashlib
import json
import subprocess

import numpy as np
import pytest

from valorant_ai_coach.knowledge import second_features

SIZE = (320, 180)


class Pixels:
    """Reports which pictures it was given."""

    followers = 2

    def __init__(self, _cache):
        pass

    def read(self, frame, after):
        return {"shown": [hashlib.sha256(image.tobytes()).hexdigest() for image in (frame, *after)]}


@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    path = tmp_path_factory.mktemp("features") / "video.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         f"testsrc2=size={SIZE[0]}x{SIZE[1]}:rate=30:duration=5.05", "-c:v", "libx264", "-g", "30",
         "-bf", "2", "-pix_fmt", "yuv420p", "-video_track_timescale", "15360", str(path)],
        check=True)
    data = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vf", "scale=flags=bilinear,format=bgr24",
         "-f", "rawvideo", "pipe:1"], check=True, capture_output=True).stdout
    return path, np.frombuffer(data, np.uint8).reshape(-1, SIZE[1], SIZE[0], 3)


def extract(path, output, workers, **options):
    return second_features.extract(path, "rec", "a" * 64, output, cache=output.parent,
                                   ffmpeg="ffmpeg", ffprobe="ffprobe", workers=workers, **options)


def test_each_keyframe_is_read_with_the_two_frames_after_it(recording, tmp_path, monkeypatch):
    monkeypatch.setattr(second_features, "Readers", Pixels)
    path, frames = recording
    shares: list[float] = []
    outputs = {workers: tmp_path / f"{workers}.jsonl" for workers in (1, 4)}
    for workers, output in outputs.items():
        assert extract(path, output, workers, progress=shares.append)["written"] == 6
    assert outputs[1].read_bytes() == outputs[4].read_bytes()
    assert max(shares) == 1.0
    rows = [json.loads(line) for line in outputs[1].read_text(encoding="utf-8").splitlines()]
    digests = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
    # 30 frames a second, 512 ticks apart; the recording ends one frame after the last keyframe.
    for index, row in enumerate(rows):
        first = 30 * index
        assert row["shown"] == digests[first:first + 3]
        assert row["sec"] == index
        assert row["sample"]["native_pts_tick"] == 512 * first
        assert row["sample"]["native_pixel_sha256"] == digests[first]
        assert row["motion_dt_ticks"] == [512, 1024][:len(row["shown"]) - 1]
    assert len(rows[-1]["shown"]) == len(frames) - 150 == 2
    packets = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_packets", "-show_data_hash", "sha256", "-of", "json",
         str(path)], check=True, capture_output=True).stdout)["packets"]
    assert [row["sample"]["acquired_frame_sha256"] for row in rows] == [
        packet["data_hash"].partition(":")[2].lower() for packet in packets
        if "K" in packet["flags"]]


def test_a_failed_reader_leaves_no_file(recording, tmp_path, monkeypatch):
    class Broken(Pixels):
        def read(self, frame, after):
            raise RuntimeError("reader stopped")

    monkeypatch.setattr(second_features, "Readers", Broken)
    output = tmp_path / "rows.jsonl"
    with pytest.raises(RuntimeError, match="reader stopped"):
        extract(recording[0], output, 2)
    assert not output.exists()
    output.touch()
    with pytest.raises(ValueError, match="New output"):
        extract(recording[0], output, 1)
