"""Automatic-cycle adapter for the existing portrait-identity pipeline (#105 / #154).

The portrait task already has its own registry, feature cache and gate
(``pipeline.run_cycle``). This adapter only feeds it: the HUD crop archives the
catalog lists for development (``learning_archives``) are synced into the portrait
registry, then one cycle runs. Recordings without a crop archive are reported as
pending.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .auto import CycleContext, Fitted, Item, Task


class PortraitIdentityTask(Task):
    name = "portrait_identity"
    title = "上部バーの顔からエージェント特定"

    def __init__(self, *, workspace: Path, cache: Path | None = None,
                 artifact_kind: str = "frames") -> None:
        self.workspace = workspace
        self.cache = cache
        self.artifact_kind = artifact_kind

    # The pipeline fits and gates by itself; these are never called.
    def missing(self, item: Item) -> str | None:
        raise NotImplementedError

    def fit(self, train: Sequence[Item]) -> Fitted:
        raise NotImplementedError

    def evaluate(self, fitted: Fitted, items: Sequence[Item]) -> dict[str, float]:
        raise NotImplementedError

    def run(self, context: CycleContext, items: Sequence[Item]) -> dict[str, Any]:
        from . import pipeline

        if context.catalog is None:
            raise ValueError("The portrait task needs the recording catalog")
        allowed = {i.source_id for i in items}
        rows = [r for r in context.catalog.learning_archives(
            artifact_kind=self.artifact_kind, include_authorised_exposed=True)
            if set(r["recording_ids"]) <= allowed]
        covered = {rid for r in rows for rid in r["recording_ids"]}
        pending = [{"source_id": i.source_id, "split": i.split,
                    "reason": "上部バーの切り出し（frames）がまだない"}
                   for i in items if i.source_id not in covered]
        workspace = pipeline.Workspace(self.workspace)
        registry = workspace.dataset
        sync = context.catalog.sync_learning_registry(registry, rows)
        models = workspace.models
        before = models.active_id(pipeline.TASK)
        cycle = pipeline.run_cycle(workspace, pipeline.Context(workspace, self.cache))
        decision = cycle["decision"] or {}
        after = models.active_id(pipeline.TASK)
        status = ("adopted" if after != before and decision.get("adopt")
                  else "unchanged" if cycle["version_id"] == before else "rejected")
        baseline = None if before is None else models.versions[before].metrics
        return {
            "task": self.name, "title": self.title, "status": status,
            "usable": {s: registry.summary()["splits"][s]["sources"]
                       for s in ("TRAIN", "VALIDATION", "DEV_COMPARISON")},
            "pending": pending, "sync": sync, "active_before": before, "active_after": after,
            "active_metrics_now": baseline, "candidate": cycle["version_id"],
            "candidate_metrics": cycle["metrics"], "decision": decision,
        }
