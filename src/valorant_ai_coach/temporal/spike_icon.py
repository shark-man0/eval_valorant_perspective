"""Combat-phase evidence from the planted spike icon, bound to exact native samples.

After a plant, the top bar's centre no longer shows the Round clock: a red
inverted-triangle spike icon replaces it until the Round is decided
(``knowledge.top_bar``). The shared timeline reads the Round phase mostly from
that clock, so without this display every post-plant second was left UNKNOWN.

A sample counts as showing the icon when the centre box is filled with red
(``SPIKE_RED_FILL``) and the red lies inside the icon's triangle and not around it
(``spike_icon_shaped``); the same rule the per-round context uses. As there, a
single frame is not enough: only runs of at least ``MIN_RUN`` measured samples,
each at most ``RUN_GAP`` seconds from the last, give rows. Each such sample is
an ``active`` claim (the spike is planted only in the combat phase), supplied as
an unqualified Round claim: the timeline projects it onto seconds it left
unobserved, after its own inference. Used as a measured anchor instead, the claim
let ACTIVE carry across the score update after the plant, and the short clock
readings of the result and the next purchase phase then continued it (an overtime
purchase phase of 28 s became ACTIVE on one DEVELOPMENT recording).

DEVELOPMENT check (2026-12-14): on 13 DEVELOPMENT recordings with provisional frame
labels, 45 labelled frames showed the icon and all 45 were labelled ACTIVE; no
BUY or ENDED frame showed it.

The icon does not outlast the Round: at all 255 run ends of 14 DEVELOPMENT
recordings (2026-12-16) it was gone one second later, and at none did the last
frame show a result. Half a second later it was gone at 132. A row speaks for its
sample's instant, so within the one-second bucket where a Round is decided a later
frame can already be ENDED.

Rows are development supplements (``export --supplement``). They are never
qualified Facts/Events and carry their measurements in ``raw``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from ..knowledge.top_bar import (
    CENTRE_BOX,
    SPIKE_ICON_INSIDE_MIN,
    SPIKE_ICON_OUTSIDE_MAX,
    SPIKE_RED_FILL,
    _centre_red,
    spike_icon_shape_centre,
    spike_icon_shaped,
)
from .camera_panel import decode_samples
from .evidence import digest, freeze_native_sample, native_time
from .game import observation

VERSION = "development_spike_icon_v1"
REFERENCE_SIZE = (1920, 1080)
MIN_RUN = 2
RUN_GAP = Fraction(8, 5)


def measure_frame(image: NDArray[np.uint8]) -> dict[str, Any]:
    """Red fill and icon shape of the centre box of one full frame."""
    if (image.shape[1], image.shape[0]) != REFERENCE_SIZE:
        image = np.asarray(cv2.resize(image, REFERENCE_SIZE, interpolation=cv2.INTER_AREA),
                           dtype=np.uint8)
    x0, y0, x1, y1 = CENTRE_BOX
    centre = image[y0:y1, x0:x1]
    fill = round(float(_centre_red(centre).mean()), 4)
    inside, outside = spike_icon_shape_centre(centre)
    return {"red_fill": fill, "inside": inside, "outside": outside,
            "icon": bool(fill >= SPIKE_RED_FILL and spike_icon_shaped(inside, outside))}


def held_runs(measured: list[tuple[dict[str, Any], dict[str, Any]]]) -> set[str]:
    """Sample digests in runs of at least ``MIN_RUN`` icon samples (gaps <= ``RUN_GAP``)."""
    ordered = sorted(measured, key=lambda item: native_time(item[0]))
    held: set[str] = set()
    run: list[dict[str, Any]] = []
    last = None

    def close() -> None:
        if len(run) >= MIN_RUN:
            held.update(s["sample_sha256"] for s in run)

    for sample, m in ordered:
        t = native_time(sample)
        if not m["icon"] or (last is not None and t - last > RUN_GAP):
            close()
            run = []
        if m["icon"]:
            run.append(sample)
        last = t
    close()
    return held


def spike_rows(measured: list[tuple[dict[str, Any], dict[str, Any]]]) -> dict[str, Any]:
    """Return a supplement with one ``active`` row per held icon sample."""
    bindings = {
        "version": VERSION,
        "centre_box": CENTRE_BOX,
        "thresholds": {"red_fill": SPIKE_RED_FILL, "inside_min": SPIKE_ICON_INSIDE_MIN,
                       "outside_max": SPIKE_ICON_OUTSIDE_MAX, "min_run": MIN_RUN,
                       "run_gap": str(RUN_GAP)},
        "implementation_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }
    producer = digest(bindings)
    held = held_runs(measured)
    rows = []
    counts = {"measured": len(measured), "icon": 0, "held": 0}
    for sample, m in measured:
        counts["icon"] += int(m["icon"])
        if sample["sample_sha256"] not in held:
            continue
        counts["held"] += 1
        rows.append(observation(
            sample=freeze_native_sample(sample),
            producer=producer,
            signals=["active"],
            raw={"spike_icon": m, "qualified": False, "formal_outputs": 0},
            # A research Round claim: projected onto unobserved seconds only, after
            # the lifecycle inference, so it cannot anchor or extend other phases.
            context={"stream_kind": "spike_icon", "unqualified_round_model": True},
        ))
    return {"version": VERSION, "bindings": bindings, "counts": counts,
            "observations": rows, "qualified": False, "formal_outputs": 0}


def supplement_main(
    argv: list[str] | None,
    description: str,
    measure: Callable[[NDArray[np.uint8]], dict[str, Any]],
    rows: Callable[[list[tuple[dict[str, Any], dict[str, Any]]]], dict[str, Any]],
) -> int:
    """Measure every native sample of a timeline and write the supplement."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--timeline", type=Path, required=True,
                        help="Timeline or observation JSON whose samples are measured")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.output.exists():
        raise SystemExit("New output path required")
    data = json.loads(args.timeline.read_text(encoding="utf-8"))
    hasher = hashlib.sha256()
    with args.video.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(block)
    source = hasher.hexdigest()
    samples = {
        row["sample"]["sample_sha256"]: row["sample"]
        for row in data["observations"]
        if row["sample"]["source_sha256"] == source
    }
    missing: list[dict[str, Any]] = []
    measured = [
        (sample, measure(image))
        for sample, image in decode_samples(args.video, list(samples.values()), missing)
    ]
    if not measured:
        # An empty supplement would read as "never shown in the whole match".
        raise SystemExit(f"No sample could be measured: {len(missing)} of {len(samples)} "
                         "differ in pixels from this machine's decode or were not found")
    result = rows(measured)
    result["samples_requested"] = len(samples)
    result["samples_not_pixel_identical"] = len(missing)
    args.output.write_text(json.dumps(result), encoding="utf-8")
    print(json.dumps({"rows": len(result["observations"]), "counts": result["counts"],
                      "samples_not_pixel_identical": len(missing)}))
    return 0


def main(argv: list[str] | None = None) -> int:
    return supplement_main(argv, __doc__.splitlines()[0], measure_frame, spike_rows)


if __name__ == "__main__":
    raise SystemExit(main())
