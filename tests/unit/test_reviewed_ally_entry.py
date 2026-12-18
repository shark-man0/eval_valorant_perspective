"""Reviewed ally entries must pass raw quality and the shared timeline before use."""
from __future__ import annotations

import hashlib
import io
import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from tests.unit.test_timeline_formal_promotion import SOURCE_VIDEO, two_rounds
from valorant_ai_coach.ally_entry.minimap_markers import MarkerParameters
from valorant_ai_coach.application.timeline_evaluation import (
    check_consistency,
    evaluate_timeline,
    persist_evaluation,
    run,
    scorability,
)
from valorant_ai_coach.facts import FactBuilder
from valorant_ai_coach.facts import ally_entry_review as review
from valorant_ai_coach.facts.reviewed_ally_entry import ReviewedAllyEntryPromoter
from valorant_ai_coach.facts.timeline_promotion import TimelinePromoter
from valorant_ai_coach.storage import SQLiteRepository

SHA, TIMELINE = "a" * 64, "b" * 64
CANDIDATES = 20  # 40 crossing frames: one correct marker each -> Wilson lower > 0.90


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def ally(x=100, y=150, portrait="jett"):
    return {"x": x, "y": y, "portrait": portrait}


def label(markers=None, boxes=None, unknown=False):
    return {"ally_markers": [ally()] if markers is None else markers,
            "unknown_boxes": boxes or [], "frame_unknown": unknown, "label_source": "ai_visual"}


@pytest.mark.parametrize("predictions,annotation,expected", [
    ([(100, 150), (100, 150)], label(), (1, 1, 0, 0)),
    ([(107, 150)], label(), (1, 0, 0, 0)),
    ([(108, 150)], label(), (0, 1, 1, 0)),
    ([(100, 150)], label(unknown=True), (0, 0, 1, 1)),
    ([(100, 150)], label(boxes=[[90, 140, 110, 160]]), (0, 0, 1, 1)),
    ([], label(), (0, 0, 1, 0)),
])
def test_agreement_keeps_unknown_and_one_to_one_matching(predictions, annotation, expected):
    result = review.marker_agreement(predictions, annotation)
    assert (result.correct, result.incorrect, result.missed, result.unknown) == expected


def test_agreement_requires_a_portrait_key():
    with pytest.raises(ValueError, match="portrait"):
        review.marker_agreement([(100, 150)], label(markers=[{"x": 100, "y": 150}]))


def sample_key(i, role):
    return hashlib.sha256(f"{i}-{role}".encode("utf-8")).hexdigest()  # noqa: UP012


