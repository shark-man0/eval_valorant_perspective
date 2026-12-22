"""Train the self-marker scorer from stored 5 Hz candidate patches (development only).

This is the learning loop for new recordings: extract candidates with
``extract_candidates.py``, then retrain here. No video is decoded again.

Labels, by round:

- **Round 0 (no model needed).** In every fifth frame (the strict test is slow) where
  exactly one candidate passes the strict closed-ring test of ``map_self_ring``, that
  candidate is positive and the other
  candidates of the frame are negative. Positives and negatives are copied with a
  teammate icon of the same frame pasted 6 to 12 pixels from the centre, so the scorer
  sees partly covered markers.
- **Round 1 (``--previous`` model).** Candidates are scored and tracked. A tracked
  candidate scoring at least 0.9 is positive, candidates 10 or more pixels from it are
  negative. Between two such frames at most 5 s apart whose positions lie within
  3 pixels (the player stood still), the candidate nearest that spot in each frame in
  between is positive: these are the covered markers the strict test cannot see.
- **Human labels (``--labels``)**, if given, replace any automatic label of the same
  candidate.

Recordings are split by name: ``--holdout`` recordings are never used for training and
only reported. The scorer is a two-hidden-layer perceptron trained with Adam in numpy.
"""

from __future__ import annotations

import argparse
import json
import math
import random
from pathlib import Path
from typing import Any

import numpy as np

from valorant_ai_coach.temporal.map_self_marker import (
    PATCH_RADIUS,
    MarkerModel,
    patch_features,
    save_model,
)
from valorant_ai_coach.temporal.map_self_ring import find_rings
from valorant_ai_coach.temporal.map_self_trajectory import Frame, TrackRules, track

STEP = 3072


def load(directory: Path) -> dict[str, np.ndarray]:
    parts = [np.load(p) for p in sorted(directory.glob("w*.npz")) if ".tmp" not in p.name]
    if not parts:
        raise SystemExit(f"No candidate windows in {directory}")
    data = {k: np.concatenate([p[k] for p in parts])
            for k in ("ticks", "counts", "centres", "patches")}
    order = np.argsort(data["ticks"], kind="stable")
    return {k: v[order] for k, v in data.items()}


def _paste(patch: np.ndarray, icon: np.ndarray, dx: int, dy: int, radius: int = 9,
           ) -> np.ndarray:
    out = patch.copy()
    c = PATCH_RADIUS
    yy, xx = np.mgrid[-radius:radius + 1, -radius:radius + 1]
    inside = np.hypot(xx, yy) <= radius - 0.5
    for oy, ox in zip(yy[inside], xx[inside], strict=True):
        ty, tx = c + dy + oy, c + dx + ox
        if 0 <= ty < out.shape[0] and 0 <= tx < out.shape[1]:
            out[ty, tx] = icon[c + oy, c + ox]
    return out


def _ring_centre(patch: np.ndarray) -> bool:
    return any(c.accepted and math.dist(c.center_roi_px, (PATCH_RADIUS, PATCH_RADIUS)) <= 3
               for c in find_rings(patch))


def round0(data: dict[str, np.ndarray], rng: random.Random, augment: int = 2,
           stride: int = 5) -> list[tuple[np.ndarray, int]]:
    rows: list[tuple[np.ndarray, int]] = []
    for f, count in enumerate(data["counts"]):
        if f % stride:
            continue
        count = int(count)
        ring = [c for c in range(count) if _ring_centre(data["patches"][f, c])]
        if len(ring) != 1:
            continue
        self_c = ring[0]
        others = [c for c in range(count) if math.dist(
            data["centres"][f, c, :2], data["centres"][f, self_c, :2]) > 6]
        rows.append((patch_features(data["patches"][f, self_c],
                                    float(data["centres"][f, self_c, 2])), 1))
        for c in others:
            rows.append((patch_features(data["patches"][f, c], float(data["centres"][f, c, 2])),
                         0))
        if not others:
            continue
        for label, target in [(1, self_c)] * augment + [(0, rng.choice(others))]:
            angle, distance = rng.uniform(0, math.tau), rng.uniform(6, 12)
            icon = data["patches"][f, rng.choice(others)]
            pasted = _paste(data["patches"][f, target], icon, int(distance * math.cos(angle)),
                            int(distance * math.sin(angle)))
            rows.append((patch_features(pasted, float(data["centres"][f, target, 2])), label))
    return rows


