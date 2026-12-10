"""Which site the spike is on, from how loud its beeps are where the recorder stands.

The beep is at full loudness within about 25 m of the spike, fades between about 30 and
50 m and is rarely heard beyond 60 m. For every second after the plant in which the
recorder is alive and on the minimap, the observation is the loudest beep of that second
relative to the recording's own loud beeps (or "not heard"), together with the
recorder's distance to each site. A table learned from rounds whose site is known gives
how likely each loudness is at each distance; the site whose distances explain the
seconds best wins. When the best and second-best site are too close the answer is
UNKNOWN. So is a Round with fewer than three such seconds, or in which the beeps
were never heard.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numpy.typing import NDArray

MODEL_SCHEMA = "development_spike_site_audio_model_v1"
UNKNOWN = "UNKNOWN"
NOT_HEARD_DB = -100.0
DISTANCE_EDGES_M: tuple[float, ...] = (0, 10, 20, 25, 30, 35, 40, 45, 50, 60, 80, math.inf)
LEVEL_EDGES_DB: tuple[float, ...] = (-math.inf, -45, -30, -20, -15, -10, -6, -3, math.inf)
LEVEL_REFERENCE_QUANTILE = 0.9
SECONDS_POWER = 0.5  # n seconds count as n**0.5 independent observations
MIN_OBSERVED_SECONDS = 3  # one or two seconds are too easily masked by gunfire
MIN_HEARD_SECONDS = 1  # silence alone is too easily caused by walls between recorder and spike
MIN_SECONDS_AFTER_PLANT = 7.0  # a defuse takes 7 s, so the spike beeps at least this long


@dataclass(frozen=True)
class SiteObservation:
    second: float
    heard: bool
    level_rel_db: float  # NOT_HEARD_DB when not heard
    distances_m: Mapping[str, float]


def level_reference(levels_db: Iterable[float]) -> float | None:
    values = [v for v in levels_db if math.isfinite(v)]
    if not values:
        return None
    return float(np.quantile(values, LEVEL_REFERENCE_QUANTILE))


def observations(
    beeps: Sequence[tuple[float, float]], positions: Sequence[tuple[float, float, float]],
    sites_px: Mapping[str, tuple[float, float]], px_per_m: float, *, plant_s: float,
    round_end_s: float, reference_db: float, position_tolerance_s: float = 0.5,
) -> list[SiteObservation]:
    """One observation per second from ``plant_s`` while the spike is still beeping.

    ``beeps`` are (second, level_db) of beeps heard after the plant; ``positions`` are
    (second, x_px, y_px) of the recorder on the map reference image. Seconds without a
    position are skipped. The spike counts as beeping until the last heard beep, and at
    least ``MIN_SECONDS_AFTER_PLANT`` (but never past the round's end).
    """
    if px_per_m <= 0 or not sites_px:
        raise ValueError("Map geometry is required")
    end = min(round_end_s, plant_s + 45.0)
    heard = sorted((t, lv) for t, lv in beeps if plant_s - 0.3 <= t <= end)
    stop = max(heard[-1][0] if heard else plant_s, min(end, plant_s + MIN_SECONDS_AFTER_PLANT))
    pos_t = np.array([p[0] for p in positions], float)
    order = np.argsort(pos_t)
    pos_t = pos_t[order]
    pos_xy = np.array([(p[1], p[2]) for p in positions], float).reshape(-1, 2)[order]
    out: list[SiteObservation] = []
    second = plant_s
    while second < stop:
        centre = second + 0.5
        i = int(np.searchsorted(pos_t, centre))
        cand = [k for k in (i - 1, i) if 0 <= k < len(pos_t)
                and abs(pos_t[k] - centre) <= position_tolerance_s]
        if cand:
            k = min(cand, key=lambda j: abs(pos_t[j] - centre))
            x, y = pos_xy[k]
            in_slot = [lv for t, lv in heard if second <= t < second + 1]
            level = max(in_slot) - reference_db if in_slot else NOT_HEARD_DB
            dist = {s: math.hypot(x - c[0], y - c[1]) / px_per_m for s, c in sites_px.items()}
            out.append(SiteObservation(second, bool(in_slot), level, dist))
        second += 1.0
    return out


def _bins(distance: NDArray[np.float64], level: NDArray[np.float64]
          ) -> tuple[NDArray[np.intp], NDArray[np.intp]]:
    d = np.clip(np.searchsorted(DISTANCE_EDGES_M, distance, side="right") - 1,
                0, len(DISTANCE_EDGES_M) - 2)
    lv = np.clip(np.searchsorted(LEVEL_EDGES_DB, level, side="right") - 1,
                 0, len(LEVEL_EDGES_DB) - 2)
    return d, lv


@dataclass(frozen=True)
class SiteDecision:
    site: str
    reason: str
    margin: float | None = None
    seconds: int = 0
    heard_seconds: int = 0
    scores: Mapping[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"site": self.site, "reason": self.reason,
                "margin": None if self.margin is None else round(self.margin, 3),
                "seconds": self.seconds, "heard_seconds": self.heard_seconds,
                "scores": {k: round(v, 3) for k, v in self.scores.items()}}


@dataclass(frozen=True)
class SiteAudioModel:
    """log P(loudness bin | distance bin), learned from rounds with a known site."""

    log_prob: NDArray[np.float64]
    min_margin: float | None
    trained_on: tuple[str, ...] = ()
    counts: NDArray[np.float64] | None = None

    @classmethod
    def fit(cls, rows: Iterable[tuple[float, float]], *, min_margin: float | None,
            alpha: float = 1.0, trained_on: Sequence[str] = ()) -> SiteAudioModel:
        """``rows`` are (distance to the true site in m, relative level in dB)."""
        pairs = list(rows)
        counts = np.full((len(DISTANCE_EDGES_M) - 1, len(LEVEL_EDGES_DB) - 1), 0.0)
        if pairs:
            d, lv = _bins(np.array([p[0] for p in pairs]), np.array([p[1] for p in pairs]))
            np.add.at(counts, (d, lv), 1.0)
        smoothed = counts + alpha
        return cls(np.log(smoothed / smoothed.sum(axis=1, keepdims=True)), min_margin,
                   tuple(sorted(trained_on)), counts)

    def score(self, obs: Sequence[SiteObservation]) -> dict[str, float]:
        if not obs:
            return {}
        sites = sorted(set.intersection(*(set(o.distances_m) for o in obs)))
        level = np.array([o.level_rel_db for o in obs])
        weight = 1 / len(obs) ** (1 - SECONDS_POWER)
        out: dict[str, float] = {}
        for s in sites:
            d, lv = _bins(np.array([o.distances_m[s] for o in obs]), level)
            out[s] = float(weight * self.log_prob[d, lv].sum())
        return out

    def classify(self, obs: Sequence[SiteObservation],
                 extra: Mapping[str, float] | None = None,
                 min_margin: float | None = None) -> SiteDecision:
        """``extra`` adds per-site log-likelihoods from other cues (the beeps' direction)."""
        heard = sum(o.heard for o in obs)
        if self.min_margin is None:
            return SiteDecision(UNKNOWN, "no_validated_margin", None, len(obs), heard)
        if not obs:
            return SiteDecision(UNKNOWN, "no_positioned_seconds")
        scores = self.score(obs)
        if extra:
            scores = {s: v + extra.get(s, 0.0) for s, v in scores.items()}
        threshold = self.min_margin if min_margin is None else min_margin
        if len(obs) < MIN_OBSERVED_SECONDS:
            return SiteDecision(UNKNOWN, "too_few_seconds", None, len(obs), heard, scores)
        if heard < MIN_HEARD_SECONDS:
            return SiteDecision(UNKNOWN, "never_heard", None, len(obs), heard, scores)
        if len(scores) < 2:
            return SiteDecision(UNKNOWN, "fewer_than_two_sites", None, len(obs), heard, scores)
        ranked = sorted(scores.items(), key=lambda kv: -kv[1])
        margin = ranked[0][1] - ranked[1][1]
        if margin < threshold:
            return SiteDecision(UNKNOWN, "low_margin", margin, len(obs), heard, scores)
        return SiteDecision(ranked[0][0], "beep_loudness", margin, len(obs), heard, scores)

    def to_json(self) -> dict[str, Any]:
        return {"schema": MODEL_SCHEMA, "qualified": False, "formal_outputs": 0,
                "distance_edges_m": [e if math.isfinite(e) else "inf" for e in DISTANCE_EDGES_M],
                "level_edges_db": [e if math.isfinite(e) else ("-inf" if e < 0 else "inf")
                                   for e in LEVEL_EDGES_DB],
                "level_reference_quantile": LEVEL_REFERENCE_QUANTILE,
                "seconds_power": SECONDS_POWER, "min_margin": self.min_margin,
                "trained_on": list(self.trained_on),
                "counts": None if self.counts is None else self.counts.tolist(),
                "log_prob": self.log_prob.tolist()}

    @classmethod
    def from_json(cls, doc: Mapping[str, Any]) -> SiteAudioModel:
        if doc.get("schema") != MODEL_SCHEMA:
            raise ValueError("Not a spike site audio model")
        edges = [float(e) for e in doc["distance_edges_m"]]
        levels = [float(e) for e in doc["level_edges_db"]]
        if edges != list(DISTANCE_EDGES_M) or levels != list(LEVEL_EDGES_DB):
            raise ValueError("Model bins differ from this code")
        counts = doc.get("counts")
        margin = None if doc["min_margin"] is None else float(doc["min_margin"])
        # Older fit outputs saved the largest threshold even when every threshold failed.
        selection = doc.get("margin_selection")
        if selection is not None and not any(
            row["min_margin"] == margin and row["decided"] > 0
            and row["correct"] / row["decided"] >= selection["target_precision"]
            for row in selection["leave_one_recording_out"]
        ):
            margin = None
        return cls(np.array(doc["log_prob"], float), margin,
                   tuple(doc.get("trained_on", ())),
                   None if counts is None else np.array(counts, float))

    def dumps(self) -> str:
        return json.dumps(self.to_json(), ensure_ascii=False, indent=1)
