"""Automatic improvement cycle: more development recordings, better recognisers.

One command runs every registered task over the recordings the catalog allows for
development. Per task:

1. Recordings come from ``RecordingCatalog.learning_view`` (TRAIN / VALIDATION /
   DEV_COMPARISON, fixed per physical match when first seen). FINAL_HOLDOUT never
   enters, even if a row says otherwise; QUALIFICATION enters only where the user
   authorised its development use (the catalog decides that).
2. Recordings whose inputs are not ready yet are listed as pending, not guessed.
3. The task fits on TRAIN only.
4. The candidate and the ACTIVE version are both measured on the same VALIDATION
   recordings; the gate (``GatePolicy``) reads only those metrics. DEV_COMPARISON is
   reported and never decides.
5. An adopted candidate becomes the development ACTIVE version. Formal promotion is
   a separate, approved step (``ModelRegistry.promote_formal``).

The report (JSON and a short Japanese summary) lists what changed, why a candidate
was rejected, which recordings wait for inputs, and optionally how the VALIDATION
metric grows with the number of TRAIN matches.
"""

from __future__ import annotations

import hashlib
import json
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from .model_registry import GatePolicy, ModelRegistry

LEARNING_SPLITS = ("TRAIN", "VALIDATION", "DEV_COMPARISON")
NEVER_AUTOMATIC = frozenset({"FINAL_HOLDOUT"})


class CycleError(ValueError):
    """The cycle refuses to run on inconsistent inputs."""


@dataclass(frozen=True)
class Item:
    """One development recording as the cycle sees it."""

    source_id: str
    physical_match_id: str
    split: str
    catalog_split: str = "DEVELOPMENT"
    order: int = 0


def items_from_view(rows: Sequence[Mapping[str, Any]]) -> list[Item]:
    """Items from ``RecordingCatalog.learning_view`` rows, with leakage checks."""
    items: list[Item] = []
    by_match: dict[str, str] = {}
    for row in rows:
        catalog_split = str(row.get("catalog_split", "DEVELOPMENT"))
        if catalog_split in NEVER_AUTOMATIC:
            continue
        split = str(row["split"])
        if split not in LEARNING_SPLITS:
            raise CycleError(f"{row['source_id']}: split {split} is not a development split")
        match = str(row["physical_match_id"])
        if by_match.setdefault(match, split) != split:
            raise CycleError(f"{match} spans {by_match[match]} and {split}")
        items.append(Item(str(row["source_id"]), match, split, catalog_split,
                          int(row.get("order", len(items)))))
    return sorted(items, key=lambda i: (i.order, i.source_id))


@dataclass
class Fitted:
    family: str
    config: dict[str, Any]
    document: dict[str, Any]
    arrays: dict[str, np.ndarray] = field(default_factory=dict)


@dataclass
class CycleContext:
    workspace: Path
    catalog: Any = None
    curve_sizes: tuple[int, ...] = ()

    @property
    def models(self) -> ModelRegistry:
        return ModelRegistry(self.workspace / "models")


def _prefixed(prefix: str, metrics: Mapping[str, float]) -> dict[str, float]:
    return {f"{prefix}_{k}": float(v) for k, v in metrics.items()}