def fixture(tmp_path, monkeypatch, *, wrong=0, other_portrait=False, unknown_end=False,
            drop_candidate=False, overlay=True):
    """Twenty entry candidates; candidate 0 crosses at 30 -> 31 s inside confirmed Round 1."""
    bundle = two_rounds()
    observations, candidates, cohort, annotations, native = [], [], [], {}, {}
    for i in range(CANDIDATES):
        round_no, before = (1, 30) if i == 0 else (100 + i, 1000 + i * 10)
        ids = []
        for offset, role, zone in ((0, "entry_before", "OUTSIDE_SITE"),
                                   (1, "entry_after", "INSIDE_SITE")):
            index = len(cohort)
            roi = np.full(review.ROI_SHAPE, index % 200, np.uint8)
            ok, encoded = cv2.imencode(".png", roi)
            assert ok
            (tmp_path / f"crop-{index:03d}.png").write_bytes(encoded.tobytes())
            roi_sha = hashlib.sha256(roi.tobytes()).hexdigest()
            key = sample_key(i, role)
            oid = f"obs-{i}-{role}"
            ids.append(oid)
            observations.append({
                "observation_id": oid, "sample_sha256": key, "time_sec": float(before + offset),
                "round_no": round_no, "minimap_roi_pixel_sha256": roi_sha,
                "roi_center_px": [100.0, 150.0],
                "zone_id": "site_A" if zone == "INSIDE_SITE" else "a_main",
                "zone_status": zone,
            })
            cohort.append({"index": index, "recording_id": "synthetic", "sample_sha256": key,
                           "roi_pixel_sha256": roi_sha,
                           "entry_roles": [{"candidate_id": f"entry-{i:04d}", "role": role}]})
            portrait = "sova" if (other_portrait and i == 0 and offset == 1) else "jett"
            markers = [] if index < wrong else [ally(portrait=portrait)]
            annotations[str(index)] = label(markers=markers,
                                            unknown=(unknown_end and i == 0 and offset == 0))
            if i == 0:
                def claim(value):
                    return {"value": value, "hypotheses": [value],
                            "reason": "current_observation",
                            "origin": "observation_projection", "evidence_ids": ["obs"]}
                native[key] = {"camera": claim("SELF"), "life": claim("ALIVE")}
                bundle["seconds"][before + offset]["sample_refs"] = [key]
        candidates.append({"candidate_id": f"entry-{i:04d}", "proposed_type": "ally_entry_start",
                           "round_no": round_no, "before_observation_id": ids[0],
                           "after_observation_id": ids[1], "from_zone_id": "a_main",
                           "to_zone_id": "site_A", "site": "site_A"})
    bundle["native_frames"] = native
    if drop_candidate:
        cohort = cohort[:-2]
        annotations = {k: v for k, v in annotations.items() if int(k) < len(cohort)}
    params = MarkerParameters()
    static = np.zeros(review.ROI_SHAPE[:2], np.float32)
    buffer = io.BytesIO()
    np.save(buffer, static, allow_pickle=False)
    overlay_path = tmp_path / "overlay.npy"
    overlay_path.write_bytes(buffer.getvalue())
    overlay_ref = {"path": str(overlay_path),
                   "sha256": hashlib.sha256(buffer.getvalue()).hexdigest()}
    ally_bundle = write(tmp_path / "bundle.json", {
        "schema": "ally_entry_observation_v1", "qualified": False, "formal_outputs": 0,
        "source_sha256": SHA, "timeline_sha256": TIMELINE, "reference_sha256": "c" * 64,
        "zone_hash": "d" * 64, "model_sha256": "e" * 64,
        "observations": observations, "entry_candidates": candidates,
        "development_run": {"recording_id": "synthetic",
                            "detector": f"minimap_markers {params.sha256()}",
                            "static_teal_overlay": {
                                "sha256": hashlib.sha256(static.tobytes()).hexdigest()
                                if overlay else None}}})

    def fake_read(roi, *, parameters, static_teal):
        assert parameters == params
        assert (static_teal is not None) == overlay
        return [SimpleNamespace(roi_center_px=(100.0, 150.0), accepted=True),
                SimpleNamespace(roi_center_px=(300.0, 300.0), accepted=False)]
    monkeypatch.setattr(review, "read_markers", fake_read)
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
    manifest = {"schema": "reviewed_ally_entry_v1", "label_source": "ai_visual",
                "status": "provisional", "independently_qualified": 0,
                "development_recordings": {"synthetic": SHA}, "frozen_protocol": frozen,
                "scoring_protocol": scoring, "cohort": cohort_ref, "labels": labels,
                "label_pin": pin, "crops_directory": ".", "bindings": [{
                    "recording_id": "synthetic", "source_sha256": SHA, "bundle": ally_bundle,
                    "overlay": overlay_ref if overlay else None}]}
    path = tmp_path / "manifest.json"
    write(path, manifest)
    catalog = SimpleNamespace(guard=lambda *args: None, state=SimpleNamespace(recordings={
        "synthetic": SimpleNamespace(split="DEVELOPMENT", source_sha256=SHA)}))
    return bundle, path, catalog


def evaluate(bundle, quality, timeline=TIMELINE):
    return evaluate_timeline(bundle, match_id="DEV-ally", source_video=SOURCE_VIDEO,
                             promoter=TimelinePromoter(),
                             ally_entry_promoter=ReviewedAllyEntryPromoter(quality, timeline))