def round1(data: dict[str, np.ndarray], model: MarkerModel, rng: random.Random,
           ) -> list[tuple[np.ndarray, int]]:
    feats: dict[tuple[int, int], np.ndarray] = {}
    for f, count in enumerate(data["counts"]):
        for c in range(int(count)):
            feats[(f, c)] = patch_features(data["patches"][f, c], float(data["centres"][f, c, 2]))
    keys = list(feats)
    scores = dict(zip(keys, model.score(np.asarray([feats[k] for k in keys], np.float32))
                      .tolist(), strict=True)) if keys else {}
    frames = [Frame(int(t), [(float(data["centres"][f, c, 0]), float(data["centres"][f, c, 1]),
                              scores[(f, c)]) for c in range(int(data["counts"][f]))], 2.9)
              for f, t in enumerate(data["ticks"])]
    tracked = track(frames, STEP, TrackRules())
    confident = {r["index"]: (r["candidate"], r["roi_px"]) for r in tracked
                 if r.get("measured") and r["score"] >= 0.9}
    segment = {r["index"]: r["segment"] for r in tracked}
    rows: list[tuple[np.ndarray, int]] = []

    def negatives(f: int, spot: tuple[float, float], distance: float, k: int) -> None:
        far = [c for c in range(int(data["counts"][f]))
               if math.dist(data["centres"][f, c, :2], spot) >= distance]
        for c in rng.sample(far, min(k, len(far))):
            rows.append((feats[(f, c)], 0))

    for f, (c, spot) in confident.items():
        rows.append((feats[(f, c)], 1))
        negatives(f, spot, 10, 3)
    ordered = sorted(confident)
    for a, b in zip(ordered, ordered[1:], strict=False):
        pa, pb = confident[a][1], confident[b][1]
        if segment[a] != segment[b] or not 2 <= b - a <= 25 or math.dist(pa, pb) > 3:
            continue
        spot = ((pa[0] + pb[0]) / 2, (pa[1] + pb[1]) / 2)
        for f in range(a + 1, b):
            near = sorted((c for c in range(int(data["counts"][f]))
                           if math.dist(data["centres"][f, c, :2], spot) <= 4),
                          key=lambda c: math.dist(data["centres"][f, c, :2], spot))
            if near:
                rows.append((feats[(f, near[0])], 1))
            negatives(f, spot, 12, 2)
    return rows


