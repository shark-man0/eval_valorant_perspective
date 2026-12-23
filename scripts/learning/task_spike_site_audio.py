"""Automatic-cycle task: the spike site from the game audio (``scripts/audio/spike_audio.py``).

Inputs per recording are the files ``spike_audio.py`` already reads: tone features,
the Round context and the 5 Hz trajectory (optionally view and spectate CSVs). The
weak label is the plant site the minimap shows (gold icon or defender marker); no
person labels anything.

Metrics on a set of recordings, over the Rounds whose site the minimap shows:

* ``accuracy``: audio site equals the minimap site, over all those Rounds
  (abstaining counts as not correct, so deciding more Rounds correctly raises it)
* ``precision``: correct over decided (the gate refuses any drop)
* ``abstain_rate``: share of those Rounds the audio leaves UNKNOWN
* ``precision_wilson95_lower``: the lower bound used by the promotion dry run
"""

from __future__ import annotations

from argparse import Namespace
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from scripts.audio import spike_audio as sa
from valorant_ai_coach.audio.spike_direction import DirectionModel
from valorant_ai_coach.audio.spike_site import UNKNOWN, SiteAudioModel
from valorant_ai_coach.learning.auto import Fitted, Item, Task
from valorant_ai_coach.learning.model_registry import GatePolicy


class SpikeSiteAudioTask(Task):
    name = "spike_site_audio"
    title = "設置サイト（音）"
    policy = GatePolicy(metric="validation_accuracy", min_improvement=0.005,
                        guard_metrics=("validation_precision",), max_guard_drop=0.0)

    def __init__(self, *, tones: Path, round_context: Path, trajectories: Path,
                 views: Path | None = None, spectate: Path | None = None,
                 baseline_model: Path | None = None) -> None:
        self.args = Namespace(tones=tones, round_context=round_context,
                              trajectories=trajectories, views=views, spectate=spectate)
        self.baseline_model = baseline_model
        self._recordings: dict[str, sa.Recording] = {}

    def missing(self, item: Item) -> str | None:
        rid = item.source_id
        needed = {
            "音の特徴": self.args.tones / f"{rid}.npz",
            "Round の文脈": self.args.round_context / rid / "round_context_PRIVATE.csv",
            "5Hz 軌跡": self.args.trajectories / f"{rid}.trajectory.json",
        }
        absent = [name for name, path in needed.items() if not path.exists()]
        return None if not absent else "・".join(absent) + " がまだない"

    def recording(self, item: Item) -> sa.Recording:
        if item.source_id not in self._recordings:
            self._recordings[item.source_id] = sa.load_recording(item.source_id, item.split,
                                                                 self.args)
        return self._recordings[item.source_id]

    def fit(self, train: Sequence[Item]) -> Fitted:
        recs = [self.recording(i) for i in train]
        doc = sa.fit_document(recs)
        return Fitted("loudness_table", {"trained_on": sorted(r.rid for r in recs)}, doc)

    def baseline(self) -> Fitted | None:
        if self.baseline_model is None:
            return None
        import json

        doc = json.loads(self.baseline_model.read_text(encoding="utf-8"))
        return Fitted("loudness_table_baseline", {"source": self.baseline_model.name}, doc)

    def apply(self, fitted: Fitted, version_id: str, items: Sequence[Item],
              out: Path) -> dict[str, Any]:
        return sa.run_document(fitted.document, (self.recording(i) for i in items), out,
                               model_name=version_id)

    def evaluate(self, fitted: Fitted, items: Sequence[Item]) -> dict[str, float]:
        doc = fitted.document
        model = SiteAudioModel.from_json(doc)
        centres: dict[str, Any] = doc.get("site_centres_px", {})
        direction = DirectionModel.from_json(doc["direction"]) if "direction" in doc else None
        weight = float(doc.get("direction_weight", 0.0))
        known = decided = correct = 0
        for item in items:
            rec = self.recording(item)
            for r in rec.rounds:
                if r.get("plant_site_reason") not in sa.KNOWN_SITE_REASONS:
                    continue
                train = sa.round_train(rec, r)
                obs, _ = sa.round_observations(rec, r, train, centres)
                dobs = sa.round_direction(rec, r, train, centres)
                site = model.classify(obs, sa.direction_extra(direction, weight, dobs)).site
                known += 1
                if site != UNKNOWN:
                    decided += 1
                    correct += site == r["plant_site"]
        lower = sa._wilson_lower(correct, decided)
        return {
            "accuracy": correct / known if known else 0.0,
            "precision": correct / decided if decided else 0.0,
            "abstain_rate": 1 - decided / known if known else 1.0,
            "precision_wilson95_lower": 0.0 if lower is None else lower,
            "known_site_rounds": float(known),
        }
