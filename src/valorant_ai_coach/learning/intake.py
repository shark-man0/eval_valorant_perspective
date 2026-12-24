"""Automatic intake: read every new development recording, then run the improvement cycle.

Stage 3 of the automatic improvement (``docs/auto_improvement.md``). The cycle in
``learning/auto.py`` only learns from inputs that already exist next to each recording.
This module produces those inputs, one stage at a time, for every recording the
catalog's ``learning_view`` admits, and starts the cycle when something new is ready.

Stages run in the order of the configuration, each in its own process. The built-in
stages are the common timeline that the independent evaluation also runs, for the
development purpose:

* ``acquisition``: decode and screen readers (``temporal.match.run_match``), resumable
  from its checkpoint; the large JSON outputs are kept gzip-compressed
* ``camera_panel``, ``spike_icon``, ``decimal_timer``: the supplements the export reads

Any other stage is a command template from the private configuration (for example the
audio features), with the files it produces. A stage is done when all of its outputs
exist; outputs made by hand before this module existed count as done, so nothing is
decoded twice.

Safety rules, whatever the configuration says:

* recordings come only from ``learning_view`` (development-authorised); FINAL_HOLDOUT
  rows are dropped there and again here, and every stage re-checks the catalog guard
  for ``development_analysis`` before it starts;
* one run at a time (a lock file); a second start exits at once;
* the run stops before a stage when the disk has less free space than ``min_free_gb``;
* a failed stage is retried on later runs up to ``max_attempts`` times, and only that
  recording waits; the others go on.

The configuration (kept outside Git)::

    {
     "catalog": "/path/to/catalog", "path_map": {},
     "runs": "/path/to/runs",                  # runs/<recording>/acquisition, ...
     "workspace": "/path/to/auto_improvement_PRIVATE",
     "cycle_config": "/path/to/auto_cycle_PRIVATE.json",   # optional
     "min_free_gb": 12, "max_attempts": 3, "keep_awake": true,
     "timeline": {"reader_config": "...", "label_reference": "...",
                  "remote_hint": "...", "remote_duration": "...", "camera_hint": "..."},
     "vars": {"tones": "/path/to/tones"},
     "stages": ["acquisition", "camera_panel", "spike_icon", "decimal_timer",
                {"name": "tones", "outputs": ["{tones}/{rid}.npz"],
                 "command": ["{python}", "{repo}/scripts/audio/extract_tone_features.py",
                             "--recordings", "{recordings_tsv}", "--out", "{tones}",
                             "--only", "{rid}"],
                 "needs": [], "timeout_hours": 3}]
    }

Placeholders in a command or output: ``{rid}``, ``{video}``, ``{split}``,
``{source_sha256}``, ``{run}`` (``runs/<rid>``), ``{runs}``, ``{workspace}``,
``{python}``, ``{repo}``, ``{recordings_tsv}`` (``recording_id<TAB>video`` of every
admitted recording) and every key of ``vars``.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from valorant_ai_coach.file_io import write_json_atomic

VERSION = "auto_intake_v1"
REPO = Path(__file__).resolve().parents[3]
NEVER_AUTOMATIC = frozenset({"FINAL_HOLDOUT"})
BUILTIN_STAGES: tuple[str, ...] = ("acquisition", "camera_panel", "spike_icon", "decimal_timer")
# Options of the approved common timeline, the same as the independent evaluation
# freezes (``independent_evaluation.FROZEN_OPTIONS``) so development and evaluation
# recordings are read alike.
ACQUISITION_OPTIONS: dict[str, Any] = {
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
}
COMPACT_MIN_BYTES = 64 * 1024 * 1024
EXIT_OK, EXIT_FAILED, EXIT_BUSY, EXIT_LOW_DISK, EXIT_INTERRUPTED = 0, 1, 2, 4, 5
STOP_REQUEST = "stop_request"
# A lock file exists for a moment before its owner has written its process id.
LOCK_WRITE_SECONDS = 10.0


class IntakeError(RuntimeError):
    pass


class Interrupted(Exception):
    """SIGTERM or SIGINT while a run was going: the current stage was stopped."""


# Configuration --------------------------------------------------------------------
@dataclass(frozen=True)
class Stage:
    name: str
    outputs: tuple[str, ...]
    command: tuple[str, ...] = ()
    needs: tuple[str, ...] = ()
    timeout_hours: float = 3.0
    builtin: bool = False

    def definition(self) -> str:
        body = {"name": self.name, "outputs": self.outputs, "command": self.command,
                "needs": self.needs, "builtin": self.builtin}
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()


BUILTIN_DEFINITIONS: dict[str, Stage] = {
    "acquisition": Stage("acquisition", ("{run}/acquisition/completion_PRIVATE.json",),
                         timeout_hours=8.0, builtin=True),
    "camera_panel": Stage("camera_panel", ("{run}/camera_panel_PRIVATE.json",),
                          needs=("acquisition",), builtin=True),
    "spike_icon": Stage("spike_icon", ("{run}/spike_icon_PRIVATE.json",),
                        needs=("acquisition",), builtin=True),
    "decimal_timer": Stage("decimal_timer", ("{run}/decimal_timer_PRIVATE.json",),
                           needs=("acquisition",), builtin=True),
}


@dataclass
class IntakeConfig:
    catalog: Path
    runs: Path
    workspace: Path
    stages: list[Stage]
    path_map: dict[str, str] = field(default_factory=dict)
    cycle_config: Path | None = None
    min_free_gb: float = 12.0
    max_attempts: int = 3
    keep_awake: bool = True
    timeline: dict[str, str] = field(default_factory=dict)
    variables: dict[str, str] = field(default_factory=dict)
    source: Path | None = None

    @property
    def state(self) -> Path:
        return self.workspace / "intake"

    @classmethod
    def load(cls, path: Path) -> IntakeConfig:
        raw = json.loads(path.read_text(encoding="utf-8"))
        config = cls.from_mapping(raw)
        config.source = path.resolve()
        return config

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> IntakeConfig:
        stages: list[Stage] = []
        for entry in raw.get("stages", list(BUILTIN_STAGES)):
            if isinstance(entry, str):
                if entry not in BUILTIN_DEFINITIONS:
                    raise IntakeError(f"Unknown built-in stage {entry}")
                stages.append(BUILTIN_DEFINITIONS[entry])
                continue
            name = str(entry["name"])
            if name in BUILTIN_DEFINITIONS:
                raise IntakeError(f"{name} is a built-in stage; list it by name")
            if not entry.get("command") or not entry.get("outputs"):
                raise IntakeError(f"Stage {name} needs a command and its outputs")
            stages.append(Stage(name, tuple(map(str, entry["outputs"])),
                                tuple(map(str, entry["command"])),
                                tuple(map(str, entry.get("needs", ()))),
                                float(entry.get("timeout_hours", 3.0))))
        names = [s.name for s in stages]
        if len(set(names)) != len(names):
            raise IntakeError("Stage names must be distinct")
        for index, stage in enumerate(stages):
            unknown = [n for n in stage.needs if n not in names[:index]]
            if unknown:
                raise IntakeError(f"{stage.name} needs {unknown}, not listed before it")
        timeline = {k: str(v) for k, v in (raw.get("timeline") or {}).items()}
        needs_timeline = {s.name for s in stages if s.builtin}
        if "acquisition" in needs_timeline and "reader_config" not in timeline:
            raise IntakeError("timeline.reader_config is required for acquisition")
        if "camera_panel" in needs_timeline and "label_reference" not in timeline:
            raise IntakeError("timeline.label_reference is required for camera_panel")
        cycle = raw.get("cycle_config")
        return cls(
            catalog=Path(str(raw["catalog"])).expanduser(),
            runs=Path(str(raw["runs"])).expanduser(),
            workspace=Path(str(raw["workspace"])).expanduser(),
            stages=stages,
            path_map={str(k): str(v) for k, v in (raw.get("path_map") or {}).items()},
            cycle_config=None if cycle in (None, "") else Path(str(cycle)).expanduser(),
            min_free_gb=float(raw.get("min_free_gb", 12.0)),
            max_attempts=int(raw.get("max_attempts", 3)),
            keep_awake=bool(raw.get("keep_awake", True)),
            timeline=timeline,
            variables={str(k): str(v) for k, v in (raw.get("vars") or {}).items()},
        )


# Recordings -----------------------------------------------------------------------
@dataclass(frozen=True)
class Recording:
    rid: str
    split: str
    catalog_split: str
    video: str
    source_sha256: str


def recordings_from_view(rows: Sequence[Mapping[str, Any]]) -> list[Recording]:
    """Development recordings of ``learning_view``; never a FINAL_HOLDOUT row."""
    chosen: list[tuple[int, Recording]] = []
    for index, row in enumerate(rows):
        catalog_split = str(row.get("catalog_split", "DEVELOPMENT"))
        if catalog_split in NEVER_AUTOMATIC or row.get("archive") in (None, ""):
            continue
        chosen.append((int(row.get("order", index)),
                       Recording(str(row["source_id"]), str(row["split"]), catalog_split,
                                 str(row["archive"]), str(row.get("archive_sha256") or ""))))
    return [recording for _, recording in sorted(chosen, key=lambda c: (c[0], c[1].rid))]


def open_catalog(config: IntakeConfig) -> Any:
    from valorant_ai_coach.recordings.catalog import RecordingCatalog

    return RecordingCatalog(config.catalog, path_map=config.path_map)


def admitted(catalog: Any) -> list[Recording]:
    return recordings_from_view(catalog.learning_view(include_authorised_exposed=True))


# Stage status ---------------------------------------------------------------------
def variables(config: IntakeConfig, recording: Recording | None) -> dict[str, str]:
    values = dict(config.variables)
    values.update({
        "runs": str(config.runs), "workspace": str(config.workspace),
        "python": sys.executable, "repo": str(REPO),
        "recordings_tsv": str(config.state / "recordings.tsv"),
    })
    if recording is not None:
        values.update({"rid": recording.rid, "video": recording.video,
                       "split": recording.split, "source_sha256": recording.source_sha256,
                       "run": str(config.runs / recording.rid)})
    return values


def expand(template: str, values: Mapping[str, str]) -> str:
    try:
        return template.format_map(values)
    except KeyError as exc:
        raise IntakeError(f"Unknown placeholder {exc} in {template!r}") from None


def marker(config: IntakeConfig, recording: Recording, stage: Stage, kind: str) -> Path:
    return config.runs / recording.rid / "intake" / f"{stage.name}.{kind}.json"


def outputs(config: IntakeConfig, recording: Recording, stage: Stage) -> list[Path]:
    values = variables(config, recording)
    return [Path(expand(t, values)) for t in stage.outputs]


def _exists(path: Path) -> bool:
    return path.exists() or path.with_name(path.name + ".gz").exists()


def is_done(config: IntakeConfig, recording: Recording, stage: Stage) -> bool:
    return all(_exists(p) for p in outputs(config, recording, stage))


def _saved_state(path: Path) -> dict[str, Any]:
    """A small state file; {} when it is missing or was cut off by a crash."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def attempts(config: IntakeConfig, recording: Recording, stage: Stage) -> int:
    return int(_saved_state(marker(config, recording, stage, "failed")).get("attempts", 0))


