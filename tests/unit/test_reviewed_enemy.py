"""Reviewed points must pass raw quality and the shared timeline before use."""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import asdict, replace
from types import SimpleNamespace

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
from valorant_ai_coach.facts import FactBuilder
from valorant_ai_coach.facts import enemy_review as review
from valorant_ai_coach.facts.reviewed_enemy import ReviewedEnemyPromoter
from valorant_ai_coach.facts.timeline_promotion import TimelinePromoter
from valorant_ai_coach.storage import SQLiteRepository
from valorant_ai_coach.temporal.evidence import freeze_native_sample


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def candidate(x=100, y=150):
    return {"center_roi_px": [x, y]}


def label(centres=None, boxes=None, unknown=False):
    return {"enemy_centres": [[100, 150]] if centres is None else centres,
            "unknown_boxes": boxes or [], "frame_unknown": unknown, "label_source": "ai_visual"}


@pytest.mark.parametrize("predictions,annotation,expected", [
    ([candidate(), candidate()], label(), (1, 1, 0, 0)),
    ([candidate(108)], label(), (1, 0, 0, 0)),
    ([candidate(109)], label(), (0, 1, 1, 0)),
    ([candidate()], label(unknown=True), (0, 0, 1, 1)),
    ([candidate()], label(boxes=[[90, 140, 110, 160]]), (0, 0, 1, 1)),
    ([], label(), (0, 0, 1, 0)),
])
def test_agreement_keeps_unknown_and_one_to_one_matching(predictions, annotation, expected):
    result = review.portrait_agreement({"candidates": predictions}, annotation)
    assert tuple(asdict(result).values()) == expected


