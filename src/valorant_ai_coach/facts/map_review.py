"""Integrity-bound development review for the explicitly enabled Map promoter.

The receipt is a development review, not independent qualification. Recompute
agreement from the frozen annotations and actual native pixels, rather than
trusting a claimed success count or a confidence scalar.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import cv2
import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.recordings.catalog import RecordingCatalog
from valorant_ai_coach.temporal.evidence import freeze_native_sample, is_sha
from valorant_ai_coach.temporal.map_coordinate_review import (
    CentreBounds,
    coordinate_agreement,
    wilson_lower,
)

LIBRARY_METHOD = "map_library_rim"
# Readers of the recorder's own marker that may stand beside the Map library: the closed
# gold ring, and the learned 5 Hz track that replaced it in ``build_trajectory.py``.
SELF_READERS = ("self_ring", "self_marker_track")
LOWER_TARGET = .90


def self_reader(methods: Collection[str] | None) -> str | None:
    """The self-marker reader that agrees with the Map library, or None without both."""
    if not methods or LIBRARY_METHOD not in methods:
        return None
    return next((reader for reader in SELF_READERS if reader in methods), None)


def checked_json(base: Path, item: dict[str, str]) -> Any:
    path = (base / item["path"]).resolve()
    data = path.read_bytes()
    if not is_sha(item.get("sha256")) or hashlib.sha256(data).hexdigest() != item["sha256"]:
        raise ValueError("Map review input changed")
    return json.loads(data)


def read_pixels(path: Path) -> NDArray[np.uint8] | None:
    """Keep non-ASCII evidence paths out of OpenCV's platform filename handling."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    return None if image is None else cast(NDArray[np.uint8], image)


