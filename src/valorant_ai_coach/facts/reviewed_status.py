"""Optional reviewed negative HUD evidence inside the shared confirmed Round."""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .reviewed_enemy import _native_claim, _own_active
from .second_feature_promotion import _event_order
from .status_review import QUALITY_TARGET, ReviewedStatusQuality
from .timeline_promotion import FORMAL_QUALIFICATION, PromotionResult

VERSION = "reviewed_negative_status_promotion_v1"


@dataclass(frozen=True)
class ReviewedStatusPromoter:
    quality: ReviewedStatusQuality
    timeline_sha256: str

    def augment(self, bundle: Mapping[str, Any], promotion: PromotionResult) -> dict[str, Any]:
        sha = (bundle.get("source") or {}).get("source_sha256")
        binding = self.quality.bindings.get(sha) if isinstance(sha, str) else None
        if (binding is None or binding["timeline_sha256"] != self.timeline_sha256
                or self.quality.lower < QUALITY_TARGET):
            raise ValueError("Status review does not belong to this timeline/source")
        seconds = {row["timestamp"]: row for row in bundle["seconds"]}
        rounds = {row.round_no: row for row in promotion.rounds if row.confirmed}
        counts: Counter[str] = Counter()
        added = set()
        for point in self.quality.points:
            if point.source_sha256 != sha:
                continue
            sec, key = point.sec, point.sample["sample_sha256"]
            round_ = rounds.get(point.round_no)
            if (point.timeline_sha256 != self.timeline_sha256
                    or point.index_sha256 != binding["index_sha256"]
                    or round_ is None or round_.start is None or round_.end is None
                    or not round_.start.time_sec <= sec < round_.end.time_sec
                    or not _own_active(seconds.get(sec))
                    or not _own_active(seconds.get(sec + 1))
                    or key not in seconds.get(sec, {}).get("sample_refs", [])):
                counts["not_confirmed_observed_own_active"] += 1
                continue
            native = bundle.get("native_frames", {}).get(key, {})
            if (native.get("sample") != point.sample
                    or native.get("camera") != point.native_claims.get("camera")
                    or native.get("life") != point.native_claims.get("life")
                    or not _native_claim(native.get("camera") or {}, "SELF")
                    or not _native_claim(native.get("life") or {}, "ALIVE")):
                counts["native_claim_or_binding_unverified"] += 1
                continue
            if (point.round_no in added
                    or any(e["type"] == "status_effect" for e in round_.events)):
                counts["round_already_has_status_observation"] += 1
                continue
            round_.events.append({
                "event_id": f"tl-status-effect-{str(sha)[:12]}-R{point.round_no}-{sec}",
                "type": "status_effect", "time_sec": float(sec), "actor": "player",
                "confidence": min(self.quality.lower, promotion.policy.boundary_confidence),
                "attributes": {
                    "qualification": FORMAL_QUALIFICATION, "producer": VERSION,
                    "effect_type": "observed_negative_hud_label", "affected_side": "player",
                    "source_side": "unknown", "duration_sec": None,
                    "literal_subtype": None, "effect_absence_inferred": False,
                    # Reviewed text only (null = unreadable); never a reader guess.
                    "reviewed_words_ja": list(point.literal_words),
                    "reviewed_boxes_1080p": [list(box) for box in point.boxes],
                    "evidence_refs": [f"sample:{key}",
                                      f"status-review:{self.quality.receipt_sha256}"],
                    "source_sha256": sha, "timeline_sha256": self.timeline_sha256,
                    "native_sample": point.sample,
                    "native_pixel_sha256": point.sample["native_pixel_sha256"],
                    "native_index_sha256": point.index_sha256,
                    "reader_model_sha256": self.quality.model_sha256,
                    "status_word_scope": self.quality.word_scope,
                    "quality_review_sha256": self.quality.receipt_sha256,
                    "quality_label_source": self.quality.label_source,
                    "independently_qualified": 0,
                },
            })
            round_.events.sort(key=_event_order)
            added.add(point.round_no)
            counts["status_effect"] += 1
        return {"version": VERSION, "qualification": FORMAL_QUALIFICATION,
                "status_word_scope": self.quality.word_scope,
                "quality_review_sha256": self.quality.receipt_sha256,
                "quality_wilson95_lower": self.quality.lower,
                "quality_fully_read_wilson95_lower": self.quality.fully_read_lower,
                "quality_metrics": self.quality.metrics,
                "independently_qualified": 0, "counts": dict(counts)}