def train(x: np.ndarray, y: np.ndarray, *, hidden: tuple[int, ...] = (64, 32),
          epochs: int = 30, batch: int = 512, rate: float = 1e-3, l2: float = 1e-4,
          seed: int = 0) -> tuple[np.ndarray, np.ndarray, list[np.ndarray], list[np.ndarray],
                                  dict[str, Any]]:
    rng = np.random.default_rng(seed)
    mean = x.mean(axis=0)
    scale = x.std(axis=0)
    scale[scale < 1e-6] = 1.0
    z = x
    z -= mean
    z /= scale
    order = rng.permutation(len(z))
    cut = max(1, len(z) // 10)
    val, fit = order[:cut], order[cut:]
    sizes = [z.shape[1], *hidden, 1]
    weights = [rng.normal(0, math.sqrt(2 / a), (a, b)).astype(np.float32)
               for a, b in zip(sizes, sizes[1:], strict=False)]
    biases = [np.zeros(b, np.float32) for b in sizes[1:]]
    moments = [[np.zeros_like(p), np.zeros_like(p)] for p in weights + biases]
    step = 0

    def forward(batch_x: np.ndarray) -> list[np.ndarray]:
        acts = [batch_x]
        for i, (w, b) in enumerate(zip(weights, biases, strict=True)):
            h = acts[-1] @ w + b
            acts.append(np.maximum(h, 0) if i < len(weights) - 1 else h)
        return acts

    def loss(idx: np.ndarray) -> float:
        logits = forward(z[idx])[-1][:, 0]
        p = 1 / (1 + np.exp(-np.clip(logits, -40, 40)))
        t = y[idx]
        return float(-np.mean(t * np.log(p + 1e-7) + (1 - t) * np.log(1 - p + 1e-7)))

    best: tuple[float, list[np.ndarray], list[np.ndarray]] | None = None
    for _ in range(epochs):
        rng.shuffle(fit)
        for start in range(0, len(fit), batch):
            idx = fit[start:start + batch]
            acts = forward(z[idx])
            p = 1 / (1 + np.exp(-np.clip(acts[-1][:, 0], -40, 40)))
            grad = ((p - y[idx]) / len(idx))[:, None].astype(np.float32)
            grads_w: list[np.ndarray] = []
            grads_b: list[np.ndarray] = []
            for i in range(len(weights) - 1, -1, -1):
                grads_w.insert(0, acts[i].T @ grad + l2 * weights[i])
                grads_b.insert(0, grad.sum(axis=0))
                if i:
                    grad = (grad @ weights[i].T) * (acts[i] > 0)
            step += 1
            for k, (param, g) in enumerate(zip(weights + biases, grads_w + grads_b,
                                               strict=True)):
                m, v = moments[k]
                m[:] = 0.9 * m + 0.1 * g
                v[:] = 0.999 * v + 0.001 * g * g
                param -= rate * (m / (1 - 0.9 ** step)) / (
                    np.sqrt(v / (1 - 0.999 ** step)) + 1e-8)
        current = loss(val)
        if best is None or current < best[0]:
            best = (current, [w.copy() for w in weights], [b.copy() for b in biases])
    assert best is not None
    return (mean.astype(np.float32), scale.astype(np.float32), best[1], best[2],
            {"validation_log_loss": round(best[0], 5), "rows": len(z)})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--candidates", type=Path, nargs="+", required=True,
                        help="Candidate directories of training recordings")
    parser.add_argument("--previous", type=Path, help="Model for round-1 labels")
    parser.add_argument("--labels", type=Path, help="Human labels JSON (optional)")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--cache", type=Path, help="Keep per-recording labelled rows here")
    parser.add_argument("--include-round0", action="store_true",
                        help="With --previous, also train on cached round-0 rows")
    parser.add_argument("--harvest-only", action="store_true",
                        help="Only fill the cache (recordings can run in parallel)")
    args = parser.parse_args(argv)
    previous = MarkerModel.load(args.previous) if args.previous else None
    per: dict[str, int] = {}
    tag = f"r1_{previous.sha256[:12]}" if previous else "r0"
    xs: list[np.ndarray] = []
    ys: list[np.ndarray] = []

    def arrays(got: list[tuple[np.ndarray, int]]) -> tuple[np.ndarray, np.ndarray]:
        if not got:
            return np.zeros((0, 0), np.float32), np.zeros(0, np.int8)
        return (np.asarray([g[0] for g in got], np.float32),
                np.asarray([g[1] for g in got], np.int8))

    for directory in args.candidates:
        cached = args.cache / f"{directory.name}.{tag}.npz" if args.cache else None
        if cached is not None and cached.exists():
            with np.load(cached) as z:
                x_rec, y_rec = z["x"], z["y"]
        else:
            data = load(directory)
            rng_rec = random.Random(f"{args.seed}:{directory.name}")
            x_rec, y_rec = arrays(round1(data, previous, rng_rec) if previous
                                  else round0(data, rng_rec))
            if cached is not None:
                cached.parent.mkdir(parents=True, exist_ok=True)
                with cached.open("wb") as handle:
                    np.savez_compressed(handle, x=x_rec, y=y_rec)
        per[directory.name] = len(y_rec)
        if args.harvest_only:
            continue
        if len(y_rec):
            xs.append(x_rec)
            ys.append(y_rec)
        zero = args.cache / f"{directory.name}.r0.npz" if args.cache else None
        if previous and args.include_round0 and zero is not None and zero.exists():
            with np.load(zero) as z:
                xs.append(z["x"])
                ys.append(z["y"])
    if args.harvest_only:
        print(json.dumps(per))
        return 0
    if args.labels:
        human = json.loads(args.labels.read_text(encoding="utf-8"))
        extra = []
        for item in human.get("labels", []):
            data = load(Path(item["candidates"]))
            f = int(np.searchsorted(data["ticks"], int(item["native_pts_tick"])))
            if f < len(data["ticks"]) and int(data["ticks"][f]) == int(item["native_pts_tick"]):
                c = int(item["candidate"])
                extra.append((patch_features(data["patches"][f, c],
                                             float(data["centres"][f, c, 2])),
                              int(bool(item["is_self"]))))
        if extra:
            x_h, y_h = arrays(extra)
            xs.append(x_h)
            ys.append(y_h)
    if not ys:
        raise SystemExit("No labelled candidates")
    x = np.concatenate(xs).astype(np.float32, copy=False)
    del xs
    y = np.concatenate(ys).astype(np.float32)
    mean, scale, weights, biases, info = train(x, y, seed=args.seed)
    save_model(args.output, mean=mean, scale=scale, weights=weights, biases=biases,
               trained_on=np.asarray(sorted(per)), label_round=np.asarray(
                   1 if previous else 0), previous_sha256=np.asarray(
                   previous.sha256 if previous else ""),
               positives=np.asarray(int(y.sum())), negatives=np.asarray(int(len(y) - y.sum())))
    print(json.dumps({"rows": int(len(y)), "positives": int(y.sum()), **info,
                      "per_recording": per}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
