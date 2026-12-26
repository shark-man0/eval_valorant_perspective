"""Per-second HUD and motion readings of a recording, decoded with FFmpeg.

A recording carries about one keyframe per second. For every keyframe this writes one
JSON line: the native sample identity (PTS tick, time base, encoded-packet and pixel
SHA-256), the readings of the development readers (top bar, ability HUD, kill feed,
inventory, ammunition), and the motion to the two frames after it.

``scripts/knowledge/extract_second_features.py`` writes the same rows through PyAV and
imports the readers from here. ``extract`` needs only the FFmpeg and ffprobe that the
application already uses, so the application gains no further decoder.
"""

from __future__ import annotations

import csv
import hashlib
import json
import subprocess
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from valorant_ai_coach.temporal.media_tools import track_decoder
from valorant_ai_coach.video.native import decoded_source_ticks
from valorant_ai_coach.video.service import _subprocess_environment

from .agent_portraits import AgentPortraitReader
from .ammo_reader import AMMO_ROI, AmmoReader
from .assets import ReferenceAssets
from .catalog import load_game_knowledge
from .hud_abilities import AbilityHudReader
from .kill_feed import FEED_BOX, READER_VERSION, KillFeedReader
from .label_reader import READER_VERSION as LABEL_READER_VERSION
from .label_reader import LocationLabelReader, location_record
from .score_reader import ScoreReader
from .spike_carrier import TALL_INVENTORY_ROI, SpikeCarrierReader
from .top_bar import read_top_bar, spike_planted_indicator

ImageU8 = NDArray[np.uint8]

TOP_BAR_ROI = (385, 0, 1540, 100)
ABILITY_ROI = (745, 975, 1175, 1062)
KILL_FEED_ROI = FEED_BOX
KILL_FEED_SCALE = 1.0  # the local-player frame lines are 2 px thick
MOTION_SIZE = (480, 270)
# Playfield mask at MOTION_SIZE: drop top bar, minimap, kill feed, bottom HUD,
# the weapon model and the centre crosshair.
MOTION_MASK_BOXES = ((0, 0, 480, 30), (0, 0, 110, 110), (350, 0, 480, 60),
                     (0, 225, 480, 270), (300, 160, 480, 270), (225, 120, 255, 150))
EXTRACTOR_VERSION = "second_features_v1"


def crop(frame: ImageU8, roi: tuple[int, int, int, int], scale: float = 1.0) -> ImageU8:
    height, width = frame.shape[:2]
    sx, sy = width / 1920.0, height / 1080.0
    x0, y0, x1, y1 = roi
    part = frame[round(y0 * sy):round(y1 * sy), round(x0 * sx):round(x1 * sx)]
    size = (round((x1 - x0) * scale), round((y1 - y0) * scale))
    if part.shape[1] != size[0] or part.shape[0] != size[1]:
        part = np.asarray(cv2.resize(part, size, interpolation=cv2.INTER_AREA), dtype=np.uint8)
    return part


def motion_mask() -> ImageU8:
    mask = np.full((MOTION_SIZE[1], MOTION_SIZE[0]), 255, np.uint8)
    for x0, y0, x1, y1 in MOTION_MASK_BOXES:
        mask[y0:y1, x0:x1] = 0
    return mask


