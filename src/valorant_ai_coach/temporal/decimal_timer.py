"""Round evidence from the decimal clock (``ss.cc``), bound to exact native samples.

The shared timeline reads the Round clock as ``m:ss``. Two displays use another
form, and every second showing one was left UNKNOWN:

- below 15 s the clock of the combat phase counts down as ``14.79`` on a red pill;
- once a planted Round is decided, the spike's remaining time stands still on the
  ordinary grey pill until the result clock (``0:06``) or the purchase phase.

The form is checked by place: four digit-high white glyphs in their fixed slots and
one dot on the baseline between the second and third (``m:ss`` has three glyphs and
two dots). The digits' values are not read. Whether the clock runs is decided by the
digits first: compared with the neighbouring sample they either stayed the same or
changed. The pill colour decides only where no neighbour does, because the pill is
translucent: purple light turned a running clock's pill grey and a red effect turned
a stopped one's red (both on DEVELOPMENT recordings). A running clock is an
``active`` claim, a stopped one a ``result`` claim; contradicting or weak cues claim
nothing.

DEVELOPMENT check (2026-12-16): of the key frames of 20 DEVELOPMENT recordings, 700
matched the form and all 700 showed a decimal clock when viewed. Between samples one
second apart the weakest digit match was at most 0.64 for running clocks and, but
for three partly covered pairs (0.62 to 0.66), at least 0.75 for stopped ones.

Rows are unqualified Round claims, as in ``spike_icon``: projected after the
timeline's own inference onto samples it left unobserved, never anchors.
"""

from __future__ import annotations

import hashlib
from fractions import Fraction
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from ..knowledge.top_bar import CENTRE_BOX
from .evidence import digest, freeze_native_sample, native_time
from .game import observation
from .spike_icon import supplement_main

VERSION = "development_decimal_timer_v1"
REFERENCE_SIZE = (1920, 1080)
# Everything below is in pixels of ``CENTRE_BOX`` at 1920x1080.
DIGIT_CENTRES = (43, 62, 87, 105)
DIGIT_CENTRE_TOLERANCE = 4
DIGIT_TOP, DIGIT_WIDTH, DIGIT_HEIGHT = (27, 32), (6, 19), (23, 29)
DIGIT_AREA_X = (33, 102)
DOT_X, DOT_Y, DOT_SIZE = (70, 75), (48, 54), (2, 7)
COLON_UPPER_Y = (33, 41)
PILL_PATCHES = ((38, 50, 24, 33), (38, 50, 117, 126))  # y0, y1, x0, x1
WHITE_MIN, CONTRAST_MIN = 130, 45
RED_MIN = 60  # red pill: R - max(G, B)
GREY_MAX = 24
# Digit match between neighbouring samples (lowest of the four slots).
SAME_MIN, CHANGED_MAX = 0.72, 0.60
NEIGHBOUR_GAP = (Fraction(4, 5), Fraction(8, 5))  # seconds
GLYPH_ROWS, GLYPH_HALF_WIDTH, GLYPH_SHIFT = (28, 58), 10, 2
_TOPHAT = cv2.getStructuringElement(cv2.MORPH_RECT, (11, 11))


def _within(value: int, bounds: tuple[int, int]) -> bool:
    return bounds[0] <= value <= bounds[1]


def _strokes(centre: NDArray[np.uint8]) -> NDArray[np.uint8]:
    white = centre.min(axis=2)
    local = cv2.morphologyEx(white, cv2.MORPH_TOPHAT, _TOPHAT)
    return np.asarray((local > CONTRAST_MIN) & (white > WHITE_MIN), dtype=np.uint8)


def decimal_form(mask: NDArray[np.uint8]) -> bool:
    """Whether the centre box's white strokes have the form ``dd.dd``."""
    count, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    parts = [tuple(int(v) for v in stats[i][:4]) for i in range(1, count)]
    digits = sorted(
        (x, w) for x, y, w, h in parts
        if _within(h, DIGIT_HEIGHT) and _within(w, DIGIT_WIDTH)
        and _within(y, DIGIT_TOP) and _within(x, DIGIT_AREA_X)
    )
    if len(digits) != len(DIGIT_CENTRES) or any(
        abs(x + w / 2 - expected) > DIGIT_CENTRE_TOLERANCE
        for (x, w), expected in zip(digits, DIGIT_CENTRES, strict=True)
    ):
        return False

    def dot(rows: tuple[int, int]) -> bool:
        return any(_within(x, DOT_X) and _within(y, rows)
                   and _within(w, DOT_SIZE) and _within(h, DOT_SIZE)
                   for x, y, w, h in parts)

    return dot(DOT_Y) and not dot(COLON_UPPER_Y)


