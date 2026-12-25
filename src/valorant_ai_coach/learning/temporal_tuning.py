"""Automatic-cycle task: thresholds of the Round / Life / Camera timeline.

The recogniser stays the rule-based common timeline. What the cycle changes is the
set of declared thresholds (``config/tunable_parameters_v1.json``, see
``learning.tunable``). For each candidate set the timeline export is re-run from
the saved acquisition of each recording (no video decoding) and the one-second states
are compared with frame labels.

Labels are a CSV with ``recording_id, second, round, life, camera`` and optionally
``label_source`` and ``status``. Claude's visual labels made without looking at the
recogniser (``label_source=claude_visual, status=provisional``) are accepted for
development recordings by the user's decision of 2026-12-10. ``UNSURE`` is skipped;
``OUT_OF_ROUND`` / ``NA`` count a definite prediction as a false claim, as in the
independent scoring protocol.

Search: coordinate descent over the declared candidates, starting from the ACTIVE
set, on TRAIN only. The objective is ``correct - 2 * wrong`` summed over the labelled
frames of the three domains, so a wrong answer costs more than an abstention.
Every export is cached per recording and parameter fingerprint, keeping only the
three state values per second; the full export is deleted.
"""

from __future__ import annotations

import atexit
import csv
import functools
import gzip
import hashlib
import json
import shutil
import signal
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .auto import Fitted, Item, Task
from .model_registry import GatePolicy
from .tunable import ParameterSpace, fingerprint, overlay

DOMAINS = {"round": "round_state", "life": "life_state", "camera": "camera_state"}
LABELS: dict[str, tuple[str, ...]] = {
    "round": ("BUY", "ACTIVE", "ENDED", "INTERMISSION", "OUT_OF_ROUND", "UNSURE"),
    "life": ("ALIVE", "DOWNED", "DEAD", "NA", "UNSURE"),
    "camera": ("SELF", "SPECTATOR", "REMOTE", "NA", "UNSURE"),
}
UNDEFINED = {"round": "OUT_OF_ROUND", "life": "NA", "camera": "NA"}
WRONG_WEIGHT = 2
# Export options of the approved common timeline (the same switches the independent
# evaluation freezes). Only the declared thresholds differ between candidates.
EXPORT_OPTIONS: dict[str, bool] = {
    "provisional_map_roles": True,
    "active_clock_bridge": True,
    "return_display_tail": True,
    "buy_clock_tail": True,
    "current_hp_return_candidate": True,
    "current_menu_return_candidate": True,
    "practical_visual_state": True,
    "evidence_continuity": True,
    "measured_view_precedence": True,
}

States = list[dict[str, str]]
Runner = Callable[[str, Path], Path]  # (recording id, output dir) -> timeline_1s csv


def read_labels(path: Path) -> dict[str, dict[int, dict[str, str]]]:
    """``recording_id -> second -> domain -> label`` from a labels CSV."""
    out: dict[str, dict[int, dict[str, str]]] = {}
    with path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            rid = row["recording_id"].strip()
            second = int(float(row["second"]))
            labels = {}
            for domain in DOMAINS:
                value = (row.get(domain) or "").strip().upper()
                if not value:
                    continue
                if value not in LABELS[domain]:
                    raise ValueError(f"{path}: unknown {domain} label {value!r} ({rid} {second})")
                labels[domain] = value
            if labels:
                out.setdefault(rid, {})[second] = labels
    return out


def read_states(path: Path) -> States:
    """States per second from a full ``timeline_1s_PRIVATE.csv`` or a slim cache file."""
    csv.field_size_limit(2**31 - 1)
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if set(DOMAINS) <= set(reader.fieldnames or ()):
            return [{d: row[d] for d in DOMAINS} for row in reader]
        return [{d: json.loads(row[col])["value"] for d, col in DOMAINS.items()}
                for row in reader]


def write_slim(source: Path, target: Path) -> None:
    """Keep only the three state values per second (the full CSV is 1.5 to 2 GB)."""
    tmp = target.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(list(DOMAINS))
        for state in read_states(source):
            writer.writerow([state[d] for d in DOMAINS])
    tmp.replace(target)