def motion_features(a: ImageU8, b: ImageU8, mask: ImageU8) -> dict[str, Any]:
    ga = cv2.cvtColor(cv2.resize(a, MOTION_SIZE, interpolation=cv2.INTER_AREA),
                      cv2.COLOR_BGR2GRAY)
    gb = cv2.cvtColor(cv2.resize(b, MOTION_SIZE, interpolation=cv2.INTER_AREA),
                      cv2.COLOR_BGR2GRAY)
    points = cv2.goodFeaturesToTrack(ga, maxCorners=300, qualityLevel=0.01, minDistance=6,
                                     mask=mask)
    if points is None or len(points) < 12:
        return {"tracked": 0}
    moved, status, _ = cv2.calcOpticalFlowPyrLK(  # type: ignore[call-overload]
        ga, gb, points, None, winSize=(15, 15), maxLevel=3)
    ok = status.reshape(-1) == 1
    p0, p1 = points.reshape(-1, 2)[ok], moved.reshape(-1, 2)[ok]
    if len(p0) < 12:
        return {"tracked": int(len(p0))}
    flow = np.linalg.norm(p1 - p0, axis=1)
    homography, inliers = cv2.findHomography(p0, p1, cv2.RANSAC, 1.5)
    if homography is None:
        return {"tracked": int(len(p0)), "flow_median": float(np.median(flow))}
    projected = cv2.perspectiveTransform(p0.reshape(-1, 1, 2), homography).reshape(-1, 2)
    residual = np.linalg.norm(projected - p1, axis=1)
    return {
        "tracked": int(len(p0)),
        "flow_median": round(float(np.median(flow)), 3),
        "flow_p90": round(float(np.percentile(flow, 90)), 3),
        "inlier_ratio": round(float(inliers.mean()), 3),
        "residual_p50": round(float(np.median(residual)), 3),
        "residual_p90": round(float(np.percentile(residual, 90)), 3),
        "translation": [round(float(homography[0, 2]), 2), round(float(homography[1, 2]), 2)],
        "scale": round(float(np.sqrt(abs(np.linalg.det(homography[:2, :2])))), 4),
    }


class AmmoReaders:
    """``--ammo-only``: magazine and reserve counts, no followers needed."""

    followers = 0

    def __init__(self, cache: Path) -> None:
        self.ammo = AmmoReader.load(cache)

    def read(self, frame: ImageU8, after: list[ImageU8]) -> dict[str, Any]:
        ammo = crop(frame, AMMO_ROI)
        return {"magazine": self.ammo.read(ammo).value,
                "reserve": self.ammo.read_reserve(ammo).value}


def feed_record(reader: KillFeedReader, part: ImageU8) -> list[dict[str, Any]] | None:
    """The feed's entries, or None when the feed region is unreadable."""
    entries = reader.read_or_none(part)
    if entries is None:
        return None
    return [{"killer_team": e.killer_team, "victim_team": e.victim_team,
             "killer": e.killer, "victim": e.victim,
             "victim_score": round(e.victim_score, 3),
             "recorder_victim": e.recorder_victim,
             "recorder_killer": e.recorder_killer,
             "weapon_px": e.weapon_width}
            for e in entries]


class FeedReaders:
    """``--feed-only``: the kill feed at full resolution, no followers needed."""

    followers = 0

    def __init__(self, cache: Path | None) -> None:
        assets = None
        if cache is not None and cache.exists():
            assets = ReferenceAssets.load(cache)
        self.feed = KillFeedReader(load_game_knowledge() if assets else None, assets)

    def read(self, frame: ImageU8, after: list[ImageU8]) -> dict[str, Any]:
        return {"feed": feed_record(self.feed, crop(frame, KILL_FEED_ROI)),
                "feed_reader": READER_VERSION}


class Readers:
    followers = 2

    def __init__(self, cache: Path) -> None:
        knowledge = load_game_knowledge()
        assets = ReferenceAssets.load(cache)
        self.names = {a.uuid: a.name for a in knowledge.agents}
        self.hud = AbilityHudReader(knowledge, assets)
        self.portraits = AgentPortraitReader(knowledge, assets)
        self.feed = KillFeedReader(knowledge, assets)
        self.score = ScoreReader.load(cache)
        self.spike = SpikeCarrierReader.load(cache)
        self.ammo = AmmoReader.load(cache)
        self.location = LocationLabelReader(knowledge)
        self.mask = motion_mask()

    def read(self, frame: ImageU8, after: list[ImageU8]) -> dict[str, Any]:
        bar = crop(frame, TOP_BAR_ROI, 0.5)
        top = read_top_bar(bar)
        score = self.score.read(bar)
        hud = self.hud.read(crop(frame, ABILITY_ROI))
        best = int(np.argmax(hud.agent_scores))
        spike = self.spike.read(crop(frame, TALL_INVENTORY_ROI, 0.5),
                                roi=TALL_INVENTORY_ROI)
        portraits = self.portraits.read(crop(frame, TOP_BAR_ROI)) if top.consistent else []
        record: dict[str, Any] = {
            "alive": ([top.ally.alive, top.enemy.alive] if top.consistent else [None, None]),
            # Agents of the living players, in bar order; null: a portrait not read.
            "agents": {team: [p.agent for p in portraits if p.team == team]
                       for team in ("ally", "enemy")} if top.consistent else None,
            "score": [score.ally, score.enemy],
            "timer": self.score.read_timer(bar),
            "planted": spike_planted_indicator(bar)[0],
            "hud": {"present": hud.hud_present, "agent": self.names.get(hud.agent_uuids[best]),
                    "agent_score": round(float(hud.agent_scores[best]), 3),
                    "charges": [round(s.charge_fraction, 3) for s in hud.slots]},
            "feed": feed_record(self.feed, crop(frame, KILL_FEED_ROI, KILL_FEED_SCALE)),
            "feed_reader": READER_VERSION,
            "spike_score": round(spike.score, 3),
            "spike_carried": spike.carried,
            "magazine": self.ammo.read(crop(frame, AMMO_ROI)).value,
            "reserve": self.ammo.read_reserve(crop(frame, AMMO_ROI)).value,
            "location": location_record(self.location.read(frame)),
            "label_reader": LABEL_READER_VERSION,
        }
        record["motion"] = [motion_features(frame, later, self.mask) for later in after]
        return record


