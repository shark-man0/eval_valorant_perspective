"""Independent evaluation path: the only route that analyses opened hold-out recordings.

Development commands admit recordings for ``development_analysis`` only. This module
is the separate path for ``qualification`` and ``final_evaluation``. It runs the
same common timeline (acquisition, camera panel, spike icon, export) with options
frozen in advance, and nothing else:

1. ``prepare`` freezes a plan before anything is analysed: the catalog recordings,
   the evaluation purpose, the analysis options, the references, the reader
   configuration and a digest of the analysis code. The catalog must already show
   every recording opened for that purpose and never exposed otherwise. ``prepare``
   reads the catalog and writes only the new plan file.
2. ``execute`` runs a prepared plan. It needs a recorded approval note, refuses a
   plan whose code, references, reader configuration or catalog admission changed,
   and writes new private outputs with a receipt.

Opening hold-out material (``recordings open``) and formal qualification are
separate decisions; this module performs neither. Its outputs carry
``formal_qualification: NOT_GRANTED`` and ``formal_outputs: 0``. No supplement,
override or tuning input is accepted: the options are fixed in this file and bound
by the plan.

Usage::

    python -m valorant_ai_coach.temporal.independent_evaluation prepare \\
        --catalog CATALOG --purpose qualification --recording REC_ID [...] \\
        --reader-config screen_PRIVATE.json --label-reference label.png \\
        --remote-hint hint.png --remote-duration bat.png --camera-hint camera.png \\
        --plan plan_PRIVATE.json
    python -m valorant_ai_coach.temporal.independent_evaluation execute \\
        --plan plan_PRIVATE.json --approval-note "who approved, when" --output OUT
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import shutil
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from valorant_ai_coach.parallel import default_workers

from .replay import file_sha, read_json, write_private

VERSION = "independent_evaluation_v1"
EVALUATION_PURPOSES: tuple[str, ...] = ("qualification", "final_evaluation")
OBSERVER = "valorant_ai_coach.temporal.screen_cues:ScreenCueObserver"
# The options of the approved common timeline (#150 and #151), frozen.
FROZEN_OPTIONS: dict[str, Any] = {
    "coarse_seconds": "1",
    "dense_seconds": "1/5",
    "max_refinement_windows": 0,
    "max_refinement_seconds": "0",
    "refinement_selection_policy": "evidence",
    "report_view_bridge": True,
    "buy_clock_expiry": True,
    "provisional_map_roles": True,
    "active_clock_bridge": True,
    "return_display_tail": True,
    "buy_clock_tail": True,
    "current_hp_return_candidate": True,
    "current_menu_return_candidate": True,
    "practical_visual_state": True,
    "evidence_continuity": True,
    "measured_view_precedence": True,
    # The planted spike icon in place of the Round clock (``spike_icon``), added
    # 2026-12-14; plans frozen before carry no such option and are refused.
    "spike_icon": True,
    # The decimal clock, running or stopped (``decimal_timer``), added 2026-12-16.
    "decimal_timer": True,
}
REFERENCE_NAMES: tuple[str, ...] = (
    "label_reference", "remote_hint", "remote_duration", "camera_hint",
)


def code_digest() -> str:
    """Digest of every module of the package (analysis, catalog and rules)."""
    root = Path(__file__).resolve().parent.parent
    entries = sorted(
        (path.relative_to(root).as_posix(), file_sha(path))
        for path in root.rglob("*.py")
        if "__pycache__" not in path.parts
    )
    return hashlib.sha256(
        json.dumps(entries, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _catalog(root: Path, path_map: dict[str, str] | None) -> Any:
    from valorant_ai_coach.recordings.catalog import RecordingCatalog

    return RecordingCatalog(root, path_map=path_map or {})


def _new_private_path(path: Path) -> Path:
    path = path.expanduser().resolve()
    if path.exists() or any((p / ".git").exists() for p in path.parents):
        raise ValueError("New private path outside Git required")
    return path


def prepare(
    *,
    catalog_root: Path,
    recording_ids: list[str],
    purpose: str,
    reader_config: Path,
    references: dict[str, Path],
    plan_path: Path,
    path_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Freeze an evaluation plan; refuse recordings not opened for ``purpose``."""
    if purpose not in EVALUATION_PURPOSES:
        raise ValueError("Evaluation purpose must be qualification or final_evaluation")
    if not recording_ids or len(set(recording_ids)) != len(recording_ids):
        raise ValueError("Explicit distinct recording ids required")
    if set(references) != set(REFERENCE_NAMES):
        raise ValueError("All camera panel references required")
    plan_path = _new_private_path(plan_path)
    catalog = _catalog(catalog_root, path_map)
    catalog.guard(recording_ids, purpose)  # opened for purpose, otherwise unexposed
    plan = {
        "version": VERSION,
        "created_at": datetime.now(UTC).isoformat(),
        "purpose": purpose,
        "catalog": str(Path(catalog_root).resolve()),
        "path_map": dict(path_map or {}),
        "catalog_head_at_plan": catalog.head_anchor(),
        "recordings": [
            {
                "recording_id": rid,
                "source_sha256": catalog.state.recordings[rid].source_sha256,
                "split": catalog.state.recordings[rid].split,
            }
            for rid in recording_ids
        ],
        "options": FROZEN_OPTIONS,
        "observer": OBSERVER,
        "reader_config": {"path": str(reader_config.resolve()), "sha256": file_sha(reader_config)},
        "references": {
            name: {"path": str(path.resolve()), "sha256": file_sha(path)}
            for name, path in sorted(references.items())
        },
        "code_digest": code_digest(),
        "formal_qualification": "NOT_GRANTED",
        "formal_outputs": 0,
    }
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    write_private(plan_path, plan)
    return plan