def tally(states: States, labels: Mapping[int, Mapping[str, str]]) -> dict[str, dict[str, int]]:
    """Correct, wrong and abstained labelled seconds per domain.

    ``transition`` counts the wrong answers that the next second already gets right.
    A state is read from the frame at the start of its second and the label from the
    frame half a second later, so a change of phase in between (purchase to combat,
    one Round to the next) shows as one wrong second although the reading is only
    half a second late. These stay in ``wrong`` (the objective and the gate do not
    change); the count lets a report keep them apart from misreadings.
    """
    out = {d: {"correct": 0, "wrong": 0, "abstain": 0, "transition": 0} for d in DOMAINS}
    for second, by_domain in labels.items():
        if not 0 <= second < len(states):
            continue
        for domain, label in by_domain.items():
            predicted = states[second][domain]
            if label == "UNSURE":
                continue
            if label == UNDEFINED[domain]:
                # The state is not defined here: only a definite claim is counted (wrong).
                wrong = predicted != "UNKNOWN"
            elif predicted == "UNKNOWN":
                out[domain]["abstain"] += 1
                continue
            else:
                wrong = predicted != label
            if not wrong:
                out[domain]["correct"] += 1
                continue
            out[domain]["wrong"] += 1
            following = states[second + 1][domain] if second + 1 < len(states) else None
            if following == label or (label == UNDEFINED[domain] and following == "UNKNOWN"):
                out[domain]["transition"] += 1
    return out


def summarise(tallies: Iterable[Mapping[str, Mapping[str, int]]]) -> dict[str, float]:
    total = {d: {"correct": 0, "wrong": 0, "abstain": 0, "transition": 0} for d in DOMAINS}
    for t in tallies:
        for d in DOMAINS:
            for k in total[d]:
                total[d][k] += t[d].get(k, 0)
    out: dict[str, float] = {}
    acc, err, abst, late = [], [], [], []
    for d, c in total.items():
        n = c["correct"] + c["wrong"] + c["abstain"]
        out[f"{d}_frames"] = float(n)
        if n:
            out[f"{d}_accuracy"] = c["correct"] / n
            out[f"{d}_error_rate"] = c["wrong"] / n
            out[f"{d}_transition_error_rate"] = c["transition"] / n
            acc.append(c["correct"] / n)
            err.append(c["wrong"] / n)
            abst.append(c["abstain"] / n)
            late.append(c["transition"] / n)
    out["accuracy"] = sum(acc) / len(acc) if acc else 0.0
    out["error_rate"] = sum(err) / len(err) if err else 1.0
    out["neg_error_rate"] = -out["error_rate"]
    out["abstain_rate"] = sum(abst) / len(abst) if abst else 1.0
    # Part of ``error_rate``: wrong only in the half second before a change of phase.
    out["transition_error_rate"] = sum(late) / len(late) if late else 0.0
    out["objective"] = float(sum(c["correct"] - WRONG_WEIGHT * c["wrong"]
                                 for c in total.values()))
    return out


SUPPLEMENTS = ("camera_panel_PRIVATE.json", "spike_icon_PRIVATE.json",
               "decimal_timer_PRIVATE.json")


# The code that turns a saved acquisition into 1-second states. A change to any of
# these gives the cached exports a new key (``ExportRunner.cache_key``).
EXPORT_CODE: tuple[str, ...] = (
    "temporal", "hud", "knowledge", "maps",
    "learning/temporal_tuning.py", "learning/tunable.py",
)


@functools.cache
def export_code_digest() -> str:
    """Digest of the modules named in ``EXPORT_CODE`` (paths and contents)."""
    package = Path(__file__).resolve().parent.parent
    files: list[Path] = []
    for entry in EXPORT_CODE:
        path = package / entry
        files.extend(sorted(path.rglob("*.py")) if path.is_dir() else [path])
    digest = hashlib.sha256()
    for path in files:
        if "__pycache__" in path.parts:
            continue
        digest.update(path.relative_to(package).as_posix().encode("utf-8"))
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


