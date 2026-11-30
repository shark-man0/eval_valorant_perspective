"""Split each reference image's walkable floor into callout regions (development only).

Every callout of the game knowledge file (region, super region and world position) is
projected onto the reference image with the Map's minimap multipliers and snapped to the
nearest floor pixel. Each floor pixel goes to the callout nearest along the floor
(8-connected walking distance), so a wall is never crossed. Pixels off the floor take the
region of the nearest floor pixel, so a region boundary lies only where two regions meet,
never along a wall. For every pixel the distance to the nearest region boundary is kept.

The result is a proposal derived from public callout points, not a verified Zone
definition: it is reviewed visually and by the Map owner before any formal use.

Output per reference image: ``callout_cells_<reference_sha256>.npz`` with ``labels``
(int16, -1 for none) and ``boundary_px`` (float32), and one JSON index listing the
regions, the snapped seeds and the input hashes.
"""

from __future__ import annotations

import argparse
import hashlib
import heapq
import json
import math
from pathlib import Path

import cv2
import numpy as np

SCHEMA = "development_map_callout_cells_v1"
MAX_SNAP_PX = 40.0
STEPS = [(dy, dx, math.hypot(dy, dx)) for dy in (-1, 0, 1) for dx in (-1, 0, 1)
         if dy or dx]


def floor_mask(atlas: np.ndarray) -> np.ndarray:
    if atlas.ndim == 3 and atlas.shape[2] == 4:
        return atlas[:, :, 3] > 127
    raise ValueError("A reference image with a floor alpha channel is required")


def callout_cells(floor: np.ndarray, seeds: list[tuple[int, int]]) -> np.ndarray:
    """Label of the seed nearest along the floor, for every pixel (off-floor: nearest)."""
    height, width = floor.shape
    labels = np.full(floor.shape, -1, np.int32)
    cost = np.full(floor.shape, np.inf)
    heap: list[tuple[float, int, int, int]] = []
    for label, (y, x) in enumerate(seeds):
        cost[y, x] = 0.0
        labels[y, x] = label
        heap.append((0.0, y, x, label))
    heapq.heapify(heap)
    while heap:
        d, y, x, label = heapq.heappop(heap)
        if d > cost[y, x]:
            continue
        for dy, dx, step in STEPS:
            ny, nx = y + dy, x + dx
            if 0 <= ny < height and 0 <= nx < width and floor[ny, nx]:
                nd = d + step
                if nd < cost[ny, nx]:
                    cost[ny, nx] = nd
                    labels[ny, nx] = label
                    heapq.heappush(heap, (nd, ny, nx, label))
    reached = labels >= 0
    if not reached.any():
        raise ValueError("No floor pixel was reached")
    # Off-floor and unreached pixels: the label of the nearest reached pixel.
    _, nearest = cv2.distanceTransformWithLabels(
        (~reached).astype(np.uint8), cv2.DIST_L2, 5, labelType=cv2.DIST_LABEL_PIXEL)
    ys, xs = np.nonzero(reached)
    by_index = np.zeros(nearest.max() + 1, np.int32)
    # distanceTransformWithLabels numbers zero pixels in row-major order from 1.
    order = np.zeros(floor.shape, np.int32)
    order[ys, xs] = np.arange(1, len(ys) + 1)
    by_index[order[ys, xs]] = labels[ys, xs]
    return np.asarray(by_index[nearest], np.int16)


def boundary_distance(labels: np.ndarray) -> np.ndarray:
    edge = np.zeros(labels.shape, bool)
    edge[:, 1:] |= labels[:, 1:] != labels[:, :-1]
    edge[:, :-1] |= labels[:, 1:] != labels[:, :-1]
    edge[1:, :] |= labels[1:, :] != labels[:-1, :]
    edge[:-1, :] |= labels[1:, :] != labels[:-1, :]
    if not edge.any():
        return np.full(labels.shape, np.inf, np.float32)
    return cv2.distanceTransform((~edge).astype(np.uint8), cv2.DIST_L2, 5)