def _check_plan(plan: dict[str, Any]) -> Any:
    if plan.get("version") != VERSION or plan.get("purpose") not in EVALUATION_PURPOSES:
        raise ValueError("Independent evaluation plan required")
    if plan["options"] != FROZEN_OPTIONS or plan["observer"] != OBSERVER:
        raise ValueError("Plan options differ from the frozen evaluation options")
    if plan["code_digest"] != code_digest():
        raise ValueError("Analysis code changed after the plan was frozen")
    for binding in [plan["reader_config"], *plan["references"].values()]:
        if file_sha(Path(binding["path"])) != binding["sha256"]:
            raise ValueError("Frozen reference or reader configuration changed")
    catalog = _catalog(Path(plan["catalog"]), plan.get("path_map"))
    ids = [r["recording_id"] for r in plan["recordings"]]
    catalog.guard(ids, plan["purpose"])
    for row in plan["recordings"]:
        if catalog.state.recordings[row["recording_id"]].source_sha256 != row["source_sha256"]:
            raise ValueError("Catalog recording differs from the plan")
    return catalog


def _set_aside(path: Path) -> None:
    """Keep an interrupted partial output for audit; never reuse or delete it."""
    if path.exists():
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
        path.rename(path.with_name(f"{path.name}_interrupted_{stamp}"))


