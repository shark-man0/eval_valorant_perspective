"""Run the automatic improvement cycle over every development recording (private data).

    python scripts/learning/auto_cycle.py --config auto_cycle_PRIVATE.json
    python scripts/learning/auto_cycle.py --config auto_cycle_PRIVATE.json --plan
    python scripts/learning/auto_cycle.py --config auto_cycle_PRIVATE.json --rollback TASK
    python scripts/learning/auto_cycle.py --config auto_cycle_PRIVATE.json --apply TASK --out DIR

The config (kept outside Git) names the catalog, the private workspace and, per task,
where its inputs are. A task without a section is skipped::

    {
     "catalog": "/path/to/catalog", "path_map": {},
     "workspace": "/path/to/auto_improvement_PRIVATE",
     "curve_sizes": [1, 2, 4, 8, 16],
     "tasks": {
      "spike_site_audio": {"tones": "...", "round_context": "...", "trajectories": "...",
                           "views": null, "spectate": null, "baseline_model": null},
      "temporal_thresholds": {"runs": "...", "policy": "...", "labels": "...",
                              "workers": 2},
      "portrait_identity": {"workspace": "...", "cache": null}
     }
    }

``--apply`` runs the adopted version of TASK on every development recording that has its
inputs and writes the readings to DIR (``spike_site_audio`` only: the Round table that
``timeline_evaluation evaluate --spike-plant`` reads). ``--plan`` only lists which
recordings each task can use and what is missing. The
report goes to ``<workspace>/reports/auto_cycle_latest.md`` (and ``.json``).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for entry in (ROOT, ROOT / "src"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from valorant_ai_coach.learning.auto import (  # noqa: E402
    CycleContext,
    Item,
    Task,
    apply_active,
    items_from_view,
    render_markdown,
    run_cycle,
    write_active,
)


def _path(value: Any) -> Path | None:
    return None if value in (None, "") else Path(str(value)).expanduser()


def build_tasks(config: dict[str, Any], workspace: Path, only: set[str] | None) -> list[Task]:
    sections = config.get("tasks", {})
    tasks: list[Task] = []
    for name, section in sections.items():
        if only and name not in only:
            continue
        if name == "spike_site_audio":
            from scripts.learning.task_spike_site_audio import SpikeSiteAudioTask

            tasks.append(SpikeSiteAudioTask(
                tones=_path(section["tones"]), round_context=_path(section["round_context"]),
                trajectories=_path(section["trajectories"]), views=_path(section.get("views")),
                spectate=_path(section.get("spectate")),
                baseline_model=_path(section.get("baseline_model"))))
        elif name == "temporal_thresholds":
            from valorant_ai_coach.learning.temporal_tuning import (
                ExportRunner,
                TemporalThresholdTask,
            )
            from valorant_ai_coach.learning.tunable import load_values

            runner = ExportRunner(_path(section["runs"]), _path(section["policy"]))
            active = workspace / "active" / "temporal_thresholds.json"
            tasks.append(TemporalThresholdTask(
                labels=_path(section["labels"]), runner=runner, ready=runner.ready,
                cache=workspace / "cache" / "temporal_thresholds",
                start=load_values(active) if active.exists() else None,
                workers=int(section.get("workers", 1))))
        elif name == "portrait_identity":
            from valorant_ai_coach.learning.portrait_task import PortraitIdentityTask

            tasks.append(PortraitIdentityTask(workspace=_path(section["workspace"]),
                                              cache=_path(section.get("cache"))))
        else:
            raise SystemExit(f"Unknown task {name}")
    return tasks


def plan(tasks: list[Task], items: list[Item]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for task in tasks:
        try:
            rows = [{"source_id": i.source_id, "split": i.split, "missing": task.missing(i)}
                    for i in items]
        except NotImplementedError:
            continue
        out[task.name] = {
            "ready": {s: sum(r["split"] == s and r["missing"] is None for r in rows)
                      for s in ("TRAIN", "VALIDATION", "DEV_COMPARISON")},
            "missing": [r for r in rows if r["missing"]]}
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--tasks", help="comma-separated task names (default: all configured)")
    parser.add_argument("--plan", action="store_true", help="list usable recordings only")
    parser.add_argument("--rollback", metavar="TASK",
                        help="re-activate the previous version of TASK")
    parser.add_argument("--apply", metavar="TASK",
                        help="run the adopted version of TASK on the development recordings")
    parser.add_argument("--out", type=Path, help="output directory of --apply")
    parser.add_argument("--no-curve", action="store_true", help="skip the learning curve")
    args = parser.parse_args(argv)
    if (args.apply is None) != (args.out is None):
        parser.error("--apply と --out は一緒に指定してください")
    config = json.loads(args.config.read_text(encoding="utf-8"))
    workspace = _path(config["workspace"])
    assert workspace is not None
    context = CycleContext(workspace)
    if args.rollback:
        models = context.models
        target = models.rollback(args.rollback)
        if target:
            write_active(workspace, args.rollback, models)
        print(json.dumps({"task": args.rollback, "active": target}, ensure_ascii=False))
        return 0 if target else 1
    from valorant_ai_coach.recordings.catalog import RecordingCatalog

    catalog = RecordingCatalog(_path(config["catalog"]), path_map=config.get("path_map") or {})
    items = items_from_view(catalog.learning_view(include_authorised_exposed=True))
    if args.apply:
        chosen = build_tasks(config, workspace, {args.apply})
        if not chosen:
            parser.error(f"設定に {args.apply} がありません")
        print(json.dumps(apply_active(context, chosen[0], items, args.out),
                         ensure_ascii=False, indent=1))
        return 0
    only = set(args.tasks.split(",")) if args.tasks else None
    tasks = build_tasks(config, workspace, only)
    if args.plan:
        print(json.dumps(plan(tasks, items), ensure_ascii=False, indent=1))
        return 0
    context.catalog = catalog
    if not args.no_curve:
        context.curve_sizes = tuple(int(s) for s in config.get("curve_sizes", ()))
    report = run_cycle(context, tasks, items)
    sys.stdout.write(render_markdown(report))
    return 1 if any(t["status"] == "failed" for t in report["tasks"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
