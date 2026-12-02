"""Development-only 5 Hz self-marker trajectory over own-live minimap frames.

Each 5 Hz frame has scored marker candidates (``map_self_marker``). A single frame can
be undecided: the marker is partly hidden under a teammate, or two gold-looking things
compete. Over time the marker moves at most at running speed except for dashes and
teleports, so a path that links candidates of neighbouring frames settles most of them.

The path is the best-scoring chain under these rules (a dynamic programme over a
directed acyclic graph of frames and candidates):

- including a candidate earns its score's log-odds;
- linking it to a candidate ``k`` frames earlier (``k <= max_skip``) within reach of
  running speed earns ``link_bonus`` (less for longer skips);
- a link beyond that reach (a dash or teleport) costs ``jump_cost``; starting a fresh
  track while the previous one is still recent costs the same;
- skipped frames cost nothing, so a frame is never forced to take a weak candidate.

A selected candidate becomes a *measured* position only when its own score is at least
``min_score`` and its run of consistent links contains an anchor scoring at least
``anchor_score``. Positions are the candidates' own pixels: nothing is interpolated
between frames. Runs never cross a gap in the own-live frames.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

VERSION = "development_map_self_trajectory_v1"
STEP_SECONDS = 0.2


@dataclass(frozen=True)
class TrackRules:
    max_speed_m_s: float = 7.0
    tolerance_m: float = 1.0
    max_skip: int = 10
    link_bonus: float = 1.0
    skip_decay: float = 0.08
    jump_cost: float = 2.5
    min_score: float = 0.15
    anchor_score: float = 0.7


@dataclass
class Frame:
    tick: int
    candidates: list[tuple[float, float, float]]  # (x, y, score) in minimap pixels
    roi_px_per_m: float
    extra: dict[str, Any] = field(default_factory=dict)


def _logit(score: float) -> float:
    p = min(max(score, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def segments(frames: Sequence[Frame], step_ticks: int) -> list[list[int]]:
    """Indices of frames split wherever the own-live 5 Hz grid has a gap."""
    groups: list[list[int]] = []
    for index, frame in enumerate(frames):
        if groups and frame.tick - frames[groups[-1][-1]].tick == step_ticks:
            groups[-1].append(index)
        else:
            groups.append([index])
    return groups


def track_segment(frames: Sequence[Frame], rules: TrackRules) -> list[dict[str, Any]]:
    """Best path through one gap-free run of frames; one result row per frame."""
    n = len(frames)
    value: list[list[float]] = [[0.0] * len(f.candidates) for f in frames]
    back: list[list[tuple[int, int] | None]] = [[None] * len(f.candidates) for f in frames]
    link: list[list[str]] = [["start"] * len(f.candidates) for f in frames]
    best_until = [0.0] * (n + 1)  # best_until[t+1]: best path value over frames <= t
    best_end: list[tuple[int, int] | None] = [None] * (n + 1)
    for t, frame in enumerate(frames):
        for i, (x, y, score) in enumerate(frame.candidates):
            own = _logit(score)
            # A track lost more than max_skip frames ago may restart for free.
            lost = max(0, t - rules.max_skip)
            options: list[tuple[float, tuple[int, int] | None, str]] = [
                (best_until[lost], best_end[lost], "start"),
                (best_until[t] - rules.jump_cost, best_end[t], "restart"),
            ]
            for k in range(1, min(rules.max_skip, t) + 1):
                previous = frames[t - k]
                reach = (rules.max_speed_m_s * STEP_SECONDS * k + rules.tolerance_m) * (
                    frame.roi_px_per_m)
                for j, (px, py, _) in enumerate(previous.candidates):
                    distance = math.hypot(x - px, y - py)
                    if distance <= reach:
                        gain = rules.link_bonus * max(0.0, 1 - rules.skip_decay * (k - 1))
                        options.append((value[t - k][j] + gain, (t - k, j), "link"))
                    else:
                        options.append((value[t - k][j] - rules.jump_cost, (t - k, j), "jump"))
            total, origin, kind = max(options, key=lambda o: o[0])
            value[t][i] = own + total
            back[t][i] = origin
            link[t][i] = kind
        best_until[t + 1], best_end[t + 1] = best_until[t], best_end[t]
        for i in range(len(frame.candidates)):
            if value[t][i] > best_until[t + 1]:
                best_until[t + 1], best_end[t + 1] = value[t][i], (t, i)
    chosen: dict[int, tuple[int, str]] = {}
    node = best_end[n]
    while node is not None:
        t, i = node
        chosen[t] = (i, link[t][i])
        node = back[t][i]
    rows: list[dict[str, Any]] = []
    run = 0
    for t, frame in enumerate(frames):
        if t in chosen:
            i, kind = chosen[t]
            if kind != "link":
                run += 1
            x, y, score = frame.candidates[i]
            rows.append({"index": t, "candidate": i, "roi_px": [x, y], "score": score,
                         "link": kind, "run": run})
        else:
            rows.append({"index": t, "candidate": None})
    anchored: dict[int, bool] = {}
    for row in rows:
        if row["candidate"] is not None:
            anchored[row["run"]] = anchored.get(row["run"], False) or (
                row["score"] >= rules.anchor_score)
    for row in rows:
        row["measured"] = bool(row["candidate"] is not None and row["score"] >= rules.min_score
                               and anchored[row["run"]])
    return rows


def track(frames: Sequence[Frame], step_ticks: int, rules: TrackRules | None = None,
          ) -> list[dict[str, Any]]:
    """Track every gap-free run; rows carry the frame index into ``frames``."""
    rules = rules or TrackRules()
    result: list[dict[str, Any]] = []
    for number, group in enumerate(segments(frames, step_ticks)):
        rows = track_segment([frames[i] for i in group], rules)
        for row in rows:
            row["index"] = group[row["index"]]
            row["segment"] = number
            if "run" in row:
                row["run"] = f"{number}:{row['run']}"
        result.extend(rows)
    return result


def summarize(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    measured = [r for r in rows if r.get("measured")]
    kinds: dict[str, int] = {}
    for row in measured:
        kinds[row["link"]] = kinds.get(row["link"], 0) + 1
    runs = {r["run"] for r in measured}
    return {"frames": len(rows), "measured": len(measured),
            "measured_share": round(len(measured) / len(rows), 4) if rows else None,
            "links": kinds, "runs": len(runs),
            "score_median": float(np.median([r["score"] for r in measured])) if measured
            else None}