def test_recomputed_review_reaches_fact_selector_and_storage(tmp_path, monkeypatch):
    bundle, path, catalog = fixture(tmp_path, monkeypatch)
    quality = review.ReviewedAllyEntryQuality.load(path, catalog)
    assert quality.metrics == {"correct": 40, "incorrect": 0, "missed": 0, "unknown": 0,
                               "frames": 40, "candidates": 20, "confirmed_entries": 20}
    assert quality.lower > .90
    baseline = evaluate_timeline(bundle, match_id="DEV-base", source_video=SOURCE_VIDEO,
                                 promoter=TimelinePromoter())
    assert baseline.ally_entries is None
    assert scorability(baseline)["per_rule"].get("TEAM-02", {}).get("ready_for_api", 0) == 0
    result = evaluate(bundle, quality)
    assert result.ally_entries["counts"]["ally_entry_start"] == 1
    package = result.packages[0]
    entries = [e for e in package["events"] if e["type"] == "ally_entry_start"]
    assert len(entries) == 1
    event = entries[0]
    assert event["event_id"].startswith("tl-") and event["time_sec"] == 31.0
    assert event["attributes"]["crossing_interval_sec"] == [30, 31]
    assert event["attributes"]["tactical_intent"] == "UNKNOWN"
    assert event["attributes"]["ally_identity_asserted"] is False
    assert event["attributes"]["independently_qualified"] == 0
    enriched = FactBuilder().enrich(package)
    assert any(f["key"] == "ally_entry_active" and f["value"] is True
               for f in enriched["deterministic_facts"])
    per_rule = scorability(result)["per_rule"]
    assert per_rule["TEAM-02"]["ready_for_api"] == 1
    assert per_rule["ADV-05"]["ready_for_api"] == 1
    stored = persist_evaluation(SQLiteRepository(tmp_path / "app.db"), result,
                                source_video_path=tmp_path / "video.mp4", source=bundle["source"])
    assert check_consistency(result, stored) == []


def test_bundle_without_overlay_is_reproduced_without_one(tmp_path, monkeypatch):
    _, path, catalog = fixture(tmp_path, monkeypatch, overlay=False)
    assert review.ReviewedAllyEntryQuality.load(path, catalog).metrics["correct"] == 40


@pytest.mark.parametrize("change", ["pixels", "labels", "bundle", "overlay", "reader",
                                    "protected", "unreproduced"])
def test_changed_review_or_protected_source_fails_closed(tmp_path, monkeypatch, change):
    _, path, catalog = fixture(tmp_path, monkeypatch)
    if change in {"labels", "bundle"}:
        target = tmp_path / f"{change}.json"
        target.write_bytes(target.read_bytes() + b" ")
    elif change == "pixels":
        (tmp_path / "crop-000.png").write_bytes(b"invalid")
    elif change == "overlay":
        (tmp_path / "overlay.npy").write_bytes(b"changed")
    elif change == "reader":
        monkeypatch.setattr(review, "reader_fingerprints", lambda: {"changed": "0" * 64})
    elif change == "unreproduced":
        monkeypatch.setattr(review, "read_markers", lambda roi, **kwargs: [])
    else:
        catalog.state.recordings["synthetic"].split = "QUALIFICATION"
    with pytest.raises(ValueError):
        review.ReviewedAllyEntryQuality.load(path, catalog)


def test_every_candidate_must_stay_in_the_cohort(tmp_path, monkeypatch):
    _, path, catalog = fixture(tmp_path, monkeypatch, drop_candidate=True)
    with pytest.raises(ValueError, match="stay in the review cohort"):
        review.ReviewedAllyEntryQuality.load(path, catalog)


def test_raw_false_markers_cannot_be_filtered_to_pass_quality(tmp_path, monkeypatch):
    _, path, catalog = fixture(tmp_path, monkeypatch, wrong=3)
    with pytest.raises(ValueError, match="Raw ally review fails"):
        review.ReviewedAllyEntryQuality.load(path, catalog)