def build(atlas_path: Path, knowledge_row: list, reference_sha256: str,
          size_px: int = 1024) -> tuple[dict, np.ndarray, np.ndarray]:
    atlas = cv2.imread(str(atlas_path), cv2.IMREAD_UNCHANGED)
    if atlas is None or hashlib.sha256(atlas_path.read_bytes()).hexdigest() != reference_sha256:
        raise ValueError(f"Reference image {atlas_path} does not match {reference_sha256}")
    if atlas.shape[:2] != (size_px, size_px):
        raise ValueError("A square reference image of the minimap size is required")
    floor = floor_mask(atlas)
    map_id, name, _path, _sites, x_mult, y_mult, x_add, y_add, callouts = knowledge_row[:9]
    # Distance from every pixel to the nearest floor pixel, and which one it is.
    snap_dist, snap_index = cv2.distanceTransformWithLabels(
        (~floor).astype(np.uint8), cv2.DIST_L2, 5, labelType=cv2.DIST_LABEL_PIXEL)
    fy, fx = np.nonzero(floor)
    seeds, regions, skipped = [], [], []
    for region, super_region, x, y in callouts:
        u, v = (y * x_mult + x_add) * size_px, (x * y_mult + y_add) * size_px
        iu, iv = int(round(u)), int(round(v))
        label = f"{super_region} {region}"
        if not (0 <= iu < size_px and 0 <= iv < size_px):
            skipped.append({"name": label, "reason": "outside_image"})
            continue
        distance = float(snap_dist[iv, iu])
        if floor[iv, iu]:
            sy, sx = iv, iu
        else:
            k = int(snap_index[iv, iu]) - 1
            sy, sx = int(fy[k]), int(fx[k])
        if distance > MAX_SNAP_PX:
            skipped.append({"name": label, "reason": "far_from_floor",
                            "distance_px": round(distance, 1), "nearest_floor_px": [sx, sy]})
            continue
        seeds.append((sy, sx))
        regions.append({"name": label, "region": region, "super_region": super_region,
                        "projected_px": [round(u, 1), round(v, 1)],
                        "seed_px": [sx, sy], "snap_px": round(distance, 1)})
    labels = callout_cells(floor, seeds)
    # A callout that could not be placed would have taken part of the region around its
    # nearest floor pixel: that region's extent is unknown, so it is marked unreliable.
    for item in skipped:
        if "nearest_floor_px" in item:
            x, y = item["nearest_floor_px"]
            absorbed = int(labels[y, x])
            item["absorbed_by"] = regions[absorbed]["name"]
            regions[absorbed]["unreliable"] = True
    index = {"map_id": map_id, "map": name, "reference_sha256": reference_sha256,
             "regions": regions, "skipped": skipped}
    return index, labels, boundary_distance(labels)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--knowledge", type=Path, required=True)
    parser.add_argument("--atlas-dir", type=Path, required=True,
                        help="folder with atlas_<reference_sha256>.png reference images")
    parser.add_argument("--zones", type=Path, required=True,
                        help="Zone registry naming the map_id of each reference image")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    knowledge_bytes = args.knowledge.read_bytes()
    rows = {row[0]: row for row in json.loads(knowledge_bytes.decode("utf-8"))["maps"]}
    registry = json.loads(args.zones.read_text(encoding="utf-8"))
    args.output.mkdir(parents=True, exist_ok=True)
    maps = []
    for entry in registry["maps"]:
        atlas = args.atlas_dir / f"atlas_{entry['reference_sha256']}.png"
        if not atlas.exists():
            continue
        index, labels, boundary = build(atlas, rows[entry["map_id"]],
                                        entry["reference_sha256"])
        path = args.output / f"callout_cells_{entry['reference_sha256']}.npz"
        np.savez_compressed(path, labels=labels, boundary_px=boundary.astype(np.float32))
        index["cells_file"] = path.name
        index["cells_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        maps.append(index)
        print(index["map"], len(index["regions"]), "regions,", len(index["skipped"]), "skipped")
    result = {"schema": SCHEMA, "formal_outputs": 0, "verified": False,
              "knowledge_sha256": hashlib.sha256(knowledge_bytes).hexdigest(),
              "max_snap_px": MAX_SNAP_PX, "maps": maps}
    (args.output / "callout_cells_index.json").write_text(
        json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