class ExportRunner:
    """Re-run the timeline export from a saved acquisition (no video decoding).

    Layout per recording: ``<runs>/<id>/acquisition/timeline_PRIVATE.json[.gz]``,
    ``<runs>/<id>/acquisition/completion_PRIVATE.json`` and optionally the
    supplements ``<runs>/<id>/<name>`` named in ``SUPPLEMENTS``.
    """

    def __init__(self, runs: Path, policy: Path) -> None:
        self.runs = runs
        self.policy = policy

    def timeline(self, rid: str) -> Path | None:
        folder = self.runs / rid / "acquisition"
        for name in ("timeline_PRIVATE.json", "timeline_PRIVATE.json.gz"):
            if (folder / name).exists():
                return folder / name
        return None

    def cache_key(self, rid: str) -> str:
        """Digest of the export code and of the supplements beyond the camera panel.

        States exported by older code are never mixed with new ones: a change to
        any module the export reads (``EXPORT_CODE``) gives every recording a new
        key, and so does a new or changed supplement.
        """
        digest = hashlib.sha256(export_code_digest().encode("utf-8"))
        for name in SUPPLEMENTS[1:]:
            if (path := self.runs / rid / name).exists():
                digest.update(path.name.encode("utf-8"))
                digest.update(path.read_bytes())
        return digest.hexdigest()[:12]

    def ready(self, rid: str) -> bool:
        return (self.timeline(rid) is not None
                and (self.runs / rid / "acquisition" / "completion_PRIVATE.json").exists())

    def __call__(self, rid: str, output: Path) -> Path:
        source = self.timeline(rid)
        if source is None:
            raise FileNotFoundError(f"{rid}: no saved acquisition")
        # The unpacked timeline (about 1 GB) sits beside ``output`` rather than in
        # the system temporary folder, so a worker stopped part way leaves it where
        # the next attempt at the same export removes it.
        scratch = output.with_name(output.name + ".tmp")
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir(parents=True)
        try:
            self._export(rid, source, scratch, output)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        return output / "timeline_1s_PRIVATE.csv"

    def _export(self, rid: str, source: Path, scratch: Path, output: Path) -> None:
        from valorant_ai_coach.temporal.application import export_application

        with _remembered_digests():
            timeline = source
            if source.suffix == ".gz":
                timeline = scratch / "timeline_PRIVATE.json"
                with gzip.open(source, mode="rb") as src, timeline.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
            supplements = [path for name in SUPPLEMENTS
                           if (path := self.runs / rid / name).exists()]
            export_application(
                timeline_path=timeline,
                receipt_path=self.runs / rid / "acquisition" / "completion_PRIVATE.json",
                policy_path=self.policy, output=output,
                supplements=supplements or None,
                provisional_map_roles=EXPORT_OPTIONS["provisional_map_roles"],
                active_clock_bridge=EXPORT_OPTIONS["active_clock_bridge"],
                return_display_tail=EXPORT_OPTIONS["return_display_tail"],
                buy_clock_tail=EXPORT_OPTIONS["buy_clock_tail"],
                current_hp_return_candidate=EXPORT_OPTIONS["current_hp_return_candidate"],
                current_menu_return_candidate=EXPORT_OPTIONS["current_menu_return_candidate"],
                practical_visual_state=EXPORT_OPTIONS["practical_visual_state"],
                evidence_continuity=EXPORT_OPTIONS["evidence_continuity"],
                measured_view_precedence=EXPORT_OPTIONS["measured_view_precedence"])


def _exit_on_terminate() -> None:
    """Pool worker start-up: turn SIGTERM into ``SystemExit``.

    Stopping a run sends SIGTERM to every process. By default that ends a worker at
    once, skipping ``finally`` blocks; exiting through ``SystemExit`` lets the
    export remove its scratch folder on the way out.
    """
    def leave(signum: int, frame: object) -> None:
        sys.exit(128 + signum)

    signal.signal(signal.SIGTERM, leave)


def _export_one(runner: Runner, space: ParameterSpace, values: dict[str, Any], rid: str,
                folder: Path) -> None:
    """Export ``rid`` with ``values`` and keep the slim states in ``folder``."""
    work = folder.with_name(folder.name + ".work")
    shutil.rmtree(work, ignore_errors=True)
    work.parent.mkdir(parents=True, exist_ok=True)
    with overlay(space, values):
        produced = runner(rid, work)
    folder.mkdir(parents=True, exist_ok=True)
    write_slim(produced, folder / "states_1s_PRIVATE.csv")
    (folder / "parameters.json").write_text(
        json.dumps(space.to_json(values), indent=1), encoding="utf-8")
    shutil.rmtree(work, ignore_errors=True)


_DIGESTS: dict[tuple[str, int, int], str] = {}


@contextmanager
def _remembered_digests() -> Iterator[None]:
    """Hash each unchanged file once per process during a tuning run.

    The export re-hashes the original recording (several GB) and the acquisition on
    every call. A file whose path, size and modification time are unchanged keeps its
    digest; any change to the file changes the key, so the check still holds.
    """
    from valorant_ai_coach.temporal import application

    original = application.file_sha  # type: ignore[attr-defined]

    def remembered(path: Path) -> str:
        stat = Path(path).stat()
        key = (str(Path(path).resolve()), stat.st_size, stat.st_mtime_ns)
        if key not in _DIGESTS:
            _DIGESTS[key] = original(path)
        return _DIGESTS[key]

    application.file_sha = remembered  # type: ignore[attr-defined]
    try:
        yield
    finally:
        application.file_sha = original  # type: ignore[attr-defined]