def stage_status(config: IntakeConfig, recording: Recording) -> dict[str, str]:
    """``done``, ``todo``, ``waiting`` (a needed stage is not done) or ``failed``."""
    status: dict[str, str] = {}
    for stage in config.stages:
        if is_done(config, recording, stage):
            status[stage.name] = "done"
        elif any(status[n] != "done" for n in stage.needs):
            status[stage.name] = "waiting"
        elif attempts(config, recording, stage) >= config.max_attempts:
            status[stage.name] = "failed"
        else:
            status[stage.name] = "todo"
    return status


def plan(config: IntakeConfig, recordings: Sequence[Recording]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for recording in recordings:
        status = stage_status(config, recording)
        rows.append({"recording_id": recording.rid, "split": recording.split,
                     "catalog_split": recording.catalog_split, "stages": status,
                     "ready": all(v == "done" for v in status.values())})
    return {
        "version": VERSION,
        "stages": [s.name for s in config.stages],
        "recordings": rows,
        "ready": sum(r["ready"] for r in rows),
        "todo": sum(any(v == "todo" for v in r["stages"].values()) for r in rows),
        "failed": [r["recording_id"] for r in rows
                   if any(v == "failed" for v in r["stages"].values())],
    }


# Running --------------------------------------------------------------------------
def free_gb(path: Path) -> float:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free / 1e9


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        # os.kill(pid, 0) would send CTRL_C_EVENT on Windows; ask the kernel instead.
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        try:
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and \
                code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@contextlib.contextmanager
def single_run(config: IntakeConfig) -> Iterator[bool]:
    """Yield True when this process holds the lock; False when another run holds it."""
    config.state.mkdir(parents=True, exist_ok=True)
    lock = config.state / "lock.json"
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                held = json.loads(lock.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                held = {}
                with contextlib.suppress(OSError):
                    if abs(time.time() - lock.stat().st_mtime) < LOCK_WRITE_SECONDS:
                        yield False
                        return
            if int(held.get("pid", 0)) > 0 and _alive(int(held["pid"])):
                yield False
                return
            lock.unlink(missing_ok=True)  # left by a run that ended without cleanup
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"pid": os.getpid(), "started_at": _now()}, handle)
        try:
            yield True
        finally:
            lock.unlink(missing_ok=True)
        return
    yield False


