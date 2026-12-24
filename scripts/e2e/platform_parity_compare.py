"""Compare two results of ``platform_parity_record.py`` item by item (Issue #36).

Differences are sorted by what they mean. ``meaning`` is a different reading, state, time,
event or decision, or a value that only one side has. ``number`` is a decimal value outside
the tolerance. ``rounding`` lies inside it. ``pixels`` and ``encoded`` are content hashes of
decoded pictures and of the files they were written to: they say that the material differs,
the other kinds say whether that mattered. Nothing is judged by these rules to be correct.
"""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np

STAGES = ("opencv_frames", "ffmpeg_frames", "second_features", "timeline", "application",
          "rules")
KINDS = ("meaning", "number", "rounding", "pixels", "encoded")
FAILING = frozenset({"meaning", "number"})
# Scores and distances are rounded to 3-6 places by the code that writes most of them.
TOLERANCE = 1e-3
# New in every run, also on one machine: random identifiers, clock times and hashes of them.
# Only their number and presence are compared.
VOLATILE = frozenset({
    "acquisition_id", "native_epoch", "sample_sha256", "observation_id", "sample_ref",
    "sample_refs", "event_candidates", "evidence_refs", "evidence_ids", "created_at",
})
PIXELS = ("pixel_sha256",)
ENCODED = ("image_sha256", "acquired_frame_sha256")


@dataclass(frozen=True, slots=True)
class Difference:
    kind: str
    path: str
    left: Any
    right: Any


def _kind(name: str, left: Any, right: Any) -> str:
    if isinstance(left, str) and isinstance(right, str):
        if name.endswith(PIXELS):
            return "pixels"
        if name.endswith(ENCODED):
            return "encoded"
    numbers = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (left, right))
    if numbers and (isinstance(left, float) or isinstance(right, float)):
        near = math.isclose(left, right, rel_tol=TOLERANCE, abs_tol=TOLERANCE)
        return "rounding" if near else "number"
    return "meaning"


def differences(left: Any, right: Any, path: str = "", name: str = "") -> Iterator[Difference]:
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(left.keys() | right.keys()):
            here = f"{path}.{key}" if path else key
            if key not in left or key not in right:
                yield Difference("meaning", here, left.get(key, "<missing>"),
                                 right.get(key, "<missing>"))
            else:
                yield from differences(left[key], right[key], here, key)
    elif isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            yield Difference("meaning", f"{path}.length", len(left), len(right))
        for index, (a, b) in enumerate(zip(left, right, strict=False)):
            yield from differences(a, b, f"{path}[{index}]", name)
    elif type(left) is not type(right) and not (
            isinstance(left, (int, float)) and isinstance(right, (int, float))
            and not isinstance(left, bool) and not isinstance(right, bool)):
        yield Difference("meaning", path, left, right)
    elif left != right and not (name in VOLATILE and isinstance(left, str)):
        yield Difference(_kind(name, left, right), path, left, right)


def leaves(value: Any) -> int:
    if isinstance(value, dict):
        return sum(leaves(child) for child in value.values())
    if isinstance(value, list):
        return sum(leaves(child) for child in value)
    return 1


def _load(path: Path) -> dict[str, Any]:
    document: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return document


def picture_differences(left: Path, right: Path) -> list[dict[str, Any]]:
    """How far apart the kept decoded pictures are, in levels of 0-255."""
    result = []
    for path in sorted(left.glob("*.png")):
        a, b = cv2.imread(str(path)), cv2.imread(str(right / path.name))
        if a is None or b is None or a.shape != b.shape:
            result.append({"picture": path.name, "comparable": False})
            continue
        delta = cv2.absdiff(a, b)
        result.append({"picture": path.name, "comparable": True, "largest": int(delta.max()),
                       "mean": round(float(delta.mean()), 5),
                       "changed_share": round(float(np.count_nonzero(delta) / delta.size), 5)})
    return result