def measure_frame(image: NDArray[np.uint8]) -> dict[str, Any]:
    """Clock form and pill colour of one full frame."""
    if (image.shape[1], image.shape[0]) != REFERENCE_SIZE:
        image = np.asarray(cv2.resize(image, REFERENCE_SIZE, interpolation=cv2.INTER_AREA),
                           dtype=np.uint8)
    x0, y0, x1, y1 = CENTRE_BOX
    centre = image[y0:y1, x0:x1]
    pill = np.concatenate([centre[a:b, c:d].reshape(-1, 3) for a, b, c, d in PILL_PATCHES])
    blue, green, red = (float(v) for v in np.median(pill, axis=0))
    redness = round(red - max(blue, green), 1)
    mask = _strokes(centre)
    if not decimal_form(mask):
        return {"redness": redness, "digits": None}
    top, bottom = GLYPH_ROWS
    return {"redness": redness, "digits": [
        mask[top:bottom, x - GLYPH_HALF_WIDTH:x + GLYPH_HALF_WIDTH] for x in DIGIT_CENTRES]}


def digit_match(first: list[NDArray[np.uint8]], second: list[NDArray[np.uint8]]) -> float:
    """Lowest correlation among the four digit slots, allowing a small shift."""
    pad = GLYPH_SHIFT
    return min(
        float(cv2.matchTemplate(
            cv2.copyMakeBorder(a.astype(np.float32), pad, pad, pad, pad,
                               cv2.BORDER_CONSTANT, value=(0.0,)),
            b.astype(np.float32), cv2.TM_CCOEFF_NORMED).max())
        for a, b in zip(first, second, strict=True)
    )


def displays(
    measured: list[tuple[dict[str, Any], dict[str, Any]]],
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """(sample, measurement with ``display``) for every sample showing the form."""
    shown = sorted((item for item in measured if item[1]["digits"] is not None),
                   key=lambda item: native_time(item[0]))
    matches: list[list[float]] = [[] for _ in shown]
    for i in range(len(shown) - 1):
        (a, first), (b, second) = shown[i], shown[i + 1]
        if NEIGHBOUR_GAP[0] <= native_time(b) - native_time(a) <= NEIGHBOUR_GAP[1]:
            match = round(digit_match(first["digits"], second["digits"]), 3)
            matches[i].append(match)
            matches[i + 1].append(match)
    result = []
    for (sample, m), near in zip(shown, matches, strict=True):
        same = any(v >= SAME_MIN for v in near)
        changed = any(v <= CHANGED_MAX for v in near)
        if same != changed:
            display, basis = ("stopped" if same else "running"), "digits"
        elif same or GREY_MAX < m["redness"] < RED_MIN:
            display, basis = "unclear", "digits" if same else "colour"
        else:
            display, basis = ("running" if m["redness"] >= RED_MIN else "stopped"), "colour"
        result.append((sample, {"redness": m["redness"], "digit_matches": near,
                                "display": display, "basis": basis}))
    return result


CLAIMS = {"running": "active", "stopped": "result"}


def decimal_rows(measured: list[tuple[dict[str, Any], dict[str, Any]]]) -> dict[str, Any]:
    """Return a supplement with one Round claim per sample showing a decimal clock."""
    bindings = {
        "version": VERSION,
        "centre_box": CENTRE_BOX,
        "thresholds": {"red_min": RED_MIN, "grey_max": GREY_MAX,
                       "same_min": SAME_MIN, "changed_max": CHANGED_MAX,
                       "neighbour_gap": [str(g) for g in NEIGHBOUR_GAP]},
        "implementation_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }
    producer = digest(bindings)
    counts = {"measured": len(measured), "running": 0, "stopped": 0, "unclear": 0}
    rows = []
    for sample, m in displays(measured):
        counts[m["display"]] += 1
        if m["display"] not in CLAIMS:
            continue
        rows.append(observation(
            sample=freeze_native_sample(sample),
            producer=producer,
            signals=[CLAIMS[m["display"]]],
            raw={"decimal_timer": m, "qualified": False, "formal_outputs": 0},
            context={"stream_kind": "decimal_timer", "unqualified_round_model": True},
        ))
    return {"version": VERSION, "bindings": bindings, "counts": counts,
            "observations": rows, "qualified": False, "formal_outputs": 0}


def main(argv: list[str] | None = None) -> int:
    return supplement_main(argv, __doc__.splitlines()[0], measure_frame, decimal_rows)


if __name__ == "__main__":
    raise SystemExit(main())
