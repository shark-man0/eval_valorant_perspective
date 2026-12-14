from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from fractions import Fraction
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from scripts.rules import probe_native_rule_inputs as probe


def index():
    return {"seconds": [{"timestamp": t, **{
        key: {"value": value, "status": "OBSERVED"}
        for key, value in (("camera_state", "SELF"), ("life_state", "ALIVE"),
                           ("round_state", "ACTIVE"))}} for t in range(3)]}


def test_both_bracketing_seconds_must_observe_all_three_states():
    data = index()
    assert probe.own_active(data, 0)
    data["seconds"][1]["camera_state"]["status"] = "INFERRED"
    assert not probe.own_active(data, 0)
    assert not probe.own_active(data, 1)
    assert not probe.own_active(data, 2)


def test_protected_source_is_refused_before_an_index_is_opened(tmp_path, monkeypatch):
    class Catalog:
        def __init__(self, path):
            self.state = SimpleNamespace(recordings={
                "protected": SimpleNamespace(split="QUALIFICATION")})

        def guard(self, recordings, purpose):
            assert recordings == ["protected"] and purpose == "development_analysis"

    monkeypatch.setattr(probe, "RecordingCatalog", Catalog)
    with pytest.raises(ValueError, match="DEVELOPMENT"):
        probe.probe(catalog_path=tmp_path, recording_id="protected",
                    index_path=tmp_path / "must-not-be-opened", start=0, seconds=1,
                    output=tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_evidence_must_use_a_new_directory_outside_git(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").write_text("gitdir: elsewhere", encoding="utf-8")
    with pytest.raises(ValueError, match="outside Git"):
        probe.require_private_new_output(repo / "evidence")
    with pytest.raises(ValueError, match="new private"):
        probe.require_private_new_output(tmp_path)


@pytest.mark.parametrize("start,seconds", [(-1, 1), (True, 1), (1, 3), (1, True)])
def test_unbounded_or_ambiguous_time_requests_are_refused(tmp_path, start, seconds):
    with pytest.raises(ValueError, match="bounded"):
        probe.probe(catalog_path=tmp_path, recording_id="synthetic", index_path=tmp_path,
                    start=start, seconds=seconds, output=tmp_path / "out")


@pytest.mark.parametrize("dense,expected", [(False, 6), (True, 7)])
def test_dense_review_keeps_extra_native_frames_and_the_same_map_intervals(
    tmp_path, monkeypatch, dense, expected,
):
    data = index()
    data.update(source={"source_sha256": "a"*64}, input_sha256="b"*64, native_frames={})
    frames = []
    for i, tick in enumerate([0, 256, 3072, 6144, 9216, 12288, 15360]):
        image = np.full((1080, 1920, 3), i, np.uint8)
        ok, raw = cv2.imencode(".png", image)
        assert ok
        encoded = raw.tobytes()
        path = tmp_path / f"native-{tick}.png"
        path.write_bytes(encoded)
        pixel = hashlib.sha256(image.tobytes()).hexdigest()
        frames.append(SimpleNamespace(
            path=path, time_base=Fraction(1, 15360), pts_ticks=tick,
            time_sec=tick / 15360, encoded_sha256=hashlib.sha256(encoded).hexdigest(),
            pixel_sha256=pixel, source_epoch="test-native-epoch",
        ))
        if tick in (0, 15360):
            data["native_frames"][str(tick)] = {"sample": {
                "native_time_base": "1/15360", "source_sha256": "a"*64,
                "native_pts_tick": tick, "native_pixel_sha256": pixel,
            }}
    index_path = tmp_path / "index.json"
    index_path.write_text(json.dumps(data), encoding="utf-8")
    executable = tmp_path / "binary"
    executable.write_bytes(b"fixed")

    class Catalog:
        def __init__(self, _path):
            self.state = SimpleNamespace(recordings={"test": SimpleNamespace(
                split="DEVELOPMENT", source_sha256="a"*64,
                locations={"local": {"path": str(executable)}},
            )})

        def guard(self, ids, purpose):
            assert ids == ["test"] and purpose == "development_analysis"

        def local_path(self, path):
            return executable

        def record_exposure(self, *_args):
            pass

    @contextmanager
    def decode(*_args, **_kwargs):
        yield frames

    monkeypatch.setattr(probe, "RecordingCatalog", Catalog)
    monkeypatch.setattr(probe, "decode_native_window", decode)
    monkeypatch.setattr(probe.shutil, "which", lambda _: str(executable))
    monkeypatch.setattr(probe, "inspect_red_portraits", lambda _: {"passing_pixel_checks": 0})
    monkeypatch.setattr(probe, "inspect_minimap_obscuration", lambda *_: {"status": "UNKNOWN"})
    monkeypatch.setattr(probe, "relative_minimap_displacement",
                        lambda *_: {"status": "MEASURED", "motion_state": "UNKNOWN"})
    output = tmp_path / "output"
    result = probe.probe(catalog_path=tmp_path, recording_id="test", index_path=index_path,
                         start=0, seconds=1, output=output, dense_native=dense)
    assert result["frames"] == expected
    report = json.loads((output / "report_PRIVATE.json").read_text(encoding="utf-8"))
    assert len(report["relative_displacements"]) == 5
    assert report["formal_outputs"] == 0
    assert report["enemy_spotted_count"] is None
    assert report["native_camera_qualification"] == "UNVERIFIED"
    assert report["optional_reader_input_sha256"] == {}
