from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path

import cv2
import numpy as np
import pytest

from tests.unit.test_timeline_formal_promotion import SOURCE_VIDEO, two_rounds
from valorant_ai_coach.application.timeline_evaluation import (
    check_consistency,
    evaluate_timeline,
    persist_evaluation,
    run,
    scorability,
)
from valorant_ai_coach.facts.formal_map_position import FormalMapPositionPromoter
from valorant_ai_coach.facts.map_review import ReviewedMapQuality
from valorant_ai_coach.facts.timeline_promotion import TimelinePromoter
from valorant_ai_coach.storage import SQLiteRepository
from valorant_ai_coach.temporal.evidence import freeze_native_sample
from valorant_ai_coach.temporal.map_recorder_path import join_recorder_seconds


def write(path: Path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def fixture(tmp_path, reader="self_ring", by_reader=None):
    bundle = two_rounds()
    bundle["native_frames"] = {}
    for row in bundle["seconds"]:
        row["sample_refs"] = []
    points, positions, frames = [], [], []
    for sec in range(30, 35):
        image = np.full((1080, 1920, 3), 150, np.uint8)
        image[50, 22, 0] = sec
        native_path, roi_path = tmp_path / f"full-{sec}.png", tmp_path / f"roi-{sec}.png"
        ok, encoded = cv2.imencode(".png", image)
        assert ok
        native_path.write_bytes(encoded.tobytes())
        roi = image[48:475, 20:475]
        ok, encoded = cv2.imencode(".png", roi)
        assert ok
        roi_path.write_bytes(encoded.tobytes())
        pixel = hashlib.sha256(image.tobytes()).hexdigest()
        sample = freeze_native_sample({
            "source_id": "synthetic", "source_sha256": "a" * 64,
            "acquisition_id": "native", "native_epoch": "native",
            "native_pts_tick": sec * 15360, "native_time_base": "1/15360",
            "acquired_frame_sha256": hashlib.sha256(native_path.read_bytes()).hexdigest(),
            "native_pixel_sha256": pixel, "frame_size_px": [1920, 1080],
        })
        key = sample["sample_sha256"]
        bundle["native_frames"][key] = {"sample": sample, "camera": {"value": "SELF"},
                                        "life": {"value": "ALIVE"}}
        bundle["seconds"][sec]["sample_refs"] = [key]
        point = {"sample": sample, "kind": "selected", "map_id": "test_map",
                 "reference_sha256": "c" * 64, "map_reference_px": [50., 50.],
                 "methods_agreeing": [reader, "map_library_rim"],
                 "selection_method": reader, "qualified": False,
                 "position_authority": False, "zone_candidate": "Main"}
        points.append(point)
        positions.append({"sec": sec, "round_no": 1, "map_id": "test_map",
                          "map_reference_px": [50., 50.], "eligible": True,
                          "support_detail": "corroborated", "confidence": .94,
                          "zone_status": "inside", "zone_id": "test_main",
                          "evidence_refs": [f"sample:{key}"]})
        frames.append({"sample_sha256": key, "roi_path": roi_path.name,
                       "native_path": native_path.name, "full_pixel_sha256": pixel,
                       "roi_pixel_sha256": hashlib.sha256(roi.tobytes()).hexdigest()})
    timeline = write(tmp_path / "timeline.json", bundle)
    report = {"schema": "development_recorder_map_path_v1", "qualified": False,
              "formal_outputs": 0, "interpolated_samples": 0, "segments": [points],
              "timeline_sha256": timeline["sha256"],
              "canonical_pass": {"source_sha256": "a" * 64, "atlas_sha256": "c" * 64}}
    report["second_rows"] = join_recorder_seconds(report, bundle)
    report_ref = write(tmp_path / "report.json", report)
    candidates = {"schema": "development_map_position_candidates_v3",
                  "qualification": "development_candidate", "formal_outputs": 0,
                  "continuous_path_inferred": False, "instantaneous_speed_inferred": False,
                  "map_id": "test_map", "reference_px_per_m": 10.,
                  "timeline_sha256": timeline["sha256"],
                  "provenance": {"report_sha256": report_ref["sha256"]},
                  "positions": positions,
                  "events": [{"type": "position_hold", "round_no": 1, "start_sec": 30,
                              "end_sec": 34, "observed_seconds": 5, "confidence": .94,
                              "evidence_refs": [p["evidence_refs"][0] for p in positions]}]}
    candidate_ref = write(tmp_path / "candidates.json", candidates)
    binding = {"report": report_ref, "candidates": candidate_ref, "reference_sha256": "c" * 64}
    quality = ReviewedMapQuality("d" * 64, 48, 48, 96, {"a" * 64: binding}, "ai_visual",
                                 by_reader or {reader: (48, 48)})
    index = {"source": bundle["source"], "input_sha256": timeline["sha256"],
             "native_frames": bundle["native_frames"]}
    index_ref = write(tmp_path / "index.json", index)
    write(tmp_path / "evidence.json", {
        "schema": "formal_map_native_evidence_v1", "source_sha256": "a" * 64,
        "timeline_sha256": timeline["sha256"], "report_sha256": report_ref["sha256"],
        "candidates_sha256": candidate_ref["sha256"], "index": index_ref,
        "frames_directory": ".", "frames": frames,
    })
    def load():
        return FormalMapPositionPromoter.load(
            report_path=tmp_path / "report.json", candidates_path=tmp_path / "candidates.json",
            evidence_path=tmp_path / "evidence.json", quality=quality,
            timeline_sha256=timeline["sha256"], bundle=bundle)
    return bundle, load(), load, quality


def test_map_observations_reach_selection_and_storage_without_making_motion(tmp_path):
    bundle, promoter, _, _ = fixture(tmp_path)
    baseline = evaluate_timeline(bundle, match_id="DEV-map-base", source_video=SOURCE_VIDEO,
                                 promoter=TimelinePromoter())
    result = evaluate_timeline(bundle, match_id="DEV-map", source_video=SOURCE_VIDEO,
                               promoter=TimelinePromoter(), map_position_promoter=promoter)
    assert baseline.map_position is None
    assert result.map_position["counts"]["position_hold"] == 1
    assert scorability(result)["per_rule"]["POS-01"]["ready_for_api"] == 1
    assert scorability(result)["per_rule"]["POS-03"]["ready_for_api"] == 1
    package = result.packages[0]
    event = next(e for e in package["events"] if e["type"] == "position_hold")
    assert event["attributes"]["independently_qualified"] == 0
    assert event["attributes"]["observations"]
    assert not any(e["type"] in {"peek", "movement_state", "save_decision"}
                   for e in package["events"])
    facts = [f for f in package["deterministic_facts"] if f["fact_id"].startswith("tl-map-")]
    assert facts and all(f["provenance_event_ids"] == [event["event_id"]] for f in facts)
    stored = persist_evaluation(SQLiteRepository(tmp_path / "app.db"), result,
                                source_video_path=tmp_path / "video.mp4", source=bundle["source"])
    assert check_consistency(result, stored) == []


@pytest.mark.parametrize("change", ["pixels", "full_pixels", "report", "candidates", "index"])
def test_changed_evidence_or_artifact_is_rejected(tmp_path, change):
    _, _, load, _ = fixture(tmp_path)
    if change in {"pixels", "full_pixels"}:
        path = tmp_path / ("roi-30.png" if change == "pixels" else "full-30.png")
        image = cv2.imread(str(path))
        image[-1, -1] = (0, 0, 0)
        cv2.imwrite(str(path), image)
    else:
        path = tmp_path / f"{change}.json"
        path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError):
        load()