def fixture(tmp_path, monkeypatch, incorrect=0, unresolved=False):
    """Forty fixed model positives in distinct Rounds plus a missed control."""
    bundle = two_rounds()
    sha, timeline = "a" * 64, "b" * 64
    native, cohort, rounds, annotations = {}, [], [], {}
    for i in range(41):
        sec = 30 + i * 100
        image = np.full((1080, 1920, 3), i, np.uint8)
        ok, encoded = cv2.imencode(".png", image)
        assert ok
        path = tmp_path / f"native-{i:03d}.png"
        path.write_bytes(encoded.tobytes())
        sample = freeze_native_sample({
            "source_id": "synthetic", "source_sha256": sha,
            "acquisition_id": "epoch", "native_epoch": "epoch",
            "native_pts_tick": sec, "native_time_base": "1",
            "acquired_frame_sha256": hashlib.sha256(encoded.tobytes()).hexdigest(),
            "native_pixel_sha256": hashlib.sha256(image.tobytes()).hexdigest(),
            "frame_size_px": [1920, 1080],
        })
        def claim(value):
            return {"value": value, "hypotheses": [value], "reason": "current_observation",
                    "origin": "observation_projection", "evidence_ids": ["obs"]}
        native[sample["sample_sha256"]] = {
            "sample": sample, "camera": claim("SELF"), "life": claim("ALIVE")}
        cohort.append({"index": i, "recording_id": "synthetic", "sample": sample,
                       "round_no": i + 1, "sec": sec,
                       "selection_output_PRIVATE": {"candidates": [candidate()] if i < 40 else []}})
        rounds.append({"round_no": i + 1, "start": {"time_sec": sec - 10},
                       "end": {"time_sec": sec + 30}})
        annotations[str(i)] = label(centres=[] if i < incorrect else [[100, 150]],
                                    unknown=(unresolved and i == 0))
    bundle["native_frames"] = native
    bundle["seconds"][30]["sample_refs"] = [cohort[0]["sample"]["sample_sha256"]]
    atlas = tmp_path / "atlas.png"
    ok, encoded = cv2.imencode(".png", np.full((100, 100, 3), 100, np.uint8))
    assert ok
    atlas.write_bytes(encoded.tobytes())
    reference = {"path": str(atlas), "sha256": hashlib.sha256(atlas.read_bytes()).hexdigest()}
    index = write(tmp_path / "index.json", {"source": {"source_sha256": sha},
                  "input_sha256": timeline, "native_frames": native})
    report = write(tmp_path / "report.json", {"timeline_sha256": timeline,
                   "canonical_pass": {"source_sha256": sha,
                                      "atlas_sha256": reference["sha256"],
                                      "registration_modes": []}})
    round_ref = write(tmp_path / "rounds.json", {"formal_promotion": {"rounds": rounds}})
    class Reader:
        fingerprint = "c" * 64
        def __init__(self, assets, params):
            assert params == review.STRICT_PARAMETERS
        def inspect(self, image, modes):
            return {"candidates": [candidate()] if int(image[0, 0, 0]) < 40 else []}
    monkeypatch.setattr(review, "EnemyPortraitReader", Reader)
    monkeypatch.setattr(review, "reader_fingerprints", lambda: {"test": "d" * 64})
    frozen = write(tmp_path / "frozen.json", {"parameters": asdict(review.STRICT_PARAMETERS),
                   "model_sha256": "c" * 64, "assets_digest": "e" * 64,
                   "reader_pins": review.reader_fingerprints()})
    scoring = write(tmp_path / "scoring.json", {"distance_px": 8,
                    "precision_target_wilson95_lower": .90,
                    "positive_frame_target_wilson95_lower": .90,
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
    manifest = {"schema": "reviewed_enemy_presence_v1", "label_source": "ai_visual",
                "status": "provisional", "independently_qualified": 0,
                "development_recordings": {"synthetic": sha}, "frozen_protocol": frozen,
                "scoring_protocol": scoring, "cohort": cohort_ref, "labels": labels,
                "label_pin": pin, "frames_directory": ".", "bindings": [{
                    "recording_id": "synthetic", "source_sha256": sha, "index": index,
                    "report": report, "rounds": round_ref, "atlas": reference}]}
    path = tmp_path / "manifest.json"
    write(path, manifest)
    catalog = SimpleNamespace(guard=lambda *args: None, state=SimpleNamespace(recordings={
        "synthetic": SimpleNamespace(split="DEVELOPMENT", source_sha256=sha)}))
    assets = SimpleNamespace(content_digest="e" * 64)
    return bundle, path, catalog, assets


def test_recomputed_review_reaches_fact_selector_and_storage(tmp_path, monkeypatch):
    bundle, path, catalog, assets = fixture(tmp_path, monkeypatch)
    quality = review.ReviewedEnemyQuality.load(path, catalog, assets)
    assert quality.metrics == {"correct": 40, "incorrect": 0, "missed": 1, "unknown": 0,
                               "frames": 41, "positive_frames": 40,
                               "resolved_positive_frames": 40, "all_correct_frames": 40}
    assert quality.lower > .90
    baseline = evaluate_timeline(bundle, match_id="DEV-base", source_video=SOURCE_VIDEO,
                                 promoter=TimelinePromoter())
    assert baseline.enemy_observations is None
    result = evaluate_timeline(bundle, match_id="DEV-enemy", source_video=SOURCE_VIDEO,
                               promoter=TimelinePromoter(),
                               enemy_observation_promoter=ReviewedEnemyPromoter(quality, "b" * 64))
    assert result.enemy_observations["counts"]["enemy_spotted"] == 1
    package = result.packages[0]
    spotted = [e for e in package["events"] if e["type"] == "enemy_spotted"]
    assert len(spotted) == 1
    assert spotted[0]["attributes"]["count"] == 1
    assert spotted[0]["attributes"]["agent_identity_asserted"] is False
    assert spotted[0]["attributes"]["independently_qualified"] == 0
    enriched = FactBuilder().enrich(package)
    assert any(f["key"] == "enemy_spotted_count" and f["value"] == 1
               for f in enriched["deterministic_facts"])
    assert scorability(result)["per_rule"]["DEC-04"]["ready_for_api"] == 1
    stored = persist_evaluation(SQLiteRepository(tmp_path / "app.db"), result,
                                source_video_path=tmp_path / "video.mp4", source=bundle["source"])
    assert check_consistency(result, stored) == []


@pytest.mark.parametrize("change", ["pixels", "labels", "index", "model", "protected"])
def test_changed_review_or_protected_source_fails_closed(tmp_path, monkeypatch, change):
    _, path, catalog, assets = fixture(tmp_path, monkeypatch)
    if change in {"labels", "index"}:
        target = tmp_path / f"{change}.json"
        target.write_bytes(target.read_bytes() + b" ")
    elif change == "pixels":
        (tmp_path / "native-000.png").write_bytes(b"invalid")
    elif change == "model":
        monkeypatch.setattr(review, "reader_fingerprints", lambda: {"changed": "f" * 64})
    else:
        catalog.state.recordings["synthetic"].split = "QUALIFICATION"
    with pytest.raises(ValueError):
        review.ReviewedEnemyQuality.load(path, catalog, assets)


def test_raw_false_positives_cannot_be_filtered_to_pass_quality(tmp_path, monkeypatch):
    _, path, catalog, assets = fixture(tmp_path, monkeypatch, incorrect=5)
    with pytest.raises(ValueError, match="Raw enemy review fails"):
        review.ReviewedEnemyQuality.load(path, catalog, assets)


def test_unknown_positive_is_kept_in_metrics_and_never_promoted(tmp_path, monkeypatch):
    bundle, path, catalog, assets = fixture(tmp_path, monkeypatch, unresolved=True)
    quality = review.ReviewedEnemyQuality.load(path, catalog, assets)
    assert quality.metrics["unknown"] == 1 and len(quality.points) == 39
    result = evaluate_timeline(bundle, match_id="DEV-unknown", source_video=SOURCE_VIDEO,
                               promoter=TimelinePromoter(),
                               enemy_observation_promoter=ReviewedEnemyPromoter(quality, "b" * 64))
    assert result.enemy_observations["counts"].get("enemy_spotted", 0) == 0


@pytest.mark.parametrize("change", [
    "inferred", "dead", "remote", "native", "ambiguous_native", "sample", "boundary",
])
def test_reviewed_point_still_requires_observed_own_confirmed_round(tmp_path, monkeypatch, change):
    bundle, path, catalog, assets = fixture(tmp_path, monkeypatch)
    quality = review.ReviewedEnemyQuality.load(path, catalog, assets)
    if change == "inferred":
        bundle["seconds"][31]["camera_state"]["status"] = "INFERRED"
    elif change == "dead":
        bundle["seconds"][30]["life_state"]["value"] = "DEAD"
    elif change == "remote":
        bundle["seconds"][30]["camera_state"]["value"] = "REMOTE"
    elif change == "ambiguous_native":
        key = quality.points[0].sample["sample_sha256"]
        bundle["native_frames"][key]["camera"]["hypotheses"] = ["REMOTE", "SELF", "UNKNOWN"]
        claims = deepcopy(bundle["native_frames"][key])
        quality = replace(quality, points=(replace(quality.points[0], native_claims=claims),))
    elif change == "sample":
        bundle["seconds"][30]["sample_refs"] = []
    elif change == "native":
        key = quality.points[0].sample["sample_sha256"]
        bundle["native_frames"][key]["camera"]["reason"] = "inferred"
    else:
        quality = replace(quality, points=(replace(quality.points[0], sec=60),))
    result = evaluate_timeline(bundle, match_id="DEV-reject", source_video=SOURCE_VIDEO,
                               promoter=TimelinePromoter(),
                               enemy_observation_promoter=ReviewedEnemyPromoter(quality, "b" * 64))
    assert result.enemy_observations["counts"].get("enemy_spotted", 0) == 0
    assert not any(e["type"] in {"enemy_spotted", "enemy_lost"}
                   for p in result.packages for e in p["events"])


def test_enemy_cli_requires_flag_and_complete_inputs_before_reading(tmp_path):
    args = {"timeline_path": tmp_path / "absent.json", "output": tmp_path / "out",
            "match_id": "DEV-optin"}
    with pytest.raises(ValueError, match="formal-enemy-presence"):
        run(**args, formal_enemy_review_path=tmp_path / "review.json")
    with pytest.raises(ValueError, match="正式敵観測には"):
        run(**args, formal_enemy_presence=True)


def test_opt_in_cli_uses_original_timeline_digest_and_persists(tmp_path, monkeypatch):
    from valorant_ai_coach.knowledge.assets import ReferenceAssets
    from valorant_ai_coach.recordings.catalog import RecordingCatalog

    bundle, path, catalog, assets = fixture(tmp_path, monkeypatch)
    quality = review.ReviewedEnemyQuality.load(path, catalog, assets)
    timeline = tmp_path / "timeline.json"
    timeline_ref = write(timeline, bundle)
    bindings = deepcopy(quality.bindings)
    bindings["a" * 64]["timeline_sha256"] = timeline_ref["sha256"]
    quality = replace(quality, bindings=bindings)
    monkeypatch.setattr(RecordingCatalog, "__init__", lambda *args: None)
    monkeypatch.setattr(ReferenceAssets, "load", lambda *args: assets)
    monkeypatch.setattr(review.ReviewedEnemyQuality, "load", lambda *args: quality)
    report = run(timeline_path=timeline, output=tmp_path / "evaluated", match_id="DEV-cli",
                 database=tmp_path / "cli.db", formal_enemy_presence=True,
                 formal_enemy_review_path=path, formal_enemy_catalog_path=tmp_path / "catalog",
                 formal_enemy_assets_path=tmp_path / "assets")
    assert report["enemy_observation_promotion"]["counts"]["enemy_spotted"] == 1
    assert (tmp_path / "evaluated/match_evaluation_PRIVATE.json").exists()


def test_another_timeline_cannot_inherit_the_review(tmp_path, monkeypatch):
    bundle, path, catalog, assets = fixture(tmp_path, monkeypatch)
    quality = review.ReviewedEnemyQuality.load(path, catalog, assets)
    with pytest.raises(ValueError, match="timeline/source"):
        evaluate_timeline(bundle, match_id="DEV-wrong", source_video=SOURCE_VIDEO,
                          promoter=TimelinePromoter(), enemy_observation_promoter=
                          ReviewedEnemyPromoter(quality, "f" * 64))