def compare(left: Path, right: Path) -> dict[str, Any]:
    environments = [_load(folder / "environment.json") for folder in (left, right)]
    if environments[0]["input"] != environments[1]["input"]:
        raise ValueError("The two results were made from different inputs")
    stages: dict[str, Any] = {}
    for stage in STAGES:
        paths = [folder / f"{stage}.json" for folder in (left, right)]
        if not all(path.is_file() for path in paths):
            stages[stage] = {"compared": 0, "failed": True, "reason": "stage did not finish",
                             "finished": [path.is_file() for path in paths]}
            continue
        documents = [_load(path) for path in paths]
        found = list(differences(documents[0]["values"], documents[1]["values"]))
        counts = Counter(item.kind for item in found)
        stages[stage] = {
            "compared": leaves(documents[0]["values"]),
            "failed": any(counts[kind] for kind in FAILING),
            "seconds": [document["seconds"] for document in documents],
            "counts": {kind: counts[kind] for kind in KINDS},
            "largest_rounding": max((abs(item.left - item.right) for item in found
                                     if item.kind == "rounding"), default=0.0),
            "differences": [vars_of(item) for item in found],
        }
    return {"failed": any(stage["failed"] for stage in stages.values()),
            "tolerance": TOLERANCE,
            "environments": [item["environment"] for item in environments],
            "stages": stages, "pictures": picture_differences(left, right)}


def vars_of(item: Difference) -> dict[str, Any]:
    return {"kind": item.kind, "path": item.path, "left": item.left, "right": item.right}


def _short(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False).replace("|", "\\|")
    return text if len(text) <= 60 else text[:57] + "..."


def markdown(report: dict[str, Any], names: tuple[str, str], shown: int = 20) -> str:
    lines = [f"## {names[0]} と {names[1]} の解析結果の比較: "
             + ("**差あり**" if report["failed"] else "一致"), "",
             "| 段階 | 比べた値 | 読み取り・判定の差 | 数値の差 | 丸めの差 | 画素の差 "
             f"| 保存ファイルの差 | 秒（{names[0]} / {names[1]}） |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for name, stage in report["stages"].items():
        if "counts" not in stage:
            lines.append(f"| {name} | 0 | 途中で止まった | | | | | |")
            continue
        counts = " | ".join(str(stage["counts"][kind]) for kind in KINDS)
        lines.append(f"| {name} | {stage['compared']} | {counts} | "
                     f"{stage['seconds'][0]} / {stage['seconds'][1]} |")
    lines += ["", "| 環境 | " + " | ".join(names) + " |", "|---|---|---|"]
    for key in ("system", "machine", "python", "packages", "ffmpeg", "opencv_threads"):
        values = [_short(item[key]) for item in report["environments"]]
        lines.append(f"| {key} | {values[0]} | {values[1]} |")
    for picture in report["pictures"]:
        lines.append(f"| {picture['picture']} | {_short(picture)} | |")
    failing = [(name, item) for name, stage in report["stages"].items()
               for item in stage.get("differences", ()) if item["kind"] in FAILING]
    if failing:
        lines += ["", f"### 差の内訳（{len(failing)}件のうち先頭{min(shown, len(failing))}件）", "",
                  f"| 段階 | 種類 | 場所 | {names[0]} | {names[1]} |", "|---|---|---|---|---|"]
        lines += [f"| {name} | {item['kind']} | {item['path']} | {_short(item['left'])} "
                  f"| {_short(item['right'])} |" for name, item in failing[:shown]]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left", type=Path)
    parser.add_argument("right", type=Path)
    parser.add_argument("--names", nargs=2, default=("left", "right"))
    parser.add_argument("--output", type=Path, help="new JSON file with every difference")
    parser.add_argument("--summary", type=Path, help="append the Markdown table to this file")
    args = parser.parse_args()
    report = compare(args.left, args.right)
    text = markdown(report, (args.names[0], args.names[1]))
    if args.output:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n",
                               encoding="utf-8")
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write(text)
    print(text)
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
