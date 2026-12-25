from __future__ import annotations

import json
from types import SimpleNamespace

import cv2
import pytest

from tests.unit.test_formal_map_position import fixture, write
from valorant_ai_coach.facts import map_review
from valorant_ai_coach.facts.map_review import ReviewedMapQuality


class Catalog:
    def __init__(self, split="DEVELOPMENT"):
        self.state = SimpleNamespace(recordings={
            "synthetic": SimpleNamespace(split=split, source_sha256="a" * 64)})
        self.guarded = False

    def guard(self, recording_ids, purpose):
        assert recording_ids == ["synthetic"] and purpose == "development_analysis"
        self.guarded = True


def review_fixture(tmp_path, reader="self_ring"):
    bundle, _, _, quality = fixture(tmp_path, reader)
    sample = next(iter(bundle["native_frames"].values()))["sample"]
    binding = {**quality.bindings["a" * 64], "recording_id": "synthetic",
               "source_sha256": "a" * 64}
    candidate = json.loads((tmp_path / "candidates.json").read_text(encoding="utf-8"))
    position = candidate["positions"][0]
    cohort = write(tmp_path / "cohort.json", [{"recording_id": "synthetic", "sample": sample,
                                             "position": position}])
    labels = write(tmp_path / "labels.json", {
        "label_source": "ai_visual", "status": "provisional", "annotations": {"0": {
            "label_source": "ai_visual", "identity": "SELF",
            "centre_definition": "circular_rim_excluding_direction_wedge",
            "left": [40, 42], "right": [58, 60], "top": [40, 42], "bottom": [58, 60],
        }}})
    results = write(tmp_path / "results.json", [{
        "index": 0, "sample_sha256": sample["sample_sha256"], "verdict": "CORRECT",
        "reference_to_roi": [[1., 0., 0.], [0., 1., 0.], [0., 0., 1.]],
    }])
    protocol = write(tmp_path / "protocol.json", {
        "correct_distance_m": 2.5, "wilson95_lower_target": .90,
        "cohort_sha256": cohort["sha256"],
    })
    (tmp_path / "frame-new-000.png").write_bytes((tmp_path / "full-30.png").read_bytes())
    manifest = {"schema": "development_map_position_review_v1", "label_source": "ai_visual",
                "status": "provisional", "independently_qualified": 0,
                "development_recordings": {"synthetic": "a" * 64}, "bindings": [binding],
                "frames_directory": ".", "cohort": cohort, "labels": labels,
                "results": results, "protocol": protocol,
                # A claimed scalar is deliberately not accepted as the evidence.
                "correct": 70, "total": 70, "wilson95_lower": .99}
    path = tmp_path / "review.json"
    write(path, manifest)
    return path, manifest


def test_claimed_accuracy_cannot_replace_the_actual_denominator(tmp_path):
    path, _ = review_fixture(tmp_path)
    catalog = Catalog()
    with pytest.raises(ValueError, match="Wilson"):
        ReviewedMapQuality.load(path, catalog)
    assert catalog.guarded


@pytest.mark.parametrize("reader", ["self_ring", "self_marker_track"])
def test_each_reader_is_credited_only_with_its_own_reviews(tmp_path, monkeypatch, reader):
    path, _ = review_fixture(tmp_path, reader)
    monkeypatch.setattr(map_review, "LOWER_TARGET", 0.0)
    review = ReviewedMapQuality.load(path, Catalog())
    assert review.by_reader == {reader: (1, 1)}
    other = next(r for r in map_review.SELF_READERS if r != reader)
    assert review.reader_lower(other) == 0.0


def test_protected_recording_is_refused_before_annotation_files_are_opened(tmp_path):
    path, _ = review_fixture(tmp_path)
    (tmp_path / "labels.json").unlink()
    with pytest.raises(ValueError, match="current DEVELOPMENT"):
        ReviewedMapQuality.load(path, Catalog("QUALIFICATION"))


def test_review_input_and_native_pixels_cannot_drift(tmp_path):
    path, _ = review_fixture(tmp_path)
    frame = tmp_path / "frame-new-000.png"
    image = cv2.imread(str(frame))
    image[-1, -1] = (0, 0, 0)
    cv2.imwrite(str(frame), image)
    with pytest.raises(ValueError, match="native review pixels"):
        ReviewedMapQuality.load(path, Catalog())
    (tmp_path / "labels.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="input changed"):
        ReviewedMapQuality.load(path, Catalog())


def test_even_rehashed_review_cannot_substitute_another_candidate(tmp_path):
    path, manifest = review_fixture(tmp_path)
    cohort = json.loads((tmp_path / "cohort.json").read_text(encoding="utf-8"))
    cohort[0]["position"]["map_reference_px"] = [60., 50.]
    manifest["cohort"] = write(tmp_path / "cohort.json", cohort)
    protocol = json.loads((tmp_path / "protocol.json").read_text(encoding="utf-8"))
    protocol["cohort_sha256"] = manifest["cohort"]["sha256"]
    manifest["protocol"] = write(tmp_path / "protocol.json", protocol)
    write(path, manifest)
    with pytest.raises(ValueError, match="another Map artifact"):
        ReviewedMapQuality.load(path, Catalog())