@pytest.mark.parametrize("change", ["view", "life", "support", "coordinate", "missing_pixel",
                                   "confidence", "native_view"])
def test_incomplete_position_never_supplies_a_partial_event(tmp_path, change):
    bundle, promoter, _, _ = fixture(tmp_path)
    if change == "view":
        bundle["seconds"][32]["camera_state"]["value"] = "SPECTATOR"
    elif change == "life":
        bundle["seconds"][32]["life_state"]["status"] = "INFERRED"
    elif change == "support":
        promoter.candidates["positions"][2]["support_detail"] = "temporally_supported:self_ring"
    elif change == "coordinate":
        promoter.candidates["positions"][2]["map_reference_px"] = [99, 99]
    elif change == "confidence":
        promoter.candidates["positions"][2]["confidence"] = True
    elif change == "native_view":
        bundle["native_frames"][next(iter(bundle["native_frames"]))]["camera"]["value"] = "REMOTE"
    else:
        promoter.pixels.pop(next(iter(promoter.pixels)))
    result = evaluate_timeline(bundle, match_id="DEV-map", source_video=SOURCE_VIDEO,
                               promoter=TimelinePromoter(), map_position_promoter=promoter)
    assert not any(e["type"] == "position_hold" for p in result.packages for e in p["events"])
    assert not any(f["fact_id"].startswith("tl-map-") for p in result.packages
                   for f in p["deterministic_facts"])


