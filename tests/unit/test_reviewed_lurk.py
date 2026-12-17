"""Lurk context needs a fully reviewed ally frame and the recorder's formal Map position."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from tests.unit.test_timeline_formal_promotion import SOURCE_VIDEO, two_rounds
from valorant_ai_coach.ally_entry.minimap_markers import MarkerParameters
from valorant_ai_coach.application.timeline_evaluation import evaluate_timeline, run, scorability
from valorant_ai_coach.facts import FactBuilder
from valorant_ai_coach.facts import ally_entry_review as review
from valorant_ai_coach.facts import reviewed_lurk as lurk
from valorant_ai_coach.facts.timeline_promotion import TimelinePromoter

SHA, TIMELINE = "a" * 64, "b" * 64
FRAMES = 20  # two allies each: 40 correct markers -> Wilson lower > 0.90
ALLY_CENTRES = ((100.0, 150.0), (200.0, 250.0))


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def claim(value):
    return {"value": value, "hypotheses": [value], "reason": "current_observation",
            "origin": "observation_projection", "evidence_ids": ["obs"]}


def key_for(i):
    return hashlib.sha256(f"lurk-{i}".encode("utf-8")).hexdigest()  # noqa: UP012


FAR = ((600.0, 600.0), (700.0, 650.0))  # reference px; own position is (100, 100), 2 px/m


def fixture(tmp_path, monkeypatch, *, ally_points=FAR, miss=False, box=False, wrong=0):
    """Frame 0 is at 30 s in confirmed Round 1; the others are in unconfirmed Rounds."""
    bundle = two_rounds()
    observations, cohort, annotations = [], [], {}
    for i in range(FRAMES):
        sec, round_no = (30, 1) if i == 0 else (1000 + i, 100 + i)
        roi = np.full(review.ROI_SHAPE, i, np.uint8)
        ok, encoded = cv2.imencode(".png", roi)
        assert ok
        (tmp_path / f"crop-{i:03d}.png").write_bytes(encoded.tobytes())
        roi_sha = hashlib.sha256(roi.tobytes()).hexdigest()
        key = key_for(i)
        for n, (centre, point) in enumerate(zip(ALLY_CENTRES, ally_points, strict=True)):
            observations.append({
                "observation_id": f"obs-{i}-{n}", "sample_sha256": key, "time_sec": float(sec),
                "round_no": round_no, "minimap_roi_pixel_sha256": roi_sha,
                "roi_center_px": list(centre),
                "map_reference_px": None if point is None else list(point),
                "registration_method": "UNKNOWN" if point is None else "per_frame_verified",
                "zone_id": None, "zone_status": "UNKNOWN"})
        cohort.append({"index": i, "recording_id": "synthetic", "sample_sha256": key,
                       "roi_pixel_sha256": roi_sha})
        markers = [{"x": x, "y": y, "portrait": f"p{n}"}
                   for n, (x, y) in enumerate(ALLY_CENTRES)]
        if i < wrong:
            markers = []
        if i == 0 and miss:
            markers.append({"x": 400, "y": 400, "portrait": "p9"})
        annotations[str(i)] = {"ally_markers": markers,
                               "unknown_boxes": [[300, 300, 320, 320]] if i == 0 and box else [],
                               "frame_unknown": False, "label_source": "ai_visual"}
    key0 = key_for(0)
    bundle["native_frames"] = {key0: {"camera": claim("SELF"), "life": claim("ALIVE")}}
    bundle["seconds"][30]["sample_refs"] = [key0]
    params = MarkerParameters()
    ally_bundle = write(tmp_path / "bundle.json", {
        "schema": "ally_entry_observation_v1", "qualified": False, "formal_outputs": 0,
        "source_sha256": SHA, "timeline_sha256": TIMELINE, "reference_sha256": "c" * 64,
        "zone_hash": "d" * 64, "model_sha256": "e" * 64, "observations": observations,
        "entry_candidates": [],
        "development_run": {"recording_id": "synthetic",
                            "detector": f"minimap_markers {params.sha256()}",
                            "static_teal_overlay": {"sha256": None}}})
    monkeypatch.setattr(review, "read_markers", lambda roi, **kwargs: [
        SimpleNamespace(roi_center_px=c, accepted=True) for c in ALLY_CENTRES])
    monkeypatch.setattr(review, "reader_fingerprints", lambda: {"test": "f" * 64})
    frozen = write(tmp_path / "frozen.json", {"marker_parameters_sha256": params.sha256(),
                                              "reader_pins": review.reader_fingerprints()})
    scoring = write(tmp_path / "scoring.json", {"distance_px": 7,
                    "precision_target_wilson95_lower": .90,
                    "frozen_model_protocol_sha256": frozen["sha256"]})
    cohort_ref = write(tmp_path / "cohort.json", cohort)
    labels = write(tmp_path / "labels.json", {"annotations": annotations,
                   "cohort_sha256": cohort_ref["sha256"], "label_source": "ai_visual",
                   "scoring_protocol_sha256": scoring["sha256"], "status": "provisional",
                   "model_outputs_inspected": False})
    pin = write(tmp_path / "pin.json", {"model_protocol_sha256": frozen["sha256"],
                "labels_sha256": labels["sha256"], "cohort_sha256": cohort_ref["sha256"],
                "scoring_protocol_sha256": scoring["sha256"],
                "model_outputs_inspected_before_pin": False})
    path = tmp_path / "manifest.json"
    write(path, {"schema": "reviewed_lurk_context_v1", "label_source": "ai_visual",
                 "status": "provisional", "independently_qualified": 0,
                 "development_recordings": {"synthetic": SHA}, "frozen_protocol": frozen,
                 "scoring_protocol": scoring, "cohort": cohort_ref, "labels": labels,
                 "label_pin": pin, "crops_directory": ".", "bindings": [{
                     "recording_id": "synthetic", "source_sha256": SHA,
                     "bundle": ally_bundle, "overlay": None}]})
    catalog = SimpleNamespace(guard=lambda *args: None, state=SimpleNamespace(recordings={
        "synthetic": SimpleNamespace(split="DEVELOPMENT", source_sha256=SHA)}))
    return bundle, path, catalog


class MapStub:
    """Formal Map output for Round 1: one position_hold whose parent is the reviewed frame."""

    source_sha256 = SHA

    def __init__(self, zone="a_main", sample=None, reference="c" * 64):
        self.zone, self.sample = zone, sample or key_for(0)
        self.quality = SimpleNamespace(bindings={SHA: {"reference_sha256": reference,
                                                       "reference_px_per_m": 2.0}})

    def promote(self, bundle, promotion):
        event = {"event_id": "tl-map-position_hold-R1-30-32", "type": "position_hold",
                 "time_sec": 30.0, "actor": "player", "confidence": .95,
                 "attributes": {"qualification": "promoted_from_shared_timeline",
                                "observations": [{"sec": 30, "sample_sha256": self.sample,
                                                  "map_reference_px": [100.0, 100.0]}]}}
        facts = [{"fact_id": "tl-map-F-R1-30-spatial_context_available",
                  "key": "spatial_context_available", "value": True, "confidence": .95,
                  "source": "visual", "time_sec": 30.0,
                  "provenance_event_ids": [event["event_id"]]},
                 {"fact_id": "tl-map-F-R1-30-zone_id", "key": "zone_id", "value": self.zone,
                  "confidence": .95, "source": "visual", "time_sec": 30.0,
                  "provenance_event_ids": [event["event_id"]]}]
        return {1: {"events": [event], "facts": facts}}, {"counts": {"position_hold": 1}}


def evaluate(bundle, quality, map_stub=None, timeline=TIMELINE):
    return evaluate_timeline(bundle, match_id="DEV-lurk", source_video=SOURCE_VIDEO,
                             promoter=TimelinePromoter(),
                             map_position_promoter=map_stub or MapStub(),
                             lurk_context_promoter=lurk.ReviewedLurkPromoter(quality, timeline))


def test_far_allies_reach_fact_selector(tmp_path, monkeypatch):
    bundle, path, catalog = fixture(tmp_path, monkeypatch)
    quality = lurk.ReviewedLurkQuality.load(path, catalog)
    assert quality.metrics["correct"] == 40 and quality.metrics["fully_resolved_frames"] == 20
    baseline = evaluate_timeline(bundle, match_id="DEV-base", source_video=SOURCE_VIDEO,
                                 promoter=TimelinePromoter(), map_position_promoter=MapStub())
    assert scorability(baseline)["per_rule"]["ADV-04"].get("ready_for_api", 0) == 0
    result = evaluate(bundle, quality)
    assert result.lurk_context["counts"]["lurk_context_observed"] == 1
    enriched = FactBuilder().enrich(result.packages[0])
    fact = next(f for f in enriched["deterministic_facts"]
                if f["key"] == "lurk_context_observed")
    assert fact["value"] is True
    assert scorability(result)["per_rule"]["ADV-04"]["ready_for_api"] == 1


@pytest.mark.parametrize("points,reason", [
    (((600.0, 600.0), (130.0, 100.0)), "ally_within_distance"),  # 15 m away
    (((600.0, 600.0), None), "ally_position_unverified"),
])
def test_every_visible_ally_must_be_verified_and_far(tmp_path, monkeypatch, points, reason):
    bundle, path, catalog = fixture(tmp_path, monkeypatch, ally_points=points)
    quality = lurk.ReviewedLurkQuality.load(path, catalog)
    result = evaluate(bundle, quality)
    counts = result.lurk_context["counts"]
    assert counts[reason] == 1 and "lurk_context_observed" not in counts


def test_exactly_the_fixed_distance_counts(tmp_path, monkeypatch):
    points = ((600.0, 600.0), (100.0 + 2 * lurk.MIN_NEAREST_ALLY_M, 100.0))
    bundle, path, catalog = fixture(tmp_path, monkeypatch, ally_points=points)
    result = evaluate(bundle, lurk.ReviewedLurkQuality.load(path, catalog))
    assert result.lurk_context["counts"]["lurk_context_observed"] == 1


def test_another_reference_map_is_refused(tmp_path, monkeypatch):
    bundle, path, catalog = fixture(tmp_path, monkeypatch)
    quality = lurk.ReviewedLurkQuality.load(path, catalog)
    with pytest.raises(ValueError, match="reference map"):
        evaluate(bundle, quality, MapStub(reference="9" * 64))


@pytest.mark.parametrize("kind", ["miss", "box"])
def test_absence_is_trusted_only_on_fully_labelled_frames(tmp_path, monkeypatch, kind):
    bundle, path, catalog = fixture(tmp_path, monkeypatch, **{kind: True})
    quality = lurk.ReviewedLurkQuality.load(path, catalog)
    assert key_for(0) not in {f.sample_sha256 for f in quality.frames}
    result = evaluate(bundle, quality)
    assert result.lurk_context["counts"].get("lurk_context_observed", 0) == 0


def test_raw_false_markers_cannot_be_filtered_to_pass_quality(tmp_path, monkeypatch):
    _, path, catalog = fixture(tmp_path, monkeypatch, wrong=3)
    with pytest.raises(ValueError, match="Raw ally review fails"):
        lurk.ReviewedLurkQuality.load(path, catalog)


@pytest.mark.parametrize("change", ["no_position", "dead", "native", "sample", "timeline"])
def test_lurk_requires_formal_own_position_and_observed_own_view(tmp_path, monkeypatch, change):
    bundle, path, catalog = fixture(tmp_path, monkeypatch)
    quality = lurk.ReviewedLurkQuality.load(path, catalog)
    stub = MapStub()
    if change == "no_position":
        stub = MapStub(sample="9" * 64)
    elif change == "dead":
        bundle["seconds"][31]["life_state"]["value"] = "DEAD"
    elif change == "native":
        bundle["native_frames"][key_for(0)]["life"]["reason"] = "inferred"
    elif change == "sample":
        bundle["seconds"][30]["sample_refs"] = []
    else:
        with pytest.raises(ValueError, match="timeline/source"):
            evaluate(bundle, quality, timeline="9" * 64)
        return
    result = evaluate(bundle, quality, stub)
    assert result.lurk_context["counts"].get("lurk_context_observed", 0) == 0


def test_lurk_needs_the_formal_map_option(tmp_path, monkeypatch):
    bundle, path, catalog = fixture(tmp_path, monkeypatch)
    quality = lurk.ReviewedLurkQuality.load(path, catalog)
    with pytest.raises(ValueError, match="正式Map"):
        evaluate_timeline(bundle, match_id="DEV-x", source_video=SOURCE_VIDEO,
                          promoter=TimelinePromoter(),
                          lurk_context_promoter=lurk.ReviewedLurkPromoter(quality, TIMELINE))
    args = {"timeline_path": tmp_path / "absent.json", "output": tmp_path / "out",
            "match_id": "DEV-optin"}
    with pytest.raises(ValueError, match="formal-lurk-context"):
        run(**args, formal_lurk_review_path=path)
    with pytest.raises(ValueError, match="formal-map-positions"):
        run(**args, formal_lurk_context=True, formal_lurk_review_path=path,
            formal_lurk_catalog_path=tmp_path)


def test_own_positions_lists_formal_positions():
    items, _ = MapStub().promote({}, None)
    assert lurk.own_positions(items) == {key_for(0): {
        "round_no": 1, "sec": 30, "map_reference_px": [100.0, 100.0], "confidence": .95,
        "event_ids": ["tl-map-position_hold-R1-30-32"]}}


def test_one_fact_per_round(tmp_path, monkeypatch):
    bundle, path, catalog = fixture(tmp_path, monkeypatch)
    quality = lurk.ReviewedLurkQuality.load(path, catalog)
    first = next(f for f in quality.frames if f.sample_sha256 == key_for(0))
    quality = replace(quality, frames=(first, first))
    result = evaluate(bundle, quality)
    counts = result.lurk_context["counts"]
    assert counts["lurk_context_observed"] == 1
    assert counts["round_already_has_lurk_context"] == 1


def test_own_positions_from_evaluated_packages(tmp_path, monkeypatch):
    bundle, _, _ = fixture(tmp_path, monkeypatch)
    result = evaluate_timeline(bundle, match_id="DEV-regions", source_video=SOURCE_VIDEO,
                               promoter=TimelinePromoter(), map_position_promoter=MapStub())
    own = lurk.own_positions_from_packages(result.packages)[key_for(0)]
    assert own["map_reference_px"] == [100.0, 100.0]


def test_prepare_lurk_and_pin_feed_the_real_reader_review(tmp_path):
    """End to end: real reader on synthetic crops, apart and together frames, pinned labels."""
    from scripts.ally_entry import prepare_entry_review as prep
    from tests.unit.test_ally_entry_markers import _ally
    from valorant_ai_coach.ally_entry.minimap_markers import accepted_markers, read_markers

    decode = tmp_path / "decode"
    (decode / "crops").mkdir(parents=True)
    params = MarkerParameters()
    observations, regions, truth = [], {}, {}
    for i in range(FRAMES + 1):
        roi = np.full(review.ROI_SHAPE, 128, np.uint8)
        centres = [(100 + i * 4, 150), (250, 120 + i * 5)]
        for n, centre in enumerate(centres):
            _ally(roi, centre, seed=i + 100 * n)
        key = key_for(i)
        ok, encoded = cv2.imencode(".png", roi)
        assert ok
        (decode / "crops" / f"{key}.png").write_bytes(encoded.tobytes())
        found = accepted_markers(read_markers(roi, parameters=params, static_teal=None))
        assert len(found) == 2
        truth[key] = [c.roi_center_px for c in found]
        together = i == FRAMES  # the last frame has an ally next to the recorder
        for n, c in enumerate(found):
            observations.append({
                "observation_id": f"o-{i}-{n}", "sample_sha256": key,
                "time_sec": float(500 + i),
                "round_no": 100 + i,
                "minimap_roi_pixel_sha256": hashlib.sha256(roi.tobytes()).hexdigest(),
                "roi_center_px": list(c.roi_center_px),
                "map_reference_px": [110.0, 100.0] if together else [600.0 + n, 600.0],
                "registration_method": "per_frame_verified",
                "zone_id": None, "zone_status": "UNKNOWN"})
        regions[key] = {"round_no": 100 + i, "sec": 500 + i,
                        "map_reference_px": [100.0, 100.0]}
    bundle_path = tmp_path / "bundle.json"
    write(bundle_path, {
        "schema": "ally_entry_observation_v1", "qualified": False, "formal_outputs": 0,
        "source_sha256": SHA, "timeline_sha256": TIMELINE, "reference_sha256": "c" * 64,
        "zone_hash": "d" * 64, "model_sha256": "e" * 64, "observations": observations,
        "entry_candidates": [],
        "development_run": {"recording_id": "synthetic",
                            "detector": f"minimap_markers {params.sha256()}",
                            "static_teal_overlay": {"sha256": None}}})
    regions_path = tmp_path / "regions.json"
    write(regions_path, regions)
    out = tmp_path / "review"
    assert prep.main(["prepare-lurk", "--source",
                      f"synthetic={bundle_path},{decode},{tmp_path / 'none.npy'},{regions_path},2",
                      "--output", str(out)]) == 0
    cohort = json.loads((out / "cohort.json").read_bytes())
    assert len(cohort) == FRAMES + 1  # one apart frame per Round plus one together frame
    template = json.loads((out / "labels_template.json").read_bytes())
    for row in cohort:
        template["annotations"][str(row["index"])]["ally_markers"] = [
            {"x": x, "y": y, "portrait": f"p{n}"}
            for n, (x, y) in enumerate(truth[row["sample_sha256"]])]
    labels = tmp_path / "filled.json"
    write(labels, template)
    assert prep.main(["pin", "--output", str(out), "--labels", str(labels)]) == 0
    catalog = SimpleNamespace(guard=lambda *args: None, state=SimpleNamespace(recordings={
        "synthetic": SimpleNamespace(split="DEVELOPMENT", source_sha256=SHA)}))
    quality = lurk.ReviewedLurkQuality.load(out / "manifest.json", catalog)
    assert quality.metrics["correct"] == 2 * (FRAMES + 1)
    assert quality.metrics["fully_resolved_frames"] == FRAMES + 1