def keep_awake(config: IntakeConfig) -> subprocess.Popen[bytes] | None:
    """On macOS, hold off idle and system sleep while this process lives."""
    if not config.keep_awake or sys.platform != "darwin" or not shutil.which("caffeinate"):
        return None
    return subprocess.Popen(["caffeinate", "-i", "-s", "-w", str(os.getpid())])


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Journal:
    """``<workspace>/intake``: a log, the live status and the last summary."""

    def __init__(self, config: IntakeConfig) -> None:
        self.config = config
        config.state.mkdir(parents=True, exist_ok=True)
        self.status: dict[str, Any] = {"version": VERSION, "pid": os.getpid(),
                                       "started_at": _now(), "state": "running",
                                       "current": None, "finished": [], "failed": []}

    def log(self, text: str) -> None:
        with (self.config.state / "intake.log").open("a", encoding="utf-8") as handle:
            handle.write(f"{_now()} {text}\n")

    def save(self, **changes: Any) -> None:
        self.status.update(changes)
        self.status["updated_at"] = _now()
        self.status["free_gb"] = round(free_gb(self.config.runs), 1)
        path = self.config.state / "status.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.status, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(tmp, path)


def write_recordings_tsv(config: IntakeConfig, recordings: Sequence[Recording]) -> None:
    lines = "".join(f"{r.rid}\t{r.video}\n" for r in recordings)
    (config.state / "recordings.tsv").write_text(lines, encoding="utf-8")