def _formal_holds(bundle, promoter):
    result = evaluate_timeline(bundle, match_id="DEV-map", source_video=SOURCE_VIDEO,
                               promoter=TimelinePromoter(), map_position_promoter=promoter)
    holds = [e for p in result.packages for e in p["events"] if e["type"] == "position_hold"]
    return holds, result.map_position["counts"]


def test_reviewed_marker_track_positions_reach_the_formal_path(tmp_path):
    bundle, promoter, _, _ = fixture(tmp_path, "self_marker_track")
    holds, counts = _formal_holds(bundle, promoter)
    assert len(holds) == 1 and counts["spatial_context_available"] == 5


@pytest.mark.parametrize("by_reader", [
    {"self_ring": (48, 48)},  # only the older reader was reviewed
    {"self_ring": (48, 48), "self_marker_track": (9, 9)},  # too few of its own cases
])
def test_a_review_of_the_ring_does_not_cover_the_marker_track(tmp_path, by_reader):
    bundle, promoter, _, _ = fixture(tmp_path, "self_marker_track", by_reader)
    holds, counts = _formal_holds(bundle, promoter)
    assert not holds
    assert counts["position_reader_not_reviewed:self_marker_track"] == 5


def test_marker_track_without_the_map_library_is_never_formal(tmp_path):
    bundle, promoter, _, _ = fixture(tmp_path, "self_marker_track")
    for point in promoter.points.values():
        point["methods_agreeing"] = ["self_marker_track"]
    holds, counts = _formal_holds(bundle, promoter)
    assert not holds and counts["position_not_reviewed_or_pixel_verified"] == 5


def test_no_promotion_and_changed_source_cannot_use_formal_map(tmp_path):
    bundle, promoter, _, _ = fixture(tmp_path)
    with pytest.raises(ValueError, match="確定Round"):
        evaluate_timeline(bundle, match_id="DEV-map", source_video=SOURCE_VIDEO,
                          map_position_promoter=promoter)
    other = deepcopy(bundle)
    other["source"]["source_sha256"] = "9" * 64
    with pytest.raises(ValueError, match="source differs"):
        evaluate_timeline(other, match_id="DEV-map", source_video=SOURCE_VIDEO,
                          promoter=TimelinePromoter(), map_position_promoter=promoter)


def test_cli_needs_the_explicit_option_and_all_inputs(tmp_path):
    kwargs = {"timeline_path": tmp_path / "absent.json", "output": tmp_path / "out",
              "match_id": "DEV-map"}
    with pytest.raises(ValueError, match="formal-map-positions"):
        run(**kwargs, formal_map_report_path=tmp_path / "report.json")
    with pytest.raises(ValueError, match="正式Mapには"):
        run(**kwargs, formal_map_positions=True)


def test_unicode_evidence_directory_is_supported(tmp_path):
    path = tmp_path / "位置の証拠"
    path.mkdir()
    bundle, promoter, _, _ = fixture(path)
    result = evaluate_timeline(bundle, match_id="DEV-unicode-map", source_video=SOURCE_VIDEO,
                               promoter=TimelinePromoter(), map_position_promoter=promoter)
    assert result.map_position["counts"]["position_hold"] == 1