def _fingerprint(items: Sequence[Item]) -> str:
    text = "\n".join(sorted(f"{i.source_id}:{i.physical_match_id}" for i in items))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class Task(ABC):
    """A recogniser the cycle can refit. Subclasses supply fit and evaluate."""

    name: str = ""
    title: str = ""
    policy: GatePolicy = GatePolicy(metric="validation_accuracy", guard_metrics=())
    # The learning curve refits once per size; tasks with an expensive fit turn it off.
    supports_curve: bool = True

    @abstractmethod
    def missing(self, item: Item) -> str | None:
        """Why ``item`` cannot be used yet, or None when its inputs are ready."""

    @abstractmethod
    def fit(self, train: Sequence[Item]) -> Fitted:
        """Fit on TRAIN recordings only."""

    @abstractmethod
    def evaluate(self, fitted: Fitted, items: Sequence[Item]) -> dict[str, float]:
        """Unprefixed metrics (``accuracy``, ``abstain_rate``, guards) on ``items``."""

    def apply(self, fitted: Fitted, version_id: str, items: Sequence[Item],
              out: Path) -> dict[str, Any]:
        """Write this version's readings of ``items`` to ``out`` (development use)."""
        raise CycleError(f"{self.name}: この認識器の採用版は、このコマンドでは使えません")

    def baseline(self) -> Fitted | None:
        """The version in use before the first cycle (registered first, if any)."""
        return None

    def trained_on(self, fitted: Fitted) -> set[str]:
        """Recordings a version was fitted on, as far as its document or config says."""
        names: set[str] = set()
        for source in (fitted.document, fitted.config):
            for key in ("trained_on", "train"):
                value = source.get(key)
                if isinstance(value, list | tuple):
                    names.update(str(v) for v in value)
        return names

    def load(self, models: ModelRegistry, version_id: str) -> Fitted:
        version = models.versions[version_id]
        return Fitted(version.family, dict(version.config),
                      models.load_document(version_id) or {}, models.load_arrays(version_id))

    def run(self, context: CycleContext, items: Sequence[Item]) -> dict[str, Any]:
        return run_standard(self, context, items)


def _register(models: ModelRegistry, task: Task, fitted: Fitted, metrics: dict[str, float],
              fingerprint: str) -> str:
    version = models.register(task.name, fitted.family, fitted.arrays, fitted.config, metrics,
                              fingerprint, document=fitted.document)
    return version.version_id


def write_active(workspace: Path, task_name: str, models: ModelRegistry) -> Path | None:
    """Copy the ACTIVE document to ``active/<task>.json`` for development runs.

    With no ACTIVE version the copy is removed: a version taken out of service must
    not stay in use through it. The registry keeps the document itself.
    """
    active = models.active_id(task_name)
    path = workspace / "active" / f"{task_name}.json"
    if active is None:
        path.unlink(missing_ok=True)
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = models.load_document(active) or {}
    payload = {**doc, "version_id": active, "task": task_name}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1, default=str),
                    encoding="utf-8")
    return path


def run_standard(task: Task, context: CycleContext, items: Sequence[Item]) -> dict[str, Any]:
    started = time.time()
    models = context.models
    usable: dict[str, list[Item]] = {s: [] for s in LEARNING_SPLITS}
    pending = []
    for item in items:
        reason = task.missing(item)
        if reason is None:
            usable[item.split].append(item)
        else:
            pending.append({"source_id": item.source_id, "split": item.split, "reason": reason})
    report: dict[str, Any] = {
        "task": task.name, "title": task.title,
        "usable": {s: len(v) for s, v in usable.items()}, "pending": pending,
        "active_before": models.active_id(task.name),
    }
    train, validation, comparison = (usable["TRAIN"], usable["VALIDATION"],
                                     usable["DEV_COMPARISON"])
    if not train or not validation:
        report.update(status="waiting", reason="TRAIN と VALIDATION の両方に使える録画が要る")
        return report
    held_out = {i.source_id for i in (*validation, *comparison)}
    if report["active_before"] is None:
        base = task.baseline()
        leaked = set() if base is None else task.trained_on(base) & held_out
        if base is not None and leaked:
            # Measured on recordings it was fitted on, it would look better than it is.
            report["baseline_skipped"] = (
                f"既存の版は VALIDATION・DEV_COMPARISON の {len(leaked)} 本で学習済みのため、"
                "比較の基準にしない")
        elif base is not None:
            metrics = _prefixed("validation", task.evaluate(base, validation))
            base_id = _register(models, task, base, metrics, "baseline")
            if models.versions[base_id].status == "CANDIDATE":
                models.decide(base_id, task.policy)
            report["baseline"] = base_id
    active_id = models.active_id(task.name)
    if active_id is not None:
        leaked = task.trained_on(task.load(models, active_id)) & held_out
        if leaked:
            models.retire(active_id, f"fitted on {len(leaked)} held-out recordings")
            report["active_retired"] = (
                f"いまの版は VALIDATION・DEV_COMPARISON の {len(leaked)} 本で学習済みのため、"
                "比較から外した")
    fitted = task.fit(train)
    metrics = _prefixed("validation", task.evaluate(fitted, validation))
    if comparison:
        metrics.update(_prefixed("dev_comparison", task.evaluate(fitted, comparison)))
    metrics["train_recordings"] = float(len(train))
    version_id = _register(models, task, fitted, metrics, _fingerprint(train))
    active = models.active_id(task.name)
    baseline_metrics = None
    if active is not None and active != version_id:
        current = task.load(models, active)
        baseline_metrics = _prefixed("validation", task.evaluate(current, validation))
        report["active_metrics_now"] = baseline_metrics
    version = models.versions[version_id]
    # A rejection is only as current as what it was measured on. The same candidate
    # (same TRAIN, same fit) is decided again every cycle with this cycle's numbers:
    # VALIDATION may have grown, and the version it was compared with may be gone.
    stale = version.status == "REJECTED"
    if stale:
        models.remeasure(version_id, metrics)
    if version.status == "CANDIDATE" or stale:
        decision = models.decide(version_id, task.policy, baseline_metrics=baseline_metrics)
        report["status"] = "adopted" if decision["adopt"] else "rejected"
    else:
        decision = version.decision
        report["status"] = "unchanged"
    report.update(candidate=version_id, candidate_metrics=metrics, decision=decision,
                  active_after=models.active_id(task.name))
    path = write_active(context.workspace, task.name, models)
    report["active_document"] = None if path is None else str(path)
    if context.curve_sizes and task.supports_curve:
        report["curve"] = learning_curve(task, train, validation, context.curve_sizes)
    report["seconds"] = round(time.time() - started, 1)
    return report