@dataclass(frozen=True, slots=True)
class _Stream:
    """The packets of the video stream that decide which frames are read."""

    time_base: Fraction
    size: tuple[int, int]
    follow_ticks: int  # a follower lies at most this far after its keyframe
    ticks: tuple[int, ...]  # every frame, in display order
    keyframes: tuple[tuple[int, str], ...]  # (tick, SHA-256 of the encoded packet)


def _read_stream(video: Path, ffprobe: str) -> _Stream:
    def probe(*arguments: str) -> str:
        return subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0", *arguments, str(video)],
            check=True, capture_output=True, text=True, encoding="utf-8",
            env=_subprocess_environment(),
        ).stdout

    stream = json.loads(probe(
        "-show_entries", "stream=time_base,width,height,avg_frame_rate", "-of", "json",
    ))["streams"][0]
    base = Fraction(stream["time_base"])
    numerator, denominator = (int(part) for part in stream["avg_frame_rate"].split("/"))
    rate = numerator / denominator if numerator and denominator else 60.0
    ticks: list[int] = []
    keyframes: list[tuple[int, str]] = []
    rows = csv.reader(probe(
        "-show_packets", "-show_data_hash", "sha256",
        "-show_entries", "packet=pts,flags,data_hash", "-of", "csv=p=0",
    ).splitlines())
    for row in rows:
        if not row or not row[0].lstrip("-").isdigit():
            continue  # a packet without a timestamp shows no frame of its own
        ticks.append(int(row[0]))
        if "K" in row[1]:
            keyframes.append((int(row[0]), row[2].rpartition(":")[2].lower()))
    if not keyframes:
        raise ValueError("The recording has no keyframe with a timestamp")
    return _Stream(base, (int(stream["width"]), int(stream["height"])),
                   2 * max(1, round(1 / (float(base) * rate))),
                   tuple(sorted(ticks)), tuple(sorted(keyframes)))


def _wanted(stream: _Stream, keyframes: tuple[tuple[int, str], ...]) -> list[int]:
    """The display ticks of the given keyframes and of the frames read after each."""
    keys = {tick for tick, _ in stream.keyframes}
    first, last = keyframes[0][0], keyframes[-1][0] + stream.follow_ticks
    wanted, key = [], None
    for tick in stream.ticks:
        if tick in keys:
            key = tick
        if (first <= tick <= last and key is not None and first <= key <= keyframes[-1][0]
                and tick - key <= stream.follow_ticks):
            wanted.append(tick)
    return wanted


