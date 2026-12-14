"""Native ammo candidates from an integrity-bound, catalogued TRAIN model.

A template match is not calibrated accuracy, weapon identity, ownership,
movement, or a physical shot time. This supplier never creates formal Facts.
"""
from __future__ import annotations

import hashlib
import json
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.knowledge import ammo_reader
from valorant_ai_coach.knowledge.ammo_reader import AmmoReader, MagazineReading
from valorant_ai_coach.recordings.catalog import RecordingCatalog
from valorant_ai_coach.temporal.evidence import is_sha

VERSION = "development_native_TRAIN_template_ammo_v1"


class NativeTemplateAmmoReader:
    def __init__(self, directory: Path, catalog: RecordingCatalog) -> None:
        manifest = (directory / "hud_templates" / ammo_reader.MANIFEST_NAME).read_bytes()
        meta = json.loads(manifest)
        declared = meta.get("sha256")
        sources = (meta.get("lineage") or {}).get("sources", [])
        if (not is_sha(declared) or not sources
                or meta["lineage"].get("split") != "TRAIN"):
            raise ValueError("Pinned TRAIN ammo model lineage required")
        manifest_sha = hashlib.sha256(manifest).hexdigest()
        models = [a for a in catalog.state.artifacts.values()
                  if a.kind == "model" and a.sha256 == declared
                  and a.producer.get("name") == "TRAIN_ammo_digit_templates_v1"
                  and a.producer.get("manifest_sha256") == manifest_sha]
        if len(models) != 1:
            raise ValueError("A unique registered TRAIN ammo model receipt is required")
        model = models[0]
        ancestors = catalog.state.ancestry(model.artifact_id)
        if {s["catalog_recording_id"] for s in sources} != ancestors:
            raise ValueError("Ammo model ancestry differs from its recorded TRAIN lineage")
        catalog.guard(sorted(ancestors), "development_analysis")
        for source in sources:
            record = catalog.state.recordings[source["catalog_recording_id"]]
            learning = record.learning or {}
            if (record.split != "DEVELOPMENT" or learning.get("split") != "TRAIN"
                    or source["source_video_sha256"] != record.source_sha256
                    or source["source_id"] != learning.get("registry_source_id")
                    or source["physical_match_id"] != learning.get("registry_physical_match_id")):
                raise ValueError("Ammo templates must remain current DEVELOPMENT/TRAIN")
        # Decode the in-memory snapshot after source admission. Reopening through
        # AmmoReader.load could observe different files after the receipt check.
        raw = (directory / "hud_templates" / ammo_reader.TEMPLATE_NAME).read_bytes()
        if hashlib.sha256(raw).hexdigest() != declared:
            raise ValueError("TRAIN ammo model changed")
        with np.load(BytesIO(raw), allow_pickle=False) as arrays:
            if set(arrays.files) != {"digits", "reserve"}:
                raise ValueError("Both magazine and reserve templates are required")
            if not all(np.isfinite(arrays[k]).all() for k in arrays.files):
                raise ValueError("Finite TRAIN digit templates required")
            self.reader = AmmoReader(arrays["digits"], arrays["reserve"])
        self.fingerprint = hashlib.sha256(json.dumps({
            "version": VERSION, "bank_sha256": declared, "manifest_sha256": manifest_sha,
            "implementation_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "reader_sha256": hashlib.sha256(Path(ammo_reader.__file__).read_bytes()).hexdigest(),
        }, sort_keys=True).encode("utf-8")).hexdigest()
        self.artifact_id = model.artifact_id

    @staticmethod
    def _reading(reading: MagazineReading) -> dict[str, Any]:
        return {"value": reading.value, "glyphs": reading.glyphs,
                "template_match": reading.match, "confidence_is_probability": False}

    def inspect(self, image: NDArray[np.uint8]) -> dict[str, Any]:
        if image.dtype != np.uint8 or image.shape != (1080, 1920, 3):
            raise ValueError("Native 1080p BGR frame required")
        x0, y0, x1, y1 = ammo_reader.AMMO_ROI
        crop = image[y0:y1, x0:x1]
        return {"schema": VERSION, "model_sha256": self.fingerprint,
                "model_artifact_id": self.artifact_id,
                "native_pixel_sha256": hashlib.sha256(image.tobytes()).hexdigest(),
                "ammo_pixel_sha256": hashlib.sha256(crop.tobytes()).hexdigest(),
                "magazine": self._reading(self.reader.read(crop)),
                "reserve": self._reading(self.reader.read_reserve(crop)),
                "qualification": "development_only", "formal_outputs": 0,
                "weapon": None, "physical_shot_time": "UNKNOWN", "shot_while_moving": None,
                "native_camera_qualification": "UNVERIFIED", "independently_qualified": 0}