def apply_active(context: CycleContext, task: Task, items: Sequence[Item], out: Path
                 ) -> dict[str, Any]:
    """Run the ACTIVE version of ``task`` on every development recording with its inputs.

    ``items`` come from ``items_from_view``, so FINAL_HOLDOUT and recordings without a
    development authorisation never reach a task. Output is development-only.
    """
    models = context.models
    active = models.active_id(task.name)
    if active is None:
        raise CycleError(f"{task.name}: 採用中の版がありません")
    pending = [{"source_id": i.source_id, "split": i.split, "reason": reason}
               for i in items if (reason := task.missing(i)) is not None]
    skipped = {row["source_id"] for row in pending}
    usable = [i for i in items if i.source_id not in skipped]
    if not usable:
        raise CycleError(f"{task.name}: 入力がそろった録画がありません")
    summary = task.apply(task.load(models, active), active, usable, out)
    return {"task": task.name, "version_id": active, "qualified": False, "formal_outputs": 0,
            "recordings": len(usable), "pending": pending, "summary": summary}


def learning_curve(task: Task, train: Sequence[Item], validation: Sequence[Item],
                   sizes: Sequence[int]) -> list[dict[str, Any]]:
    """VALIDATION metrics when fitting on the first N TRAIN matches (reporting only)."""
    matches: list[str] = []
    for item in train:
        if item.physical_match_id not in matches:
            matches.append(item.physical_match_id)
    rows = []
    for size in sorted({*sizes, len(matches)}):
        if size < 1 or size > len(matches):
            continue
        keep = set(matches[:size])
        fitted = task.fit([i for i in train if i.physical_match_id in keep])
        rows.append({"train_matches": size, **task.evaluate(fitted, validation)})
    return rows


def run_cycle(context: CycleContext, tasks: Sequence[Task], items: Sequence[Item]
              ) -> dict[str, Any]:
    if any(i.catalog_split in NEVER_AUTOMATIC for i in items):
        raise CycleError("FINAL_HOLDOUT recordings never enter the automatic cycle")
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    results = []
    for task in tasks:
        try:
            results.append(task.run(context, items))
        except Exception as exc:  # one broken task must not stop the others
            results.append({"task": task.name, "title": task.title, "status": "failed",
                            "reason": f"{type(exc).__name__}: {exc}"})
    counts = {s: sum(i.split == s for i in items) for s in LEARNING_SPLITS}
    report = {"schema": "auto_improvement_cycle_v1", "started_at": started,
              "recordings": counts, "tasks": results, "formal_outputs": 0}
    save_report(context.workspace, report)
    return report