class TemporalThresholdTask(Task):
    name = "temporal_thresholds"
    title = "Round・Life・Camera の閾値"
    policy = GatePolicy(metric="validation_accuracy", min_improvement=0.005,
                        guard_metrics=("validation_neg_error_rate",), max_guard_drop=0.0)
    supports_curve = False

    def __init__(self, *, labels: Path, runner: Runner, ready: Callable[[str], bool],
                 cache: Path, space: ParameterSpace | None = None, passes: int = 2,
                 start: Mapping[str, Any] | None = None, workers: int = 1) -> None:
        self.labels = read_labels(labels)
        self.runner = runner
        self.ready = ready
        self.cache = cache
        self.space = space or ParameterSpace.load()
        self.passes = passes
        self.start = dict(start or {})
        self.workers = workers
        self._pool: ProcessPoolExecutor | None = None

    def missing(self, item: Item) -> str | None:
        if not self.ready(item.source_id):
            return "タイムラインの取得結果（acquisition）がまだない"
        if not self.labels.get(item.source_id):
            return "正解ラベルがない（Claude の目視の暫定正解を付けると使える）"
        return None

    # Evaluation ---------------------------------------------------------------
    def _folder(self, rid: str, values: Mapping[str, Any]) -> Path:
        key = fingerprint(self.space.normalise(values))
        extra = getattr(self.runner, "cache_key", None)
        if extra is not None and (suffix := extra(rid)):
            key = f"{key}_{suffix}"
        return self.cache / rid / key

    def states(self, rid: str, values: Mapping[str, Any]) -> States:
        folder = self._folder(rid, values)
        result = folder / "states_1s_PRIVATE.csv"
        if not result.exists():
            _export_one(self.runner, self.space, dict(self.space.normalise(values)), rid,
                        folder)
        return read_states(result)

    def prefetch(self, values: Mapping[str, Any], items: Sequence[Item]) -> None:
        """Run the missing exports of ``values`` side by side (``workers`` processes)."""
        missing = [i.source_id for i in items
                   if not (self._folder(i.source_id, values) / "states_1s_PRIVATE.csv").exists()]
        if self.workers < 2 or len(missing) < 2:
            return
        full = dict(self.space.normalise(values))
        if self._pool is None:
            # Kept for the whole run so each worker hashes a recording only once.
            self._pool = ProcessPoolExecutor(max_workers=self.workers,
                                             initializer=_exit_on_terminate)
            atexit.register(self._pool.shutdown)
        jobs = [self._pool.submit(_export_one, self.runner, self.space, full, rid,
                                  self._folder(rid, values)) for rid in missing]
        for job in jobs:
            job.result()

    def measure(self, values: Mapping[str, Any], items: Sequence[Item]) -> dict[str, float]:
        self.prefetch(values, items)
        return summarise(tally(self.states(i.source_id, values), self.labels[i.source_id])
                         for i in items)

    def evaluate(self, fitted: Fitted, items: Sequence[Item]) -> dict[str, float]:
        return self.measure(fitted.document["values"], items)

    # Fitting ------------------------------------------------------------------
    def _document(self, values: Mapping[str, Any], trace: list[dict[str, Any]]
                  ) -> dict[str, Any]:
        return {"schema": "tuned_parameter_set_v1", "values": self.space.to_json(values),
                "changed_from_code": self.space.changed(values), "search": trace}

    def baseline(self) -> Fitted | None:
        return Fitted("code_defaults", {}, self._document(self.space.defaults(), []))

    def fit(self, train: Sequence[Item]) -> Fitted:
        current = self.space.normalise(self.start)
        best = self.measure(current, train)["objective"]
        trace = [{"values": self.space.changed(current), "objective": best}]
        for _ in range(self.passes):
            improved = False
            for name, param in self.space.parameters.items():
                for candidate in param.candidates:
                    if candidate == current[name]:
                        continue
                    trial = {**current, name: candidate}
                    score = self.measure(trial, train)["objective"]
                    trace.append({"values": self.space.changed(trial), "objective": score})
                    if score > best:
                        best, current, improved = score, trial, True
            if not improved:
                break
        return Fitted("coordinate_search", {"passes": self.passes,
                                            "train": sorted(i.source_id for i in train)},
                      self._document(current, trace))
