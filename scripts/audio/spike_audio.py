"""Spike beeps and spike site from the game audio, joined to the Round context (development).

Inputs per recording ``<id>``:

- ``--tones/<id>.npz``: tone features (``extract_tone_features.py``)
- ``--round-context/<id>/round_context_PRIVATE.csv``: Rounds, top-bar plant times and
  minimap plant sites (``valorant_ai_coach.temporal.round_context``)
- ``--trajectories/<id>.trajectory.json``: the recorder's 5 Hz map trajectory

``fit`` learns the loudness table and the decision margin from DEVELOPMENT recordings
only (``--splits``: TSV of recording id and catalog split) and writes the model. ``run``
applies a model and writes one CSV row per Round plus a summary. Every output is
development-only (``formal_outputs: 0``).
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import math
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from valorant_ai_coach.audio.game_audio import ToneTrack
from valorant_ai_coach.audio.spike_beeps import SpikeTrain, detect_spike_trains
from valorant_ai_coach.audio.spike_direction import (
    DirectionModel,
    DirectionObservation,
    RingSample,
    ViewSample,
    direction_observations,
    fit_rotation,
    fit_similarity,
    read_ring_csv,
    read_view_csv,
)
from valorant_ai_coach.audio.spike_site import (
    UNKNOWN,
    SiteAudioModel,
    SiteObservation,
    level_reference,
    observations,
)
from valorant_ai_coach.knowledge.catalog import load_game_knowledge

TICKS_PER_SECOND = 15360
KNOWN_SITE_REASONS = {"gold_icon", "defender_marker"}
# Without a top-bar plant, a train counts as a plant only when its start was heard and it
# follows the schedule for at least this many beeps. The low-time warning in the last seconds
# of a Round also beeps once a second; 2 of the 4 audio-only trains in the 36 recordings were
# that warning (checked against the top bar in the video). All 4 were found by the comb alone
# with 2 to 5 beeps on the schedule.
AUDIO_ONLY_MIN_ON_SCHEDULE = 6
AUDIO_SITE_REASON = "audio_beeps"
CONFLICT_REASON = "audio_recorder_conflict"
DIRECTION_WEIGHTS = (0.0, 0.5, 1.0, 2.0)
MARGIN_GRID = tuple(np.round(np.arange(0.0, 6.01, 0.25), 2))
TARGET_PRECISION = 0.97
REFERENCE_SIZE_PX = 1024


@dataclass(frozen=True)
class Geometry:
    map_id: str
    map_name: str
    px_per_m: float
    callout_sites_px: dict[str, tuple[float, float]]


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _float(value: str | None) -> float | None:
    if value in (None, "", "UNKNOWN"):
        return None
    return float(value)


RoiPair = tuple[float, float, float, float, float]  # second, roi x, roi y, reference x, y


def roi_pairs(doc: Mapping[str, Any]) -> list[RoiPair]:
    return [(int(f["native_pts_tick"]) / TICKS_PER_SECOND, *map(float, f["roi_px"]),
             *map(float, f["map_reference_px"]))
            for f in doc["frames"]
            if f.get("measured") and f.get("roi_px") and f.get("map_reference_px")]


def load_trajectory(path: Path) -> tuple[dict[str, Any], list[tuple[float, float, float]]]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("qualified") is not False or doc.get("formal_outputs") != 0:
        raise ValueError(f"{path}: expected a development trajectory")
    positions: list[tuple[float, float, float]] = []
    for frame in doc["frames"]:
        tick = int(frame["native_pts_tick"])
        if math.floor(tick / TICKS_PER_SECOND) != int(frame["second"]):
            raise ValueError(f"{path}: unexpected time base")
        if frame.get("measured") and frame.get("map_reference_px"):
            x, y = frame["map_reference_px"]
            positions.append((tick / TICKS_PER_SECOND, float(x), float(y)))
    return doc, positions


def geometry(map_id: str) -> Geometry:
    game_map = load_game_knowledge().map(map_id)
    sites = {c.super_region: (c.minimap_xy[0] * REFERENCE_SIZE_PX,
                              c.minimap_xy[1] * REFERENCE_SIZE_PX)
             for c in game_map.callouts if c.region == "Site"}
    return Geometry(map_id, game_map.name, abs(game_map.x_multiplier) * 100 * REFERENCE_SIZE_PX,
                    sites)


@dataclass
class Recording:
    rid: str
    split: str
    geo: Geometry
    rounds: list[dict[str, str]]
    trains: list[SpikeTrain]
    positions: list[tuple[float, float, float]]
    reference_db: float | None
    pairs: list[RoiPair] = dataclasses.field(default_factory=list)
    views: dict[str, list[ViewSample]] = dataclasses.field(default_factory=dict)
    rings: dict[str, list[RingSample]] = dataclasses.field(default_factory=dict)


def load_recording(rid: str, split: str, args: argparse.Namespace) -> Recording:
    track = ToneTrack.load(args.tones / f"{rid}.npz")
    doc, positions = load_trajectory(args.trajectories / f"{rid}.trajectory.json")
    if track.source_sha256 and track.source_sha256 != doc.get("source_sha256"):
        raise ValueError(f"{rid}: audio and trajectory come from different source videos")
    rounds = _read_csv(args.round_context / rid / "round_context_PRIVATE.csv")
    trains = detect_spike_trains(track)
    ref = level_reference(b.level_db for t in trains for b in t.beeps if b.on_schedule)
    views: dict[str, list[ViewSample]] = {}
    if getattr(args, "views", None):
        for r in rounds:
            path = args.views / f"{rid}_r{r['round_index']}.csv"
            if path.exists():
                views[r["round_index"]] = read_view_csv(path)
    rings: dict[str, list[RingSample]] = {}
    if getattr(args, "spectate", None):
        for r in rounds:
            path = args.spectate / f"{rid}_r{r['round_index']}.csv"
            if path.exists():
                rings[r["round_index"]] = read_ring_csv(path)
    return Recording(rid, split, geometry(doc["map_id"]), rounds, trains, positions, ref,
                     roi_pairs(doc), views, rings)


def site_centres(recordings: Iterable[Recording]) -> dict[str, dict[str, tuple[float, float]]]:
    """Median plant position per map and site, from rounds whose site is read on the minimap."""
    acc: dict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
    for rec in recordings:
        for r in rec.rounds:
            x, y = _float(r.get("plant_reference_x")), _float(r.get("plant_reference_y"))
            if r.get("plant_site_reason") == "gold_icon" and x is not None and y is not None:
                acc[(rec.geo.map_id, r["plant_site"])].append(
                    (x * REFERENCE_SIZE_PX, y * REFERENCE_SIZE_PX))
    out: dict[str, dict[str, tuple[float, float]]] = defaultdict(dict)
    for (map_id, site), pts in acc.items():
        out[map_id][site] = (float(np.median([p[0] for p in pts])),
                             float(np.median([p[1] for p in pts])))
    return dict(out)


def sites_for(rec: Recording, centres: Mapping[str, Mapping[str, Sequence[float]]]
              ) -> dict[str, tuple[float, float]]:
    learned = centres.get(rec.geo.map_id, {})
    return {s: (float(learned[s][0]), float(learned[s][1])) if s in learned else c
            for s, c in rec.geo.callout_sites_px.items()}


def round_train(rec: Recording, r: Mapping[str, str]) -> SpikeTrain | None:
    lo, hi = float(r["start_second"]) - 2, float(r["end_second"]) + 2
    inside = [t for t in rec.trains if lo <= t.first_beep_s <= hi]
    return max(inside, key=lambda t: t.heard) if inside else None


def _has_top_bar_plant(r: Mapping[str, str]) -> bool:
    return _float(r.get("plant_by_sec")) is not None


def plant_check(r: Mapping[str, str], train: SpikeTrain | None) -> str:
    """How the top bar and the beeps agree on whether the spike was planted."""
    top = _has_top_bar_plant(r)
    if train is None:
        return "top_bar_only" if top else "neither"
    if top:
        return "both"
    if train.first_beep_cue == "comb" or train.heard < AUDIO_ONLY_MIN_ON_SCHEDULE:
        return "audio_only_weak"
    return "audio_only"


def merged_site(r: Mapping[str, str], audio_site: str) -> tuple[str, str]:
    """Plant site from the minimap, then the beeps, then where the recorder stood.

    The order is gold icon > red marker (``defender_marker``) > beeps > recorder on site.
    When the beeps and the recorder's position name different sites, neither is used.
    """
    site, reason = r.get("plant_site", UNKNOWN) or UNKNOWN, r.get("plant_site_reason", "")
    if reason in KNOWN_SITE_REASONS:
        return site, reason
    if audio_site != UNKNOWN:
        if reason == "recorder_on_site" and site != audio_site:
            return UNKNOWN, CONFLICT_REASON
        return audio_site, AUDIO_SITE_REASON
    return site, reason


SPECTATE_GAP_S = 0.5  # a ring sample is used only where the recorder has no position


@dataclass(frozen=True)
class RoundGeometry:
    """Where the listener is in one Round: the recorder, and while the recorder is dead,
    the ally being spectated (its ring, mapped with the Round's minimap-to-map fit)."""

    positions: list[tuple[float, float, float]]
    views: list[ViewSample]
    rotation: Any  # NDArray or None
    spectated: frozenset[float]


def round_geometry(rec: Recording, r: Mapping[str, str]) -> RoundGeometry:
    start, end = float(r["start_second"]), float(r["end_second"])
    inside = [p for p in rec.pairs if start <= p[0] <= end]
    roi, ref = [p[1:3] for p in inside], [p[3:5] for p in inside]
    rotation = fit_rotation(roi, ref)
    positions = list(rec.positions)
    views = list(rec.views.get(r["round_index"], []))
    spectated: set[float] = set()
    rings = rec.rings.get(r["round_index"], [])
    fit = fit_similarity(roi, ref) if rings else None
    if fit is not None:
        own = np.array(sorted(p[0] for p in rec.positions)) if rec.positions else np.array([])
        a, t = fit
        for g in rings:
            if len(own):
                k = int(np.searchsorted(own, g.second))
                near = [abs(own[j] - g.second) for j in (k - 1, k) if 0 <= j < len(own)]
                if near and min(near) <= SPECTATE_GAP_S:
                    continue
            x, y = a @ np.array([g.x, g.y]) + t
            positions.append((g.second, float(x), float(y)))
            views.append(ViewSample(g.second, g.yaw_deg, g.score))
            spectated.add(g.second)
        positions.sort()
        views.sort(key=lambda v: v.second)
    return RoundGeometry(positions, views, rotation, frozenset(spectated))


def round_observations(rec: Recording, r: Mapping[str, str], train: SpikeTrain | None,
                       centres: Mapping[str, Mapping[str, Sequence[float]]]
                       ) -> tuple[list[SiteObservation], str]:
    plant = _float(r.get("plant_by_sec"))
    source = "top_bar"
    if plant is None and train is not None and plant_check(r, train) == "audio_only":
        plant, source = train.first_beep_s, "audio_first_beep"
    if plant is None or rec.reference_db is None:
        return [], "no_plant"
    beeps = [(b.second, b.level_db) for b in train.beeps] if train else []
    obs = observations(beeps, round_geometry(rec, r).positions, sites_for(rec, centres),
                       rec.geo.px_per_m,
                       plant_s=plant, round_end_s=float(r["end_second"]),
                       reference_db=rec.reference_db)
    return obs, source


def _spectated_seconds(rec: Recording, r: Mapping[str, str],
                       obs: Sequence[SiteObservation]) -> int:
    spec = round_geometry(rec, r).spectated
    if not spec:
        return 0
    times = np.array(sorted(spec))
    return sum(bool(np.any(np.abs(times - (o.second + 0.5)) <= 0.5)) for o in obs)


def round_direction(rec: Recording, r: Mapping[str, str], train: SpikeTrain | None,
                    centres: Mapping[str, Mapping[str, Sequence[float]]]
                    ) -> list[DirectionObservation]:
    geo = round_geometry(rec, r)
    if not geo.views or train is None or geo.rotation is None:
        return []
    end = float(r["end_second"])
    plant = _float(r.get("plant_by_sec"))
    if plant is None:
        plant = train.first_beep_s
    beeps = [(b.second, b.balance_db) for b in train.beeps if b.on_schedule]
    return direction_observations(beeps, geo.views, geo.positions, geo.rotation,
                                  sites_for(rec, centres), plant_s=plant,
                                  end_s=min(end, plant + 45.0))


def direction_pairs(recs: Iterable[Recording],
                    centres: Mapping[str, Mapping[str, Sequence[float]]]
                    ) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for rec in recs:
        for r in rec.rounds:
            if r.get("plant_site_reason") not in KNOWN_SITE_REASONS:
                continue
            out += [(o.side_by_site[r["plant_site"]], o.balance_db)
                    for o in round_direction(rec, r, round_train(rec, r), centres)
                    if r["plant_site"] in o.side_by_site]
    return out


def direction_extra(direction: DirectionModel | None, weight: float,
                    obs: Sequence[DirectionObservation]) -> dict[str, float]:
    if direction is None or weight == 0 or not obs:
        return {}
    return {s: weight * v for s, v in direction.score(obs).items()}


def training_pairs(recs: Iterable[Recording], centres: Mapping[str, Mapping[str, Sequence[float]]]
                   ) -> list[tuple[float, float]]:
    pairs: list[tuple[float, float]] = []
    for rec in recs:
        for r in rec.rounds:
            if r.get("plant_site_reason") not in KNOWN_SITE_REASONS:
                continue
            obs, _ = round_observations(rec, r, round_train(rec, r), centres)
            pairs += [(o.distances_m[r["plant_site"]], o.level_rel_db) for o in obs
                      if r["plant_site"] in o.distances_m]
    return pairs


def _wilson_lower(k: int, n: int, z: float = 1.96) -> float | None:
    if n == 0:
        return None
    p = k / n
    return (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (
        1 + z * z / n)


def leave_one_out(recs: Sequence[Recording], weights: Sequence[float] = (0.0,)
                  ) -> dict[float, list[tuple[str, float, bool]]]:
    """Per direction weight, (side, margin, correct) per known-site Round, from models
    learned without the Round's recording."""
    out: dict[float, list[tuple[str, float, bool]]] = {w: [] for w in weights}
    for held in recs:
        others = [r for r in recs if r is not held]
        centres = site_centres(others)
        model = SiteAudioModel.fit(training_pairs(others, centres), min_margin=0.0)
        pairs = direction_pairs(others, centres)
        direction = DirectionModel.fit(pairs) if pairs else None
        for r in held.rounds:
            if r.get("plant_site_reason") not in KNOWN_SITE_REASONS:
                continue
            train = round_train(held, r)
            obs, _ = round_observations(held, r, train, centres)
            dobs = round_direction(held, r, train, centres)
            for w in weights:
                d = model.classify(obs, direction_extra(direction, w, dobs))
                if d.margin is not None and d.site != UNKNOWN:
                    out[w].append((r["side"], d.margin, d.site == r["plant_site"]))
    return out


def choose_margin(
    loo: Sequence[tuple[str, float, bool]],
) -> tuple[float | None, list[dict[str, Any]]]:
    table = []
    chosen = None
    for m in MARGIN_GRID:
        kept = [ok for _, margin, ok in loo if margin >= m]
        prec = sum(kept) / len(kept) if kept else None
        table.append({"min_margin": float(m), "decided": len(kept), "correct": sum(kept),
                      "precision": None if prec is None else round(prec, 4),
                      "wilson95_lower": None if not kept else round(
                          _wilson_lower(sum(kept), len(kept)) or 0.0, 4)})
        if chosen is None and prec is not None and prec >= TARGET_PRECISION:
            chosen = float(m)
    return chosen, table


def load_all(args: argparse.Namespace, *, split: str | None = None) -> list[Recording]:
    splits = {row[0]: row[1] for row in csv.reader(
        args.splits.open(encoding="utf-8", newline=""), delimiter="\t") if row}
    recs = []
    for rid in sorted(splits):
        if split is not None and splits[rid] != split:
            continue
        if (args.tones / f"{rid}.npz").exists():
            recs.append(load_recording(rid, splits[rid], args))
    return recs


def cmd_fit(args: argparse.Namespace) -> int:
    recs = load_all(args, split="DEVELOPMENT")
    doc, loo_rounds = _fit(recs)
    args.model.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    with_views = "direction" in doc
    print(f"recordings={len(recs)} loo_rounds={loo_rounds} min_margin={doc['min_margin']} "
          f"direction_weight={doc.get('direction_weight') if with_views else None}")
    return 0


def fit_document(recs: Sequence[Recording]) -> dict[str, Any]:
    """The model document fitted on ``recs`` (the caller decides which recordings)."""
    return _fit(recs)[0]


def _fit(recs: Sequence[Recording]) -> tuple[dict[str, Any], int]:
    with_views = any(r.views for r in recs)
    weights = DIRECTION_WEIGHTS if with_views else (0.0,)
    loo = leave_one_out(recs, weights)
    # The weight whose chosen margin keeps the most correct Rounds, then the fewest wrong,
    # then the smallest weight.
    choices = []
    for w in weights:
        margin, table = choose_margin(loo[w])
        kept = [ok for _, m, ok in loo[w] if margin is not None and m >= margin]
        choices.append((-sum(kept), len(kept) - sum(kept), w, margin, table))
    _, _, weight, margin, table = min(choices)
    centres = site_centres(recs)
    model = SiteAudioModel.fit(training_pairs(recs, centres), min_margin=margin,
                               trained_on=[r.rid for r in recs])
    doc = model.to_json()
    doc["site_centres_px"] = {m: {s: list(v) for s, v in c.items()} for m, c in centres.items()}
    doc["margin_selection"] = {"target_precision": TARGET_PRECISION,
                               "leave_one_recording_out": table}
    if with_views:
        doc["direction"] = DirectionModel.fit(direction_pairs(recs, centres)).to_json()
        doc["direction_weight"] = weight
        doc["direction_weight_selection"] = [
            {"weight": c[2], "min_margin": c[3], "correct": -c[0], "wrong": c[1]}
            for c in sorted(choices, key=lambda c: c[2])]
    return doc, len(loo[weight])


ROW_FIELDS = (
    "source_id", "split", "map", "round_index", "side", "plant_after_sec", "plant_by_sec",
    "plant_site", "plant_site_reason", "audio_spike", "audio_first_beep_sec",
    "audio_first_beep_cue", "audio_first_beep_minus_plant_by", "audio_last_beep_sec",
    "audio_reached_detonation", "audio_beeps_on_schedule", "audio_site", "audio_site_reason",
    "audio_site_margin", "audio_site_seconds", "audio_site_heard_seconds",
    "audio_site_direction_beeps", "audio_site_spectated_seconds",
    "audio_site_plant_time", "site_agreement", "plant_check", "merged_plant_site",
    "merged_plant_site_reason", "qualification", "audio_model")


def cmd_run(args: argparse.Namespace) -> int:
    doc = json.loads(args.model.read_text(encoding="utf-8"))
    summary = run_document(doc, load_all(args), args.out, model_name=args.model.name)
    print(json.dumps(summary["headline"], ensure_ascii=False))
    return 0


def run_document(doc: Mapping[str, Any], recs: Iterable[Recording], out: Path, *,
                 model_name: str) -> dict[str, Any]:
    """Apply a model document to ``recs`` and write the Round table and its summary.

    ``model_name`` is written on every row, so a table says which version made it.
    """
    model = SiteAudioModel.from_json(doc)
    centres = doc.get("site_centres_px", {})
    direction = DirectionModel.from_json(doc["direction"]) if "direction" in doc else None
    weight = float(doc.get("direction_weight", 0.0))
    trained = set(model.trained_on)
    out.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    for rec in recs:
        for r in rec.rounds:
            train = round_train(rec, r)
            obs, plant_source = round_observations(rec, r, train, centres)
            dobs = round_direction(rec, r, train, centres)
            decision = model.classify(obs, direction_extra(direction, weight, dobs))
            pb = _float(r.get("plant_by_sec"))
            known = r.get("plant_site_reason") in KNOWN_SITE_REASONS
            merged = merged_site(r, decision.site)
            agree = ("" if decision.site == UNKNOWN or not known
                     else ("agree" if decision.site == r["plant_site"] else "disagree"))
            rows.append({
                "source_id": rec.rid, "split": rec.split, "map": rec.geo.map_name,
                "round_index": r["round_index"], "side": r["side"],
                "plant_after_sec": r["plant_after_sec"], "plant_by_sec": r["plant_by_sec"],
                "plant_site": r["plant_site"], "plant_site_reason": r["plant_site_reason"],
                "audio_spike": train is not None,
                "audio_first_beep_sec": "" if train is None else round(train.first_beep_s, 3),
                "audio_first_beep_cue": "" if train is None else train.first_beep_cue,
                "audio_first_beep_minus_plant_by": "" if train is None or pb is None
                else round(train.first_beep_s - pb, 3),
                "audio_last_beep_sec": "" if train is None else round(train.last_beep_s, 3),
                "audio_reached_detonation": "" if train is None else train.reached_detonation,
                "audio_beeps_on_schedule": "" if train is None else train.heard,
                "audio_site": decision.site, "audio_site_reason": decision.reason,
                "audio_site_margin": "" if decision.margin is None else round(decision.margin, 3),
                "audio_site_seconds": decision.seconds,
                "audio_site_heard_seconds": decision.heard_seconds,
                "audio_site_direction_beeps": len(dobs) if direction is not None else "",
                "audio_site_spectated_seconds": _spectated_seconds(rec, r, obs),
                "audio_site_plant_time": plant_source if obs else "",
                "site_agreement": agree,
                "plant_check": plant_check(r, train),
                "merged_plant_site": merged[0], "merged_plant_site_reason": merged[1],
                "qualification": "development_only" if rec.rid in trained
                else "development_only_held_out",
                "audio_model": model_name})
    path = out / "spike_audio_rounds_PRIVATE.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        w = csv.DictWriter(handle, fieldnames=ROW_FIELDS)
        w.writeheader()
        w.writerows(rows)
    summary = {**summarise(rows, trained), "audio_model": model_name,
               "audio_model_trained_on": sorted(trained)}
    (out / "spike_audio_summary_PRIVATE.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    return summary


def summarise(rows: Sequence[Mapping[str, Any]], trained: set[str]) -> dict[str, Any]:
    def plant(r: Mapping[str, Any]) -> bool:
        return r["plant_by_sec"] not in ("", "UNKNOWN")

    det = Counter((plant(r), bool(r["audio_spike"])) for r in rows)
    lag = [float(r["audio_first_beep_minus_plant_by"]) for r in rows
           if r["audio_first_beep_minus_plant_by"] != ""]
    out: dict[str, Any] = {
        "schema": "development_spike_audio_summary_v1", "qualified": False, "formal_outputs": 0,
        "rounds": len(rows),
        "detection": {"top_bar_plant_and_audio": det[(True, True)],
                      "top_bar_plant_no_audio": det[(True, False)],
                      "no_top_bar_plant_audio": det[(False, True)],
                      "neither": det[(False, False)]},
        "first_beep_minus_plant_by": {
            "n": len(lag),
            "within_-0.5_1.5": sum(-0.5 <= v <= 1.5 for v in lag),
            "quantiles": {q: round(float(np.quantile(lag, q / 100)), 3)
                          for q in (5, 25, 50, 75, 95)} if lag else {}},
    }
    for group, keep in (("held_out", lambda r: r["source_id"] not in trained),
                        ("training", lambda r: r["source_id"] in trained)):
        sel = [r for r in rows if keep(r) and r["site_agreement"]]
        by_side: dict[str, Any] = {}
        for side in ("attack", "defense"):
            s = [r for r in sel if r["side"] == side]
            k = sum(r["site_agreement"] == "agree" for r in s)
            by_side[side] = {"decided": len(s), "agree": k}
        k = sum(r["site_agreement"] == "agree" for r in sel)
        known = [r for r in rows if keep(r) and r["plant_site_reason"] in KNOWN_SITE_REASONS]
        out[f"site_vs_minimap_{group}"] = {
            "known_site_rounds": len(known), "decided": len(sel), "agree": k,
            "agreement": None if not sel else round(k / len(sel), 4),
            "wilson95_lower": None if not sel else round(_wilson_lower(k, len(sel)) or 0, 4),
            "by_side": by_side}
    filled = [r for r in rows if plant(r) and r["plant_site"] == "UNKNOWN"]
    out["minimap_unknown_sites"] = {
        "rounds": len(filled),
        "audio_decided": sum(r["audio_site"] != UNKNOWN for r in filled),
        "by_side": dict(Counter(r["side"] for r in filled if r["audio_site"] != UNKNOWN)),
        "reasons": dict(Counter(r["audio_site_reason"] for r in filled))}
    out["plant_check"] = dict(Counter(r["plant_check"] for r in rows))
    planted = [r for r in rows if plant(r) or r["plant_check"] == "audio_only"]
    out["merged_sites"] = {
        "planted_rounds": len(planted),
        "known": sum(r["merged_plant_site"] != UNKNOWN for r in planted),
        "by_side": {side: {"rounds": sum(r["side"] == side for r in planted),
                           "known": sum(r["side"] == side and r["merged_plant_site"] != UNKNOWN
                                        for r in planted)} for side in ("attack", "defense")},
        "reasons": dict(Counter(r["merged_plant_site_reason"] for r in planted))}
    out["headline"] = {
        "audio_trains_in_plant_rounds": det[(True, True)],
        "plant_rounds": det[(True, True)] + det[(True, False)],
        "held_out_site_agreement": out["site_vs_minimap_held_out"]["agreement"],
        "held_out_decided": out["site_vs_minimap_held_out"]["decided"],
        "unknown_sites_filled": out["minimap_unknown_sites"]["audio_decided"]}
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("fit", "run"):
        p = sub.add_parser(name)
        p.add_argument("--tones", type=Path, required=True)
        p.add_argument("--round-context", type=Path, required=True)
        p.add_argument("--trajectories", type=Path, required=True)
        p.add_argument("--splits", type=Path, required=True, help="TSV: recording id, split")
        p.add_argument("--model", type=Path, required=True)
        p.add_argument("--spectate", type=Path, default=None,
                       help="highlighted ring per Round (spectate_probe.py), for dead recorders")
        p.add_argument("--views", type=Path, default=None,
                       help="view directions per Round (extract_view_direction.py)")
        if name == "run":
            p.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    return cmd_fit(args) if args.cmd == "fit" else cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
