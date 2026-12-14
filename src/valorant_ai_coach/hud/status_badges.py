"""Literal negative-status HUD badges, without inferring effects from brightness.

Two fixed Japanese OCR models must read the same allowed word inside a red HUD
badge. Their scores are kept as measurements, never treated as probabilities.
The result still needs temporal, owner and held-out quality review before use.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import subprocess
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

VERSION = "development_literal_negative_status_badge_v2"
LABELS = frozenset({"衰弱", "抑制", "スロウ", "拘束", "弱体化", "脆弱", "行動妨害"})
SEARCH = (1180, 800, 1395, 990)


def badge_boxes(image: NDArray[np.uint8]) -> list[tuple[int, int, int, int]]:
    if image.dtype != np.uint8 or image.shape != (1080, 1920, 3):
        raise ValueError("Native 1080p BGR frame required")
    x0, y0, x1, y1 = SEARCH
    hsv = cv2.cvtColor(image[y0:y1, x0:x1], cv2.COLOR_BGR2HSV)
    red = (((hsv[:, :, 0] <= 12) | (hsv[:, :, 0] >= 168))
           & (hsv[:, :, 1] >= 100) & (hsv[:, :, 2] >= 80)).astype(np.uint8)
    joined = cv2.morphologyEx(red, cv2.MORPH_CLOSE, np.ones((3, 7), np.uint8))
    count, _, stats, _ = cv2.connectedComponentsWithStats(joined)
    boxes = []
    for i in range(1, count):
        x, y, w, h, _ = (int(v) for v in stats[i])
        if (70 <= w <= 200 and 18 <= h <= 36 and w >= 2.5 * h
                and float(red[y:y+h, x:x+w].mean()) >= .60):
            boxes.append((x + x0, y + y0, w, h))
    return sorted(boxes, key=lambda b: (b[1], b[0]))


class LiteralStatusBadgeReader:
    def __init__(self, *, tesseract: Path, model_directories: tuple[Path, Path]) -> None:
        self.executable = tesseract.resolve()
        self.models = tuple(path.resolve() for path in model_directories)
        self._pins = self._fingerprints()
        if self._pins["model_0"] == self._pins["model_1"]:
            raise ValueError("Different fixed OCR models required")
        self.fingerprint = hashlib.sha256(json.dumps({
            "version": VERSION, "pins": self._pins, "labels": sorted(LABELS),
            "search": SEARCH, "ocr": {"language": "jpn", "psm": 7, "scale": 5},
        }, sort_keys=True).encode("utf-8")).hexdigest()

    def _fingerprints(self) -> dict[str, str]:
        return {"executable": hashlib.sha256(self.executable.read_bytes()).hexdigest(),
                **{f"model_{i}": hashlib.sha256((p / "jpn.traineddata").read_bytes()).hexdigest()
                   for i, p in enumerate(self.models)}}

    def _read(self, encoded: bytes, directory: Path) -> dict[str, Any]:
        process = subprocess.run(
            [str(self.executable), "stdin", "stdout", "--tessdata-dir", str(directory),
             "-l", "jpn", "--psm", "7", "-c", "tessedit_create_tsv=1"],
            input=encoded, capture_output=True, timeout=15, check=True,
        )
        rows = list(csv.DictReader(io.StringIO(process.stdout.decode("utf-8")), delimiter="\t"))
        if not rows or "conf" not in rows[0] or "text" not in rows[0]:
            raise ValueError("OCR did not return the requested TSV measurements")
        words = [r for r in rows if r.get("level") == "5" and r.get("text", "").strip()]
        text = "".join("".join(r["text"].split()) for r in words)
        return {"text": text, "token_confidence": [float(r["conf"]) for r in words]}

    def inspect(self, image: NDArray[np.uint8]) -> dict[str, Any]:
        boxes = badge_boxes(image)
        if self._fingerprints() != self._pins:
            raise ValueError("OCR implementation or models changed")
        candidates, measurements = [], []
        for x, y, w, h in boxes:
            # The first 32 pixels carry a status icon, never part of the word.
            crop = image[max(0, y-2):min(1080, y+h), x+33:min(1920, x+w+h//2)]
            if crop.size == 0:
                continue
            large = cv2.resize(crop, None, fx=5, fy=5, interpolation=cv2.INTER_CUBIC)
            ok, encoded = cv2.imencode(".png", large)
            if not ok:
                raise ValueError("Cannot encode literal status crop")
            reads = [self._read(encoded.tobytes(), p) for p in self.models]
            measurement = {"box_1080p": [x, y, w, h], "ocr": reads,
                           "word_pixel_sha256": hashlib.sha256(crop.tobytes()).hexdigest()}
            measurements.append(measurement)
            word = reads[0]["text"]
            if word in LABELS and all(r["text"] == word for r in reads):
                candidates.append({**measurement, "literal_label_ja": word,
                                   "effect_type": "observed_negative_hud_label",
                                   "affected_side": "UNKNOWN", "duration_sec": None})
        if self._fingerprints() != self._pins:
            raise ValueError("OCR implementation or models changed during inspection")
        return {"schema": VERSION, "qualification": "development_only", "formal_outputs": 0,
                "model_sha256": self.fingerprint,
                "native_pixel_sha256": hashlib.sha256(image.tobytes()).hexdigest(),
                "status": "CANDIDATE" if candidates else "UNKNOWN", "candidates": candidates,
                "measurements": measurements, "disadvantageous_effect_active": None,
                "confidence_is_probability": False, "independently_qualified": 0}
