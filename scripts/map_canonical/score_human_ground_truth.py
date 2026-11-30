"""Score development Map candidates against an independent human ground truth.

The human labels come from the offline labeling page of the ground-truth package: for each
minimap frame, the centre of the recorder's own icon in minimap pixels (or "not visible" /
"cannot tell") and which site the recorder is in. The page never shows a prediction. The
answer key, kept apart from the page, holds the candidate for each frame and the event
windows the frames were sampled from.

Errors are measured in minimap pixels against the candidate's own minimap pixel and turned
into metres with the frame's Map scale, so the Map registration is not part of the
position error. Every claim gets a verdict: CONFIRMED, REFUTED or INCOMPLETE. A missing or
partial label (no click, "cannot tell", no site answer, or any second of a hold without a
click) makes the claim INCOMPLETE, and INCOMPLETE is never counted as correct.
"""

from __future__ import annotations

import argparse
import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

from valorant_ai_coach.facts.map_position_promotion import zone_role

SAME_MARKER_M = 2.5  # the hold radius; a click farther away is a different place
HOLD_RADIUS_M = 2.5
CHANGE_MIN_M = 5.0


def _site_of(zone_id: str | None) -> str | None:
    match = re.search(r"_([abc])_(?:site_)?plant", zone_id or "")
    return match.group(1).upper() if match else None


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 2)


CONFIRMED, REFUTED, INCOMPLETE = "CONFIRMED", "REFUTED", "INCOMPLETE"
SITES = ("A", "B", "C")


def _verdicts(results: list[dict[str, Any]]) -> dict[str, Any]:
    counts = Counter(r["verdict"] for r in results)
    decided = counts[CONFIRMED] + counts[REFUTED]
    return {
        "claims": len(results), "confirmed": counts[CONFIRMED], "refuted": counts[REFUTED],
        "incomplete": counts[INCOMPLETE],
        # Incomplete labels are never correct: the second share counts them as not confirmed.
        "precision_of_decided": round(counts[CONFIRMED] / decided, 4) if decided else None,
        "confirmed_share_of_all": (round(counts[CONFIRMED] / len(results), 4)
                                   if results else None),
    }


def _distribution(values: list[float]) -> dict[str, Any]:
    return {"n": len(values), "p50_m": _quantile(values, 0.5),
            "p95_m": _quantile(values, 0.95), "max_m": _quantile(values, 1.0)}


