"""Keyframe readings for the per-round side and spike plant (development only).

Decodes only the recording's keyframes (one per second) and writes, per keyframe, the
native PTS tick, the top-bar planted-spike reading (``knowledge.top_bar``), the
spike-coloured blobs on the minimap (``temporal.round_context.gold_blobs``) and the
minimap placement: the Map pass's registration mode against the official map image
(``map_canonical_pass.RegistrationModes``), fitted with ``PublicMapPixels`` on a subset
of keyframes and checked on every keyframe by floor agreement.

The output is JSON lines (gzip): a header with the source SHA-256, the native start
tick and time base, the map, the reference image and the placement homographies, then
one line per keyframe. ``python -m valorant_ai_coach.temporal.round_context`` joins it
to the common timeline. The H.264 keyframe decode is bit-exact; the RGB conversion is
PyAV's, so pixels are not claimed identical to the timeline's samples.

    python scripts/round_context/extract_minimap_features.py --video V.mp4 \
        --source-id personal_20261021_005 --reference lotus.png --map-id <uuid> \
        --scratch /tmp/rc --out personal_20261021_005.jsonl.gz

The work folder keeps the decoded crops, so a run with ``--budget`` can stop and be
resumed (exit status 3 means: run again). ``--reference-rotation`` restores the official
image geometry of a reference that was stored rotated (``cw90``, ``ccw90`` or ``180``).
PyAV is a development dependency of this script only.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import shutil
import tempfile
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from valorant_ai_coach.knowledge.top_bar import spike_icon_shape, spike_planted_indicator
from valorant_ai_coach.temporal.map_canonical_pass import (
    ROI_1080P,
    RegistrationModes,
    to_reference,
)
from valorant_ai_coach.temporal.public_map_pixels import PublicMapPixels
from valorant_ai_coach.temporal.round_context import (
    FEATURES_SCHEMA,
    gold_blobs,
    red_blobs,
    ring_features,
)

EXTRACTOR_VERSION = "minimap_features_v3"
LAYOUT = Path(__file__).resolve().parents[2] / "config" / "hud_layout_1080p_v3.json"
TOP_BAR_ROI = (385, 0, 1540, 100)
FIT_EVERY = 5  # keyframes between registration fits
ROTATIONS = {"0": None, "cw90": cv2.ROTATE_90_CLOCKWISE,
             "ccw90": cv2.ROTATE_90_COUNTERCLOCKWISE, "180": cv2.ROTATE_180}


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 22), b""):
            digest.update(block)
    return digest.hexdigest()


def reference_image(path: Path, rotation: str) -> np.ndarray:
    image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
    if image is None or image.ndim != 3:
        raise SystemExit(f"Unreadable reference image {path}")
    turn = ROTATIONS[rotation]
    return image if turn is None else cv2.rotate(image, turn)


def projector(image: np.ndarray, map_id: str, folder: Path) -> PublicMapPixels:
    ok, data = cv2.imencode(".png", image)
    if not ok:
        raise SystemExit("Reference image could not be encoded")
    (folder / "reference.png").write_bytes(data.tobytes())
    (folder / "index.json").write_text(json.dumps({
        "catalog_version": "round_context_single_reference",
        "maps": [{"id": map_id, "name": map_id, "reference": "reference.png"}],
    }), encoding="utf-8")
    return PublicMapPixels(folder / "index.json", LAYOUT)


def read_roi(path: Path) -> np.ndarray:
    roi = cv2.imread(str(path))
    if roi is None:
        raise SystemExit(f"Scratch crop missing: {path}")
    return np.asarray(roi, dtype=np.uint8)


def frame_fit(matcher: PublicMapPixels, roi: np.ndarray) -> np.ndarray | None:
    canvas = np.zeros((1080, 1920, 3), np.uint8)
    left, top, right, bottom = ROI_1080P
    canvas[top:bottom, left:right] = roi
    candidates = matcher.inspect_exact(canvas)["raw"]["map_name_candidates"]
    if len(candidates) != 1 or candidates[0]["fit_residual_p95_reference_px"] > 8:
        return None
    return np.asarray(candidates[0]["reference_to_roi_homography_candidate"], dtype=float)


def decode(video: Path, work: Path, budget: float) -> bool:
    """Append keyframe rows to ``work/rows.jsonl`` and crops to ``work/crops``.

    Resumes after the last written keyframe and stops after ``budget`` seconds; returns
    True when the whole file has been decoded.
    """
    import av  # development-time dependency of this script only

    began = time.perf_counter()
    crops = work / "crops"
    crops.mkdir(exist_ok=True)
    rows_path = work / "rows.jsonl"
    done = [json.loads(line) for line in rows_path.open(encoding="utf-8")] \
        if rows_path.exists() else []
    last = done[-1]["pts"] if done else None
    # Binary video container, not text: open the file in binary mode and hand the
    # handle to PyAV (same convention as scripts/knowledge/extract_second_features.py).
    open_container = av.open
    with video.open("rb") as raw, open_container(raw) as container, \
            rows_path.open("a", encoding="utf-8") as out:
        stream = container.streams.video[0]
        stream.codec_context.skip_frame = "NONKEY"
        start = int(stream.start_time or 0)
        base = Fraction(stream.time_base)
        (work / "stream.json").write_text(json.dumps(
            {"start_pts_tick": start, "time_base": f"{base.numerator}/{base.denominator}"}),
            encoding="utf-8")
        if last is not None:
            container.seek(int(last), stream=stream, backward=True, any_frame=False)
        decode_video = container.decode  # binary video frames, not text
        for frame in decode_video(stream):
            if last is not None and int(frame.pts) <= last:
                continue
            image = frame.to_ndarray(format="bgr24")
            if image.shape[:2] != (1080, 1920):
                image = cv2.resize(image, (1920, 1080), interpolation=cv2.INTER_AREA)
            x0, y0, x1, y1 = TOP_BAR_ROI
            _, fraction = spike_planted_indicator(image[y0:y1, x0:x1])
            icon = spike_icon_shape(image[y0:y1, x0:x1])
            left, top, right, bottom = ROI_1080P
            roi = np.ascontiguousarray(image[top:bottom, left:right])
            cv2.imwrite(str(crops / f"{int(frame.pts)}.png"), roi)
            out.write(json.dumps({"pts": int(frame.pts), "planted_fraction": round(fraction, 4),
                                  "icon": list(icon),
                                  "gold": [list(g) for g in gold_blobs(roi)],
                                  "red": [list(g) for g in red_blobs(roi)],
                                  "red_ring": [list(ring_features(roi, g[0], g[1]))
                                               for g in red_blobs(roi)]}) + "\n")
            if time.perf_counter() - began > budget:
                return False
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--source-id", required=True)
    parser.add_argument("--expected-sha256", help="refuse a source with other bytes")
    parser.add_argument("--reference", type=Path, help="official map image of the recording")
    parser.add_argument("--reference-rotation", choices=sorted(ROTATIONS), default="0")
    parser.add_argument("--map-id", help="map UUID of the reference")
    parser.add_argument("--scratch", type=Path, required=True,
                        help="work folder; a rerun resumes from it")
    parser.add_argument("--budget", type=float, default=float("inf"),
                        help="stop after about this many seconds (rerun to resume)")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    began = time.perf_counter()
    work = args.scratch / args.source_id
    work.mkdir(parents=True, exist_ok=True)
    sha_path = work / "source_sha256.txt"
    if not sha_path.exists():
        sha_path.write_text(file_sha256(args.video), encoding="utf-8")
        if time.perf_counter() - began > args.budget / 2:
            print(json.dumps({"source_id": args.source_id, "stage": "hashed"}))
            return 3
    source_sha = sha_path.read_text(encoding="utf-8").strip()
    if args.expected_sha256 and source_sha != args.expected_sha256:
        raise SystemExit("Source bytes differ from the catalog")
    if not (work / "decoded").exists():
        remaining = args.budget - (time.perf_counter() - began)
        if not decode(args.video, work, remaining):
            rows = sum(1 for _ in (work / "rows.jsonl").open(encoding="utf-8"))
            print(json.dumps({"source_id": args.source_id, "stage": "decoding",
                              "keyframes": rows}))
            return 3
        (work / "decoded").write_text("", encoding="utf-8")
    stream = json.loads((work / "stream.json").read_text(encoding="utf-8"))
    rows = [json.loads(line) for line in (work / "rows.jsonl").open(encoding="utf-8")]
    header: dict[str, Any] = {
        "schema": FEATURES_SCHEMA, "extractor": EXTRACTOR_VERSION,
        "source_id": args.source_id, "source_sha256": source_sha,
        "start_pts_tick": stream["start_pts_tick"], "time_base": stream["time_base"],
        "keyframes": len(rows), "map_id": None, "reference_size": None, "modes": [],
        "mode_support": [], "decode": "pyav_keyframes_bgr24",
        "pixels_identical_to_timeline": "not_checked", "formal_outputs": 0,
    }
    if args.reference is not None and args.map_id:
        image = reference_image(args.reference, args.reference_rotation)
        header.update({
            "map_id": args.map_id.lower(), "reference_file_sha256": file_sha256(args.reference),
            "reference_rotation": args.reference_rotation,
            "reference_pixel_sha256": hashlib.sha256(image.tobytes()).hexdigest(),
            "reference_size": [int(image.shape[1]), int(image.shape[0])],
        })
        with tempfile.TemporaryDirectory() as folder:
            matcher = projector(image, args.map_id.lower(), Path(folder))
            fits = []
            for row in rows[::FIT_EVERY]:
                fit = frame_fit(matcher, read_roi(work / "crops" / f"{row['pts']}.png"))
                if fit is not None:
                    fits.append(fit)
        modes = RegistrationModes.from_fits(args.map_id.lower(), header["reference_pixel_sha256"],
                                            image, fits)
        header.update({"fits": len(fits), "fit_attempts": len(rows[::FIT_EVERY]),
                       "modes": [m.tolist() for m in modes.modes],
                       "mode_support": list(modes.support)})
        for row in rows:
            verified = modes.verify(read_roi(work / "crops" / f"{row['pts']}.png"))
            row["mode"] = None if verified is None else int(verified[0])
            if verified is not None:
                row["mode_iou"] = [round(verified[1], 3), round(verified[2], 3)]
                matrix = modes.modes[int(verified[0])]
                for key in ("gold", "red"):
                    for blob in row[key]:
                        distance = modes.distance_to_floor(to_reference(matrix, blob[:2]))
                        blob.append(None if distance == float("inf") else round(distance, 1))
    for row in rows:
        # Blob lists: x, y, area, width, height, floor distance (None: not measured),
        # then for red blobs the ring saturation share and the red count.
        for key in ("gold", "red"):
            for blob in row[key]:
                if len(blob) == 5:
                    blob.append(None)
        for blob, ring in zip(row["red"], row.pop("red_ring", []), strict=True):
            blob.extend(ring)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    partial = args.out.with_name(args.out.name + ".part")
    with gzip.open(partial, "wt", encoding="utf-8") as handle:
        handle.write(json.dumps(header) + "\n")
        for row in rows:
            handle.write(json.dumps(row) + "\n")
    partial.replace(args.out)
    shutil.rmtree(work)
    print(json.dumps({k: header[k] for k in ("source_id", "keyframes", "map_id",
                                             "mode_support")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