@pytest.mark.parametrize("kind", ["other_portrait", "unknown_end"])
def test_entry_needs_the_same_labelled_ally_at_both_ends(tmp_path, monkeypatch, kind):
    bundle, path, catalog = fixture(tmp_path, monkeypatch, **{kind: True})
    quality = review.ReviewedAllyEntryQuality.load(path, catalog)
    assert quality.metrics["confirmed_entries"] == 19
    assert "entry-0000" not in {e.candidate_id for e in quality.entries}
    result = evaluate(bundle, quality)
    assert result.ally_entries["counts"].get("ally_entry_start", 0) == 0


@pytest.mark.parametrize("change", ["inferred", "dead", "remote", "native", "sample",
                                    "boundary"])
def test_reviewed_entry_still_requires_observed_own_confirmed_round(tmp_path, monkeypatch,
                                                                    change):
    bundle, path, catalog = fixture(tmp_path, monkeypatch)
    quality = review.ReviewedAllyEntryQuality.load(path, catalog)
    first = next(e for e in quality.entries if e.candidate_id == "entry-0000")
    if change == "inferred":
        bundle["seconds"][32]["camera_state"]["status"] = "INFERRED"
    elif change == "dead":
        bundle["seconds"][30]["life_state"]["value"] = "DEAD"
    elif change == "remote":
        bundle["seconds"][31]["camera_state"]["value"] = "REMOTE"
    elif change == "native":
        bundle["native_frames"][first.after["sample_sha256"]]["camera"]["reason"] = "inferred"
    elif change == "sample":
        bundle["seconds"][31]["sample_refs"] = []
    else:
        moved = replace(first, before={**first.before, "sec": 10})
        quality = replace(quality, entries=(moved,))
    result = evaluate(bundle, quality)
    assert result.ally_entries["counts"].get("ally_entry_start", 0) == 0
    assert not any(e["type"] == "ally_entry_start"
                   for p in result.packages for e in p["events"])


def test_another_timeline_cannot_inherit_the_review(tmp_path, monkeypatch):
    bundle, path, catalog = fixture(tmp_path, monkeypatch)
    quality = review.ReviewedAllyEntryQuality.load(path, catalog)
    with pytest.raises(ValueError, match="timeline/source"):
        evaluate(bundle, quality, timeline="9" * 64)


def test_ally_cli_requires_flag_and_complete_inputs_before_reading(tmp_path):
    args = {"timeline_path": tmp_path / "absent.json", "output": tmp_path / "out",
            "match_id": "DEV-optin"}
    with pytest.raises(ValueError, match="formal-ally-entry"):
        run(**args, formal_ally_review_path=tmp_path / "review.json")
    with pytest.raises(ValueError, match="正式味方進入には"):
        run(**args, formal_ally_entry=True)


def test_opt_in_cli_uses_original_timeline_digest_and_persists(tmp_path, monkeypatch):
    from valorant_ai_coach.recordings.catalog import RecordingCatalog

    bundle, path, catalog = fixture(tmp_path, monkeypatch)
    quality = review.ReviewedAllyEntryQuality.load(path, catalog)
    timeline = tmp_path / "timeline.json"
    timeline_ref = write(timeline, bundle)
    bindings = deepcopy(quality.bindings)
    bindings[SHA]["timeline_sha256"] = timeline_ref["sha256"]
    quality = replace(quality, bindings=bindings)
    monkeypatch.setattr(RecordingCatalog, "__init__", lambda *args: None)
    monkeypatch.setattr(review.ReviewedAllyEntryQuality, "load", lambda *args: quality)
    report = run(timeline_path=timeline, output=tmp_path / "evaluated", match_id="DEV-cli",
                 database=tmp_path / "cli.db", formal_ally_entry=True,
                 formal_ally_review_path=path, formal_ally_catalog_path=tmp_path / "catalog")
    assert report["ally_entry_promotion"]["counts"]["ally_entry_start"] == 1
    assert (tmp_path / "evaluated/match_evaluation_PRIVATE.json").exists()