@dataclass(frozen=True)
class ReviewedMapQuality:
    receipt_sha256: str
    correct: int
    total: int
    preselected: int
    bindings: dict[str, dict[str, Any]]
    label_source: str
    # Correct and total reviews per self-marker reader. One reader's review says nothing
    # about another's, so each must reach the target on its own cases.
    by_reader: Mapping[str, tuple[int, int]]

    @property
    def lower(self) -> float:
        value = wilson_lower(self.correct, self.total)
        return 0.0 if value is None else value

    def reader_lower(self, reader: str) -> float:
        value = wilson_lower(*self.by_reader.get(reader, (0, 0)))
        return 0.0 if value is None else value

    @classmethod
    def load(cls, path: Path, catalog: RecordingCatalog) -> ReviewedMapQuality:
        raw = path.read_bytes()
        manifest = json.loads(raw)
        if (manifest.get("schema") != "development_map_position_review_v1"
                or manifest.get("label_source") not in {"ai_visual", "human"}
                or manifest.get("status") != "provisional"
                or manifest.get("independently_qualified") != 0):
            raise ValueError("Explicit provisional Map development review required")
        declared = manifest["development_recordings"]
        catalog.guard(list(declared), "development_analysis")
        for rid, sha in declared.items():
            rec = catalog.state.recordings[rid]
            if rec.split != "DEVELOPMENT" or rec.source_sha256 != sha:
                raise ValueError("Review recordings must remain current DEVELOPMENT sources")
        base = path.parent
        cohort = checked_json(base, manifest["cohort"])
        annotations = checked_json(base, manifest["labels"])
        results = checked_json(base, manifest["results"])
        protocol = checked_json(base, manifest["protocol"])
        if (protocol.get("correct_distance_m") != 2.5
                or protocol.get("wilson95_lower_target") != .90
                or protocol.get("cohort_sha256") != manifest["cohort"]["sha256"]
                or annotations.get("label_source") != manifest["label_source"]
                or annotations.get("status") != "provisional"):
            raise ValueError("Map review policy or annotation origin differs")
        rounds: set[tuple[str, int]] = set()
        for case in cohort:
            rid, sample = case["recording_id"], freeze_native_sample(case["sample"])
            token = (rid, case["position"]["round_no"])
            if (declared.get(rid) != sample["source_sha256"] or token in rounds
                    or case["position"].get("support_detail") != "corroborated"):
                raise ValueError("Distinct-round corroborated DEVELOPMENT review required")
            rounds.add(token)
        bindings: dict[str, dict[str, Any]] = {}
        reviewed_positions: dict[str, dict[str, Any]] = {}
        reviewed_samples: dict[str, dict[str, Any]] = {}
        readers: dict[str, str | None] = {}
        for binding in manifest["bindings"]:
            rid, sha = binding["recording_id"], binding["source_sha256"]
            if declared.get(rid) != sha or sha in bindings:
                raise ValueError("Unique reviewed source bindings required")
            candidates = checked_json(base, binding["candidates"])
            report = checked_json(base, binding["report"])
            if (candidates["provenance"]["report_sha256"] != binding["report"]["sha256"]
                    or candidates["timeline_sha256"] != report["timeline_sha256"]
                    or report["canonical_pass"]["source_sha256"] != sha):
                raise ValueError("Reviewed Map artifact binding differs")
            bindings[sha] = {**binding, "reference_px_per_m": candidates["reference_px_per_m"],
                             "timeline_sha256": report["timeline_sha256"],
                             "reference_sha256": report["canonical_pass"]["atlas_sha256"]}
            for position in candidates["positions"]:
                for ref in position["evidence_refs"]:
                    reviewed_positions[ref.removeprefix("sample:")] = position
            for segment in report["segments"]:
                for point in segment:
                    key = point["sample"]["sample_sha256"]
                    reviewed_samples[key] = point["sample"]
                    readers[key] = self_reader(point.get("methods_agreeing"))
        labels = annotations["annotations"]
        if (len(results) != len(labels) or len(results) == 0
                or {str(r["index"]) for r in results} != set(labels)):
            raise ValueError("Every fixed annotation must remain in the review denominator")
        correct = 0
        by_reader: dict[str, tuple[int, int]] = {}
        reviewed_sources: set[str] = set()
        frames_root = (base / manifest["frames_directory"]).resolve()
        for result in results:
            i = result["index"]
            if type(i) is not int or not 0 <= i < len(cohort):
                raise ValueError("Valid review case index required")
            case = cohort[i]
            sample = freeze_native_sample(case["sample"])
            sha = sample["source_sha256"]
            if result["sample_sha256"] != sample["sample_sha256"] or sha not in bindings:
                raise ValueError("Review case is not a bound source observation")
            if (reviewed_positions.get(sample["sample_sha256"]) != case["position"]
                    or reviewed_samples.get(sample["sample_sha256"]) != sample):
                raise ValueError("Review labels describe another Map artifact")
            image = read_pixels(frames_root / f"frame-new-{i:03d}.png")
            if (image is None or list(image.shape[:2][::-1]) != sample["frame_size_px"]
                    or hashlib.sha256(image.tobytes()).hexdigest()
                    != sample["native_pixel_sha256"]):
                raise ValueError("Original native review pixels are required")
            annotation = labels[str(i)]
            if annotation.get("label_source") != manifest["label_source"]:
                raise ValueError("Annotation origin changed")
            centre = CentreBounds.from_rim(annotation, width=455, height=427)
            agreement = coordinate_agreement(
                centre, case["position"]["map_reference_px"], result["reference_to_roi"],
                reference_px_per_m=bindings[sha]["reference_px_per_m"],
            )
            right = agreement.verdict == "CORRECT"
            correct += right
            reader = readers[sample["sample_sha256"]]
            if reader is not None:
                hits, seen = by_reader.get(reader, (0, 0))
                by_reader[reader] = (hits + right, seen + 1)
            reviewed_sources.add(sha)
        if reviewed_sources != set(bindings):
            raise ValueError("Unreviewed sources cannot inherit a review")
        review = cls(hashlib.sha256(raw).hexdigest(), correct, len(results), len(cohort),
                     bindings, manifest["label_source"], by_reader)
        if review.lower < LOWER_TARGET:
            raise ValueError("Map development review does not meet the Wilson 95% lower target")
        return review
