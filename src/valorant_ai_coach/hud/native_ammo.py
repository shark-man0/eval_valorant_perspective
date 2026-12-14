"""Fixed external OCR and bounded native-frame magazine-drop candidates.

An interval between HUD readings is not an exact physical shot time. Nothing
here infers movement, peeking, ownership, or a formal Event. Two image views
must agree; their agreement is not an independent quality assessment.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

VERSION = "development_native_ammo_interval_v1"


class NativeAmmoReader:
    def __init__(self, *, tesseract: Path, model_directory: Path) -> None:
        self.executable = tesseract.resolve()
        self.directory = model_directory.resolve()
        self.pins = self._pins()
        self.fingerprint = hashlib.sha256(json.dumps({
            "version": VERSION, "pins": self.pins, "language": "eng", "psm": 7,
            "scale": 4, "windows": [[1265, 998, 1335, 1052], [1351, 1012, 1395, 1040]],
            "views": ["inverted_gray", "inverted_bright_mask"],
        }, sort_keys=True).encode()).hexdigest()

    def _pins(self) -> dict[str, str]:
        model = self.directory / "eng.traineddata"
        return {"executable": hashlib.sha256(self.executable.read_bytes()).hexdigest(),
                "eng": hashlib.sha256(model.read_bytes()).hexdigest()}

    def _read(self, image: NDArray[np.uint8]) -> str:
        ok, encoded = cv2.imencode(".png", image)
        if not ok:
            raise ValueError("Cannot encode native ammo crop")
        process = subprocess.run(
            [str(self.executable), "stdin", "stdout", "--tessdata-dir", str(self.directory),
             "-l", "eng", "--psm", "7", "-c", "tessedit_char_whitelist=0123456789"],
            input=encoded.tobytes(), capture_output=True, timeout=15, check=True,
        )
        return process.stdout.decode("utf-8").strip()

    def inspect(self, image: NDArray[np.uint8]) -> dict[str, Any]:
        if image.dtype != np.uint8 or image.shape != (1080, 1920, 3):
            raise ValueError("Native 1080p BGR frame required")
        if self._pins() != self.pins:
            raise ValueError("OCR binary or model changed")
        reads = {}
        for name, box, maximum in (
            ("magazine", (1265, 998, 1335, 1052), 100),
            ("reserve", (1351, 1012, 1395, 1040), 200),
        ):
            x0, y0, x1, y1 = box
            gray = cv2.cvtColor(image[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
            views = [gray, np.asarray((gray > 170) * 255, dtype=np.uint8)]
            words = [self._read(np.asarray(255 - cv2.resize(
                v, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC), dtype=np.uint8))
                     for v in views]
            valid = (words[0] == words[1] and words[0].isascii() and words[0].isdigit()
                     and len(words[0]) <= 3 and int(words[0]) <= maximum)
            reads[name] = {"value": int(words[0]) if valid else None, "ocr": words,
                           "pixel_sha256": hashlib.sha256(gray.tobytes()).hexdigest()}
        if self._pins() != self.pins:
            raise ValueError("OCR binary or model changed during inspection")
        return {"schema": VERSION, "qualification": "development_only", "formal_outputs": 0,
                "model_sha256": self.fingerprint,
                "native_pixel_sha256": hashlib.sha256(image.tobytes()).hexdigest(), **reads}


@dataclass(frozen=True)
class NativeAmmoSample:
    tick: int
    time_base: Fraction
    source_sha256: str
    pixel_sha256: str
    magazine: int | None
    reserve: int | None
    # A native supplier must read weapon identity; a caller's requested weapon
    # or a neighbour's weapon is not an observation at this frame.
    weapon: str | None
    round_no: int | None
    own_live_active_observed: bool


def magazine_drop_intervals(
    samples: Sequence[NativeAmmoSample], *, native_step: int,
) -> list[dict[str, Any]]:
    """Two stable reads before, three after, without bridging one missing frame.

    ``native_step`` is supplied by the verified decoder's cadence, never a
    guessed FPS. A changed reserve, weapon, Round, source or state vetoes the
    whole five-frame witness. This produces candidates only.
    """
    if type(native_step) is not int or native_step <= 0:
        raise ValueError("Positive native tick cadence required")
    if any(b.tick <= a.tick for a, b in zip(samples, samples[1:], strict=False)):
        raise ValueError("Native samples must be strictly ordered")
    result = []
    for i in range(2, len(samples) - 2):
        group = samples[i-2:i+3]
        before, after = group[1], group[2]
        if (not all(s.own_live_active_observed and s.round_no is not None
                    and s.weapon is not None and s.reserve is not None
                    and s.magazine is not None and s.time_base > 0 for s in group)
                or any(b.tick - a.tick != native_step
                       for a, b in zip(group, group[1:], strict=False))
                or len({(s.source_sha256, s.time_base, s.weapon, s.round_no, s.reserve)
                        for s in group}) != 1
                or not all(len(s.pixel_sha256) == 64 and len(s.source_sha256) == 64
                           for s in group)):
            continue
        assert before.magazine is not None and after.magazine is not None
        if (group[0].magazine != before.magazine
                or not all(s.magazine == after.magazine for s in group[2:])
                or not 0 < before.magazine - after.magazine <= 3):
            continue
        result.append({
            "schema": VERSION, "qualification": "development_only", "formal_outputs": 0,
            "status": "CANDIDATE", "kind": "stable_magazine_drop",
            "interval_ticks": [before.tick, after.tick], "native_time_base": str(after.time_base),
            "source_sha256": after.source_sha256, "round_no": after.round_no,
            "weapon": after.weapon, "count": before.magazine - after.magazine,
            "witness_ticks": [s.tick for s in group],
            "witness_pixel_sha256": [s.pixel_sha256 for s in group],
            "physical_shot_time": "UNKNOWN", "shot_while_moving": None,
        })
    return result