def write_development_policy(config: IntakeConfig, recordings: Sequence[Recording]) -> Path:
    """The admission policy of every admitted recording, for the cycle's exports."""
    path = config.state / "development_policy_PRIVATE.json"
    policy = {"catalog": str(config.catalog), "path_map": config.path_map,
              "purpose": "development_analysis",
              "allowed_recording_ids": [r.rid for r in recordings]}
    path.write_text(json.dumps(policy, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def stage_command(config: IntakeConfig, recording: Recording, stage: Stage) -> list[str]:
    if stage.builtin:
        if config.source is None:
            raise IntakeError("Built-in stages need a configuration file")
        return [sys.executable, "-m", "valorant_ai_coach.learning.intake", "stage",
                "--config", str(config.source), "--recording", recording.rid,
                "--stage", stage.name]
    values = variables(config, recording)
    return [expand(part, values) for part in stage.command]


def _child_env() -> dict[str, str]:
    """The stage environment: this repository only on PYTHONPATH.

    An inherited PYTHONPATH (a shell profile, another project) can shadow the
    repository's packages, such as ``tests``, so it is not passed on.
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(REPO / "src"), str(REPO)])
    return env


def run_bounded(command: Sequence[str], log: Any, seconds: float | None) -> int:
    """Run ``command`` in its own process group.

    The whole group is stopped on timeout (``seconds``; None waits without a limit) and
    when the run is interrupted.
    """
    process = subprocess.Popen(list(command), stdout=log, stderr=subprocess.STDOUT,
                               cwd=REPO, env=_child_env(),
                               start_new_session=sys.platform != "win32")
    try:
        return process.wait(timeout=seconds)
    except subprocess.TimeoutExpired as expired:
        _stop_group(process)
        log.write(f"timeout after {expired.timeout / 3600:g} hours\n")
        return -int(signal.SIGTERM)
    except Interrupted:
        _stop_group(process)
        log.write("stopped: the run was interrupted\n")
        raise


def _stop_group(process: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32":
        process.kill()
        process.wait()
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def run_stage(config: IntakeConfig, recording: Recording, stage: Stage,
              journal: Journal) -> bool:
    command = stage_command(config, recording, stage)
    (config.runs / recording.rid / "intake").mkdir(parents=True, exist_ok=True)
    log_path = config.state / "stage_logs" / f"{recording.rid}.{stage.name}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    began = time.monotonic()
    journal.log(f"start {recording.rid} {stage.name}")
    journal.save(current={"recording_id": recording.rid, "stage": stage.name,
                          "started_at": _now()})
    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"\n=== {_now()} {' '.join(command)}\n")
        log.flush()
        try:
            code = run_bounded(command, log, stage.timeout_hours * 3600)
        except Interrupted:
            journal.log(f"interrupted {recording.rid} {stage.name}")
            raise
    seconds = round(time.monotonic() - began)
    done = code == 0 and is_done(config, recording, stage)
    if done:
        marker(config, recording, stage, "failed").unlink(missing_ok=True)
        write_json_atomic(marker(config, recording, stage, "done"), {
            "stage": stage.name, "definition": stage.definition(), "finished_at": _now(),
            "seconds": seconds}, indent=1)
        journal.log(f"done {recording.rid} {stage.name} {seconds}s")
        return True
    count = attempts(config, recording, stage) + 1
    write_json_atomic(marker(config, recording, stage, "failed"), {
        "stage": stage.name, "attempts": count, "exit_code": code, "last_at": _now(),
        "outputs_missing": [str(p) for p in outputs(config, recording, stage)
                            if not _exists(p)],
        "log": str(log_path)}, indent=1)
    journal.log(f"failed {recording.rid} {stage.name} exit={code} attempt={count}")
    return False


def _cycle_inputs(config: IntakeConfig, ready: Sequence[Recording]) -> str:
    """Fingerprint of what a cycle would see: ready recordings and its input files."""
    entries: list[Any] = []
    for recording in sorted(ready, key=lambda r: r.rid):
        for stage in config.stages:
            for path in outputs(config, recording, stage):
                path = path if path.exists() else path.with_name(path.name + ".gz")
                stat = path.stat()
                entries.append([recording.rid, stage.name, stat.st_size, stat.st_mtime_ns])
    if config.cycle_config is not None and config.cycle_config.exists():
        raw = config.cycle_config.read_bytes()
        entries.append(hashlib.sha256(raw).hexdigest())
        for section in json.loads(raw).get("tasks", {}).values():
            for value in section.values() if isinstance(section, dict) else ():
                named = Path(value).expanduser() if isinstance(value, str) else None
                if named is not None and named.is_file():
                    stat = named.stat()
                    entries.append([str(named), stat.st_size, stat.st_mtime_ns])
    return hashlib.sha256(json.dumps(entries).encode("utf-8")).hexdigest()


def run_cycle(config: IntakeConfig, journal: Journal, fingerprint: str) -> int:
    assert config.cycle_config is not None
    command = [sys.executable, str(REPO / "scripts" / "learning" / "auto_cycle.py"),
               "--config", str(config.cycle_config)]
    log_path = config.state / "stage_logs" / "auto_cycle.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    journal.log("start auto_cycle")
    journal.save(current={"recording_id": None, "stage": "auto_cycle",
                          "started_at": _now()})
    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"\n=== {_now()} {' '.join(command)}\n")
        log.flush()
        try:
            code = run_bounded(command, log, None)
        except Interrupted:
            journal.log("interrupted auto_cycle")
            raise
    journal.log(f"auto_cycle exit={code}")
    write_json_atomic(config.state / "last_cycle.json", {
        "finished_at": _now(), "exit_code": code, "inputs": fingerprint}, indent=1)
    return code


@contextlib.contextmanager
def interruptible() -> Iterator[None]:
    """Turn SIGTERM and SIGINT into ``Interrupted`` so the current stage is stopped."""
    def raise_interrupted(signum: int, frame: Any) -> None:
        raise Interrupted(signal.Signals(signum).name)

    names = ("SIGTERM", "SIGINT")
    previous = {name: signal.signal(getattr(signal, name), raise_interrupted)
                for name in names if hasattr(signal, name)}
    try:
        yield
    finally:
        for name, handler in previous.items():
            signal.signal(getattr(signal, name), handler)


def request_stop(config: IntakeConfig) -> Path:
    """Ask a running intake to stop before its next stage (the current one finishes)."""
    config.state.mkdir(parents=True, exist_ok=True)
    path = config.state / STOP_REQUEST
    path.write_text(_now(), encoding="utf-8")
    return path


def run(config: IntakeConfig, *, max_hours: float | None = None,
        cycle: str = "auto", catalog: Any = None,
        only_stages: Sequence[str] | None = None) -> int:
    """One intake run: every missing stage of every admitted recording, then the cycle.

    ``cycle`` is ``auto`` (only when the ready recordings or the cycle inputs changed
    since the last cycle), ``always`` or ``never``. ``only_stages`` limits the stages
    started in this run (the others still count for readiness). A stop request
    (``request_stop``) ends the run before its next stage; SIGTERM or SIGINT stops the
    current stage at once without counting it as a failed attempt.
    """
    unknown = set(only_stages or ()) - {s.name for s in config.stages}
    if unknown:
        raise IntakeError(f"Unknown stages {sorted(unknown)}")
    with single_run(config) as mine:
        if not mine:
            return EXIT_BUSY
        (config.state / STOP_REQUEST).unlink(missing_ok=True)
        awake = keep_awake(config)
        journal = Journal(config)
        try:
            with interruptible():
                return _run_locked(config, journal, max_hours, cycle, catalog,
                                   set(only_stages) if only_stages else None)
        finally:
            if awake is not None:
                awake.terminate()


def _run_locked(config: IntakeConfig, journal: Journal, max_hours: float | None,
                cycle: str, catalog: Any, only: set[str] | None = None) -> int:
    began = time.monotonic()
    catalog = catalog if catalog is not None else open_catalog(config)
    recordings = admitted(catalog)
    write_recordings_tsv(config, recordings)
    write_development_policy(config, recordings)
    journal.save(recordings=len(recordings))
    exit_code = EXIT_OK
    stopped = None
    # Recording by recording, so the first new recording reaches the cycle soonest.
    try:
        for recording in recordings:
            for stage in config.stages:
                if only is not None and stage.name not in only:
                    continue
                status = stage_status(config, recording)[stage.name]
                if status != "todo":
                    continue
                if (config.state / STOP_REQUEST).exists():
                    stopped = "stop_requested"
                    break
                if max_hours is not None and time.monotonic() - began >= max_hours * 3600:
                    stopped = "time_budget"
                    break
                if free_gb(config.runs) < config.min_free_gb:
                    stopped = "low_disk"
                    exit_code = EXIT_LOW_DISK
                    break
                catalog.guard([recording.rid], "development_analysis")
                if run_stage(config, recording, stage, journal):
                    journal.status["finished"].append([recording.rid, stage.name])
                else:
                    journal.status["failed"].append([recording.rid, stage.name])
                    exit_code = exit_code or EXIT_FAILED
            if stopped:
                break
    except Interrupted:
        stopped = "interrupted"
        exit_code = EXIT_INTERRUPTED
    (config.state / STOP_REQUEST).unlink(missing_ok=True)
    summary = plan(config, recordings)
    ready_ids = {r["recording_id"] for r in summary["recordings"] if r["ready"]}
    ready = [r for r in recordings if r.rid in ready_ids]
    cycle_code = None
    if config.cycle_config is not None and not stopped and cycle != "never":
        fingerprint = _cycle_inputs(config, ready)
        previous = _saved_state(config.state / "last_cycle.json")
        if cycle == "always" or previous.get("inputs") != fingerprint:
            try:
                cycle_code = run_cycle(config, journal, fingerprint)
            except Interrupted:
                stopped = "interrupted"
                exit_code = EXIT_INTERRUPTED
            else:
                if cycle_code != 0:
                    exit_code = exit_code or EXIT_FAILED
    journal.save(state=stopped or "finished", current=None, finished_at=_now(),
                 ready=len(ready), todo=summary["todo"], failed_recordings=summary["failed"],
                 cycle_exit_code=cycle_code, exit_code=exit_code)
    (config.state / "intake_latest.md").write_text(render_markdown(journal.status, summary),
                                                   encoding="utf-8")
    journal.log(f"end state={stopped or 'finished'} exit={exit_code}")
    return exit_code


def render_markdown(status: Mapping[str, Any], summary: Mapping[str, Any]) -> str:
    stopped = {"low_disk": "ディスクの空きが足りないので途中で止めました",
               "time_budget": "決めた時間を過ぎたので途中で止めました",
               "stop_requested": "止める依頼があったので途中で止めました",
               "interrupted": "止める合図を受けたので、動いていた段階を止めました"}
    lines = [f"# 自動取り込み {status.get('finished_at', '')}", ""]
    lines.append(stopped.get(str(status.get("state")), "最後まで進みました") + "。")
    lines += ["", f"- 対象の録画: {len(summary['recordings'])} 本"
                  f"（すべての段階が済んだもの {summary['ready']} 本）",
              f"- 今回済ませた段階: {len(status.get('finished', []))} 件",
              f"- 今回失敗した段階: {len(status.get('failed', []))} 件",
              f"- ディスクの空き: {status.get('free_gb')} GB"]
    if status.get("cycle_exit_code") is not None:
        lines.append(f"- 自動改善サイクル: 実行（終了コード {status['cycle_exit_code']}）")
    else:
        lines.append("- 自動改善サイクル: 新しく使える録画がないので実行していません")
    if summary["failed"]:
        lines += ["", "## 何度か失敗して止めている録画", ""]
        lines += [f"- {rid}" for rid in summary["failed"]]
    waiting = [r for r in summary["recordings"] if not r["ready"]]
    if waiting:
        lines += ["", "## まだ済んでいない段階", "", "| 録画 | 段階 |", "| --- | --- |"]
        for row in waiting:
            pending = ", ".join(f"{k}: {v}" for k, v in row["stages"].items() if v != "done")
            lines.append(f"| {row['recording_id']} | {pending} |")
    return "\n".join(lines) + "\n"


# Built-in stages (run in their own process) ---------------------------------------
@contextlib.contextmanager
def plain_timeline(acquisition: Path) -> Iterator[Path]:
    """The acquisition's timeline as a plain file, unpacking a gzip copy if needed."""
    plain = acquisition / "timeline_PRIVATE.json"
    if plain.exists():
        yield plain
        return
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "timeline_PRIVATE.json"
        with gzip.open(acquisition / "timeline_PRIVATE.json.gz", mode="rb") as src, \
                target.open("wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        yield target


def compact_acquisition(acquisition: Path) -> list[dict[str, Any]]:
    """Keep the large JSON outputs gzip-compressed (the receipt stays plain)."""
    from valorant_ai_coach.temporal.independent_evaluation import _compact

    return [_compact(path) for path in sorted(acquisition.glob("*.json"))
            if path.name != "completion_PRIVATE.json"
            and path.stat().st_size >= COMPACT_MIN_BYTES]


def execute_builtin(config: IntakeConfig, rid: str, stage: str) -> int:
    catalog = open_catalog(config)
    catalog.guard([rid], "development_analysis")
    recording = next((r for r in admitted(catalog) if r.rid == rid), None)
    if recording is None:
        raise IntakeError(f"{rid} is not an admitted development recording")
    run = config.runs / rid
    run.mkdir(parents=True, exist_ok=True)
    acquisition = run / "acquisition"
    if stage == "acquisition":
        from valorant_ai_coach.temporal.match import run_match
        from valorant_ai_coach.temporal.screen_cues import ScreenCueObserver

        policy = run / "policy_PRIVATE.json"
        policy.write_text(json.dumps({
            "catalog": str(config.catalog), "path_map": config.path_map,
            "allowed_recording_ids": [rid], "purpose": "development_analysis"}, indent=1),
            encoding="utf-8")
        if acquisition.exists():  # unfinished: the checkpoint carries the progress
            shutil.rmtree(acquisition)
        options = ACQUISITION_OPTIONS
        run_match(
            policy_path=policy, source_id=rid,
            reader_config=Path(config.timeline["reader_config"]).expanduser(),
            output=acquisition, observer_factory=ScreenCueObserver,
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
            checkpoint_dir=run / "checkpoint",
        )
        compact_acquisition(acquisition)
        shutil.rmtree(run / "checkpoint", ignore_errors=True)
        return 0
    if stage not in ("camera_panel", "spike_icon", "decimal_timer"):
        raise IntakeError(f"Unknown built-in stage {stage}")
    from valorant_ai_coach.temporal import camera_panel, decimal_timer, spike_icon

    final = run / f"{stage}_PRIVATE.json"
    partial = run / f"{stage}_PRIVATE.partial.json"
    partial.unlink(missing_ok=True)
    with plain_timeline(acquisition) as timeline:
        argv = ["--video", recording.video, "--timeline", str(timeline),
                "--output", str(partial)]
        if stage == "camera_panel":
            refs = config.timeline
            argv += ["--label-reference", refs["label_reference"]]
            for name in ("remote_hint", "remote_duration", "camera_hint"):
                if refs.get(name):
                    argv += ["--" + name.replace("_", "-"), refs[name]]
            code = camera_panel.main(argv)
        elif stage == "spike_icon":
            code = spike_icon.main(argv)
        else:
            code = decimal_timer.main(argv)
    if code != 0 or not partial.exists():
        partial.unlink(missing_ok=True)
        return code or 1
    os.replace(partial, final)
    return 0


# launchd --------------------------------------------------------------------------
LAUNCHD_LABEL = "com.valorant-ai-coach.auto-intake"


def launchd_plist(config_path: Path, *, hour: int = 3, minute: int = 0,
                  max_hours: float = 20.0, python: str | None = None) -> bytes:
    """A LaunchAgent that starts one intake run every day (not installed here).

    launchd does not create the folder of ``StandardOutPath``, so it is made here: the
    first scheduled run would otherwise lose its log.
    """
    workspace = IntakeConfig.load(config_path).state
    workspace.mkdir(parents=True, exist_ok=True)
    script = REPO / "scripts" / "learning" / "auto_intake.py"
    body = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [python or sys.executable, str(script), "run",
                             "--config", str(config_path.resolve()),
                             "--max-hours", str(max_hours)],
        "WorkingDirectory": str(REPO),
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "StandardOutPath": str(workspace / "launchd.log"),
        "StandardErrorPath": str(workspace / "launchd.log"),
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
        "ProcessType": "Background",
        "LowPriorityIO": True,
    }
    return plistlib.dumps(body)


# Command line ---------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "run", "status", "stop", "launchd", "stage"):
        command = sub.add_parser(name)
        command.add_argument("--config", type=Path, required=True)
        if name == "run":
            command.add_argument("--max-hours", type=float)
            command.add_argument("--cycle", choices=("auto", "always", "never"),
                                 default="auto")
            command.add_argument("--stages", help="comma-separated stages to start")
        if name == "launchd":
            command.add_argument("--hour", type=int, default=3)
            command.add_argument("--minute", type=int, default=0)
            command.add_argument("--max-hours", type=float, default=20.0)
        if name == "stage":
            command.add_argument("--recording", required=True)
            command.add_argument("--stage", required=True, choices=BUILTIN_STAGES)
    args = parser.parse_args(argv)
    if args.command == "launchd":
        sys.stdout.buffer.write(launchd_plist(args.config, hour=args.hour,
                                              minute=args.minute, max_hours=args.max_hours))
        return 0
    config = IntakeConfig.load(args.config)
    if args.command == "stage":
        return execute_builtin(config, args.recording, args.stage)
    if args.command == "stop":
        print(request_stop(config))
        return 0
    if args.command == "status":
        path = config.state / "status.json"
        print(path.read_text(encoding="utf-8") if path.exists() else "{}")
        return 0
    if args.command == "plan":
        print(json.dumps(plan(config, admitted(open_catalog(config))),
                         ensure_ascii=False, indent=1))
        return 0
    return run(config, max_hours=args.max_hours, cycle=args.cycle,
               only_stages=args.stages.split(",") if args.stages else None)


if __name__ == "__main__":
    raise SystemExit(main())
