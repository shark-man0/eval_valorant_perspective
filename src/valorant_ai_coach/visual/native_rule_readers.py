"""Explicit optional readers for the bounded native rule-input probe.

Every result remains an observation candidate, including on a confirmed Round.
No application promoter or rule-selection threshold is changed here.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.hud.native_ammo import NativeAmmoReader
from valorant_ai_coach.hud.native_template_ammo import NativeTemplateAmmoReader
from valorant_ai_coach.hud.status_badges import LiteralStatusBadgeReader
from valorant_ai_coach.hud.status_shapes import SyntheticStatusBadgeReader
from valorant_ai_coach.knowledge.assets import ReferenceAssets
from valorant_ai_coach.recordings.catalog import RecordingCatalog
from valorant_ai_coach.temporal.map_canonical_pass import RegistrationModes
from valorant_ai_coach.visual.enemy_portraits import EnemyPortraitReader


@dataclass(frozen=True)
class ReaderOptions:
    enemy_assets: Path | None = None
    enemy_report: Path | None = None
    enemy_atlas: Path | None = None
    tesseract: Path | None = None
    status_fast: Path | None = None
    status_best: Path | None = None
    ammo_model: Path | None = None
    status_shapes: Path | None = None
    ammo_templates: Path | None = None


class NativeRuleReaders:
    def __init__(self, options: ReaderOptions, *, source_sha256: str,
                 timeline_sha256: str, catalog: RecordingCatalog | None = None) -> None:
        self.enemy: EnemyPortraitReader | None = None
        self.modes: RegistrationModes | None = None
        self.status: LiteralStatusBadgeReader | None = None
        self.ammo: NativeAmmoReader | None = None
        self.template_ammo: NativeTemplateAmmoReader | None = None
        self.status_shapes: SyntheticStatusBadgeReader | None = None
        self.input_pins: dict[str, str] = {}
        enemy_paths = (options.enemy_assets, options.enemy_report, options.enemy_atlas)
        if any(p is not None for p in enemy_paths):
            if any(p is None for p in enemy_paths):
                raise ValueError("Enemy assets, canonical report and atlas are all required")
            assert options.enemy_assets and options.enemy_report and options.enemy_atlas
            report_bytes = options.enemy_report.read_bytes()
            report = json.loads(report_bytes)
            canonical = report["canonical_pass"]
            atlas_bytes = options.enemy_atlas.read_bytes()
            reference = hashlib.sha256(atlas_bytes).hexdigest()
            if (report["timeline_sha256"] != timeline_sha256
                    or canonical["source_sha256"] != source_sha256
                    or canonical["atlas_sha256"] != reference):
                raise ValueError("Enemy registration source, timeline or atlas differs")
            atlas = cv2.imdecode(np.frombuffer(atlas_bytes, np.uint8), cv2.IMREAD_UNCHANGED)
            if atlas is None or atlas.dtype != np.uint8:
                raise ValueError("Cannot decode pinned enemy atlas")
            self.modes = RegistrationModes.from_fits("unknown", reference,
                                                      np.asarray(atlas, dtype=np.uint8), [])
            for mode in canonical["registration_modes"]:
                matrix = np.asarray(mode["matrix"], dtype=float)
                if matrix.shape != (3, 3) or not np.isfinite(matrix).all():
                    raise ValueError("Invalid enemy map registration matrix")
                self.modes.modes.append(matrix)
                self.modes.support.append(mode["support"])
            if not self.modes.modes:
                raise ValueError("No enemy map registration modes")
            self.enemy = EnemyPortraitReader(ReferenceAssets.load(options.enemy_assets))
            self.input_pins.update(enemy_model=self.enemy.fingerprint, atlas=reference,
                                   report=hashlib.sha256(report_bytes).hexdigest())
        status_paths = (options.status_fast, options.status_best)
        if any(p is not None for p in status_paths):
            if options.tesseract is None or any(p is None for p in status_paths):
                raise ValueError("Status OCR requires executable and two fixed model directories")
            assert options.status_fast and options.status_best
            self.status = LiteralStatusBadgeReader(
                tesseract=options.tesseract,
                model_directories=(options.status_fast, options.status_best),
            )
            self.input_pins["status_model"] = self.status.fingerprint
        if options.status_shapes is not None:
            self.status_shapes = SyntheticStatusBadgeReader(options.status_shapes)
            self.input_pins["status_shapes"] = self.status_shapes.fingerprint
        if options.ammo_templates is not None:
            if catalog is None:
                raise ValueError("A current recording catalog is required for TRAIN ammo templates")
            self.template_ammo = NativeTemplateAmmoReader(options.ammo_templates, catalog)
            self.input_pins["ammo_templates"] = self.template_ammo.fingerprint
        if options.ammo_model is not None:
            if options.tesseract is None:
                raise ValueError("Ammo OCR requires a fixed executable")
            self.ammo = NativeAmmoReader(tesseract=options.tesseract,
                                         model_directory=options.ammo_model)
            self.input_pins["ammo_model"] = self.ammo.fingerprint

    def inspect(self, image: NDArray[np.uint8]) -> dict[str, Any]:
        result = {}
        if self.enemy is not None:
            assert self.modes is not None
            result["registered_enemy_portraits"] = self.enemy.inspect(image[48:475, 20:475],
                                                                      self.modes)
        if self.status is not None:
            result["literal_status_badges"] = self.status.inspect(image)
        if self.status_shapes is not None:
            result["synthetic_status_badges"] = self.status_shapes.inspect(image)
        if self.template_ammo is not None:
            result["native_template_ammo"] = self.template_ammo.inspect(image)
        if self.ammo is not None:
            result["native_ammo"] = self.ammo.inspect(image)
        return result
