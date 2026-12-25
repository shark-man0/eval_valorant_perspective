"""Compare two results of ``platform_parity_record.py`` item by item (Issue #36).

Differences are sorted by what they mean. ``meaning`` is a different reading, state, time,
event or decision, or a value that only one side has. ``number`` is a decimal value outside
the tolerance. ``rounding`` lies inside it. ``pixels`` and ``encoded`` are content hashes of
decoded pictures and of the files they were written to: they say that the material differs,
the other kinds say whether that mattered. ``identity`` is a fingerprint that is only valid
on the machine that made it. Nothing is judged by these rules to be correct.
"""

from __future__ import annotations

import argparse
import json
import math
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np

STAGES = ("opencv_frames", "ffmpeg_frames", "same_pixels", "second_features", "timeline",
          "application", "rules")
KINDS = ("meaning", "number", "rounding", "pixels", "encoded", "identity")
FAILING = ("meaning", "number")
# Pictures before their conversion to RGB; H.264 defines them to the last bit.
DECODED = ".decoded_pixel_sha256"
# Scores and distances are rounded to 3-6 places by the code that writes most of them.
TOLERANCE = 1e-3
# New in every run, also on one machine: random identifiers, clock times and hashes of them.
# Only their number and presence are compared.
VOLATILE = frozenset({
    "acquisition_id", "native_epoch", "sample_sha256", "observation_id", "sample_ref",
    "sample_refs", "event_candidates", "evidence_refs", "evidence_ids", "created_at",
})
PIXELS = ("pixel_sha256",)
ENVIRONMENT = ("system", "machine", "python", "packages", "ffmpeg", "opencv_build",
               "opencv_threads")
ENCODED = ("image_sha256", "acquired_frame_sha256")
# They let one machine resume its own unfinished analysis: the first contains the folder and
# the modification time of the recording, the second Windows path spelling and file order.
IDENTITIES = frozenset({"source_fingerprint", "config_fingerprint"})
# A whole number that is a measurement (points that the motion tracker followed), no reading.
MEASURED_COUNTS = frozenset({"tracked"})
# Stages that no video decoder takes part in.
WITHOUT_VIDEO = ("same_pixels", "rules")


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
        if name in IDENTITIES:
            return "identity"
    numbers = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (left, right))
    if numbers and (isinstance(left, float) or isinstance(right, float)
                    or name in MEASURED_COUNTS):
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


def places(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Differences of the same kind of value put together, list positions left out."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in found:
        place = re.sub(r"\[\d+\]", "[]", item["path"])
        groups.setdefault((item["kind"], place), []).append(item)
    result = []
    for (kind, place), items in groups.items():
        gaps = [abs(item["left"] - item["right"]) if kind in ("number", "rounding") else 0.0
                for item in items]
        example = items[gaps.index(max(gaps))]
        result.append({"kind": kind, "place": place, "count": len(items),
                       "largest": round(max(gaps), 6),
                       "left": example["left"], "right": example["right"]})
    return sorted(result, key=lambda row: (KINDS.index(row["kind"]), -row["count"]))


def compare(left: Path, right: Path, video_differs: bool = False) -> dict[str, Any]:
    """``video_differs``: the machines are known to turn decoded video into other pixels.

    What follows from those pixels is then only reported; a difference that starts anywhere
    else (the H.264 decoder, the arithmetic of the readers, the rules) still fails.
    """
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
            "failed": any(counts[kind] for kind in FAILING) and (
                not video_differs or stage in WITHOUT_VIDEO),
            "seconds": [document["seconds"] for document in documents],
            "counts": {kind: counts[kind] for kind in KINDS},
            "largest_rounding": max((abs(item.left - item.right) for item in found
                                     if item.kind == "rounding"), default=0.0),
            "places": places([asdict(item) for item in found]),
            "differences": [asdict(item) for item in found],
        }
    decoder = [item["path"] for item in stages["ffmpeg_frames"].get("differences", ())
               if item["path"].endswith(DECODED)]
    return {"failed": bool(decoder) or any(stage["failed"] for stage in stages.values()),
            "decoder_differences": decoder,
            "video_differs": video_differs, "tolerance": TOLERANCE,
            "environments": [item["environment"] for item in environments],
            "stages": stages, "pictures": picture_differences(left, right)}


