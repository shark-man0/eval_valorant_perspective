"""Hash-bound, explicitly provisional TRAIN labels for ammo template fitting.

These are training annotations. They cannot qualify a reader or produce a Fact.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.temporal.evidence import is_sha

from .template_lineage import SourceLineage


class ReviewedAmmoLabels:
    def __init__(self, path: Path, sources: Sequence[SourceLineage]) -> None:
        self.path = path
        raw = path.read_bytes()
        self.sha256 = hashlib.sha256(raw).hexdigest()
        data = json.loads(raw)
        if (data.get("schema") != "TRAIN_ammo_crop_labels_v1"
                or data.get("label_source") not in {"ai_visual", "human"}
                or data.get("status") != "provisional"
                or data.get("pixel_layout") != "72x165x3_BGR_uint8"
                or not data.get("annotations")):
            raise ValueError("Explicit provisional TRAIN ammo crop annotations required")
        by_archive = {s.archive_sha256: s for s in sources}
        self.entries: dict[tuple[str, float, str], dict[str, Any]] = {}
        self.used: set[tuple[str, float, str]] = set()
        parents = set()
        for row in data["annotations"]:
            archive_sha, sec, region = row["archive_sha256"], row["sec"], row["region"]
            source = by_archive.get(archive_sha)
            if (source is None or source.split != "TRAIN"
                    or row.get("source_id") != source.source_id
                    or row.get("source_video_sha256") != source.source_video_sha256
                    or not is_sha(row.get("crop_pixel_sha256"))
                    or type(sec) not in (int, float) or not math.isfinite(sec) or sec < 0
                    or round(sec, 1) != sec or region not in {"magazine", "reserve"}
                    or "value" not in row):
                raise ValueError("TRAIN label source/archive/time/pixels differ")
            value = row["value"]
            maximum = 100 if region == "magazine" else 200
            if not ((value is None and row.get("status") == "UNKNOWN")
                    or (type(value) is int and 0 <= value <= maximum
                        and row.get("status") == "known")):
                raise ValueError("Explicit numeric label or UNKNOWN required")
            key = (archive_sha, float(sec), region)
            if key in self.entries:
                raise ValueError("Duplicate reviewed TRAIN crop region")
            self.entries[key] = row
            parents.add(source.catalog_recording_id)
        self.parents = sorted(parents)
        self.label_source = data["label_source"]

    def text(self, archive_sha: str, sec: float, region: str,
             crop: NDArray[np.uint8]) -> tuple[bool, str | None]:
        key = (archive_sha, sec, region)
        row = self.entries.get(key)
        if row is None:
            return False, None
        if (key in self.used or crop.dtype != np.uint8 or crop.shape != (72, 165, 3)
                or hashlib.sha256(crop.tobytes()).hexdigest() != row["crop_pixel_sha256"]):
            raise ValueError("Reviewed TRAIN crop pixels changed or were consumed twice")
        self.used.add(key)
        return True, str(row["value"]) if row["value"] is not None else None

    def finish(self) -> dict[str, Any]:
        if set(self.entries) != self.used:
            raise ValueError("Every reviewed TRAIN crop must be present and consumed")
        if hashlib.sha256(self.path.read_bytes()).hexdigest() != self.sha256:
            raise ValueError("TRAIN annotations changed during fitting")
        return {"sha256": self.sha256, "label_source": self.label_source,
                "status": "provisional", "known_regions": sum(
                    r["value"] is not None for r in self.entries.values()),
                "unknown_regions": sum(r["value"] is None for r in self.entries.values()),
                "independently_qualified": 0}