STATUS_JA = {"adopted": "採用", "rejected": "据え置き（不採用）", "unchanged": "変化なし",
             "waiting": "録画待ち", "failed": "失敗"}


def _fmt(value: Any) -> str:
    return "-" if value is None else f"{value:.3f}" if isinstance(value, float) else str(value)


def _error_breakdown(tasks: Sequence[Mapping[str, Any]]) -> list[str]:
    """Error rates split into the half-second phase changes and the rest."""
    lines: list[str] = []
    for t in tasks:
        metrics = t.get("candidate_metrics") or {}
        rows = [(name, metrics[f"{split}_error_rate"],
                 metrics[f"{split}_transition_error_rate"])
                for split, name in (("validation", "VALIDATION"),
                                    ("dev_comparison", "DEV_COMPARISON"))
                if f"{split}_transition_error_rate" in metrics]
        if not rows:
            continue
        lines += ["", f"## 誤判定の内訳（{t.get('title') or t['task']}、候補）", "",
                  "状態は秒の頭の画面で決め、正解は秒の真ん中の画面で付けています。"
                  "その間に場面が切り替わり、次の秒では正しく答えている誤判定を"
                  "「切り替わりの0.5秒の差」として分けています。", "",
                  "| 録画 | 誤判定率 | うち切り替わりの0.5秒の差 | それ以外 |",
                  "| --- | --- | --- | --- |"]
        lines += [f"| {name} | {err:.2%} | {late:.2%} | {err - late:.2%} |"
                  for name, err, late in rows]
    return lines


def render_markdown(report: Mapping[str, Any]) -> str:
    rec = report["recordings"]
    lines = [f"# 自動改善サイクルの結果（{report['started_at']}）", "",
             f"開発用の録画: TRAIN {rec['TRAIN']}本、VALIDATION {rec['VALIDATION']}本、"
             f"DEV_COMPARISON {rec['DEV_COMPARISON']}本。FINAL_HOLDOUT は読んでいません。", "",
             "| 認識器 | 結果 | 検証用の正答率（いま → 候補） | 学習に使った録画 | 理由 |",
             "| --- | --- | --- | --- | --- |"]
    for t in report["tasks"]:
        before = (t.get("active_metrics_now") or {}).get("validation_accuracy")
        after = (t.get("candidate_metrics") or {}).get("validation_accuracy")
        reason = (t.get("decision") or {}).get("reason") or t.get("reason", "")
        note = t.get("baseline_skipped") or t.get("active_retired")
        if note:
            reason = f"{reason}（{note}）"

        lines.append(f"| {t.get('title') or t['task']} | {STATUS_JA.get(t['status'], t['status'])}"
                     f" | {_fmt(before)} → {_fmt(after)} | "
                     f"{(t.get('usable') or {}).get('TRAIN', '-')} | {reason} |")
    lines += _error_breakdown(report["tasks"])
    pending = [(t.get("title") or t["task"], p) for t in report["tasks"]
               for p in t.get("pending", [])]
    if pending:
        lines += ["", "## 入力がそろっていない録画", ""]
        lines += [f"- {title}: {p['source_id']}（{p['split']}）{p['reason']}"
                  for title, p in pending]
    for t in report["tasks"]:
        if t.get("curve"):
            lines += ["", f"## 録画数と精度（{t.get('title') or t['task']}、VALIDATION）", "",
                      "| 学習に使った試合 | 正答率 |", "| --- | --- |"]
            lines += [f"| {row['train_matches']} | {_fmt(row.get('accuracy'))} |"
                      for row in t["curve"]]
    return "\n".join(lines) + "\n"


def save_report(workspace: Path, report: Mapping[str, Any]) -> Path:
    folder = workspace / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = str(report["started_at"]).replace(":", "").replace("-", "")
    path = folder / f"auto_cycle_{stamp}.json"
    text = json.dumps(report, ensure_ascii=False, indent=1, default=str)
    path.write_text(text, encoding="utf-8")
    (folder / "auto_cycle_latest.json").write_text(text, encoding="utf-8")
    markdown = render_markdown(report)
    (folder / f"auto_cycle_{stamp}.md").write_text(markdown, encoding="utf-8")
    (folder / "auto_cycle_latest.md").write_text(markdown, encoding="utf-8")
    return path
