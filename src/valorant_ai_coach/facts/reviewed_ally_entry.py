"""Explicit, reviewed ally site entries inside the shared confirmed Round."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .ally_entry_review import QUALITY_TARGET, ReviewedAllyEntryQuality
from .reviewed_enemy import _native_claim, _own_active
from .second_feature_promotion import _event_order
from .timeline_promotion import FORMAL_QUALIFICATION, PromotionResult

VERSION = "reviewed_ally_entry_promotion_v1"


@dataclass(frozen=True)
class ReviewedAllyEntryPromoter:
    quality: ReviewedAllyEntryQuality
    timeline_sha256: str

    def augment(self, bundle: Mapping[str, Any], promotion: PromotionResult) -> dict[str, Any]:
        sha = (bundle.get("source") or {}).get("source_sha256")
        if not isinstance(sha, str):
            raise ValueError("Ally review source hash required")
        binding = self.quality.bindings.get(sha)
        if (binding is None or binding["timeline_sha256"] != self.timeline_sha256
                or self.quality.lower < QUALITY_TARGET):
            raise ValueError("Ally review does not belong to this timeline/source")
        seconds = {row["timestamp"]: row for row in bundle["seconds"]}
        native_frames = bundle.get("native_frames", {})
        rounds = {row.round_no: row for row in promotion.rounds if row.confirmed}
        counts: Counter[str] = Counter()
        pending: dict[int, dict[str, Any]] = {}
        for entry in sorted((e for e in self.quality.entries if e.source_sha256 == sha),
                            key=lambda e: (e.after["sec"], e.candidate_id)):
            round_ = rounds.get(entry.round_no)
            ends = (entry.before, entry.after)
            if (round_ is None or round_.start is None or round_.end is None
                    or not all(round_.start.time_sec <= end["sec"] < round_.end.time_sec
                               for end in ends)
                    or not all(_own_active(seconds.get(end["sec"]))
                               and _own_active(seconds.get(end["sec"] + 1))
                               and end["sample_sha256"]
                               in seconds.get(end["sec"], {}).get("sample_refs", [])
                               for end in ends)):
                counts["not_confirmed_observed_own_active"] += 1
                continue
            if not all(_native_claim(native_frames.get(end["sample_sha256"], {})
                                     .get("camera", {}), "SELF")
                       and _native_claim(native_frames.get(end["sample_sha256"], {})
                                         .get("life", {}), "ALIVE")
                       for end in ends):
                counts["native_claim_unverified"] += 1
                continue
            if (entry.round_no in pending
                    or any(e["type"] == "ally_entry_start" for e in round_.events)):
                # One phase anchor per Round is enough for TEAM-02/ADV-05; later
                # entries add no new rule context and are not asserted.
                counts["round_already_has_ally_entry"] += 1
                continue
            sec = entry.after["sec"]
            eid = f"tl-ally-entry-{sha[:12]}-R{entry.round_no}-{sec}"
            pending[entry.round_no] = {
                "event_id": eid, "type": "ally_entry_start", "time_sec": float(sec),
                "actor": "ally",
                "confidence": min(self.quality.lower, promotion.policy.boundary_confidence),
                "attributes": {
                    "qualification": FORMAL_QUALIFICATION, "producer": VERSION,
                    "site": entry.site, "from_zone_id": entry.from_zone_id,
                    # The crossing instant is not interpolated.
                    "crossing_interval_sec": [entry.before["sec"], sec],
                    "tactical_intent": "UNKNOWN", "ally_identity_asserted": False,
                    "ally_count_asserted": False, "continuous_path_inferred": False,
                    "evidence_refs": [f"sample:{entry.before['sample_sha256']}",
                                      f"sample:{entry.after['sample_sha256']}",
                                      f"ally-review:{self.quality.receipt_sha256}"],
                    "development_candidate_id": entry.candidate_id,
                    "source_sha256": sha, "timeline_sha256": self.timeline_sha256,
                    "minimap_roi_pixel_sha256": [entry.before["roi_pixel_sha256"],
                                                 entry.after["roi_pixel_sha256"]],
                    "ally_bundle_sha256": binding["bundle_sha256"],
                    "reference_sha256": binding["reference_sha256"],
                    "zone_hash": binding["zone_hash"],
                    "reader_parameters_sha256": self.quality.parameters_sha256,
                    "quality_review_sha256": self.quality.receipt_sha256,
                    "quality_label_source": self.quality.label_source,
                    "independently_qualified": 0,
                },
            }
        for number, event in pending.items():
            rounds[number].events.append(event)
            rounds[number].events.sort(key=_event_order)
            counts["ally_entry_start"] += 1
        return {"version": VERSION, "qualification": FORMAL_QUALIFICATION,
                "quality_review_sha256": self.quality.receipt_sha256,
                "quality_wilson95_lower": self.quality.lower,
                "quality_metrics": self.quality.metrics, "independently_qualified": 0,
                "counts": dict(counts)}
