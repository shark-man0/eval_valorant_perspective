"""Train the network that tells an enemy player from other red lines.

    python scripts/knowledge/build_enemy_outline_model.py --labels labels_PRIVATE.npz \
        --out ~/valorant_knowledge_cache

``labels_PRIVATE.npz`` holds ``patches`` (N, 64, 64, 3; BGR, made by
``visual.enemy_outline.patch``), ``labels`` (N; 1: an enemy player) and ``recordings`` (N;
which recording each came from). Use DEVELOPMENT recordings only. The patches and the weights
come from recordings of VALORANT and must not be committed.

Training needs scikit-learn, which the application itself does not use. With
``--cross-validate`` every recording is judged by a network that never saw it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from valorant_ai_coach.visual.enemy_outline import MANIFEST_NAME, PATCH, WEIGHTS_NAME, features

COPIES = 3  # changed copies of every patch
HIDDEN = 48
SEED = 0


def changed(patch: np.ndarray, random: np.random.Generator) -> np.ndarray:
    """The patch turned, scaled, moved, mirrored and brightened a little."""
    middle = PATCH / 2
    move = cv2.getRotationMatrix2D(
        (middle, middle), random.uniform(-8, 8), random.uniform(0.8, 1.2))
    move[:, 2] += random.uniform(-5, 5, 2)
    image = cv2.warpAffine(patch, move, (PATCH, PATCH), borderMode=cv2.BORDER_REPLICATE)
    if random.random() < 0.5:
        image = image[:, ::-1]
    bright = image.astype(np.float32) * random.uniform(0.8, 1.2) + random.uniform(-12, 12)
    return np.clip(bright, 0, 255).astype(np.uint8)


def train(patches: np.ndarray, labels: np.ndarray) -> dict[str, np.ndarray]:
    from sklearn.neural_network import MLPClassifier
    from sklearn.preprocessing import StandardScaler

    random = np.random.default_rng(SEED)
    rows = [features(patch) for patch in patches]
    rows += [features(changed(patch, random)) for _ in range(COPIES) for patch in patches]
    scaler = StandardScaler().fit(np.array(rows))
    network = MLPClassifier((HIDDEN,), alpha=10, max_iter=25, batch_size=400, random_state=SEED)
    network.fit(scaler.transform(np.array(rows)), np.tile(labels, COPIES + 1))
    weights: dict[str, Any] = {
        "mean": scaler.mean_, "scale": scaler.scale_,
        "hidden": network.coefs_[0], "hidden_bias": network.intercepts_[0],
        "output": network.coefs_[1][:, 0], "output_bias": network.intercepts_[1][0],
    }
    return {name: np.asarray(value, np.float32) for name, value in weights.items()}


def judge(weights: dict[str, np.ndarray], patches: np.ndarray) -> np.ndarray:
    rows = np.array([features(patch) for patch in patches])
    hidden = (rows - weights["mean"]) / weights["scale"] @ weights["hidden"]
    return np.maximum(hidden + weights["hidden_bias"], 0) @ weights["output"] \
        + weights["output_bias"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="the private knowledge cache")
    parser.add_argument("--cross-validate", type=int, default=0, metavar="PARTS")
    args = parser.parse_args()
    with np.load(args.labels, allow_pickle=False) as data:
        patches, labels, recordings = data["patches"], data["labels"], data["recordings"]
    names = sorted(set(recordings.tolist()))
    if args.cross_validate:
        scores = np.zeros(len(labels))
        for part in range(args.cross_validate):
            held = np.isin(recordings, names[part::args.cross_validate])
            scores[held] = judge(train(patches[~held], labels[~held]), patches[held])
        print(json.dumps({
            "patches": len(labels), "enemies": int(labels.sum()),
            "wrongly_found": int(((scores > 0) & (labels == 0)).sum()),
            "missed": int(((scores <= 0) & (labels == 1)).sum())}))
    weights = args.out / WEIGHTS_NAME
    partial = weights.with_name("partial-" + weights.name)
    np.savez_compressed(partial, **train(patches, labels))  # type: ignore[arg-type]
    os.replace(partial, weights)
    (args.out / MANIFEST_NAME).write_text(json.dumps({
        "sha256": hashlib.sha256(weights.read_bytes()).hexdigest(),
        "labels_sha256": hashlib.sha256(args.labels.read_bytes()).hexdigest(),
        "patches": len(labels), "enemies": int(labels.sum()), "recordings": names,
    }, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
