"""Recompute a frozen development review of ally site-entry candidates.

The development ally reader (``valorant_ai_coach.ally_entry``) proposes
``ally_entry_start`` candidates from teal minimap markers. This module checks a
pinned review of those candidates before any of them may reach the formal path:

* the reviewed sources are current DEVELOPMENT recordings in the catalog;
* the reader parameters and implementation are the ones fixed before labelling;
* every entry candidate of every bound bundle stays in the cohort (both crossing
  ends), so a wrong candidate cannot be dropped before quality is computed;
* each cohort crop reproduces the bundle's minimap pixel hash, and the frozen
  reader, re-run on those pixels, reproduces every scored marker;
* ally centres were labelled without seeing the reader output (blind pin);
* marker precision over the whole cohort has a Wilson 95% lower bound of at
  least 0.90.

Passing the review never qualifies unseen recordings, frames or candidates. Only
an entry whose two crossing markers both match a labelled ally, with the same
labelled portrait at both ends, is returned for promotion. Identity is the
reviewer's portrait key for that pair only, never an Agent or player identity.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
from collections import Counter
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any

import numpy as np

from valorant_ai_coach.ally_entry.minimap_markers import (
    MarkerParameters,
    accepted_markers,
    read_markers,
)
from valorant_ai_coach.ally_entry.models import SCHEMA_NAME
from valorant_ai_coach.recordings.catalog import RecordingCatalog
from valorant_ai_coach.temporal.evidence import is_sha
from valorant_ai_coach.temporal.map_coordinate_review import wilson_lower

from .map_review import read_pixels

SCHEMA = "reviewed_ally_entry_v1"
MATCH_DISTANCE_PX = 7  # same tolerance as the reader's development quality checks
QUALITY_TARGET = .90
ROI_SHAPE = (427, 455, 3)  # canonical minimap crop, map_canonical_pass.ROI_1080P
_READER_MODULES = (
    "ally_entry.minimap_markers", "ally_entry.pixel_detector", "ally_entry.tracking",
    "ally_entry.crossing", "ally_entry.static_fixtures", "ally_entry.models",
)
_ROLES = ("entry_before", "entry_after")


def reader_fingerprints() -> dict[str, str]:
    result = {}
    for name in _READER_MODULES:
        filename = import_module(f"valorant_ai_coach.{name}").__file__
        if filename is None:
            raise ValueError("Ally reader implementation is unavailable")
        result[name] = hashlib.sha256(Path(filename).read_bytes()).hexdigest()
    return result


def _bytes(base: Path, reference: dict[str, str]) -> bytes:
    if not isinstance(reference, dict) or not is_sha(reference.get("sha256")):
        raise ValueError("Pinned ally review input required")
    data = (base / reference["path"]).resolve().read_bytes()
    if hashlib.sha256(data).hexdigest() != reference["sha256"]:
        raise ValueError("Ally review input changed")
    return data


def _json(base: Path, reference: dict[str, str]) -> Any:
    return json.loads(_bytes(base, reference))


def _number(value: Any, limit: int) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value < limit:
        raise ValueError("Finite coordinates inside the minimap crop are required")
    return float(value)


@dataclass(frozen=True)
class MarkerAgreement:
    correct: int
    incorrect: int
    missed: int
    unknown: int
    # prediction index -> labelled portrait key (only for correct matches)
    matched: dict[int, str]


def marker_agreement(predictions: list[tuple[float, float]],
                     label: dict[str, Any]) -> MarkerAgreement:
    """Nearest unused labelled ally within the tolerance; ambiguous regions stay unresolved."""
    if type(label.get("frame_unknown")) is not bool:
        raise ValueError("Explicit frame uncertainty required")
    allies = []
    for row in label["ally_markers"]:
        key = row.get("portrait")
        if not isinstance(key, str) or not key:
            raise ValueError("Every labelled ally needs a portrait key (UNKNOWN allowed)")
        allies.append(((_number(row["x"], ROI_SHAPE[1]), _number(row["y"], ROI_SHAPE[0])), key))
    if len({centre for centre, _ in allies}) != len(allies):
        raise ValueError("Distinct labelled allies required")
    boxes = []
    for x0, y0, x1, y1 in label["unknown_boxes"]:
        bounds = (_number(x0, ROI_SHAPE[1]), _number(y0, ROI_SHAPE[0]),
                  _number(x1, ROI_SHAPE[1]), _number(y1, ROI_SHAPE[0]))
        if bounds[2] < bounds[0] or bounds[3] < bounds[1]:
            raise ValueError("Ordered uncertainty regions required")
        boxes.append(bounds)
    used: set[int] = set()
    matched: dict[int, str] = {}
    correct = incorrect = unknown = 0
    for index, (x, y) in enumerate(predictions):
        if label["frame_unknown"] or any(x0 <= x <= x1 and y0 <= y <= y1
                                          for x0, y0, x1, y1 in boxes):
            unknown += 1
            continue
        nearest = sorted((math.dist((x, y), centre), i)
                         for i, (centre, _) in enumerate(allies) if i not in used)
        if nearest and nearest[0][0] <= MATCH_DISTANCE_PX:
            correct += 1
            used.add(nearest[0][1])
            matched[index] = allies[nearest[0][1]][1]
        else:
            incorrect += 1
    return MarkerAgreement(correct, incorrect, len(allies) - len(used), unknown, matched)


@dataclass(frozen=True)
class ReviewedAllyEntry:
    source_sha256: str
    candidate_id: str
    round_no: int
    site: str
    from_zone_id: str | None
    before: dict[str, Any]  # {"sec", "sample_sha256", "observation_id", "roi_pixel_sha256"}
    after: dict[str, Any]


@dataclass(frozen=True)
class ScoredFrame:
    case: dict[str, Any]
    source_sha256: str
    scored: list[dict[str, Any]]  # every bundle observation on this frame, in bundle order
    agreement: MarkerAgreement
    label: dict[str, Any]


@dataclass(frozen=True)
class MarkerReview:
    """A recomputed blind review of reader markers on pinned canonical crops."""

    receipt_sha256: str
    label_source: str
    parameters_sha256: str
    bindings: dict[str, dict[str, Any]]
    bundles: dict[str, dict[str, Any]]
    frames: tuple[ScoredFrame, ...]
    metrics: dict[str, int]

    @property
    def lower(self) -> float:
        return wilson_lower(self.metrics["correct"],
                            self.metrics["correct"] + self.metrics["incorrect"]) or 0.


def load_marker_review(path: Path, catalog: RecordingCatalog, schema: str) -> MarkerReview:
    """Check the pins, re-run the frozen reader on every cohort crop and score the labels."""
    raw = path.read_bytes()
    manifest = json.loads(raw)
    if (manifest.get("schema") != schema
            or manifest.get("label_source") not in {"ai_visual", "human"}
            or manifest.get("status") != "provisional"
            or manifest.get("independently_qualified") != 0):
        raise ValueError("Explicit provisional ally marker development review required")
    declared = manifest["development_recordings"]
    catalog.guard(list(declared), "development_analysis")
    for rid, sha in declared.items():
        rec = catalog.state.recordings[rid]
        if rec.split != "DEVELOPMENT" or rec.source_sha256 != sha:
            raise ValueError("Ally review source must remain current DEVELOPMENT")
    base = path.parent
    frozen = _json(base, manifest["frozen_protocol"])
    scoring = _json(base, manifest["scoring_protocol"])
    cohort = _json(base, manifest["cohort"])
    labels = _json(base, manifest["labels"])
    pin = _json(base, manifest["label_pin"])
    parameters = MarkerParameters()
    if (frozen.get("marker_parameters_sha256") != parameters.sha256()
            or frozen.get("reader_pins") != reader_fingerprints()):
        raise ValueError("Ally reader or its parameters changed after the review")
    if (scoring.get("distance_px") != MATCH_DISTANCE_PX
            or scoring.get("precision_target_wilson95_lower") != QUALITY_TARGET
            or scoring.get("frozen_model_protocol_sha256")
            != manifest["frozen_protocol"]["sha256"]
            or pin.get("model_protocol_sha256") != manifest["frozen_protocol"]["sha256"]
            or pin.get("labels_sha256") != manifest["labels"]["sha256"]
            or pin.get("cohort_sha256") != manifest["cohort"]["sha256"]
            or pin.get("scoring_protocol_sha256") != manifest["scoring_protocol"]["sha256"]
            or pin.get("model_outputs_inspected_before_pin") is not False
            or labels.get("cohort_sha256") != manifest["cohort"]["sha256"]
            or labels.get("scoring_protocol_sha256")
            != manifest["scoring_protocol"]["sha256"]
            or labels.get("model_outputs_inspected") is not False
            or labels.get("label_source") != manifest["label_source"]
            or labels.get("status") != "provisional"):
        raise ValueError("Frozen ally review protocol or blind label pin differs")
    if (not cohort or set(labels["annotations"]) != set(map(str, range(len(cohort))))
            or [row["index"] for row in cohort] != list(range(len(cohort)))):
        raise ValueError("Every fixed ally review case must remain in the denominator")

    bindings: dict[str, dict[str, Any]] = {}
    bundles: dict[str, dict[str, Any]] = {}
    overlays: dict[str, np.ndarray | None] = {}
    for binding in manifest["bindings"]:
        rid, sha = binding["recording_id"], binding["source_sha256"]
        if declared.get(rid) != sha or sha in bindings:
            raise ValueError("Unique reviewed ally source bindings required")
        bundle = _json(base, binding["bundle"])
        run = bundle.get("development_run") or {}
        if (bundle.get("schema") != SCHEMA_NAME or bundle.get("qualified") is not False
                or bundle.get("formal_outputs") != 0
                or bundle.get("source_sha256") != sha
                or run.get("recording_id") != rid
                or run.get("detector") != f"minimap_markers {parameters.sha256()}"):
            raise ValueError("Ally bundle belongs to another source or reader")
        declared_overlay = (run.get("static_teal_overlay") or {}).get("sha256")
        overlay = None
        if declared_overlay is not None:
            data = _bytes(base, binding["overlay"])
            overlay = np.load(io.BytesIO(data), allow_pickle=False)
            if (overlay.dtype != np.float32 or overlay.shape != ROI_SHAPE[:2]
                    or hashlib.sha256(overlay.tobytes()).hexdigest() != declared_overlay):
                raise ValueError("Static teal overlay differs from the bundle's")
        elif binding.get("overlay") is not None:
            raise ValueError("Unexpected static teal overlay for this bundle")
        bindings[sha] = {"recording_id": rid, "timeline_sha256": bundle["timeline_sha256"],
                         "bundle_sha256": binding["bundle"]["sha256"],
                         "reference_sha256": bundle["reference_sha256"],
                         "zone_hash": bundle["zone_hash"],
                         "model_sha256": bundle.get("model_sha256")}
        bundles[sha] = bundle
        overlays[sha] = overlay
    if set(declared.values()) != set(bindings):
        raise ValueError("Unreviewed ally sources cannot inherit a review")

    by_sample: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for sha, bundle in bundles.items():
        grouped: dict[str, list[dict[str, Any]]] = {}
        for o in bundle["observations"]:
            grouped.setdefault(o["sample_sha256"], []).append(o)
        by_sample[sha] = grouped
    frames_root = (base / manifest["crops_directory"]).resolve()
    metrics: Counter[str] = Counter(correct=0, incorrect=0, missed=0, unknown=0, frames=0)
    seen_samples: set[tuple[str, str]] = set()
    reviewed_sources: set[str] = set()
    frames: list[ScoredFrame] = []
    for case in cohort:
        i, rid = case["index"], case["recording_id"]
        sha = declared.get(rid)
        key = case["sample_sha256"]
        if sha is None or sha not in bundles or (sha, key) in seen_samples:
            raise ValueError("Unique reviewed ally samples from bound sources required")
        seen_samples.add((sha, key))
        reviewed_sources.add(sha)
        scored = by_sample[sha].get(key, [])
        if not scored or any(o["minimap_roi_pixel_sha256"] != case["roi_pixel_sha256"]
                             for o in scored):
            raise ValueError("Ally review sample is not a scored bundle frame")
        image_path = (frames_root / f"crop-{i:03d}.png").resolve()
        if not image_path.is_relative_to(frames_root):
            raise ValueError("Ally review image escaped its evidence directory")
        roi = read_pixels(image_path)
        if (roi is None or roi.shape != ROI_SHAPE
                or hashlib.sha256(roi.tobytes()).hexdigest() != case["roi_pixel_sha256"]):
            raise ValueError("Original canonical minimap pixels required")
        reproduced = [c.roi_center_px for c in accepted_markers(read_markers(
            roi, parameters=parameters, static_teal=overlays[sha]))]
        predictions = [(float(o["roi_center_px"][0]), float(o["roi_center_px"][1]))
                       for o in scored]
        if any(not any(math.dist(p, r) < 1e-6 for r in reproduced) for p in predictions):
            raise ValueError("Frozen ally marker reading was not reproduced")
        label = labels["annotations"][str(i)]
        if label.get("label_source") != manifest["label_source"]:
            raise ValueError("Ally annotation origin changed")
        agreement = marker_agreement(predictions, label)
        metrics.update(correct=agreement.correct, incorrect=agreement.incorrect,
                       missed=agreement.missed, unknown=agreement.unknown, frames=1)
        frames.append(ScoredFrame(case, sha, scored, agreement, label))
    if reviewed_sources != set(bindings):
        raise ValueError("Unused ally sources cannot inherit calibration")
    return MarkerReview(hashlib.sha256(raw).hexdigest(), manifest["label_source"],
                        parameters.sha256(), bindings, bundles, tuple(frames), dict(metrics))


@dataclass(frozen=True)
class ReviewedAllyEntryQuality:
    receipt_sha256: str
    parameters_sha256: str
    label_source: str
    bindings: dict[str, dict[str, Any]]
    entries: tuple[ReviewedAllyEntry, ...]
    metrics: dict[str, int]

    @property
    def lower(self) -> float:
        return wilson_lower(self.metrics["correct"],
                            self.metrics["correct"] + self.metrics["incorrect"]) or 0.

    @classmethod
    def load(cls, path: Path, catalog: RecordingCatalog) -> ReviewedAllyEntryQuality:
        review = load_marker_review(path, catalog, SCHEMA)
        # Every candidate's two crossing ends must be in the cohort, exactly once.
        observations: dict[str, dict[str, dict[str, Any]]] = {}
        required: set[tuple[str, str, str]] = set()
        candidates: dict[tuple[str, str], dict[str, Any]] = {}
        for sha, bundle in review.bundles.items():
            observations[sha] = {o["observation_id"]: o for o in bundle["observations"]}
            for c in bundle["entry_candidates"]:
                if c.get("proposed_type") != "ally_entry_start":
                    raise ValueError("Only ally_entry_start candidates can be reviewed")
                candidates[(sha, c["candidate_id"])] = c
                required |= {(sha, c["candidate_id"], role) for role in _ROLES}
        metrics = Counter(review.metrics)
        metrics.update(candidates=len(candidates), confirmed_entries=0)
        seen: set[tuple[str, str, str]] = set()
        portrait: dict[tuple[str, str, str], str | None] = {}
        for frame in review.frames:
            for role_ref in frame.case.get("entry_roles", []):
                token = (frame.source_sha256, role_ref["candidate_id"], role_ref["role"])
                candidate = candidates.get(token[:2])
                if candidate is None or token[2] not in _ROLES or token in seen:
                    raise ValueError("Ally review role does not name a bundle candidate")
                seen.add(token)
                wanted = candidate["before_observation_id" if token[2] == "entry_before"
                                   else "after_observation_id"]
                position = next((n for n, o in enumerate(frame.scored)
                                 if o["observation_id"] == wanted), None)
                if position is None:
                    raise ValueError("Ally review role points at another frame")
                key_ = frame.agreement.matched.get(position)
                portrait[token] = None if key_ in (None, "UNKNOWN") else key_
        if seen != required:
            raise ValueError("Every ally entry candidate must stay in the review cohort")

        entries: list[ReviewedAllyEntry] = []
        for (sha, cid), candidate in sorted(candidates.items()):
            before_key = portrait[(sha, cid, "entry_before")]
            after_key = portrait[(sha, cid, "entry_after")]
            if before_key is None or before_key != after_key:
                continue
            obs = observations[sha]
            ends = []
            for field in ("before_observation_id", "after_observation_id"):
                o = obs[candidate[field]]
                sec = o["time_sec"]
                if type(sec) not in (int, float) or sec != int(sec):
                    raise ValueError("Ally entry ends must be integer canonical seconds")
                ends.append({"sec": int(sec), "sample_sha256": o["sample_sha256"],
                             "observation_id": o["observation_id"],
                             "roi_pixel_sha256": o["minimap_roi_pixel_sha256"],
                             "zone_id": o["zone_id"], "zone_status": o["zone_status"]})
            if (ends[0]["zone_status"] != "OUTSIDE_SITE" or ends[1]["zone_status"] != "INSIDE_SITE"
                    or ends[1]["zone_id"] != candidate["to_zone_id"]):
                raise ValueError("Ally entry candidate zones differ from its observations")
            entries.append(ReviewedAllyEntry(sha, cid, int(candidate["round_no"]),
                                             candidate["site"], candidate.get("from_zone_id"),
                                             ends[0], ends[1]))
        metrics["confirmed_entries"] = len(entries)
        quality = cls(review.receipt_sha256, review.parameters_sha256, review.label_source,
                      review.bindings, tuple(entries), dict(metrics))
        if quality.lower < QUALITY_TARGET:
            raise ValueError("Raw ally review fails the Wilson 95% lower target")
        return quality

