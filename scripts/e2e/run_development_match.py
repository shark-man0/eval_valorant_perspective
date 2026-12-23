"""Run one DEVELOPMENT recording from the video to a stored evaluation, in one command.

Steps, each with its elapsed time, memory and output size recorded:

1. ``acquisition`` .. ``compact``: the shared timeline, built by the same function and
   options as the independent evaluation path (``temporal.independent_evaluation``);
2. ``second_features``: per-second HUD readings (``extract_second_features.py``);
3. ``evaluation``: formal promotion, rules and storage (``timeline_evaluation.run``)
   under a ``DEV-`` match id in the given application database.

No AI is called: a GOOD/IMPROVE appears only where the deterministic rule engine
decided it, the rest is stored as unscored. The recording must be admitted for
``development_analysis`` in the catalog; the catalog is only read. Interrupt and run
the same command with ``--resume`` to continue; a run whose inputs or code changed
is refused.

Run it with ``src`` on PYTHONPATH. A private reader configuration can name reader
modules outside this repository; add their folders to PYTHONPATH too.

Usage::

    python scripts/e2e/run_development_match.py \\
        --catalog CATALOG --recording REC_ID --reader-config screen_PRIVATE.json \\
        --label-reference label.png --remote-hint hint.png --remote-duration bat.png \\
        --camera-hint camera.png --knowledge-cache CACHE \\
        --database APP_DATA/app.db --output NEW_PRIVATE_DIR
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import shutil
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from valorant_ai_coach.application import timeline_evaluation
from valorant_ai_coach.recordings.catalog import RecordingCatalog
from valorant_ai_coach.temporal import independent_evaluation as timeline_path
from valorant_ai_coach.temporal.replay import file_sha, read_json, write_private

VERSION = "development_match_run_v1"
PURPOSE = "development_analysis"
REPOSITORY = Path(__file__).resolve().parents[2]
FEATURES_SCRIPT = REPOSITORY / "scripts" / "knowledge" / "extract_second_features.py"
MINIMUM_FREE_BYTES = 12 * 2**30


def _load_features_module() -> ModuleType:
    if importlib.util.find_spec("av") is None:  # the script imports it only when it decodes
        raise ValueError("The feature step needs PyAV (pip install av)")
    spec = importlib.util.spec_from_file_location("extract_second_features", FEATURES_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _reader_fingerprint(reader_config: Path) -> str:
    """Build the screen reader once, so a missing part surfaces before the long run."""
    # The timeline package imports ``scripts.diagnostics``; the command must work with
    # only ``src`` on PYTHONPATH.
    if str(REPOSITORY) not in sys.path:
        sys.path.insert(0, str(REPOSITORY))
    from valorant_ai_coach.temporal.screen_cues import ScreenCueObserver

    try:
        return str(ScreenCueObserver(reader_config).fingerprint)
    except ModuleNotFoundError as error:
        raise ValueError(
            f"The reader configuration needs the module {error.name!r}, which is not part of "
            "this repository; add its folder to PYTHONPATH"
        ) from error


def _peak_memory() -> dict[str, int | None]:
    """Highest memory so far of this process and of its largest finished child."""
    try:
        import resource
    except ImportError:  # Windows
        return {"process_bytes": None, "largest_child_bytes": None}
    unit = 1 if sys.platform == "darwin" else 1024
    return {
        "process_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit,
        "largest_child_bytes": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * unit,
    }


def _folder_bytes(folder: Path) -> int:
    return sum(path.stat().st_size for path in folder.rglob("*") if path.is_file())


class StepLog:
    """Append-only step records, so an interrupted attempt keeps its time."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.path = folder / "steps_PRIVATE.jsonl"

    @contextmanager
    def step(self, name: str) -> Iterator[None]:
        print(f"[{datetime.now().astimezone():%H:%M:%S}] {name}", flush=True)
        started_at, started = datetime.now(UTC).isoformat(), time.monotonic()
        status = "interrupted"
        try:
            yield
            status = "done"
        finally:
            row = {
                "step": name, "status": status, "started_at": started_at,
                "seconds": round(time.monotonic() - started, 2),
                "peak_memory_so_far": _peak_memory(),
                "output_bytes": _folder_bytes(self.folder),
            }
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row) + "\n")

    def rows(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines()]


def _inputs(record: Any, reader_config: Path, references: dict[str, Path],
            knowledge_cache: Path) -> dict[str, Any]:
    """Everything that decides the result; a resumed run must match it exactly."""
    return {
        "version": VERSION,
        "recording_id": record.recording_id,
        "source_sha256": record.source_sha256,
        "options": timeline_path.FROZEN_OPTIONS,
        "reader_config_sha256": file_sha(reader_config),
        "reader_fingerprint": _reader_fingerprint(reader_config),
        "references_sha256": {name: file_sha(path) for name, path in sorted(references.items())},
        "knowledge_cache_sha256": {
            path.relative_to(knowledge_cache).as_posix(): file_sha(path)
            for path in sorted(knowledge_cache.rglob("*")) if path.is_file()
        },
        "code_digest": timeline_path.code_digest(),
        "features_script_sha256": file_sha(FEATURES_SCRIPT),
    }


