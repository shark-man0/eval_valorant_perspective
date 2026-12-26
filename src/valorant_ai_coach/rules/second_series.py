"""Per-second observations (from ``extract_second_features.py``) for the rule
producers, plus shot, movement and peek candidates (development only).

Shots: the magazine count only drops when the viewed player fires, so a drop
between two consecutive one-second readings in the recorder's own live view is
a shot event in that second (count = size of the drop). A rise is a reload or a
weapon switch, never a shot. A drop larger than a magazine empties in one
second for any weapon is treated as a misread. When the reserve count is read
at both ends and differs, the weapon changed (a switch), so the drop is not a
shot. ``ammo_events`` classifies every change as a shot, a reload or a weapon
switch (``classify_ammo_change``). Readings are paired only inside one round of the shared timeline
(``segments``), only while the view stays the recorder's own and only across
short unreadable gaps, so no event spans a round boundary, spectating or a
missing interval.

Movement: between a keyframe and the frame 2/60 s later, a pure camera rotation
moves every playfield point by one homography; walking adds parallax that the
homography cannot explain. ``MOVING_RESIDUAL_PX`` on that residual (480x270
scale) is the best split on reviewed TRAIN seconds, but it is right only 4 of 9
times it says "moving" (recall 4/5), so movement, peeks and the facts that
need movement are gated off (``include_movement=False``) and do not reach the
rules until a better detector passes review. The 60 fps engagement-window
detector (``rules.engagement_motion``) did not pass either.

Peek: a stationary -> moving onset followed by the recorder's shot within
``PEEK_TO_SHOT_SEC``; a moving -> stationary stop shortly after an onset with
no shot is an ``info_peek`` candidate.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .development_readiness import FeedKill, Observation

LOGGER = logging.getLogger(__name__)

SWITCH_MIN_DROP = 3
MOVING_RESIDUAL_PX = 3.0
MIN_TRACKED = 30
PEEK_TO_SHOT_SEC = 2.0
MAX_READ_GAP_SEC = 3.5  # magazine readings further apart are not compared
INFO_PEEK_MAX_SEC = 3.0
VICTIM_MIN_SCORE = 0.6
# Kill-feed readers whose local-player mark is the frame around the player's half. A
# row of another reader, or without ``feed_reader`` (the first one), took any yellow
# near the killer end (an assist, a portrait) for the local player's entry.
FRAME_READERS = frozenset({"kill_feed_v3", "kill_feed_v4"})


@dataclass(frozen=True)
class SecondRecord:
    observation: Observation
    magazine: int | None
    residual_p90: float | None
    tracked: int
    reserve: int | None = None
    # Map -> the region name printed above the minimap; None in rows without a read.
    location: Mapping[str, str] | None = None

    @property
    def feed_frame_unread(self) -> bool:
        """The kill feed has entries whose local-player frame was never read."""
        return any(not kill.frame_read for kill in self.observation.feed or ())


def _motion(record: dict[str, Any]) -> tuple[float | None, int]:
    motion = record.get("motion") or []
    later = motion[-1] if motion else {}
    tracked = int(later.get("tracked", 0))
    residual = later.get("residual_p90")
    return (float(residual) if residual is not None and tracked >= MIN_TRACKED else None,
            tracked)


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _sample_key(row: dict[str, Any]) -> tuple[int, str]:
    sample = row.get("sample") or {}
    return (int(sample.get("native_pts_tick", -1)), str(sample.get("acquired_frame_sha256")))


_NO_REREAD: list[dict[str, Any]] = []


def _feed(
    row: dict[str, Any], newer: list[dict[str, Any]] | None, reader: str | None,
) -> tuple[FeedKill, ...] | None:
    """The row's kill feed (None: unreadable); ``newer`` (a ``--feed-only`` re-read of
    the same sample, None when that read found the feed unreadable) replaces it. A
    re-read without portrait identities keeps the older read's victim identity only
    when both reads have the same entries' teams in the same order.

    ``reader`` made the read that is used. The entries of a reader outside
    ``FRAME_READERS`` stay; whose they are is unknown."""
    if newer is None or (newer is _NO_REREAD and "feed" in row and row["feed"] is None):
        return None
    entries = row.get("feed") or []
    frame_read = reader in FRAME_READERS
    if newer is not _NO_REREAD:
        older = entries
        same = [(e["killer_team"], e["victim_team"]) for e in older] == [
            (e["killer_team"], e["victim_team"]) for e in newer
        ]
        entries = [
            {**e, "victim": old.get("victim"), "victim_score": old.get("victim_score", 0)}
            if same and e.get("victim") is None else e
            for e, old in zip(newer, older if same else newer, strict=True)
        ]
    return tuple(
        FeedKill(e["killer_team"], e["victim_team"],
                 e["victim"] if (e.get("victim_score") or 0) >= VICTIM_MIN_SCORE else None,
                 frame_read and bool(e["recorder_killer"]),
                 frame_read and bool(e["recorder_victim"]),
                 e.get("weapon_px") if isinstance(e.get("weapon_px"), int) else None,
                 frame_read)
        for e in entries)


def _location(read: dict[str, Any] | None) -> dict[str, str] | None:
    if read is None:
        return None
    if read.get("text"):
        return dict.fromkeys(read["maps"], str(read["text"]))
    return dict(read.get("by_map") or {})


def load_second_records(
    path: Path, ammo_path: Path | None = None, feed_path: Path | None = None,
    labels_path: Path | None = None,
) -> list[SecondRecord]:
    """Rows of ``extract_second_features.py``; ``ammo_path`` (``--ammo-only`` rows)
    adds the reserve count to rows written before it was read, and ``feed_path``
    (``--feed-only`` rows) replaces the kill feed by a newer reader's read, and
    ``labels_path`` (``--labels-only`` rows) the printed region name. Rows are
    matched by native sample identity (PTS tick and encoded-packet SHA-256).
    A ``feed_path`` or ``labels_path`` that does not exist is an error."""
    rows = _rows(path)
    rows.sort(key=lambda r: r["sec"])
    reserve: dict[tuple[int, str], int | None] = {}
    if ammo_path is not None and ammo_path.exists():
        for extra in _rows(ammo_path):
            reserve[_sample_key(extra)] = extra.get("reserve")
    feeds: dict[tuple[int, str], list[dict[str, Any]] | None] = {}
    readers: dict[tuple[int, str], str | None] = {}
    if feed_path is not None:
        for extra in _rows(feed_path):
            feeds[_sample_key(extra)] = extra.get("feed")
            readers[_sample_key(extra)] = extra.get("feed_reader")
    labels = {} if labels_path is None else {
        _sample_key(extra): extra.get("location") for extra in _rows(labels_path)}
    out = []
    for row in rows:
        hud = row.get("hud") or {}
        alive = row.get("alive") or [None, None]
        score = row.get("score") or [None, None]
        key = _sample_key(row)
        feed = _feed(row, feeds.get(key, _NO_REREAD),
                     readers.get(key, row.get("feed_reader")))
        observation = Observation(
            float(row["sec"]), bool(hud.get("present")), hud.get("agent"),
            float(hud.get("agent_score", 0.0)), tuple(hud.get("charges") or (0, 0, 0, 0)),
            alive[0], alive[1], row.get("planted"), feed,
            spike_carried=row.get("spike_carried"), spike_score=row.get("spike_score"),
            score=(score[0], score[1]), timer=row.get("timer"))
        residual, tracked = _motion(row)
        out.append(SecondRecord(observation, row.get("magazine"), residual, tracked,
                                row.get("reserve", reserve.get(key)),
                                _location(labels.get(key, row.get("location")))))
    if unread := sum(record.feed_frame_unread for record in out):
        LOGGER.warning(
            "キルフィード%d行は、本人の枠を読まない古い読み取りです。本人のキルと被撃破の"
            "根拠には使いません", unread)
    return out


@dataclass(frozen=True)
class Shot:
    sec: float
    count: int
    first: bool  # first shot after a pause (engagement start candidate)
    moving: bool | None


@dataclass(frozen=True)
class MovementChange:
    sec: float
    moving: bool


def moving_state(records: Sequence[SecondRecord]) -> list[bool | None]:
    return [None if r.residual_p90 is None else r.residual_p90 >= MOVING_RESIDUAL_PX
            for r in records]


@dataclass(frozen=True)
class WeaponLimits:
    """From the knowledge base: what a magazine drop can be."""

    max_fire_rate: float = 16.0  # shots per second, fastest weapon
    switch_magazines: frozenset[int] = frozenset()  # full sidearm magazines

    @classmethod
    def from_knowledge(cls, weapons: Iterable[Any]) -> WeaponLimits:
        rates = [w.fire_rate for w in weapons if w.fire_rate]
        sidearms = {int(w.magazine_size) for w in weapons
                    if w.category == "Sidearm" and w.magazine_size}
        return cls(max(rates) if rates else 16.0, frozenset(sidearms))


def _segments(records: Sequence[SecondRecord],
              segments: Sequence[int | None] | None) -> Sequence[int | None]:
    if segments is None:
        return [0] * len(records)
    if len(segments) != len(records):
        raise ValueError("one segment (round index) per record required")
    return segments


def _clock_restarted(before: SecondRecord, after: SecondRecord) -> bool:
    """The round clock went up: a new phase or round started in between."""
    early, late = before.observation.timer, after.observation.timer
    return early is not None and late is not None and late > early


def classify_ammo_change(before: SecondRecord, after: SecondRecord,
                         limits: WeaponLimits) -> str:
    """What happened between two magazine readings of the viewed weapon.

    - ``reload``: the magazine went up and the reserve went down by at least as
      much (rounds fired just before the reload make the reserve drop larger);
    - ``weapon_switch``: the reserve changed in any other way, or (reserve not
      read at both ends) a drop of more than a few rounds from a non-sidearm
      count lands exactly on a full sidearm magazine;
    - ``shot``: the magazine went down with the reserve unchanged (or unread),
      no faster than the fastest weapon fires;
    - ``misread``: a drop faster than any weapon fires;
    - ``rise_unexplained``: the magazine went up without a reserve reading to
      tell a reload from a switch.
    """
    assert before.magazine is not None and after.magazine is not None
    change = after.magazine - before.magazine
    elapsed = max(after.observation.sec - before.observation.sec, 0.0)
    fired_max = limits.max_fire_rate * elapsed + 1
    reserves = before.reserve is not None and after.reserve is not None
    if reserves:
        assert before.reserve is not None and after.reserve is not None
        spent = before.reserve - after.reserve
        # Rounds fired just before the reload can only come out of the old magazine.
        if change > 0 and change <= spent <= change + min(before.magazine, fired_max):
            return "reload"
        if spent != 0:
            return "weapon_switch"
    if change == 0:
        return "unchanged"
    if change > 0:
        return "weapon_switch" if reserves else "rise_unexplained"
    if (not reserves and -change > SWITCH_MIN_DROP and after.magazine in limits.switch_magazines
            and before.magazine not in limits.switch_magazines):
        return "weapon_switch"
    return "shot" if -change <= fired_max else "misread"


@dataclass(frozen=True)
class AmmoEvent:
    sec: float
    kind: str
    before: int
    after: int
    reserve_before: int | None
    reserve_after: int | None
    previous_index: int
    index: int


RESERVE_CONFIRM_SEC = 10.0


def confirmed_reserves(records: Sequence[SecondRecord]) -> list[SecondRecord]:
    """Keep a reserve reading only when the nearest other reserve reading before
    or after it (within ``RESERVE_CONFIRM_SEC``) shows the same value. The reserve
    changes only on a reload or a switch and then stays, so a lone value is
    likely a misread (a cut "60" read as "0"). Used where the magazine did not
    change, the one case a reserve misread alone would turn into an event."""
    timed = [(i, r.observation.sec, r.reserve) for i, r in enumerate(records)
             if r.reserve is not None]
    keep: set[int] = set()
    for k, (i, sec, value) in enumerate(timed):
        neighbours = [timed[j] for j in (k - 1, k + 1) if 0 <= j < len(timed)]
        if any(abs(other_sec - sec) <= RESERVE_CONFIRM_SEC and other == value
               for _, other_sec, other in neighbours):
            keep.add(i)
    return [r if r.reserve is None or i in keep else replace(r, reserve=None)
            for i, r in enumerate(records)]


def ammo_events(records: Sequence[SecondRecord], own_live: Sequence[bool],
                limits: WeaponLimits | None = None,
                segments: Sequence[int | None] | None = None,
                *, max_gap_sec: float = MAX_READ_GAP_SEC) -> list[AmmoEvent]:
    """Classified changes between consecutive magazine readings.

    Readings pair only in the recorder's own live view, within one round
    (``segments``: the shared timeline's round index per record, or ``None``
    where it has none), with no round-clock restart in between and at most
    ``max_gap_sec`` apart, so no event spans a round boundary, spectating
    or a missing interval.
    """
    limits = limits or WeaponLimits()
    rounds = _segments(records, segments)
    confirmed = confirmed_reserves(records)
    events: list[AmmoEvent] = []
    last: int | None = None
    for index, record in enumerate(records):
        if not own_live[index]:
            last = None
            continue
        if last is not None and (rounds[last] != rounds[index]
                                 or _clock_restarted(records[last], record)):
            last = None
        if record.magazine is None:
            continue
        if last is not None and record.observation.sec - records[last].observation.sec \
                <= max_gap_sec:
            previous = records[last]
            kind = classify_ammo_change(previous, record, limits)
            if kind == "weapon_switch" and previous.magazine == record.magazine:
                # Same magazine count: only a reserve change seen at both ends
                # by confirmed readings is a switch (a lone misread is not).
                kind = classify_ammo_change(confirmed[last], confirmed[index], limits)
            if kind != "unchanged":
                assert previous.magazine is not None
                events.append(AmmoEvent(record.observation.sec, kind, previous.magazine,
                                        record.magazine, previous.reserve, record.reserve,
                                        last, index))
        last = index
    return events


def detect_shots(records: Sequence[SecondRecord], own_live: Sequence[bool],
                 *, pause_sec: float = 3.0, limits: WeaponLimits | None = None,
                 segments: Sequence[int | None] | None = None) -> list[Shot]:
    """Shots: ``ammo_events`` of kind ``shot`` (count = size of the drop).

    The first shot of a round, or after ``pause_sec`` without one, is an
    engagement start candidate.
    """
    moving = moving_state(records)
    rounds = _segments(records, segments)
    shots: list[Shot] = []
    shot_round: int | None = None
    for event in ammo_events(records, own_live, limits, segments):
        if event.kind != "shot":
            continue
        first = (not shots or shot_round != rounds[event.index]
                 or event.sec - shots[-1].sec > pause_sec)
        shots.append(Shot(event.sec, event.before - event.after, first,
                          moving[event.previous_index]))
        shot_round = rounds[event.index]
    return shots


def movement_changes(records: Sequence[SecondRecord], own_live: Sequence[bool],
                     segments: Sequence[int | None] | None = None) -> list[MovementChange]:
    changes: list[MovementChange] = []
    previous: bool | None = None
    previous_round: int | None = None
    rounds = _segments(records, segments)
    for record, state, live, round_index in zip(records, moving_state(records), own_live,
                                                rounds, strict=True):
        if not live or state is None or round_index != previous_round:
            previous = None
        previous_round = round_index
        if not live or state is None:
            continue
        if previous is not None and state != previous:
            changes.append(MovementChange(record.observation.sec, state))
        previous = state
    return changes


def peeks(changes: Iterable[MovementChange], shots: Sequence[Shot]
          ) -> tuple[list[float], list[float]]:
    """(peek, info_peek) candidate times."""
    changes = list(changes)
    shot_secs = [s.sec for s in shots]
    peek, info = [], []
    for index, change in enumerate(changes):
        if not change.moving:
            continue
        if any(change.sec <= t <= change.sec + PEEK_TO_SHOT_SEC for t in shot_secs):
            peek.append(change.sec)
            continue
        stop = next((c for c in changes[index + 1:] if not c.moving), None)
        if (stop is not None and stop.sec - change.sec <= INFO_PEEK_MAX_SEC
                and not any(change.sec <= t <= stop.sec + 1 for t in shot_secs)):
            info.append(change.sec)
    return peek, info


def second_additions(records: Sequence[SecondRecord], own_live: Sequence[bool],
                     limits: WeaponLimits | None = None, *, include_movement: bool = False,
                     segments: Sequence[int | None] | None = None,
                     ) -> dict[float, tuple[set[str], dict[str, Any]]]:
    """Candidate events/facts per second for shots (and, when enabled, movement
    and peeks)."""
    out: dict[float, tuple[set[str], dict[str, Any]]] = {}

    def at(sec: float) -> tuple[set[str], dict[str, Any]]:
        return out.setdefault(sec, (set(), {}))

    shots = detect_shots(records, own_live, limits=limits, segments=segments)
    for shot in shots:
        events, facts = at(shot.sec)
        events.add("shot")
        facts["first_shot_detected"] = shot.first
        if shot.first:
            events.add("engagement_start")
        if include_movement and shot.moving is not None:
            facts["shot_while_moving"] = shot.moving
            if shot.first:
                facts["first_shot_stationary"] = not shot.moving
    if not include_movement:
        return out
    changes = movement_changes(records, own_live, segments)
    for change in changes:
        at(change.sec)[0].add("movement_state")
    peek, info = peeks(changes, shots)
    for sec in peek:
        at(sec)[0].add("peek")
    for sec in info:
        at(sec)[0].add("info_peek")
    return out
