"""What the spike plant promotion would add, from the Round table alone (development).

Reads ``spike_audio_rounds_PRIVATE.csv`` (``spike_audio.py run``) and applies the plant
gates and the site priority of ``facts/spike_plant_promotion`` with the configured site
sources and with ``audio_beeps`` / ``recorder_on_site`` switched on. Round windows are not
checked here (that needs the shared timeline); counts are an upper bound.

Also checks, without hand labels, whether the audio site is ready to be switched on:
on held-out recordings (not used to fit the audio model), the audio site is compared
with the minimap site (gold icon or defender marker) where both exist. The audio site is
``ready`` when the Wilson lower bound of that agreement is at least ``--min-agreement``.
Nothing is promoted or written to the application; the output is one JSON document.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from valorant_ai_coach.facts.spike_plant_promotion import (
    MINIMAP_SOURCES,
    UNKNOWN,
    PlantRow,
    SpikePlantPolicy,
    decide_site,
)

HELD_OUT = "development_only_held_out"


def wilson_lower(k: int, n: int, z: float = 1.96) -> float | None:
    if n == 0:
        return None
    p = k / n
    centre = p + z * z / (2 * n)
    spread = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (centre - spread) / (1 + z * z / n)


def plant_gate(row: PlantRow, policy: SpikePlantPolicy) -> str:
    """``ok`` or the abstention reason, without the Round-window checks."""
    if row.plant_by_sec is None:
        return "audio_only_plant" if row.plant_check == "audio_only" else "no_plant"
    if row.plant_after_sec is None:
        return "no_plant_bracket"
    if not 0 <= row.plant_by_sec - row.plant_after_sec <= policy.max_plant_bracket_sec:
        return "plant_bracket_too_wide"
    if policy.require_audio_train and not row.audio_spike:
        return "no_beeps_heard"
    return "ok"


def tally(rows: Iterable[PlantRow], policy: SpikePlantPolicy) -> dict[str, Any]:
    gates: Counter[str] = Counter()
    sources: Counter[str] = Counter()
    by_side: Counter[str] = Counter()
    for row in rows:
        gate = plant_gate(row, policy)
        if gate == "no_plant":
            continue
        gates[gate] += 1
        if gate != "ok":
            continue
        decision = decide_site(row, policy)
        sources[decision.source if decision.site != UNKNOWN else f"UNKNOWN:{decision.source}"] += 1
        if decision.site != UNKNOWN:
            by_side[row.side] += 1
    promoted = gates["ok"]
    with_site = sum(v for k, v in sources.items() if not k.startswith("UNKNOWN:"))
    return {"plants_promoted": promoted, "plants_with_site": with_site,
            "plants_with_site_by_side": dict(sorted(by_side.items())),
            "gates": dict(sorted(gates.items())),
            "site_sources": dict(sorted(sources.items()))}


def audio_readiness(rows: Sequence[PlantRow], policy: SpikePlantPolicy,
                    min_agreement: float) -> dict[str, Any]:
    pairs = [(r.audio_site == r.minimap_site, r) for r in rows
             if r.qualification == HELD_OUT and r.minimap_reason in MINIMAP_SOURCES
             and r.minimap_site != UNKNOWN and r.audio_site != UNKNOWN
             and (r.audio_site_margin is None or r.audio_site_margin >= policy.min_audio_margin)]
    agree = sum(ok for ok, _ in pairs)
    lower = wilson_lower(agree, len(pairs))
    by_side = Counter((r.side, ok) for ok, r in pairs)
    return {
        "reference": "minimap site (gold_icon / defender_marker) on held-out recordings",
        "compared": len(pairs), "agree": agree,
        "agreement": None if not pairs else round(agree / len(pairs), 4),
        "wilson_lower_95": None if lower is None else round(lower, 4),
        "min_agreement": min_agreement,
        "by_side": {f"{side}:{'agree' if ok else 'disagree'}": n
                    for (side, ok), n in sorted(by_side.items())},
        "ready": lower is not None and lower >= min_agreement,
        "disagreements": [f"{r.source_id} r{r.round_index}" for ok, r in pairs if not ok],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("rounds", type=Path, help="spike_audio_rounds_PRIVATE.csv")
    parser.add_argument("--policy", type=Path, help="config/timeline_promotion_v1.json の代替")
    parser.add_argument("--min-agreement", type=float, default=0.9)
    args = parser.parse_args(argv)
    with args.rounds.open(encoding="utf-8", newline="") as handle:
        rows = [PlantRow.from_csv(r) for r in csv.DictReader(handle)]
    policy = SpikePlantPolicy.load(args.policy)
    with_audio = policy.with_sources(audio_beeps=True, recorder_on_site=True)
    doc = {
        "schema": "development_spike_plant_promotion_dry_run_v1",
        "qualification": "development_only", "formal_outputs": 0,
        "rounds": len(rows), "recordings": len({r.source_id for r in rows}),
        "configured": tally(rows, policy),
        "with_audio_and_recorder": tally(rows, with_audio),
        "audio_site_readiness": audio_readiness(rows, policy, args.min_agreement),
    }
    json.dump(doc, sys.stdout, ensure_ascii=False, indent=1)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