def _compact(path: Path) -> dict[str, Any]:
    """Replace a large JSON output with a verified gzip copy of the same bytes."""
    original = file_sha(path)
    packed = path.with_name(path.name + ".gz")
    with path.open("rb") as source, packed.open("xb") as raw, gzip.GzipFile(
        fileobj=raw, mode="wb", compresslevel=1
    ) as target:
        shutil.copyfileobj(source, target, 1024 * 1024)
    digest = hashlib.sha256()
    with packed.open("rb") as stored, gzip.GzipFile(fileobj=stored, mode="rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != original:
        packed.unlink()
        raise ValueError(f"Compressed copy of {path.name} does not match")
    path.unlink()
    return {"file": str(path.name), "sha256_uncompressed": original,
            "gzip": packed.name, "gzip_sha256": file_sha(packed)}


COMPACT_MIN_BYTES = 64 * 1024 * 1024


def _reuse_acquisition(earlier: Path, rid: str, source_sha256: str,
                       acquisition: Path) -> dict[str, Any]:
    """Copy a finished acquisition of the same recording from an earlier run.

    The acquisition (decode and screen readers) is what takes hours; the later
    steps are what changed. The copy is accepted only from a finished recording
    of the same source whose compacted files restore to the digests recorded at
    the time, and the export checks the timeline against the acquisition's own
    completion receipt. The reuse is recorded in the result.
    """
    done = read_json(earlier / rid / "recording_done_PRIVATE.json")
    if done["recording_id"] != rid or done["source_sha256"] != source_sha256:
        raise ValueError("Earlier run holds another recording")
    # The acquisition and the timeline folders compact files of the same name; a
    # restored file must match one of the digests recorded under its name.
    packed: dict[str, list[dict[str, Any]]] = {}
    for row in done.get("compacted", []):
        packed.setdefault(row["gzip"], []).append(row)
    source = earlier / rid / "acquisition"
    acquisition.mkdir()
    copied = {}
    for path in sorted(source.iterdir()):
        if path.name in packed:
            target = acquisition / packed[path.name][0]["file"]
            with gzip.open(path, mode="rb") as stream, target.open("xb") as out:
                shutil.copyfileobj(stream, out, 1024 * 1024)
            if file_sha(target) not in {r["sha256_uncompressed"] for r in packed[path.name]}:
                raise ValueError(f"Earlier {path.name} does not restore to its digest")
        elif path.is_file():
            target = acquisition / path.name
            shutil.copyfile(path, target)
        else:
            continue
        copied[target.name] = file_sha(target)
    if "completion_PRIVATE.json" not in copied or "timeline_PRIVATE.json" not in copied:
        raise ValueError("Earlier acquisition is not complete")
    earlier_execution = read_json(earlier / "execution_PRIVATE.json")
    return {"from_run": str(earlier.resolve()),
            "from_plan_sha256": earlier_execution["plan_sha256"],
            "files_sha256": copied}


def _untimed(_name: str) -> AbstractContextManager[None]:
    return nullcontext()


def run_recording(
    work: Path, *, catalog: Any, recording_id: str, purpose: str, options: dict[str, Any],
    policy: dict[str, Any], reader_config: Path, references: dict[str, Path],
    reuse_acquisitions: list[Path] | None = None,
    step: Callable[[str], AbstractContextManager[None]] = _untimed,
    workers: int | None = None,
) -> dict[str, Any]:
    """Acquisition to shared timeline for one recording, in the existing folder ``work``.

    The caller decides the purpose and has already checked it against the catalog;
    ``SourcePolicy`` checks it again. A finished acquisition in ``work`` is kept, an
    unfinished one continues from its checkpoint. ``step`` wraps each step by name, so
    a caller can measure it. The development run (``scripts/e2e/run_development_match.py``)
    uses the same function, so both routes build the timeline in one way. ``workers``
    (default: up to 4) changes the speed only, not the result.
    """
    record = catalog.state.recordings[recording_id]
    earlier = next((run for run in reuse_acquisitions or []
                    if (run / recording_id / "recording_done_PRIVATE.json").exists()), None)
    location = record.locations.get("managed") or record.locations.get("original")
    return build_timeline(
        work, video=catalog.local_path(location["path"]), recording_id=recording_id,
        source_sha256=record.source_sha256, purpose=purpose, options=options, policy=policy,
        reader_config=reader_config, references=references, earlier=earlier, step=step,
        workers=workers,
    )


def build_timeline(
    work: Path, *, video: Path, recording_id: str, source_sha256: str, purpose: str,
    options: dict[str, Any], policy: dict[str, Any], reader_config: Path,
    references: dict[str, Path], earlier: Path | None = None,
    step: Callable[[str], AbstractContextManager[None]] = _untimed,
    workers: int | None = None,
    progress: Callable[[str, float], None] | None = None,
) -> dict[str, Any]:
    """``run_recording`` for a named video file; ``policy`` must admit it for ``purpose``.

    The application analyses the user's own recording through this function, without a
    catalog. ``progress`` receives a step name and the share of that step done so far.
    """
    from . import display_measurements
    from .application import export_application
    from .match import run_match
    from .screen_cues import ScreenCueObserver

    def advance(name: str) -> Callable[[float], None] | None:
        return None if progress is None else lambda share: progress(name, share)

    workers = default_workers() if workers is None else workers
    policy_path = work / "policy_PRIVATE.json"
    if policy_path.exists():
        if read_json(policy_path) != policy:
            raise ValueError("Existing policy differs from this run")
    else:
        write_private(policy_path, policy)
    started_at = datetime.now(UTC).isoformat()
    acquisition = work / "acquisition"
    reused = None
    if not (acquisition / "completion_PRIVATE.json").exists() and earlier is not None:
        _set_aside(acquisition)
        reused = _reuse_acquisition(earlier, recording_id, source_sha256, acquisition)
    if not (acquisition / "completion_PRIVATE.json").exists():
        _set_aside(acquisition)
        with step("acquisition"):
            run_match(
                policy_path=policy_path,
                source_id=recording_id,
                reader_config=reader_config,
                output=acquisition,
                observer_factory=ScreenCueObserver,
                coarse_seconds=Fraction(options["coarse_seconds"]),
                dense_seconds=Fraction(options["dense_seconds"]),
                max_refinement_windows=options["max_refinement_windows"],
                max_refinement_seconds=Fraction(options["max_refinement_seconds"]),
                refinement_selection_policy=options["refinement_selection_policy"],
                report_view_bridge=options["report_view_bridge"],
                buy_clock_expiry=options["buy_clock_expiry"],
                provisional_map_roles=options["provisional_map_roles"],
                active_clock_bridge=options["active_clock_bridge"],
                return_display_tail=options["return_display_tail"],
                buy_clock_tail=options["buy_clock_tail"],
                current_hp_return_candidate=options["current_hp_return_candidate"],
                current_menu_return_candidate=options["current_menu_return_candidate"],
                practical_visual_state=options["practical_visual_state"],
                evidence_continuity=options["evidence_continuity"],
                checkpoint_dir=work / "checkpoint",
                admission_purpose=purpose,
                workers=workers,
                progress=advance("acquisition"),
            )
    camera = work / "camera_panel_PRIVATE.json"
    spike = work / "spike_icon_PRIVATE.json"
    decimal = work / "decimal_timer_PRIVATE.json"
    timeline = work / "timeline"
    _set_aside(camera)
    _set_aside(spike)
    _set_aside(decimal)
    _set_aside(timeline)
    outputs = {"camera_panel": camera}
    if options["spike_icon"]:
        outputs["spike_icon"] = spike
    if options["decimal_timer"]:
        outputs["decimal_timer"] = decimal
    with step("display_measurements"):
        display_measurements.write_supplements(
            video=video, timeline=acquisition / "timeline_PRIVATE.json",
            references=references, outputs=outputs, workers=workers,
            progress=advance("display_measurements"),
        )
    supplements = list(outputs.values())
    with step("export"):
        manifest = export_application(
            timeline_path=acquisition / "timeline_PRIVATE.json",
            receipt_path=acquisition / "completion_PRIVATE.json",
            policy_path=policy_path,
            output=timeline,
            supplements=supplements,
            provisional_map_roles=options["provisional_map_roles"],
            active_clock_bridge=options["active_clock_bridge"],
            return_display_tail=options["return_display_tail"],
            buy_clock_tail=options["buy_clock_tail"],
            current_hp_return_candidate=options["current_hp_return_candidate"],
            current_menu_return_candidate=options["current_menu_return_candidate"],
            practical_visual_state=options["practical_visual_state"],
            evidence_continuity=options["evidence_continuity"],
            measured_view_precedence=options["measured_view_precedence"],
            admission_purpose=purpose,
        )
    with step("compact"):
        compacted = [
            _compact(path)
            for folder in (acquisition, timeline)
            for path in sorted(folder.glob("*.json"))
            if path.stat().st_size >= COMPACT_MIN_BYTES
        ]
    result = {
        "recording_id": recording_id,
        "source_sha256": source_sha256,
        "started_at": started_at,
        "finished_at": datetime.now(UTC).isoformat(),
        "output_sha256s": manifest["output_sha256s"],
        "compacted": compacted,
    }
    if reused is not None:
        result["acquisition_reused"] = reused
    return result


def execute(
    *, plan_path: Path, approval_note: str, output: Path, resume: bool = False,
    reuse_acquisitions: list[Path] | None = None,
) -> dict[str, Any]:
    """Run a frozen plan; the approval of this run is recorded, not granted here.

    ``resume`` continues an interrupted run of the same plan and approval in the same
    output directory. Finished recordings are kept as they are; an unfinished one is
    set aside (renamed, never reused) and analysed again from its own checkpoint.

    ``reuse_acquisitions`` names earlier runs whose finished acquisitions of the same
    recordings are copied instead of decoding again (``_reuse_acquisition``).
    """
    if not approval_note.strip():
        raise ValueError("Recorded approval of the evaluation run required")
    plan = read_json(plan_path)
    catalog = _check_plan(plan)
    plan_sha = file_sha(plan_path)
    if resume:
        output = output.expanduser().resolve()
        started = read_json(output / "execution_PRIVATE.json")
        if started["plan_sha256"] != plan_sha or started["approval_note"] != approval_note:
            raise ValueError("Resume needs the same plan and approval note")
    else:
        output = _new_private_path(output)
        output.mkdir(parents=True)
        write_private(output / "execution_PRIVATE.json", {
            "version": VERSION, "plan_sha256": plan_sha, "approval_note": approval_note,
            "started_at": datetime.now(UTC).isoformat(),
        })
    options, purpose = plan["options"], plan["purpose"]
    refs = {name: Path(b["path"]) for name, b in plan["references"].items()}
    results = []
    for row in plan["recordings"]:
        rid = row["recording_id"]
        work = output / rid
        done = work / "recording_done_PRIVATE.json"
        if done.exists():
            results.append(read_json(done))
            continue
        work.mkdir(exist_ok=resume)
        result = run_recording(
            work, catalog=catalog, recording_id=rid, purpose=purpose, options=options,
            policy={
                "catalog": plan["catalog"], "path_map": plan.get("path_map") or {},
                "allowed_recording_ids": [rid], "purpose": purpose,
            },
            reader_config=Path(plan["reader_config"]["path"]), references=refs,
            reuse_acquisitions=reuse_acquisitions,
        )
        write_private(done, result)
        results.append(result)
        shutil.rmtree(work / "checkpoint", ignore_errors=True)
    receipt = {
        "version": VERSION,
        "finished_at": datetime.now(UTC).isoformat(),
        "plan_sha256": plan_sha,
        "purpose": purpose,
        "approval_note": approval_note,
        "resumed": resume,
        "catalog_head_at_plan": plan["catalog_head_at_plan"],
        "catalog_head_at_run": catalog.head_anchor(),
        "code_digest": plan["code_digest"],
        "results": results,
        "scoring": "NOT_PERFORMED",
        "formal_qualification": "NOT_GRANTED",
        "formal_outputs": 0,
    }
    write_private(output / "independent_evaluation_receipt_PRIVATE.json", receipt)
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("prepare")
    plan.add_argument("--catalog", type=Path, required=True)
    plan.add_argument("--purpose", required=True, choices=EVALUATION_PURPOSES)
    plan.add_argument("--recording", action="append", required=True)
    plan.add_argument("--reader-config", type=Path, required=True)
    for name in REFERENCE_NAMES:
        plan.add_argument("--" + name.replace("_", "-"), type=Path, required=True)
    plan.add_argument("--path-map", help="JSON object mapping catalog path prefixes")
    plan.add_argument("--plan", type=Path, required=True)
    run = sub.add_parser("execute")
    run.add_argument("--plan", type=Path, required=True)
    run.add_argument("--approval-note", required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--resume", action="store_true",
                     help="continue an interrupted run of the same plan in OUTPUT")
    run.add_argument("--reuse-acquisition", type=Path, action="append", default=[],
                     help="earlier run whose finished acquisitions are copied, not decoded")
    args = parser.parse_args(argv)
    if args.command == "prepare":
        result = prepare(
            catalog_root=args.catalog,
            recording_ids=args.recording,
            purpose=args.purpose,
            reader_config=args.reader_config,
            references={name: getattr(args, name) for name in REFERENCE_NAMES},
            plan_path=args.plan,
            path_map=json.loads(args.path_map) if args.path_map else None,
        )
        print(json.dumps({"purpose": result["purpose"],
                          "recordings": len(result["recordings"]),
                          "code_digest": result["code_digest"]}))
    else:
        receipt = execute(plan_path=args.plan, approval_note=args.approval_note,
                          output=args.output, resume=args.resume,
                          reuse_acquisitions=args.reuse_acquisition)
        print(json.dumps({"recordings": len(receipt["results"]),
                          "formal_qualification": receipt["formal_qualification"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