def _short(value: Any, limit: int = 60) -> str:
    text = json.dumps(value, ensure_ascii=False).replace("|", "\\|")
    return text if len(text) <= limit else text[:limit - 3] + "..."


def verdict(report: dict[str, Any]) -> str:
    """A match only when every stage finished and no reading, state or number differs."""
    counts: Counter[str] = Counter()
    for stage in report["stages"].values():
        if "counts" not in stage:
            return "**比較できない段階あり**"
        counts.update(stage["counts"])
    if report["decoder_differences"]:
        return "**動画の復号に差あり**"
    if counts["meaning"]:
        return "**読み取り・判定に差あり**"
    if counts["number"]:
        return "読み取り・判定は一致、**測定値に差あり**"
    return "一致"


def markdown(report: dict[str, Any], names: tuple[str, str], shown: int = 15) -> str:
    left, right = names
    lines = [f"## {left} と {right} の解析結果の比較: {verdict(report)}", "",
             "| 段階 | 比べた値 | 読み取り・判定の差 | 数値の差 | 丸めの差 | 画素の差 "
             f"| 保存ファイルの差 | 端末ごとの指紋の差 | 秒（{left} / {right}） |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for name, stage in report["stages"].items():
        if "counts" not in stage:
            lines.append(f"| {name} | 0 | 途中で止まった | | | | | | |")
            continue
        counts = " | ".join(str(stage["counts"][kind]) for kind in KINDS)
        lines.append(f"| {name} | {stage['compared']} | {counts} | "
                     f"{stage['seconds'][0]} / {stage['seconds'][1]} |")
    lines += ["", f"| 環境 | {left} | {right} |", "|---|---|---|"]
    for key in ENVIRONMENT:
        values = [_short(item.get(key), 200) for item in report["environments"]]
        lines.append(f"| {key} | {values[0]} | {values[1]} |")
    if report["pictures"]:
        lines += ["", "| 残した画像 | 最大の差（0〜255） | 平均の差 | 違う画素値の割合 |",
                  "|---|---:|---:|---:|"]
        lines += [f"| {item['picture']} | {item['largest']} | {item['mean']} "
                  f"| {item['changed_share']} |" if item["comparable"] else
                  f"| {item['picture']} | 比べられない | | |" for item in report["pictures"]]
    rows = [(name, row) for name, stage in report["stages"].items()
            for row in stage.get("places", ())]
    rows.sort(key=lambda pair: KINDS.index(pair[1]["kind"]))
    if rows:
        kept = Counter[str]()
        listed = []
        for name, row in rows:
            kept[row["kind"]] += 1
            if kept[row["kind"]] <= shown:
                listed.append((name, row))
        lines += ["", f"### 差のある場所（{len(rows)}か所。種類ごとに{shown}か所まで）", "",
                  f"| 段階 | 種類 | 場所 | 件数 | 最大の差 | {left} の例 | {right} の例 |",
                  "|---|---|---|---:|---:|---|---|"]
        lines += [f"| {name} | {row['kind']} | {row['place']} | {row['count']} "
                  f"| {row['largest'] or ''} | {_short(row['left'])} | {_short(row['right'])} |"
                  for name, row in listed]
    readings = [(name, item) for name, stage in report["stages"].items()
                for item in stage.get("differences", ()) if item["kind"] == "meaning"]
    if readings:
        lines += ["", "### 読み取り・判定の差", "", f"| 段階 | 場所 | {left} | {right} |",
                  "|---|---|---|---|"]
        lines += [f"| {name} | {item['path']} | {_short(item['left'], 300)} "
                  f"| {_short(item['right'], 300)} |" for name, item in readings[:shown]]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left", type=Path)
    parser.add_argument("right", type=Path)
    parser.add_argument("--names", nargs=2, default=("left", "right"))
    parser.add_argument("--output", type=Path, help="new JSON file with every difference")
    parser.add_argument("--summary", type=Path, help="append the Markdown table to this file")
    parser.add_argument("--video-differs", action="store_true",
                        help="report, but do not fail on, what other pixels lead to")
    args = parser.parse_args()
    report = compare(args.left, args.right, args.video_differs)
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