def run_development_match(
    *, catalog_root: Path, recording_id: str, reader_config: Path,
    references: dict[str, Path], knowledge_cache: Path, database: Path, output: Path,
    resume: bool = False, path_map: dict[str, str] | None = None,
    minimum_free_bytes: int = MINIMUM_FREE_BYTES, workers: int | None = None,
) -> dict[str, Any]:
    if set(references) != set(timeline_path.REFERENCE_NAMES):
        raise ValueError("All camera panel references required")
    catalog = RecordingCatalog(catalog_root, path_map=path_map or {})
    if recording_id not in catalog.state.recordings:
        raise ValueError(f"Recording is not in the catalog: {recording_id}")
    catalog.guard([recording_id], PURPOSE)
    record = catalog.state.recordings[recording_id]
    # Load the readers now: missing assets must not surface after the long acquisition.
    features_module = _load_features_module()
    readers = features_module.Readers(knowledge_cache)
    inputs = _inputs(record, reader_config, references, knowledge_cache)
    if resume:
        output = output.expanduser().resolve()
        if read_json(output / "run_PRIVATE.json")["inputs"] != inputs:
            raise ValueError("Inputs or code changed; start a new output instead of resuming")
    else:
        output = output.expanduser().resolve()
        if output.exists() or any((p / ".git").exists() for p in output.parents):
            raise ValueError("New private output path outside Git required")
        output.parent.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(output.parent).free < minimum_free_bytes:
            raise ValueError("Not enough free disk space for the timeline")
        output.mkdir(mode=0o700)
        write_private(output / "run_PRIVATE.json", {
            "inputs": inputs, "started_at": datetime.now(UTC).isoformat(),
        })
    log = StepLog(output)
    location = record.locations.get("managed") or record.locations.get("original")
    video = catalog.local_path(location["path"])

    work = output / "timeline_run"
    done = work / "recording_done_PRIVATE.json"
    if not done.exists():
        work.mkdir(exist_ok=True)
        write_private(done, timeline_path.run_recording(
            work, catalog=catalog, recording_id=recording_id, purpose=PURPOSE,
            options=timeline_path.FROZEN_OPTIONS,
            policy={
                "catalog": str(catalog.root.resolve()), "path_map": dict(path_map or {}),
                "allowed_recording_ids": [recording_id], "purpose": PURPOSE,
            },
            reader_config=reader_config, references=references, step=log.step,
            workers=workers,
        ))
        shutil.rmtree(work / "checkpoint", ignore_errors=True)
    timeline = work / "timeline" / "timeline_PRIVATE.json"
    if not timeline.exists():
        timeline = timeline.with_name(timeline.name + ".gz")

    features = output / "features"
    marker = features / f"{recording_id}.done"
    if not marker.exists():
        features.mkdir(exist_ok=True)
        with log.step("second_features"):
            result = features_module.run(video, recording_id, record.source_sha256, features,
                                         readers, math.inf)
        marker.write_text(json.dumps(result), encoding="utf-8")

    evaluation = output / "evaluation"
    timeline_path._set_aside(evaluation)
    match_id = f"{timeline_evaluation.DEVELOPMENT_MATCH_PREFIX}{recording_id}"
    database.parent.mkdir(parents=True, exist_ok=True)
    with log.step("evaluation"):
        report = timeline_evaluation.run(
            timeline_path=timeline, output=evaluation, match_id=match_id, database=database,
            source_video_path=video, replace_development=True,
            second_features_path=features / f"{recording_id}.jsonl", save_economy_context=True,
        )
    steps = log.rows()
    receipt = {
        "version": VERSION,
        "qualification": "development_only",
        "formal_outputs": 0,
        "finished_at": datetime.now(UTC).isoformat(),
        "recording_id": recording_id,
        "match_id": match_id,
        "database": str(database.resolve()),
        "steps": steps,
        "total_seconds": round(sum(row["seconds"] for row in steps), 2),
        "output_bytes": _folder_bytes(output),
        "rounds_segmented": report["rounds_segmented"],
        "rounds_confirmed": report["formal_input_counts"]["rounds_confirmed"],
        "evaluation_counts": report["evaluation_counts"],
        "rules_ready_for_api": report["scorability"]["rules_ready_for_api"],
        "rules_deterministic_decided": report["scorability"]["rules_deterministic_decided"],
        "consistency_problems": len(report["consistency_problems"]),
    }
    target = output / "receipt_PRIVATE.json"
    timeline_path._set_aside(target)
    write_private(target, receipt)
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--recording", required=True)
    parser.add_argument("--reader-config", type=Path, required=True)
    for name in timeline_path.REFERENCE_NAMES:
        parser.add_argument("--" + name.replace("_", "-"), type=Path, required=True)
    parser.add_argument("--knowledge-cache", type=Path,
                        default=os.environ.get("VALORANT_KNOWLEDGE_CACHE"),
                        help="reference assets (default: VALORANT_KNOWLEDGE_CACHE)")
    parser.add_argument("--database", type=Path, required=True,
                        help="app.db in the data folder of the application that shows the result")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--path-map", help="JSON object mapping catalog path prefixes")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--workers", type=int,
                        help="processes that read frames (default: up to 4); same result")
    args = parser.parse_args(argv)
    if args.knowledge_cache is None:
        parser.error("--knowledge-cache or VALORANT_KNOWLEDGE_CACHE is required")
    receipt = run_development_match(
        catalog_root=args.catalog, recording_id=args.recording,
        reader_config=args.reader_config,
        references={name: getattr(args, name) for name in timeline_path.REFERENCE_NAMES},
        knowledge_cache=Path(args.knowledge_cache), database=args.database,
        output=args.output, resume=args.resume, workers=args.workers,
        path_map=json.loads(args.path_map) if args.path_map else None,
    )
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 1 if receipt["consistency_problems"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
