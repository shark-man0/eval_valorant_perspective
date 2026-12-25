"""Check the top bar's portrait reader against the scoreboard, on DEVELOPMENT recordings.

The open scoreboard shows the same ten players elsewhere on the screen, at another size
and never mirrored. For every keyframe this reads the top bar and, when it is open, the
scoreboard; ``--summary`` then counts how many portraits of the top bar were read, how many
name an agent that is not on that team's scoreboard, and how many break the fixed order.
The output is private. Runs stop after ``--budget-sec`` and continue where they stopped.

    python3 scripts/knowledge/agent_portrait_check.py --cache CACHE --out PRIVATE_DIR \
        --video ID=/path/match.mp4 --budget-sec 120
    python3 scripts/knowledge/agent_portrait_check.py --out PRIVATE_DIR --summary

NumPy, OpenCV and ffmpeg/ffprobe on PATH.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from valorant_ai_coach.knowledge import load_game_knowledge  # noqa: E402
from valorant_ai_coach.knowledge.agent_portraits import (  # noqa: E402
    AgentPortraitReader,
    IconBank,
    match_team,
)
from valorant_ai_coach.knowledge.assets import ReferenceAssets  # noqa: E402
from valorant_ai_coach.knowledge.top_bar import read_top_bar  # noqa: E402

WIDTH, HEIGHT = 1920, 1080
SEGMENT_SEC = 600
TEAMS = ("ally", "enemy")
# The scoreboard in 1920x1080 pixels: icons, table edges, and the thin lines under the
# headings and under the last player.
BOARD_ICON, BOARD_LEFT = 33, 573
BOARD_ROWS = {"ally": (339, 373, 407, 441, 475), "enemy": (570, 604, 638, 672, 706)}
BOARD_SPAN, BOARD_LINES = (576, 1344), (338, 739)


def is_scoreboard(frame: np.ndarray) -> bool:
    for y in BOARD_LINES:
        part = frame[y - 6:y + 3, BOARD_SPAN[0]:BOARD_SPAN[1]]
        gray = cv2.cvtColor(part, cv2.COLOR_BGR2GRAY).astype(int)
        if (gray[4:].max(axis=0) - gray[:3].max(axis=0) > 12).mean() <= 0.8:
            return False
    return True


def keyframes(video: str, start: int) -> Iterator[np.ndarray]:
    child = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-threads", "1", "-skip_frame", "nokey", "-ss", str(start),
         "-t", str(SEGMENT_SEC), "-i", video, "-an", "-vsync", "0", "-f", "rawvideo",
         "-pix_fmt", "bgr24", "-"], stdout=subprocess.PIPE)
    assert child.stdout is not None
    size = WIDTH * HEIGHT * 3
    while len(data := child.stdout.read(size)) == size:
        yield np.frombuffer(data, np.uint8).reshape(HEIGHT, WIDTH, 3)
    if child.wait() != 0:
        raise RuntimeError(f"ffmpeg failed on {video}")


def scan(videos: dict[str, str], out: Path, cache: Path, budget: float) -> None:
    knowledge, assets = load_game_knowledge(), ReferenceAssets.load(cache)
    reader = AgentPortraitReader(knowledge, assets)
    board = IconBank([assets.image(a.asset_id("displayicon")) for a in knowledge.agents],
                     BOARD_ICON)
    stop = time.monotonic() + budget
    for video_id, video in videos.items():
        duration = float(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
             video], check=True, capture_output=True, text=True, encoding="utf-8").stdout)
        for part in range(math.ceil(duration / SEGMENT_SEC)):
            target = out / f"{video_id}.{part}.json"
            if target.exists():
                continue
            if time.monotonic() > stop:
                return
            rows = []
            for frame in keyframes(video, part * SEGMENT_SEC):
                crop = frame[0:100, 385:1540]
                bar = read_top_bar(crop)
                read = reader.read(crop, bar)
                row: dict[str, Any] = {"consistent": bar.consistent, "bar": {
                    team: [p.agent for p in read if p.team == team] for team in TEAMS}}
                if is_scoreboard(frame):
                    row["board"] = {team: [reader.pick(s)[0] for s in board.scores_near(
                        frame, [(BOARD_LEFT, y) for y in BOARD_ROWS[team]])] for team in TEAMS}
                rows.append(row)
            partial = target.with_suffix(".partial")
            partial.write_text(json.dumps(rows), encoding="utf-8")
            partial.replace(target)
            print(video_id, part, len(rows), flush=True)


def summary(out: Path) -> dict[str, Any]:
    matches: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(out.glob("*.json")):
        matches.setdefault(path.name.rsplit(".", 2)[0], []).extend(
            json.loads(path.read_text(encoding="utf-8")))
    total: dict[str, Counter[str]] = {team: Counter() for team in TEAMS}
    teams = {}
    for match, rows in matches.items():
        for team in TEAMS:
            count = total[team]
            boards = Counter(tuple(sorted(r["board"][team])) for r in rows
                             if "board" in r and None not in r["board"][team])
            truth = boards.most_common(1)[0][0] if len(boards) == 1 else ()
            order = match_team(r["bar"][team] for r in rows if r["consistent"])
            teams[f"{match}:{team}"] = order
            count["matches"] += 1
            count["scoreboard_agrees_with_itself"] += bool(truth)
            count["team_right"] += bool(truth) and sorted(order or ()) == list(truth)
            for row in rows:
                names = row["bar"][team]
                read = [name for name in names if name is not None]
                count["portraits"] += len(names)
                count["read"] += len(read)
                count["not_on_scoreboard"] += sum(name not in truth for name in read)
                if row["consistent"] and names and not read:
                    count["unread_in_bars_with_none_read"] += len(names)
                places = [(order or ()).index(n) for n in read if n in (order or ())]
                count["frames_out_of_order"] += places != sorted(set(places))
    return {"totals": total, "teams": teams}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--video", action="append", default=[], metavar="ID=PATH")
    parser.add_argument("--budget-sec", type=float, default=math.inf)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    if args.summary:
        print(json.dumps(summary(args.out), ensure_ascii=False, indent=1))
        return
    if args.cache is None or not args.video:
        parser.error("--cache and --video are required")
    args.out.mkdir(parents=True, exist_ok=True)
    scan(dict(item.split("=", 1) for item in args.video), args.out, args.cache, args.budget_sec)


if __name__ == "__main__":
    main()
