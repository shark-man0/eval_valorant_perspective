"""Measure the camera panel, the spike icon and the decimal clock in one decode pass.

``camera_panel``, ``spike_icon`` and ``decimal_timer`` each measure every native sample
of a timeline, and each command decodes the video again. This module decodes a sample
once, hands the frame to all three measurements and writes the same three supplements,
byte for byte: their modules, thresholds and code digests are used unchanged.

The decode is already split into short batches with one FFmpeg process each, so batches
run side by side. Results are taken in batch order, whatever finishes first.
"""

from __future__ import annotations

import json
import os
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from . import camera_panel, decimal_timer, spike_icon
from .match import _native_audit_batches
from .replay import file_sha

Sample = dict[str, Any]
Measure = Callable[[NDArray[np.uint8]], dict[str, Any]]


def default_workers() -> int:
    return max(1, min(4, os.cpu_count() or 1))


def _batches(samples: list[Sample]) -> list[list[Sample]]:
    """The samples of each decode batch, split exactly as ``decode_samples`` splits them."""
    by_tick: dict[int, list[Sample]] = {}
    for sample in samples:
        by_tick.setdefault(int(sample["native_pts_tick"]), []).append(sample)
    return [
        [sample for tick in ticks for sample in by_tick[tick]]
        for ticks in _native_audit_batches(sorted(by_tick), camera_panel.NATIVE_TIME_BASE)
    ]


def measure_samples(
    video: Path, samples: list[Sample], measures: dict[str, Measure], *, workers: int,
    progress: Callable[[float], None] | None = None,
) -> tuple[dict[str, list[tuple[Sample, dict[str, Any]]]], int]:
    """Every measurement of every pixel-identical sample, and the number of the others."""
    if workers < 1:
        raise ValueError("At least one worker required")

    def run(batch: list[Sample]) -> tuple[list[tuple[Sample, dict[str, Any]]], int]:
        missing: list[Sample] = []
        rows = [
            (sample, {name: measure(image) for name, measure in measures.items()})
            for sample, image in camera_panel.decode_samples(video, batch, missing)
        ]
        return rows, len(missing)

    def ordered(pool: ThreadPoolExecutor) -> Iterator[tuple[list[Any], int]]:
        # Submit only a little ahead, so an error stops the pass early.
        waiting: deque[Future[tuple[list[Any], int]]] = deque()
        for batch in _batches(samples):
            waiting.append(pool.submit(run, batch))
            if len(waiting) > 2 * workers:
                yield waiting.popleft().result()
        while waiting:
            yield waiting.popleft().result()

    measured: dict[str, list[tuple[Sample, dict[str, Any]]]] = {name: [] for name in measures}
    not_identical = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        read = 0
        for rows, missing_count in ordered(pool):
            not_identical += missing_count
            read += len(rows) + missing_count
            if progress is not None:
                progress(read / len(samples))
            for sample, values in rows:
                for name, value in values.items():
                    measured[name].append((sample, value))
    return measured, not_identical


def write_supplements(
    *, video: Path, timeline: Path, references: dict[str, Path], outputs: dict[str, Path],
    workers: int | None = None, progress: Callable[[float], None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Write the supplements named in ``outputs``; each equals that of its own command."""
    if not outputs or set(outputs) - {"camera_panel", "spike_icon", "decimal_timer"}:
        raise ValueError("Known supplement names required")
    if any(path.exists() for path in outputs.values()):
        raise ValueError("New output path required")
    source = file_sha(video)
    samples = {
        row["sample"]["sample_sha256"]: row["sample"]
        for row in json.loads(timeline.read_text(encoding="utf-8"))["observations"]
        if row["sample"]["source_sha256"] == source
    }
    label = camera_panel.LabelReference.load(references["label_reference"])
    remote = camera_panel.RemoteReference.load(
        references["remote_hint"], references["remote_duration"])
    camera = camera_panel.CameraHintReference.load(references["camera_hint"])
    measures: dict[str, Measure] = {
        "camera_panel": lambda image: camera_panel.measure_frame(image, label, remote, camera),
        "spike_icon": spike_icon.measure_frame,
        "decimal_timer": decimal_timer.measure_frame,
    }
    build: dict[str, Callable[[list[tuple[Sample, dict[str, Any]]]], dict[str, Any]]] = {
        "camera_panel": lambda rows: camera_panel.camera_rows(rows, label, remote, camera),
        "spike_icon": spike_icon.spike_rows,
        "decimal_timer": decimal_timer.decimal_rows,
    }
    measured, not_identical = measure_samples(
        video, list(samples.values()), {name: measures[name] for name in outputs},
        workers=default_workers() if workers is None else workers, progress=progress)
    if not all(measured.values()):
        # An empty supplement would read as "never shown in the whole match".
        raise ValueError(f"No sample could be measured: {not_identical} of {len(samples)} "
                         "differ in pixels from this machine's decode or were not found")
    results = {}
    for name, path in outputs.items():
        result = build[name](measured[name])
        result["samples_requested"] = len(samples)
        result["samples_not_pixel_identical"] = not_identical
        path.write_text(json.dumps(result), encoding="utf-8")
        results[name] = result
    return results