def test_prepare_and_pin_feed_the_real_reader_review(tmp_path, monkeypatch):
    """End to end on synthetic crops: real marker reader, prepared cohort, pinned labels."""
    from scripts.ally_entry import prepare_entry_review as prep
    from tests.unit.test_ally_entry_markers import _ally
    from valorant_ai_coach.ally_entry.minimap_markers import accepted_markers, read_markers

    decode = tmp_path / "decode"
    (decode / "crops").mkdir(parents=True)
    observations, candidates, truth = [], [], {}
    params = MarkerParameters()
    for i in range(CANDIDATES):
        ids = []
        for offset, role, zone in ((0, "b", "OUTSIDE_SITE"), (1, "a", "INSIDE_SITE")):
            roi = np.full(review.ROI_SHAPE, 128, np.uint8)
            centre = (100 + i * 5 + offset * 3, 150 + offset * 4)
            _ally(roi, centre, seed=i)
            key = sample_key(i, role)
            ok, encoded = cv2.imencode(".png", roi)
            assert ok
            (decode / "crops" / f"{key}.png").write_bytes(encoded.tobytes())
            found = accepted_markers(read_markers(roi, parameters=params,
                                                  static_teal=None))
            assert len(found) == 1
            truth[key] = found[0].roi_center_px
            oid = f"obs-{i}-{role}"
            ids.append(oid)
            observations.append({
                "observation_id": oid, "sample_sha256": key, "time_sec": float(500 + i * 9
                                                                                + offset),
                "round_no": 100 + i,
                "minimap_roi_pixel_sha256": hashlib.sha256(roi.tobytes()).hexdigest(),
                "roi_center_px": list(found[0].roi_center_px),
                "zone_id": "site_B" if offset else "b_main", "zone_status": zone})
        candidates.append({"candidate_id": f"entry-{i:04d}", "proposed_type": "ally_entry_start",
                           "round_no": 100 + i, "before_observation_id": ids[0],
                           "after_observation_id": ids[1], "from_zone_id": "b_main",
                           "to_zone_id": "site_B", "site": "site_B"})
    bundle_path = tmp_path / "bundle.json"
    write(bundle_path, {
        "schema": "ally_entry_observation_v1", "qualified": False, "formal_outputs": 0,
        "source_sha256": SHA, "timeline_sha256": TIMELINE, "reference_sha256": "c" * 64,
        "zone_hash": "d" * 64, "model_sha256": "e" * 64, "observations": observations,
        "entry_candidates": candidates,
        "development_run": {"recording_id": "synthetic",
                            "detector": f"minimap_markers {params.sha256()}",
                            "static_teal_overlay": {"sha256": None}}})
    out = tmp_path / "review"
    assert prep.main(["prepare", "--source",
                      f"synthetic={bundle_path},{decode},{tmp_path / 'none.npy'}",
                      "--output", str(out)]) == 0
    assert len(list(out.glob("sheet-*.png"))) == 2 * CANDIDATES
    template = json.loads((out / "labels_template.json").read_bytes())
    cohort = json.loads((out / "cohort.json").read_bytes())
    for row in cohort:  # the blind labeller marks the drawn ally, not the reader output
        x, y = truth[row["sample_sha256"]]
        template["annotations"][str(row["index"])]["ally_markers"] = [
            ally(x + 1, y - 1, portrait=row["entry_roles"][0]["candidate_id"])]
    labels = tmp_path / "filled.json"
    write(labels, template)
    assert prep.main(["pin", "--output", str(out), "--labels", str(labels)]) == 0
    catalog = SimpleNamespace(guard=lambda *args: None, state=SimpleNamespace(recordings={
        "synthetic": SimpleNamespace(split="DEVELOPMENT", source_sha256=SHA)}))
    quality = review.ReviewedAllyEntryQuality.load(out / "manifest.json", catalog)
    assert quality.metrics["correct"] == 2 * CANDIDATES
    assert quality.metrics["confirmed_entries"] == CANDIDATES
