"""The common HUD reader and the camera-role claim, joined for one image."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.hud import identity

from .. import game
from ..evidence import digest
from ..match_observer import ProfileHudObserver
from ..replay import file_sha, read_json
from . import view_constraints
from .camera_view import CameraViewPixels
from .view_constraints import BLOCKERS, report_signature

CONFIG_KEYS = {"base_reader_config", "primary_model", "tessdata_dir"}


class SharedViewObserver:
    def __init__(self, config_path: Path) -> None:
        config = read_json(config_path)
        if "feature_module" in config:
            raise ValueError(
                "feature_module is no longer supported: the camera features are part of "
                "view_readers; remove the key from the reader configuration"
            )
        if set(config) != CONFIG_KEYS:
            raise ValueError(
                "Shared view configuration requires exactly " + ", ".join(sorted(CONFIG_KEYS))
            )
        self.base = ProfileHudObserver(Path(config["base_reader_config"]))
        self.camera = CameraViewPixels(
            self.base, Path(config["primary_model"]), Path(config["tessdata_dir"])
        )
        self.rules = {
            "composite_code": file_sha(Path(__file__)),
            "constraints_code": file_sha(Path(view_constraints.__file__)),
            "identity_code": file_sha(Path(identity.__file__)),
            "layout": self.base.bindings["layout"],
        }
        self.camera_producer = digest({"pixels": self.camera.fingerprint, "rules": self.rules})
        primary = {
            "base_pixel": self.base.fingerprint,
            "view_pixel": self.camera_producer,
            "shared_state_code": file_sha(Path(game.__file__)),
        }
        self.bindings: dict[str, Any] = {
            "schema": "development_shared_view_runtime_v2",
            "base": self.base.bindings,
            "base_observer_fingerprint": self.base.fingerprint,
            "primary_view": self.camera.bindings,
            "rules": self.rules,
            "primary_recognizer_fingerprint": digest(primary),
            "primary_bindings": primary,
            "baseline_producer_fingerprints": [self.base.fingerprint],
            "supplier_producer_fingerprints": [self.base.fingerprint, self.camera_producer],
            "configuration_sha256": file_sha(config_path),
            "source_time_roster_initialization_inputs": False,
        }
        self.fingerprint = digest(self.bindings)

    def _constrain(
        self, image: NDArray[np.uint8], measurement: dict[str, Any], proposal: dict[str, Any]
    ) -> dict[str, Any]:
        """Withdraw claims that other displays in the same image contradict."""
        ui = measurement["raw"]["ui"]
        blocked = [k for k in BLOCKERS if ui.get(k)]
        component = measurement["raw"].get("round_component_measurement")
        scene_supported = (
            measurement["raw"]["calibration"]["calibrated"]
            or bool(component and component["top_structure_supported"])
            or (
                ui.get("hp_hud_structure") is True
                and ui.get("hp_hud_structure_confidence", 0) >= 0.90
            )
        )
        if not scene_supported:
            proposal["signals"] = []
        if ui.get("buy_menu_grid_present") and ui.get("buy_menu_close_anchor_present"):
            blocked.append("open_buy_menu")
        if ui.get("self_hud_identity_trustworthy") is False:
            blocked.append("identity_explicitly_untrustworthy")
        if all(ui.get(k) for k in ("astral_geometry", "purple_palette", "astra_hand_interface")):
            blocked.append("astral_view")
        if "owner_hud" in proposal["signals"] and blocked:
            proposal["signals"].remove("owner_hud")
        left, _, right, _ = self.base.layout.normalized_roi("combat_report").pixel_bounds(
            image.shape[1], image.shape[0]
        )
        signature, details = report_signature(
            proposal["raw"].get("owned_verb_phrase"), right - left
        )
        if signature and "recorder_elimination_display" in proposal["signals"]:
            proposal["context"]["elimination_display_signature"] = signature
        proposal["raw"].update(
            current_HUD_component_supported=bool(scene_supported),
            owner_hypothesis_exclusions=blocked,
            elimination_display_identity=details,
            base_measurement_sha256=digest(measurement),
        )
        return {"producer_fingerprint": self.camera_producer, **proposal}

    def inspect(self, image: NDArray[np.uint8]) -> dict[str, Any]:
        base = self.base.inspect(image)
        view = self._constrain(image, base, self.camera.inspect(image, base))
        supplied_base = {
            "producer_fingerprint": self.base.fingerprint,
            **{k: base[k] for k in ("signals", "context", "raw", "map_candidates")},
        }
        return {
            "signals": sorted(set(base["signals"]) | set(view["signals"])),
            "context": deepcopy(base["context"]),
            "map_candidates": base["map_candidates"],
            "raw": {
                "schema": "development_composite_pixel_summary_v1",
                "not_an_additional_observation": True,
            },
            "supplier_observations": [supplied_base, view],
        }