def _segment_rows(
    video: Path, stream: _Stream, keyframes: tuple[tuple[int, str], ...], ffmpeg: str,
    readers: Readers, identity: dict[str, Any], on_row: Callable[[], None],
) -> list[dict[str, Any]]:
    width, height = stream.size
    base = stream.time_base
    wanted = _wanted(stream, keyframes)
    first, last = wanted[0], wanted[-1]
    select = (f"trim=end_pts={last + 1},select=between(pts\\,{first}\\,{last}),"
              f"select=if(key\\,st(0\\,pts)*0+1\\,lte(pts-ld(0)\\,{stream.follow_ticks})),"
              "showinfo,scale=flags=bilinear,format=bgr24")
    command = [ffmpeg, "-hide_banner", "-loglevel", "info", "-nostdin"]
    if first > 0:
        command += ["-noaccurate_seek", "-seek_timestamp", "1", "-ss", str(float(first * base))]
    command += ["-copyts", "-i", str(video), "-an", "-sn", "-dn", "-map", "0:v:0",
                "-t", str(float((last + 1) * base + 1)), "-vf", select,
                "-fps_mode", "passthrough", "-f", "rawvideo", "pipe:1"]
    encoded = dict(keyframes)
    rows: list[dict[str, Any]] = []
    pending: tuple[int, ImageU8] | None = None
    after: list[tuple[int, ImageU8]] = []

    def flush() -> None:
        if pending is None:
            return
        tick, frame = pending
        followers = after[:readers.followers]
        rows.append({
            "sample": {
                **identity, "native_pts_tick": tick, "native_time_base": str(base),
                "acquired_frame_sha256": encoded[tick],
                "native_pixel_sha256": hashlib.sha256(frame.tobytes()).hexdigest(),
                "frame_size_px": [width, height],
            },
            "sec": round(float(tick * base), 4),
            **readers.read(frame, [image for _, image in followers]),
            "motion_dt_ticks": [later - tick for later, _ in followers],
        })
        on_row()

    with tempfile.TemporaryFile() as log:
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=log, env=_subprocess_environment())
        track_decoder(child)
        assert child.stdout is not None
        try:
            for tick in wanted:
                data = child.stdout.read(width * height * 3)
                if len(data) != width * height * 3:
                    raise ValueError("The decoder returned fewer frames than the recording has")
                image: ImageU8 = np.frombuffer(data, np.uint8).reshape(height, width, 3)
                if tick in encoded:
                    flush()
                    pending, after = (tick, image), []
                else:
                    after.append((tick, image))
            if child.stdout.read(1):
                raise ValueError("The decoder returned more frames than the recording has")
            flush()
            if child.wait(timeout=60) != 0:
                raise ValueError(f"The feature decode failed ({child.returncode})")
        finally:
            child.stdout.close()
            if child.poll() is None:
                child.kill()
                child.wait(timeout=60)
        log.seek(0)
        shown = decoded_source_ticks(log.read().decode("utf-8", "replace"), base)
    if list(shown) != wanted:
        raise ValueError("The decoded frames are not the requested frames")
    return rows


def extract(
    video: Path, video_id: str, source_sha256: str, output: Path, *, cache: Path,
    ffmpeg: str, ffprobe: str, workers: int = 1,
    progress: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Write one row per keyframe to the new file ``output`` (complete or not at all).

    The recording is read in ``workers`` parts side by side; the rows do not depend on
    the number of parts, and equal those of ``extract_second_features.py``.
    """
    if workers < 1:
        raise ValueError("At least one worker required")
    if output.exists():
        raise ValueError("New output path required")
    stream = _read_stream(video, ffprobe)
    epoch = f"{EXTRACTOR_VERSION}:{source_sha256[:16]}"
    identity = {"source_id": video_id, "source_sha256": source_sha256,
                "acquisition_id": epoch, "native_epoch": epoch}
    total = len(stream.keyframes)
    size = -(-total // min(workers, total))
    parts = [stream.keyframes[index:index + size] for index in range(0, total, size)]
    done = 0

    def on_row() -> None:
        nonlocal done
        done += 1  # an occasional lost count only makes the shown progress coarser
        if progress is not None:
            progress(min(1.0, done / total))

    with ThreadPoolExecutor(max_workers=len(parts)) as pool:
        # One reader set per part: a reader is not shared between threads.
        tasks = [pool.submit(_segment_rows, video, stream, part, ffmpeg, Readers(cache),
                             identity, on_row) for part in parts]
        for task in as_completed(tasks):
            task.result()
    partial = output.with_name(output.name + ".partial")
    with partial.open("w", encoding="utf-8", newline="\n") as handle:
        for task in tasks:
            for row in task.result():
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    partial.replace(output)
    return {"video_id": video_id, "written": total, "finished": True}
