"""Weak camera-role claims (own view or spectated view) from one image."""

from __future__ import annotations

import csv
import io
import math
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.hud.templates import TesseractTextReader

from ..evidence import digest
from ..match_observer import ProfileHudObserver
from ..replay import file_sha, read_json
from . import camera_features as feature_module
from .camera_features import FEATURE_SIZE, camera_features

OWN_ELIMINATION_PHRASE = "自分を倒した"
PHRASE_MINIMUM_CONFIDENCE = 0.90
CLASS_MARGIN = 0.1
NEAREST_PROTOTYPES = 3


class CameraViewPixels:
    """Compare the image with stored SELF and SPECTATOR prototypes."""

    def __init__(self, base: ProfileHudObserver, model_path: Path, tessdata: Path) -> None:
        self.base = base
        model = read_json(model_path)
        self.mean = np.asarray(model["mean"], dtype=np.float64)
        self.scale = np.asarray(model["scale"], dtype=np.float64)
        self.prototypes = {
            label: np.asarray(rows, dtype=np.float64) for label, rows in model["prototypes"].items()
        }
        if set(self.prototypes) != {"SELF", "SPECTATOR"}:
            raise ValueError("SELF and SPECTATOR prototypes required")
        if self.mean.shape != (FEATURE_SIZE,) or self.scale.shape != (FEATURE_SIZE,):
            raise ValueError("Fixed pixel feature dimension required")
        if not (
            np.isfinite(self.mean).all()
            and np.isfinite(self.scale).all()
            and np.all(self.scale > 0)
        ):
            raise ValueError("Finite feature mean and positive scale required")
        if any(
            rows.ndim != 2
            or rows.shape[1] != FEATURE_SIZE
            or len(rows) < 1
            or not np.isfinite(rows).all()
            for rows in self.prototypes.values()
        ):
            raise ValueError("Finite per-class prototypes required")
        self.text = TesseractTextReader(language="jpn", tessdata_dir=str(tessdata), psm=6)
        if self.text.diagnostics or self.text.executable is None:
            raise ValueError("Tesseract with the configured Japanese data required")
        self.executable = self.text.executable
        self.tessdata = tessdata
        self.bindings: dict[str, Any] = {
            "model_sha256": file_sha(model_path),
            "feature_sha256": file_sha(Path(feature_module.__file__)),
            "observer_sha256": file_sha(Path(__file__)),
            "base_observer_fingerprint": base.fingerprint,
            "jpn_sha256": file_sha(tessdata / "jpn.traineddata"),
            "OCR_binary_sha256": file_sha(Path(self.executable)),
            "class_margin": CLASS_MARGIN,
            "K": NEAREST_PROTOTYPES,
            "owned_verb_phrase": OWN_ELIMINATION_PHRASE,
            "owned_phrase_threshold": PHRASE_MINIMUM_CONFIDENCE,
            "full_header_not_imputed": True,
            "REMOTE_not_trained": True,
            "role": "unadopted_development_claims_only",
        }
        self.fingerprint = digest(self.bindings)

    def own_text(self, image: NDArray[np.uint8]) -> dict[str, Any]:
        """Read the combat report and look for the phrase naming the player as the victim."""
        left, top, right, bottom = self.base.layout.normalized_roi("combat_report").pixel_bounds(
            image.shape[1], image.shape[0]
        )
        gray = cv2.cvtColor(image[top:bottom, left:right], cv2.COLOR_BGR2GRAY)
        enlarged = cv2.resize(gray, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
        ok, png = cv2.imencode(".png", enlarged)
        if not ok:
            raise ValueError("Combat report OCR encoding failed")
        process = subprocess.run(
            [self.executable, "stdin", "stdout", "--tessdata-dir", str(self.tessdata),
             "-l", "jpn", "--psm", "6", "-c", "tessedit_create_tsv=1"],
            input=png.tobytes(), capture_output=True, timeout=5, check=True,
        )
        lines: defaultdict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        words: list[dict[str, Any]] = []
        for row in csv.DictReader(io.StringIO(process.stdout.decode("utf-8")), delimiter="\t"):
            if row["level"] != "5" or not row["text"].strip():
                continue
            confidence = float(row["conf"]) / 100
            if not math.isfinite(confidence) or not 0 <= confidence <= 1:
                return {"accepted": False, "reason": "invalid_word_confidence"}
            word = {
                "text": row["text"].strip(),
                "confidence": confidence,
                "native_box": [int(row[k]) / 3 for k in ("left", "top", "width", "height")],
            }
            words.append(word)
            lines[row["block_num"], row["par_num"], row["line_num"]].append(word)
        matches = [m for line in lines.values() if (m := _phrase_match(line)) is not None]
        return {
            "accepted": any(m["accepted"] for m in matches),
            "matches": matches,
            "all_words": words,
            "full_header_imputed": False,
            "normal_death_qualified": False,
        }

    def _classify(self, image: NDArray[np.uint8]) -> dict[str, dict[str, Any]]:
        vector = (camera_features(image) - self.mean) / self.scale
        predictions: dict[str, dict[str, Any]] = {}
        for mode in ("centroid", "three_prototypes"):
            distances: dict[str, float] = {}
            for label, rows in self.prototypes.items():
                if mode == "centroid":
                    distances[label] = float(np.sum((vector - rows.mean(axis=0)) ** 2))
                else:
                    nearest = np.sort(np.sum((rows - vector) ** 2, axis=1))
                    distances[label] = float(
                        np.mean(nearest[: min(NEAREST_PROTOTYPES, len(rows))])
                    )
            ranked = sorted((distance, label) for label, distance in distances.items())
            margin = (ranked[1][0] - ranked[0][0]) / max(ranked[1][0], 1e-9)
            predictions[mode] = {
                "raw": ranked[0][1],
                "margin": margin,
                "value": ranked[0][1] if margin >= CLASS_MARGIN else "UNKNOWN",
                "class_distances": distances,
            }
        return predictions

    def _own_hp(self, image: NDArray[np.uint8]) -> dict[str, Any]:
        reader: Any = self.base.analyzer.readers["player_hp_armor"]
        x1, y1, x2, y2 = reader.fields["hp"]
        left, top, right, bottom = self.base.layout.normalized_roi("player_hp_armor").pixel_bounds(
            image.shape[1], image.shape[0]
        )
        crop = image[top:bottom, left:right]
        height, width = crop.shape[:2]
        value = reader.reader.read(
            image,
            crop[round(y1 * height) : round(y2 * height), round(x1 * width) : round(x2 * width)],
        )
        return {
            "display": value.value,
            "confidence": value.confidence,
            "sources": list(value.sources),
        }

    def inspect(self, image: NDArray[np.uint8], measurement: dict[str, Any]) -> dict[str, Any]:
        predictions = self._classify(image)
        role = predictions["centroid"]["value"]
        near_spectator = predictions["three_prototypes"]["value"] == "SPECTATOR"
        reason = "centroid_at_fixed_margin"
        owned = None
        if role == "SPECTATOR" or (role == "UNKNOWN" and near_spectator):
            owned = self.own_text(image)
        if role == "UNKNOWN" and near_spectator and owned and owned["accepted"]:
            role = "SPECTATOR"
            reason = "prototype_spectator_and_explicit_owned_verb_phrase"
        signals = []
        hp = None
        ui = measurement["raw"]["ui"]
        if role == "SPECTATOR":
            signals.append("spectator")
            if owned and owned["accepted"]:
                signals.append("recorder_elimination_display")
        if role == "SELF":
            hp = self._own_hp(image)
            display = hp["display"]
            if (
                display is not None
                and display.isascii()
                and display.isdigit()
                and 0 < int(display) <= 150
                and hp["confidence"] >= 0.90
                and ui.get("hp_hud_structure") is True
                and ui.get("hp_hud_structure_confidence", 0) >= 0.90
                and "remote" not in measurement["signals"]
            ):
                signals.append("owner_hud")
        return {
            "signals": signals,
            "context": {
                "stream_kind": "hud_learned_view_claim",
                "unqualified_view_model": True,
                "profile_fingerprint": self.base.bindings["profile"],
            },
            "raw": {
                "camera_hypothesis": role,
                "reason": reason,
                "classifiers": predictions,
                "view_hp": hp,
                "owned_verb_phrase": owned,
                "qualification": "unadopted_development_candidate",
                "remote_not_validated": True,
                "map_correspondence_authorized": False,
                "formal_outputs": 0,
            },
        }


def _phrase_match(line: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Find the phrase in one OCR line, whatever the word boundaries are."""
    text = ""
    owners: list[int] = []
    for index, word in enumerate(line):
        token = "".join(word["text"].split())
        text += token
        owners.extend([index] * len(token))
    start = text.find(OWN_ELIMINATION_PHRASE)
    if start < 0:
        return None
    parts = [line[i] for i in sorted(set(owners[start : start + len(OWN_ELIMINATION_PHRASE)]))]
    confidence = min(word["confidence"] for word in parts)
    return {
        "phrase": OWN_ELIMINATION_PHRASE,
        "line": text,
        "words": parts,
        "confidence": confidence,
        "accepted": confidence >= PHRASE_MINIMUM_CONFIDENCE,
    }