def score(labels: dict[str, Any], key: dict[str, Any]) -> dict[str, Any]:
    rows = {int(row["index"]): row for row in labels["rows"]}
    every = {int(f["id"]): f for f in key["frames"]}
    # Frames of #195's review are scored by its own audit, not here.
    frames = {i: f for i, f in every.items() if f.get("source", "canonical") == "canonical"}
    for index, row in rows.items():
        if index not in every or row["sample_ref"] != every[index]["sample_sha256"]:
            raise ValueError(f"label {index} does not belong to this answer key")
    human: dict[int, dict[str, Any]] = {}
    for index in frames:
        row = rows.get(index) or {}
        role = row.get("role")
        click = row.get("center_roi_px") if role == "SELF" else None
        if role == "SELF" and not click:
            role = None  # a SELF answer without its click is an incomplete label
        site = row.get("site_label")
        human[index] = {"role": role, "click": click,
                        "site": site if site in (*SITES, "OUTSIDE") else None}

    positions: dict[str, Any] = {}
    for group in ("eligible", "ineligible", "no_position"):
        results, errors, disagreement = [], [], []
        for index, frame in frames.items():
            if frame["group"] != group:
                continue
            h, prediction = human[index], frame.get("prediction") or {}
            if group == "no_position":
                verdict = {"SELF": REFUTED, "NOT_VISIBLE": CONFIRMED}.get(h["role"] or "",
                                                                         INCOMPLETE)
            elif h["role"] == "NOT_VISIBLE":
                verdict = REFUTED
            elif h["role"] != "SELF" or not prediction.get("roi_px"):
                verdict = INCOMPLETE
            else:
                error = math.dist(h["click"], prediction["roi_px"]) * frame["metres_per_roi_px"]
                errors.append(error)
                if frame.get("method_disagreement_m") is not None:
                    disagreement.append(frame["method_disagreement_m"])
                verdict = CONFIRMED if error <= SAME_MARKER_M else REFUTED
            h["verdict"] = verdict
            results.append({"id": index, "verdict": verdict})
        entry = _verdicts(results)
        if group != "no_position":
            # Two different quantities, never merged: the error against the human click
            # (in minimap pixels, so without the Map registration) and the disagreement
            # between the two measurement methods on the same frames.
            entry["error_vs_human_click"] = _distribution(errors)
            entry["method_disagreement_same_frames"] = _distribution(disagreement)
        positions[group] = entry

    callout = Counter()
    for index, frame in frames.items():
        prediction = frame.get("prediction") or {}
        h = human[index]
        if frame["group"] not in ("eligible", "ineligible") or not prediction.get(
                "callout_zone_id") or prediction.get("callout_zone_status") != "inside":
            continue
        if h.get("verdict") != CONFIRMED or h["site"] is None:
            callout["incomplete"] += 1
            continue
        role, letter = zone_role(prediction["callout_zone_id"].replace("_", " "))
        if role in ("site", "plant"):
            callout["site_region_same_site" if h["site"] == letter
                    else "site_region_refuted"] += 1
        elif role in ("approach", "mid", "spawn"):
            callout["outside_region_human_outside" if h["site"] == "OUTSIDE"
                    else "outside_region_refuted"] += 1
        else:
            callout[f"site_side_region_human_{h['site'].lower()}"] += 1

    zone = Counter()
    for index, frame in frames.items():
        prediction = frame.get("prediction") or {}
        h = human[index]
        if frame["group"] != "eligible":
            continue
        if h.get("verdict") != CONFIRMED or h["site"] is None:
            zone["incomplete"] += 1
            continue
        site = _site_of(prediction.get("zone_id"))
        if prediction.get("zone_status") == "inside" and site:
            zone["plant_zone_same_site" if h["site"] == site else "plant_zone_refuted"] += 1
        else:
            zone[f"no_plant_zone_human_{h['site'].lower()}"] += 1

    windows: list[dict[str, Any]] = []
    for window in key["windows"]:
        by_sec = {f["sec"]: i for i, f in frames.items() if f.get("window") == window["window"]}
        claim, group = window["claim"], window["group"]
        scale = (frames[next(iter(by_sec.values()))]["metres_per_roi_px"] if by_sec else 0.0)

        def click(sec: int, _by_sec: dict = by_sec) -> Any:
            index = _by_sec.get(sec)  # a second without a frame is missing, not skipped
            return human[index]["click"] if index is not None else None

        def site(sec: int | None, _by_sec: dict = by_sec) -> str | None:
            index = _by_sec.get(sec) if sec is not None else None
            return human[index]["site"] if index is not None else None

        result: dict[str, Any] = {"window": window["window"], "group": group}
        if group == "hold":
            points = [click(s) for s in range(claim["start_sec"], claim["end_sec"] + 1)]
            if not points or any(p is None for p in points):
                result.update({"verdict": INCOMPLETE,
                               "missing_seconds": sum(p is None for p in points)})
            else:
                spread = max(math.dist(p, points[0]) for p in points) * scale
                result.update({"human_max_distance_from_first_m": round(spread, 2),
                               "verdict": CONFIRMED if spread <= HOLD_RADIUS_M else REFUTED})
        elif group == "change":
            a, b = click(claim["start_sec"]), click(claim["end_sec"])
            if a is None or b is None:
                result["verdict"] = INCOMPLETE
            else:
                moved = math.dist(a, b) * scale
                result.update({"claimed_m": claim["displacement_m"], "human_m": round(moved, 2),
                               "verdict": CONFIRMED if moved >= CHANGE_MIN_M else REFUTED})
        else:  # plant arrivals and site entries: before outside the site, after inside it
            before, after = site(claim.get("before_sec")), site(claim["after_sec"])
            if before is None or after is None:
                result["verdict"] = INCOMPLETE
            else:
                result.update({"human_before": before, "human_after": after,
                               "verdict": CONFIRMED if before == "OUTSIDE" and after in SITES
                               else REFUTED})
        windows.append(result)
    window_groups = sorted({w["group"] for w in windows})
    return {
        "schema": "development_map_human_ground_truth_score_v2", "formal_outputs": 0,
        "package_id": labels.get("package_id"), "reviewer": "HUMAN",
        "labeled_frames": sum(1 for h in human.values() if h["role"]),
        "positions": positions, "zone_vs_human_site": dict(zone),
        "callout_zone_vs_human_site": dict(callout),
        "windows": windows,
        "window_verdicts": {g: _verdicts([w for w in windows if w["group"] == g])
                            for g in window_groups},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--key", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = score(json.loads(args.labels.read_text(encoding="utf-8")),
                   json.loads(args.key.read_text(encoding="utf-8")))
    args.output.write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n",
                           encoding="utf-8")


if __name__ == "__main__":
    main()
