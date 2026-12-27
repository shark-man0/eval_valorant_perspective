"""Promote #153/#155 knowledge-reader observations into confirmed Rounds.

``TimelinePromoter`` confirms Round boundaries, deaths and HUD snapshots from the
shared timeline. The per-second knowledge-reader observations of #153/#155
(``scripts/knowledge/extract_second_features.py``: top-bar alive counts, ability
HUD charges, kill feed, spike header) carry the facts the shared timeline does not:
``numbers_state``, ``utility_available_count``, ``first_death_by_player``, ``side``
and ``player_role``.

This module adds them to the Rounds the timeline already confirmed. It has no
recognition and no state machine of its own:

* Time, Round membership, the recorder's own live view and deaths come from the
  shared timeline only. A reading is used only in a second of a confirmed Round
  window, and an own-view reading (charges, spike header) only in a second the
  timeline observed as the recorder's own view while alive.
* The observations must come from the same recording as the timeline (same
  source SHA-256), otherwise nothing is promoted.
* Ownership: the recorder's agent is the majority agent of the ability HUD over
  the timeline's own live seconds; charges are used only when the HUD shows that
  agent. Kill-feed recorder entries need the game's own-player highlight and, when
  the victim portrait was identified, the recorder's agent.
* A death stays the timeline's. Elimination order comes from the top-bar alive
  counts, which only decrease by eliminations. The kill feed never creates or
  removes an elimination: each new feed entry is assigned to at most one top-bar
  drop of its victim's team (exclusive use), entries left over are reported as
  phantom, and only an assigned entry can name the recorder as killer or victim or
  order two eliminations read in the same second. Revives (own live view again
  after a death) and DOWNED seconds are reported apart from deaths.
* A frame image is one piece of evidence. Keyframes whose acquired frame was
  already used at an earlier time (static frames) are dropped, so a repeated
  image never supports its own stability check.

Field confidences are policy constants for readings that passed the stability and
consistency gates (``config/timeline_promotion_v1.json`` ``second_features``).
They are development values (``promoted_from_shared_timeline``), not
``independently_qualified``.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from valorant_ai_coach.events.source_contract import EventSourceContract
from valorant_ai_coach.knowledge import GameKnowledge, load_game_knowledge
from valorant_ai_coach.knowledge.label_reader import printed_regions
from valorant_ai_coach.resources import resource_path
from valorant_ai_coach.rules.development_readiness import FEED_REPEAT_SEC, FeedKill, Observation
from valorant_ai_coach.rules.enemy_in_view import EnemyFrame, enemy_in_view, enemy_sightings
from valorant_ai_coach.rules.engagement_motion import (
    AFTER_DEATH_SEC,
    BEFORE_DEATH_SEC,
    MagazineDrop,
    MotionFrame,
    between,
    first_shot_frame,
    magazine_drops,
)
from valorant_ai_coach.rules.second_series import (
    MAX_READ_GAP_SEC,
    AmmoEvent,
    SecondRecord,
    WeaponLimits,
    ammo_events,
    load_second_records,
)
from valorant_ai_coach.rules.side import ATTACK, DEFENSE, SideObservation, infer_sides
from valorant_ai_coach.rules.stopping import MovementStep, movement_at_shot

from .enemy_economy import EcoEstimate, RoundHistory, estimate_half, weapon_evidence
from .timeline_promotion import (
    _OBSERVED,
    EVENT_ID_PREFIX,
    FORMAL_QUALIFICATION,
    PromotionError,
    PromotionResult,
    RoundPromotion,
    SecondView,
    TimelinePromoter,
    TimelineView,
)

PRODUCER = "second_feature_promotion_v1"

# One smoke charge spent on the E slot, which holds two: two full readings, then two that
# fell to a middle value. Only for agents whose falls were checked by eye (Astra, one
# development recording: 8 of 8 were a Nebula, placed within 0.1 s of the fall).
SMOKE_CHECKED_AGENTS = frozenset({"Astra"})
SMOKE_FULL_CHARGE = 0.8
SMOKE_FALLEN_CHARGE = 0.65
SMOKE_MAX_READING_GAP_SEC = 2.5
SMOKE_FALL_RULE = "own_hud_smoke_charge_fell"
# Shared-timeline statuses that place a second (observed directly or inferred from
# neighbouring observations); UNKNOWN places nothing.
_KNOWN = frozenset({_OBSERVED, "INFERRED"})
_CHARGE_AVAILABLE = 0.25  # same split as #155 development_readiness


@dataclass(frozen=True, slots=True)
class FeedArrival:
    """One new kill-feed entry, at the sample where it first appears.

    ``kind`` is ``elimination`` (counted by the killer's team; the victim is the
    other team) or ``highlight`` (the own-player highlight on the killer or the
    victim side, counted apart because it flickers independently of the row).
    """

    sec: float
    kind: str
    killer_team: str
    victim_team: str
    recorder_killer: bool = False
    recorder_victim: bool = False
    # An ally elimination entry read in two consecutive reads without the local
    # player's frame: the killer was a teammate.
    unframed: bool = False
    # Position of the new entry in its read (0 = top). New entries are added at the
    # bottom, so of two entries first read together the upper one came first.
    row: int = 0
    weapon_px: int | None = None  # the new entry's weapon icon width
    # Of a killer highlight: the frame was read in the entry's first read and again
    # later; and it was read in the same row shortly before (an older entry read again).
    framed_steadily: bool = False
    framed_before: bool = False


# The region above the minimap that names a team's own spawn (super region, region).
_SPAWN_SIDES = {("Attacker Side", "Spawn"): ATTACK, ("Defender Side", "Spawn"): DEFENSE}
SPAWN_NAME_LOOKBACK_SEC = 45  # the longest purchase phase
MIN_SPAWN_NAME_READINGS = 2
_OTHER_TEAM = {"ally": "enemy", "enemy": "ally"}


# An entry leaves the feed this long after it appeared, whatever was read in between
# (measured at 60 fps on development recordings).
FEED_ENTRY_SEC = 5.05
# An entry slides in and its weapon icon is drawn last: once the icon is read, the entry
# is at least this old.
_ENTRY_DRAWN_SEC = 0.1
# The recorder's frame in the same row within this time belongs to one entry, which
# single reads lost in between.
_SAME_FRAME_SEC = 4.5
# So many reads with one team at both ends make an entry a revival or an own doing.
_ONE_TEAM_READS = 2
# So many reads of an ally entry without the recorder's frame name a teammate.
_UNFRAMED_READS = 2
# The feed may be unread for seconds after an elimination: a frame that fits no drop
# within the feed delay may belong to an enemy drop this long before it.
_LATE_FRAME_SEC = 6.0
# No kill by the recorder's own ability comes this long after their death.
_AFTERMATH_SEC = 8
# How long before its entry's first read a kill without a top-bar drop may lie.
_FRAME_ONLY_KILL_SEC = 4
# The recorder's reading just before a second whose keyframe already shows another HUD.
_LAST_OWN_READING_SEC = 3


@dataclass(slots=True)
class _FeedEntry:
    """One entry of the feed, followed over the reads it is shown in."""

    sec: float  # the read it first appears in, and its row there
    row: int
    drawn: bool = False  # the weapon icon was already there in that read
    own_killer: int = 0  # the reads that showed the local player's frame
    own_victim: bool = False
    one_team: int = 0  # the reads with one team at both ends and no weapon icon
    two_teams: int = 0  # the other reads
    unframed: int = 0  # the reads that looked for the frame and found none
    armed: bool = False  # a read showed the weapon icon

    def age(self, sec: float) -> float:
        """The least time the entry has been shown at ``sec``."""
        return sec - self.sec + (_ENTRY_DRAWN_SEC if self.drawn else 0.0)


def _killer_team(kill: FeedKill) -> str:
    return "ally" if kill.recorder_killer else kill.killer_team


def _one_team(kill: FeedKill) -> bool:
    """A revival, or a player's own doing: it has no weapon icon. (With one, the
    victim's colour was misread.)"""
    return kill.killer_team == kill.victim_team and kill.weapon_px is None


def _follow_entries(series: Sequence[Observation], team: str, entry_sec: float,
                    ) -> list[_FeedEntry]:
    """The feed's entries of one killer team.

    New entries are added at the bottom and every entry leaves ``entry_sec`` after it
    appeared. So the entries on screen are known without comparing reads: more rows
    than those are new entries, and the rows, from the bottom up, are the entries from
    the newest back. A read with fewer rows than entries that must still be shown lost
    a row, and does not say which: its frames mark nobody.
    """
    entries: list[_FeedEntry] = []
    for obs in series:
        rows = [row for row, kill in enumerate(obs.feed or ()) if _killer_team(kill) == team]
        if not rows:
            continue
        assert obs.feed is not None
        shown = [entry for entry in entries if entry.age(obs.sec) <= entry_sec]
        if (new := len(rows) - len(shown)) > 0:
            added = [_FeedEntry(obs.sec, row, obs.feed[row].weapon_px is not None)
                     for row in rows[-new:]]
            entries.extend(added)
            shown.extend(added)
        # An entry may have appeared up to a sample second before its first read.
        certain = sum(obs.sec - entry.sec <= entry_sec - 1 for entry in shown)
        if certain > len(rows):
            continue
        for entry, row in zip(reversed(shown), reversed(rows), strict=False):
            kill = obs.feed[row]
            entry.one_team += _one_team(kill)
            entry.two_teams += not _one_team(kill)
            if entry.one_team >= _ONE_TEAM_READS and not entry.two_teams:
                entry.drawn = True  # no weapon icon was still to come
            entry.unframed += kill.frame_read and not kill.recorder_killer
            entry.armed |= kill.weapon_px is not None
            if kill.recorder_killer != kill.recorder_victim:
                entry.own_killer += kill.recorder_killer
                # No teammate's kill has the recorder as its victim.
                entry.own_victim |= kill.recorder_victim and team == "enemy"
    return entries


def feed_arrivals(
    series: Sequence[Observation], repeat_sec: float = FEED_REPEAT_SEC,
    entry_sec: float = FEED_ENTRY_SEC,
) -> list[FeedArrival]:
    """New kill-feed entries, followed over time (``_follow_entries``).

    Entries drop out of single reads, and the victim's team colour, the victim name and
    the own-player highlight flicker from read to read. So an entry is keyed by its
    killer's team only (the highlight fixes the recorder's side to ``ally``). An entry
    is the recorder's when any read of it carries the highlight, and its highlight
    arrival is dated where the entry first appears: the frame may be read seconds later.
    ``unframed`` says that no read of an ally entry showed the frame, and at least
    ``_UNFRAMED_READS`` looked for it. An entry whose weapon icon is never read says
    nothing: it may be a kill by an ability, whose frame is missed more often, or a
    player's own revival.
    """

    followed = [(team, entry) for team in sorted(_OTHER_TEAM)
                for entry in _follow_entries(series, team, entry_sec)]
    reads = [obs for obs in series if obs.feed is not None]
    index = {obs.sec: i for i, obs in enumerate(reads)}

    def weapon(sec: float, row: int) -> int | None:
        feed = reads[index[sec]].feed
        return None if feed is None else feed[row].weapon_px

    def framed_before(entry: _FeedEntry) -> bool:
        return any(
            entry.row < len(obs.feed or ()) and (obs.feed or ())[entry.row].recorder_killer
            for obs in reads if entry.sec - _SAME_FRAME_SEC <= obs.sec < entry.sec
        )

    def framed_steadily(entry: _FeedEntry) -> bool:
        feed = reads[index[entry.sec]].feed
        return entry.own_killer > 1 and feed is not None and feed[entry.row].recorder_killer

    out = []
    for team, entry in followed:
        if entry.one_team >= _ONE_TEAM_READS and entry.one_team > entry.two_teams:
            continue  # nobody was eliminated by the other team
        own_killer = entry.own_killer > 0
        own = own_killer or entry.own_victim
        out.append(FeedArrival(
            entry.sec, "elimination", team, _OTHER_TEAM[team],
            unframed=team == "ally" and not own and entry.armed
            and entry.unframed >= _UNFRAMED_READS,
            row=entry.row,
            weapon_px=weapon(entry.sec, entry.row)))
        if own_killer != entry.own_victim:
            out.append(FeedArrival(
                entry.sec, "highlight", "enemy" if entry.own_victim else "ally",
                "ally" if entry.own_victim else "enemy",
                recorder_killer=own_killer, recorder_victim=entry.own_victim,
                row=entry.row,
                framed_steadily=framed_steadily(entry),
                framed_before=own_killer and framed_before(entry)))
    return sorted(out, key=lambda a: (a.sec, a.kind, a.row))


@dataclass(frozen=True, slots=True)
class SecondFeaturePolicy:
    agent_min_score: float
    agent_min_frames: int
    agent_min_share: float
    alive_confidence: float
    alive_increase_hold_sec: int
    utility_confidence: float
    kill_confidence: float
    feed_match_window_sec: float
    feed_repeat_sec: float
    feed_entry_sec: float
    top_bar_min_coverage: float
    death_drop_before_sec: int
    death_drop_after_sec: int
    death_feed_lookback_sec: int
    recovered_death_confidence: float
    spike_clear_score: float
    spike_carried_confidence: float
    spike_absent_confidence: float
    spike_absent_min_read_share: float
    spike_absent_max_gap_sec: int
    spike_absent_min_live_sec: int
    revive_min_live_sec: int
    snapshot_min_interval_sec: int
    score_min_reads: int
    score_min_share: float
    enemy_eco_confidence: float
    enemy_eco_history_confidence: float
    enemy_eco_feed_confidence: float
    ammo_min_confidence: float
    shot_confidence: float
    enemy_spotted_confidence: float
    shot_pause_sec: float
    utility_used_confidence: float
    ultimate_ready_charge: float
    ultimate_ready_hold_sec: int
    utility_available_charge: float
    utility_spent_charge: float
    utility_spent_hold_sec: int

    @classmethod
    def load(cls, path: Path | None = None) -> SecondFeaturePolicy:
        source = path or resource_path("config/timeline_promotion_v1.json")
        raw = json.loads(Path(source).read_text(encoding="utf-8"))["second_features"]
        policy = cls(
            agent_min_score=float(raw["agent_min_score"]),
            agent_min_frames=int(raw["agent_min_frames"]),
            agent_min_share=float(raw["agent_min_share"]),
            alive_confidence=float(raw["alive_confidence"]),
            alive_increase_hold_sec=int(raw["alive_increase_hold_sec"]),
            utility_confidence=float(raw["utility_confidence"]),
            kill_confidence=float(raw["kill_confidence"]),
            feed_match_window_sec=float(raw["feed_match_window_sec"]),
            feed_repeat_sec=float(raw["feed_repeat_sec"]),
            feed_entry_sec=float(raw["feed_entry_sec"]),
            top_bar_min_coverage=float(raw["top_bar_min_coverage"]),
            death_drop_before_sec=int(raw["death_drop_before_sec"]),
            death_drop_after_sec=int(raw["death_drop_after_sec"]),
            death_feed_lookback_sec=int(raw["death_feed_lookback_sec"]),
            recovered_death_confidence=float(raw["recovered_death_confidence"]),
            spike_clear_score=float(raw["spike_clear_score"]),
            spike_carried_confidence=float(raw["spike_carried_confidence"]),
            spike_absent_confidence=float(raw["spike_absent_confidence"]),
            spike_absent_min_read_share=float(raw["spike_absent_min_read_share"]),
            spike_absent_max_gap_sec=int(raw["spike_absent_max_gap_sec"]),
            spike_absent_min_live_sec=int(raw["spike_absent_min_live_sec"]),
            revive_min_live_sec=int(raw["revive_min_live_sec"]),
            snapshot_min_interval_sec=int(raw["snapshot_min_interval_sec"]),
            score_min_reads=int(raw["score_min_reads"]),
            score_min_share=float(raw["score_min_share"]),
            enemy_eco_confidence=float(raw["enemy_eco_confidence"]),
            enemy_eco_history_confidence=float(raw["enemy_eco_history_confidence"]),
            enemy_eco_feed_confidence=float(raw["enemy_eco_feed_confidence"]),
            ammo_min_confidence=float(raw["ammo_min_confidence"]),
            shot_confidence=float(raw["shot_confidence"]),
            enemy_spotted_confidence=float(raw["enemy_spotted_confidence"]),
            shot_pause_sec=float(raw["shot_pause_sec"]),
            utility_used_confidence=float(raw["utility_used_confidence"]),
            ultimate_ready_charge=float(raw["ultimate_ready_charge"]),
            ultimate_ready_hold_sec=int(raw["ultimate_ready_hold_sec"]),
            utility_available_charge=float(raw["utility_available_charge"]),
            utility_spent_charge=float(raw["utility_spent_charge"]),
            utility_spent_hold_sec=int(raw["utility_spent_hold_sec"]),
        )
        for name in (
            "alive_confidence", "utility_confidence", "kill_confidence", "enemy_eco_confidence",
            "enemy_eco_history_confidence", "enemy_eco_feed_confidence",
            "shot_confidence", "enemy_spotted_confidence", "utility_used_confidence",
        ):
            if not 0.0 < getattr(policy, name) <= 1.0:
                raise PromotionError(f"second_features.{name} は (0, 1] で指定してください")
        return policy


@dataclass(slots=True)
class SecondFeatureReport:
    recorder_agent: str | None = None
    recorder_role: str = "unknown"
    agent_share: float = 0.0
    side_status: str = "unobserved"
    first_half_side: str | None = None
    counts: Counter[str] = field(default_factory=Counter)
    rejected: Counter[str] = field(default_factory=Counter)
    per_round: dict[int, dict[str, Any]] = field(default_factory=dict)
    checks: dict[str, dict[str, int]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "producer": PRODUCER,
            "independent_qualification": "not_met_development_only",
            "recorder_agent": self.recorder_agent,
            "recorder_role": self.recorder_role,
            "agent_share": round(self.agent_share, 3),
            "side_status": self.side_status,
            "first_half_side": self.first_half_side,
            "counts": dict(sorted(self.counts.items())),
            "rejected": dict(sorted(self.rejected.items())),
            "cross_reader_checks": self.checks,
            "rounds": [
                {"round_no": number, **values}
                for number, values in sorted(self.per_round.items())
            ],
        }


def load_records(
    path: Path, ammo_path: Path | None = None, feed_path: Path | None = None,
    labels_path: Path | None = None,
) -> list[SecondRecord]:
    """Read ``extract_second_features.py`` output (.jsonl or .jsonl.gz); ``ammo_path``
    (#169 ``--ammo-only`` rows) adds the reserve count and ``feed_path``
    (``--feed-only`` rows) replaces the kill feed and ``labels_path``
    (``--labels-only`` rows) the printed region name, by native sample identity."""
    if path.suffix == ".gz":
        import gzip
        import tempfile

        with gzip.open(path, "rt", encoding="utf-8") as stream:
            text = stream.read()
        with tempfile.TemporaryDirectory() as directory:
            plain = Path(directory) / "features.jsonl"
            plain.write_text(text, encoding="utf-8")
            return load_second_records(plain, ammo_path, feed_path, labels_path)
    return load_second_records(path, ammo_path, feed_path, labels_path)


def load_frame_refs(path: Path) -> dict[float, str]:
    """``sec`` -> ``frame:<acquired_frame_sha256>`` of each feature record."""
    import gzip

    refs: dict[float, str] = {}
    text_open = gzip.open if path.suffix == ".gz" else open
    with text_open(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            digest = (row.get("sample") or {}).get("acquired_frame_sha256")
            if digest:
                refs[float(row["sec"])] = f"frame:{digest}"
    return refs


def records_source_sha256(path: Path) -> str | None:
    import gzip

    text_open = gzip.open if path.suffix == ".gz" else open
    with text_open(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                sample = json.loads(line).get("sample") or {}
                value = sample.get("source_sha256")
                return str(value) if value else None
    return None


class SecondFeaturePromoter:
    """Add knowledge-reader facts to Rounds confirmed by ``TimelinePromoter``."""

    def __init__(
        self,
        policy: SecondFeaturePolicy | None = None,
        *,
        knowledge: GameKnowledge | None = None,
    ) -> None:
        self.policy = policy or SecondFeaturePolicy.load()
        self.knowledge = knowledge or load_game_knowledge()
        self._regions = printed_regions(self.knowledge)
        self.contract = EventSourceContract.load(
            resource_path("config/event_source_contract_v1.json")
        )

    # -- entry point ---------------------------------------------------------------

    def augment(
        self,
        bundle: Mapping[str, Any],
        result: PromotionResult,
        records: Sequence[SecondRecord],
        *,
        records_sha256: str | None,
        frame_refs: Mapping[float, str] | None = None,
        motion_frames: Sequence[MotionFrame] | None = None,
        enemy_frames: Sequence[EnemyFrame] | None = None,
        round_enemies: Sequence[EnemyFrame] | None = None,
        movement: Mapping[float, Sequence[MovementStep]] | None = None,
    ) -> SecondFeatureReport:
        report = SecondFeatureReport()
        self._refs: dict[int, str] = {}
        self._timeline_refs: dict[int, tuple[str, ...]] = {}
        source = (bundle.get("source") or {}).get("source_sha256")
        if not source or records_sha256 != source:
            raise PromotionError("特徴量と共通タイムラインの元動画（SHA-256）が一致しません")
        view = result.view(bundle)
        by_second: dict[int, Observation] = {}
        self._ammo_by_second: dict[int, tuple[int, int | None]] = {}
        self._spawn_by_second: dict[int, str] = {}
        used_frames: set[str] = set()
        for record in sorted(records, key=lambda r: r.observation.sec):
            # Timeline second s covers [s, s + 1); keyframes fall anywhere inside it.
            second = math.floor(record.observation.sec)
            if not 0 <= second < len(view):
                continue
            ref = (frame_refs or {}).get(float(record.observation.sec))
            if ref and ref in used_frames:
                # The same image already counted at an earlier time (static frame).
                report.counts["reused_frame_readings_dropped"] += 1
                continue
            if second in by_second:
                report.counts["second_duplicate_readings"] += 1
                continue
            by_second[second] = record.observation
            if (spawn := self._spawn_side(record)) is not None:
                self._spawn_by_second[second] = spawn
            if record.magazine is not None:
                self._ammo_by_second[second] = (int(record.magazine), record.reserve)
            if ref:
                used_frames.add(ref)
                self._refs[second] = ref
        report.counts["aligned_seconds"] = len(by_second)
        self._magazines = sorted(
            (float(r.observation.sec), int(r.magazine)) for r in records if r.magazine is not None
        )
        self._motion = sorted(motion_frames or (), key=lambda f: f.sec)
        self._enemies = sorted(enemy_frames or (), key=lambda f: f.sec)
        self._movement = movement or {}
        agent = self._recorder_agent(view, by_second, report)
        role = "unknown"
        if agent is not None:
            known = self.knowledge.agent(agent)
            role = known.role if known is not None else "unknown"
        report.recorder_agent, report.recorder_role = agent, role
        self._timeline_refs = {
            row.index: row.evidence_refs for row in view.seconds if row.evidence_refs
        }
        feed_new = feed_arrivals(
            [by_second[s] for s in sorted(by_second)], self.policy.feed_repeat_sec,
            self.policy.feed_entry_sec,
        )
        report.counts["feed_arrivals"] = len(feed_new)
        self._feed_refs = {
            index: self._refs[int(arrival.sec)]
            for index, arrival in enumerate(feed_new) if int(arrival.sec) in self._refs
        }
        sides = self._sides(view, by_second, result, agent, report)
        for item in result.rounds:
            if not item.confirmed:
                continue
            assert item.window is not None and item.start is not None and item.end is not None
            stats: dict[str, Any] = {}
            if agent is not None:
                item.round_meta["player_agent"] = agent
                item.round_meta["player_role"] = role
            side = sides.get(item.round_no)
            if side is not None:
                item.round_meta["side"] = side[0]
                stats["side"] = list(side)
                report.counts["rounds_with_side"] += 1
            self._snapshots(view, by_second, item, agent, report, stats)
            self._recover_deaths(view, by_second, feed_new, item, report, stats)
            self._eliminations(view, by_second, feed_new, item, report, stats)
            self._revives_and_downed(view, by_second, item, report, stats)
            self._date_deaths(item, report)
            self._shots(view, by_second, item, agent, report, stats)
            self._engagements(item, report)
            self._sightings(view, item, round_enemies or (), report)
            self._utility_uses(view, by_second, item, agent, report, stats)
            self._smoke_uses(view, by_second, item, agent, report)
            item.events.sort(key=_event_order)
            for event in item.events:
                if event["type"] in {
                    "kill", "state_snapshot", "shot", "engagement_start", "utility_used",
                    "ability_state",
                }:
                    self.contract.validate_event(
                        event, "derived_event_builder" if event["type"] == "state_snapshot"
                        else "hud_analyzer"
                    )
                elif event["type"] == "enemy_spotted":
                    self.contract.validate_event(event, "visual_analyzer")
            report.per_round[item.round_no] = stats
        self._enemy_economy(by_second, result, report)
        report.checks = self._checks(by_second, result, agent, sides, report)
        return report

    # -- cross-reader consistency ---------------------------------------------------------

    def _checks(
        self, by_second: Mapping[int, Observation],
        result: PromotionResult,
        agent: str | None, sides: Mapping[int, tuple[str, str]],
        report: SecondFeatureReport,
    ) -> dict[str, dict[str, int]]:
        """Consistency between different readers of the same recording (not labels).

        * ``top_bar_vs_kill_feed``: per Round, every top-bar elimination got its own
          kill-feed entry and no feed entry was left over (``counts`` has the totals
          of assigned, missing and phantom entries).
        * ``recorder_death_vs_kill_feed``: the feed entry assigned to the recorder's
          death drop carries the own-player highlight on the victim side.
        * ``first_death_vs_kill_feed``: a recorder death derived as first (not first)
          must (must not) be the earliest assigned feed entry of the Round.
        * ``recorder_death_recall``: a Round whose top bar shows the recorder's team
          at 0 must have a promoted recorder death (``missed`` otherwise).
        * ``side_defense``: a Round given ``defense`` must show no spike header in the
          recorder's own view at all.
        * ``shot_vs_feature_ammo``: the keyframe magazine readings of the features
          also drop over a promoted shot's reading interval.
        * ``recorder_kill_has_shot``: a kill the feed gives to the recorder has a
          promoted shot in its drop interval (from 3 s before).
        """
        counts: dict[str, Counter[str]] = {
            k: Counter() for k in (
                "top_bar_vs_kill_feed", "recorder_death_vs_kill_feed",
                "first_death_vs_kill_feed", "recorder_death_recall", "side_defense",
                "shot_vs_feature_ammo", "recorder_kill_has_shot",
            )
        }
        for item in result.rounds:
            if not item.confirmed:
                continue
            assert item.window is not None and item.start is not None and item.end is not None
            stats = report.per_round.get(item.round_no, {})
            if "top_bar_eliminations" in stats:
                counts["top_bar_vs_kill_feed"][
                    "agree" if stats["top_bar_eliminations"] == stats["feed_assigned"]
                    and stats["feed_phantom"] == 0 else "disagree"
                ] += 1
            deaths = [e for e in item.events if e["type"] == "player_death"]
            kills = [e for e in item.events if e["type"] == "kill"]
            shots = [e for e in item.events if e["type"] == "shot"]
            for shot in shots:
                counts["shot_vs_feature_ammo"][shot["attributes"]["feature_ammo_check"]] += 1
            for kill in kills:
                if kill["actor"] != "player":
                    continue
                low, high = kill["attributes"]["drop_bracket_sec"]
                counts["recorder_kill_has_shot"][
                    "found" if any(low - 3 <= s["time_sec"] <= high for s in shots) else "missed"
                ] += 1
            feed_orders = [
                (float(e["attributes"]["feed_sec"]), int(e["attributes"].get("feed_row", 0)))
                for e in kills if "feed_sec" in e["attributes"]
            ]
            for death in deaths:
                attribution = death["attributes"].get("kill_feed_attribution")
                proof = death["attributes"]["evidence_provenance"]
                if attribution == "recorder_victim":
                    counts["recorder_death_vs_kill_feed"]["agree"] += 1
                elif attribution == "conflict":
                    counts["recorder_death_vs_kill_feed"]["disagree"] += 1
                elif attribution is not None:
                    counts["recorder_death_vs_kill_feed"]["undetermined"] += 1
                if proof.get("elimination_coverage") != "top_bar_alive_counts":
                    continue
                first = _first_elimination(death, kills)
                if "feed_sec" not in proof:
                    counts["first_death_vs_kill_feed"]["undetermined"] += 1
                    continue
                mine = (float(proof["feed_sec"]), int(proof.get("feed_row", 0)))
                feed_first = all(mine < order for order in feed_orders)
                counts["first_death_vs_kill_feed"][
                    "agree" if feed_first == first else "disagree"
                ] += 1
            wiped = any(
                (pair := _bar_pair(by_second.get(s))) is not None and pair[0] == 0
                and _bar_pair(by_second.get(s + 1)) == pair
                for s in range(item.start.time_sec, item.end.time_sec + 1)
            )
            if wiped:
                counts["recorder_death_recall"]["found" if deaths else "missed"] += 1
            side = sides.get(item.round_no)
            if side is not None and side[0] == "defense":
                seen = any(
                    (obs := by_second.get(s)) is not None and obs.spike_carried
                    and self._own_hud(obs, agent)
                    for s in range(item.window[0], item.end.time_sec)
                )
                counts["side_defense"]["disagree" if seen else "agree"] += 1
        return {k: dict(sorted(v.items())) for k, v in counts.items()}

    # -- ownership -------------------------------------------------------------------

    @staticmethod
    def _own_live(row: SecondView | None) -> bool:
        return row is not None and (row.camera_value, row.camera_status) == (
            "SELF", _OBSERVED
        ) and (row.life_value, row.life_status) == ("ALIVE", _OBSERVED)

    @staticmethod
    def _own_or_remote(row: SecondView | None) -> bool:
        """The recorder alive, in their own view or steering something of their own."""
        return (
            row is not None
            and (row.life_value, row.life_status) == ("ALIVE", _OBSERVED)
            and row.camera_value in {"SELF", "REMOTE"} and row.camera_status == _OBSERVED
        )

    @staticmethod
    def _left_own_view(row: SecondView | None) -> bool:
        """Observed to be another camera or not alive (not merely unobserved)."""
        return row is not None and (
            (row.camera_status == _OBSERVED and row.camera_value != "SELF")
            or (row.life_status == _OBSERVED and row.life_value != "ALIVE")
        )

    def _recorder_agent(
        self, view: TimelineView, by_second: Mapping[int, Observation],
        report: SecondFeatureReport,
    ) -> str | None:
        votes: Counter[str] = Counter()
        for second, obs in by_second.items():
            if not self._own_live(view.row(second)):
                continue
            if obs.hud_present and obs.viewed_agent and (
                obs.viewed_score >= self.policy.agent_min_score
            ):
                votes[obs.viewed_agent] += 1
        total = sum(votes.values())
        if total < self.policy.agent_min_frames:
            report.rejected["recorder_agent_too_few_frames"] += 1
            return None
        agent, count = votes.most_common(1)[0]
        report.agent_share = count / total
        if report.agent_share < self.policy.agent_min_share:
            report.rejected["recorder_agent_not_dominant"] += 1
            return None
        return agent

    def _own_hud(self, obs: Observation | None, agent: str | None) -> bool:
        return (
            obs is not None and agent is not None and obs.hud_present
            and obs.viewed_agent == agent and obs.viewed_score >= self.policy.agent_min_score
        )

    # -- side --------------------------------------------------------------------------

    def _sides(
        self, view: TimelineView, by_second: Mapping[int, Observation],
        result: PromotionResult, agent: str | None, report: SecondFeatureReport,
    ) -> dict[int, tuple[str, str]]:
        """The recorder's side in each Round, from two things only their own live view
        shows: the spike header (only attackers carry the spike) and the spawn's name
        above the minimap before the combat phase (a team buys in its own spawn). The
        half structure (#155 side.py) extends them to the other regulation Rounds."""
        sightings: dict[int, list[float]] = {}
        for item in result.rounds:
            if not item.confirmed:
                continue
            assert item.start is not None and item.end is not None and item.window is not None
            for second in range(item.window[0], item.end.time_sec):
                obs = by_second.get(second)
                if (
                    obs is not None and obs.spike_carried
                    and self._own_live(view.row(second)) and self._own_hud(obs, agent)
                ):
                    sightings.setdefault(item.round_no - 1, []).append(obs.spike_score or 0.0)
        observations = [
            SideObservation(ordinal, ATTACK, "spike_carried")
            for ordinal, scores in sightings.items()
            if len(scores) >= 2 or max(scores) >= self.policy.spike_clear_score
        ]
        observations += self._spawn_observations(view, by_second, result, agent, report)
        rules_per_half = int(self.knowledge.rule("regulation_rounds_per_half"))
        inference = infer_sides(observations, rounds_per_half=rules_per_half)
        report.side_status = inference.status
        report.first_half_side = inference.first_half_side
        report.counts["side_observations"] = len(observations)
        if inference.status == "conflict":
            report.rejected["side_conflict"] += 1
            return {}
        out: dict[int, tuple[str, str]] = {}
        for item in result.rounds:
            side = inference.side(item.round_no - 1)
            if side is not None:
                out[item.round_no] = side
        return out

    def _spawn_side(self, record: SecondRecord) -> str | None:
        """The side whose spawn the region name above the minimap states, or None."""
        if not record.location:
            return None
        sides = {
            _SPAWN_SIDES.get(self._regions.get(text, {}).get(name, ("", "")))
            for name, text in record.location.items()
        }
        return sides.pop() if len(sides) == 1 else None

    def _spawn_observations(
        self, view: TimelineView, by_second: Mapping[int, Observation],
        result: PromotionResult, agent: str | None, report: SecondFeatureReport,
    ) -> list[SideObservation]:
        """Rounds whose purchase phase names one spawn, at least twice. Defenders may
        already have left theirs, and in the combat phase either team can walk into the
        other's, so nothing else is concluded from the place."""
        found = []
        for item in result.rounds:
            if not item.confirmed:
                continue
            assert item.start is not None and item.window is not None
            low = max(item.window[0], item.start.time_sec - SPAWN_NAME_LOOKBACK_SEC)
            seen = [
                self._spawn_by_second[second] for second in range(low, item.start.time_sec)
                if second in self._spawn_by_second and self._own_live(view.row(second))
                and self._own_hud(by_second.get(second), agent)
            ]
            if len(seen) >= MIN_SPAWN_NAME_READINGS and len(set(seen)) == 1:
                found.append(SideObservation(item.round_no - 1, seen[0], "spawn_name"))
            elif len(set(seen)) > 1:
                report.rejected["side_spawn_names_disagree"] += 1
        report.counts["rounds_with_spawn_name"] = len(found)
        return found

    # -- alive counts and utility ----------------------------------------------------------

    def _spike_never_carried(
        self, view: TimelineView, by_second: Mapping[int, Observation],
        item: RoundPromotion, report: SecondFeatureReport,
    ) -> int | None:
        """The first read second of an attack Round's action phase in which the
        recorder never carried the spike, or None when that is not shown. Only the
        carrier sees the spike header and a carrier keeps it for many seconds, so it is
        shown when the recorder's whole life in the action phase is read: each second
        is either known to be outside the recorder's own live view (dead or spectating,
        observed or inferred on the shared timeline) or shows a player HUD read without
        the header, apart from short unread gaps. A HUD without the header is enough
        even when whose view it is stays unknown: in the recorder's own view it means no
        spike, and any other player view means the recorder is dead or spectating. A
        header seen in any view rejects the Round. The buy phase is left out: panels
        such as the combat report often cover the header there, so a spike dropped to a
        teammate before the round start is not seen, and the claim is only about the
        action phase."""
        assert item.window is not None and item.start is not None
        read: list[int] = []
        unread, gap, longest = 0, 0, 0
        for second in range(max(item.window[0], item.start.time_sec), item.window[1]):
            row = view.row(second)
            obs = by_second.get(second)
            outside = row is not None and (
                (row.life_status in _KNOWN and row.life_value != "ALIVE")
                or (row.camera_status in _KNOWN and row.camera_value == "SPECTATOR")
            )
            if outside:
                gap = 0
                continue
            if obs is not None and obs.hud_present and obs.spike_score is not None:
                if obs.spike_carried:
                    report.rejected["spike_absent_header_seen"] += 1
                    return None
                read.append(second)
                gap = 0
                continue
            unread += 1
            gap += 1
            longest = max(longest, gap)
        if len(read) < self.policy.spike_absent_min_live_sec:
            report.rejected["spike_absent_short_life"] += 1
            return None
        if (
            len(read) < self.policy.spike_absent_min_read_share * (len(read) + unread)
            or longest > self.policy.spike_absent_max_gap_sec
        ):
            report.rejected["spike_absent_hud_unread"] += 1
            return None
        report.counts["spike_never_carried_rounds"] += 1
        return read[0]

    def _snapshots(
        self, view: TimelineView, by_second: Mapping[int, Observation],
        item: RoundPromotion, agent: str | None, report: SecondFeatureReport,
        stats: dict[str, Any],
    ) -> None:
        assert item.window is not None
        accepted_alive: tuple[int, int] | None = None
        alive_by_second: dict[int, tuple[int, int]] = {}
        utility_by_second: dict[int, int] = {}
        for second in range(item.window[0], item.window[1]):
            obs = by_second.get(second)
            if obs is None or not self._own_live(view.row(second)):
                continue
            pair = _alive_pair(obs)
            if pair is not None:
                stable = any(_alive_pair(by_second.get(second + d)) == pair for d in (-1, 1))
                if not stable:
                    report.rejected["alive_unstable"] += 1
                elif accepted_alive is not None and (
                    pair[0] > accepted_alive[0] or pair[1] > accepted_alive[1]
                ) and not all(
                    _alive_pair(by_second.get(second + d)) == pair
                    for d in range(self.policy.alive_increase_hold_sec)
                ):
                    report.rejected["alive_increase_unconfirmed"] += 1
                else:
                    alive_by_second[second] = pair
                    accepted_alive = pair
            elif obs.ally_alive is not None or obs.enemy_alive is not None:
                report.rejected["alive_out_of_range"] += 1
            if self._own_hud(obs, agent):
                count = _utility_count(obs)
                stable = any(
                    self._own_hud(by_second.get(second + d), agent)
                    and _utility_count(by_second[second + d]) == count
                    for d in (-1, 1) if (second + d) in by_second
                )
                if stable:
                    utility_by_second[second] = count
                else:
                    report.rejected["utility_unstable"] += 1
            elif obs.hud_present and agent is not None:
                report.rejected["utility_hud_not_recorder"] += 1
        # The spike header in the recorder's own HUD: only the carrier sees it. A
        # sighting counts when it is clear or repeated in a neighbouring second; its
        # absence proves nothing (the header can be missed), so only "carried" is set.
        spike_by_second: dict[int, bool] = {}
        for second in range(item.window[0], item.window[1]):
            obs = by_second.get(second)
            if (
                obs is None or not obs.spike_carried
                or not self._own_live(view.row(second)) or not self._own_hud(obs, agent)
            ):
                continue
            clear = (obs.spike_score or 0.0) >= self.policy.spike_clear_score
            repeated = any(
                (near := by_second.get(second + d)) is not None and near.spike_carried
                and self._own_live(view.row(second + d)) and self._own_hud(near, agent)
                for d in (-1, 1)
            )
            if clear or repeated:
                spike_by_second[second] = True
            else:
                report.rejected["spike_carried_unconfirmed"] += 1
        absent_at = (
            None if spike_by_second or item.round_meta.get("side") != ATTACK
            else self._spike_never_carried(view, by_second, item, report)
        )
        if absent_at is not None:
            spike_by_second[absent_at] = False
        existing = {int(s["time_sec"]): s for s in item.snapshots}
        added = 0
        last: tuple[Any, Any, Any] | None = None
        last_at = -10**9
        seconds = set(alive_by_second) | set(utility_by_second) | set(spike_by_second)
        for second in sorted(seconds):
            snapshot = existing.get(second)
            state = (alive_by_second.get(second), utility_by_second.get(second),
                     spike_by_second.get(second))
            if snapshot is None and state == last and (
                second - last_at < self.policy.snapshot_min_interval_sec
            ):
                continue  # unchanged and recent: no new snapshot second
            last, last_at = state, second
            if snapshot is None:
                snapshot = _empty_snapshot(second)
                existing[second] = snapshot
                item.snapshots.append(snapshot)
                added += 1
            confidence = snapshot.setdefault("source_confidence", {})
            if second in alive_by_second:
                snapshot["ally_alive"], snapshot["enemy_alive"] = alive_by_second[second]
                confidence["ally_alive"] = confidence["enemy_alive"] = (
                    self.policy.alive_confidence
                )
            if second in utility_by_second:
                snapshot["utility_available_count"] = utility_by_second[second]
                confidence["utility_available_count"] = self.policy.utility_confidence
            if second in spike_by_second and snapshot.get("spike_state") in (None, "unknown"):
                if spike_by_second[second]:
                    snapshot["spike_state"] = "carried_by_player"
                    confidence["spike_state"] = self.policy.spike_carried_confidence
                else:
                    snapshot["spike_state"] = "not_carried"
                    confidence["spike_state"] = self.policy.spike_absent_confidence
        item.snapshots.sort(key=lambda s: float(s["time_sec"]))
        for event in item.events:
            second = int(event["time_sec"])
            if event["type"] == "state_snapshot" and (
                second in alive_by_second or second in utility_by_second
                or second in spike_by_second
            ) and second in self._refs:
                refs = event["attributes"]["evidence_provenance"]["evidence_refs"]
                if self._refs[second] not in refs:
                    refs.append(self._refs[second])
        self._snapshot_events(item, added)
        carried = sum(1 for value in spike_by_second.values() if value)
        stats.update({"alive_seconds": len(alive_by_second),
                      "utility_seconds": len(utility_by_second),
                      "spike_carried_seconds": carried})
        report.counts["alive_seconds"] += len(alive_by_second)
        report.counts["utility_seconds"] += len(utility_by_second)
        report.counts["spike_carried_seconds"] += carried

    def _snapshot_events(self, item: RoundPromotion, added: int) -> None:
        """One state_snapshot Event per snapshot second (existing ones are kept)."""
        if not added:
            return
        refs = {
            second: (ref, *self._timeline_refs.get(second, ()))
            for second, ref in self._refs.items()
        }
        have = {int(e["time_sec"]) for e in item.events if e["type"] == "state_snapshot"}
        for snapshot in item.snapshots:
            second = int(snapshot["time_sec"])
            if second in have:
                continue
            confidences = snapshot.get("source_confidence") or {"_": 0.0}
            item.events.append(
                TimelinePromoter._event(
                    "state_snapshot", item.round_no, second, actor="system",
                    confidence=min(confidences.values()),
                    attributes={
                        "fields": sorted(k for k in confidences),
                        "producer": PRODUCER,
                        "promotion_rule": "knowledge_reader_values_in_observed_self_alive_second",
                    },
                    evidence_refs=refs.get(second, ()),
                )
            )
            have.add(second)

    # -- kill feed -----------------------------------------------------------------------

    def _recover_deaths(
        self, view: TimelineView, by_second: Mapping[int, Observation],
        feed_new: Sequence[FeedArrival], item: RoundPromotion,
        report: SecondFeatureReport, stats: dict[str, Any],
    ) -> None:
        """A recorder death the spectator rule could not promote, from the timeline's
        own view ending plus one top-bar ally drop.

        When the recorder is the last ally alive the Round ends at once (no spectator
        view), and after some deaths the spectator view appears only seconds later.
        Promoted only if: the timeline never observes the own live view again in the
        Round after its last observed own live second L; exactly one ally drop of the
        top bar falls in [L - 1, L + death_drop_after_sec + 1]; and the drop is backed
        by an observed spectator view after L, by the ally count reaching 0 or by a
        kill-feed entry that marks the recorder as the victim. Of several drops, one
        before L is a teammate's: the recorder still lived at L; of those left, the one
        closest to such an entry is taken. The Round must have no promoted death yet.
        """
        assert item.start is not None and item.end is not None and item.window is not None
        if any(e["type"] == "player_death" for e in item.events):
            return
        live = [
            row.index for row in view.seconds[item.start.time_sec:item.end.time_sec]
            if self._own_live(row)
        ]
        if not live:
            return
        last = live[-1]
        window = range(last - 1, last + self.policy.death_drop_after_sec + 2)
        drops: list[tuple[int, int]] = []  # (second the lower count is read, new count)
        previous: tuple[int, int] | None = None
        for second in range(max(item.start.time_sec, last - 6), item.end.time_sec + 1):
            pair = _bar_pair(by_second.get(second))
            if pair is None or _bar_pair(by_second.get(second + 1)) != pair:
                continue
            if previous is not None and pair[0] < previous[0] and second in window:
                drops.append((second, pair[0]))
            previous = pair
        if not drops:
            return
        if len(drops) > 1:
            # A drop at L stays: the own HUD can still be up in the read that shows it.
            drops = [drop for drop in drops if drop[0] >= last]
        marked = self._marked_drops(drops, feed_new)
        if len(drops) > 1 and marked:
            drops = marked
        if len(drops) != 1:
            report.rejected["recovered_death_ambiguous_ally_drops"] += 1
            return
        second, remaining = drops[0]
        spectated = any(
            (row.camera_value, row.camera_status) == ("SPECTATOR", _OBSERVED)
            for row in view.seconds[last + 1:item.end.time_sec + 1]
        )
        if not spectated and remaining != 0 and not marked:
            report.rejected["recovered_death_not_backed"] += 1
            return
        last_row = view.row(last)
        refs = tuple(dict.fromkeys(
            [*(last_row.evidence_refs if last_row is not None else ()),
             *((self._refs[second],) if second in self._refs else ())]
        ))
        event = TimelinePromoter._event(
            "player_death", item.round_no, second, actor="player",
            confidence=self.policy.recovered_death_confidence,
            attributes={
                "last_self_alive_sec": last,
                "promotion_rule": (
                    "own_view_end_with_single_top_bar_ally_drop"
                    + ("_and_spectator" if spectated else
                       "_team_eliminated" if remaining == 0 else "_and_kill_feed")
                ),
                "producer": PRODUCER,
                "evidence_provenance": {"elimination_coverage": "self_death_only"},
            },
            evidence_refs=refs,
        )
        item.events.append(event)
        self.contract.validate_event(event, "hud_analyzer")
        report.counts["recovered_deaths"] += 1
        stats["recovered_death"] = second

    def _marked_drops(
        self, drops: list[tuple[int, int]], feed_new: Sequence[FeedArrival]
    ) -> list[tuple[int, int]]:
        """The drops closest to a feed entry that marks the recorder as the victim."""
        window = self.policy.feed_match_window_sec
        away = {
            drop: min(near) for drop in drops
            if (near := [
                abs(int(arrival.sec) - drop[0]) for arrival in feed_new
                if arrival.recorder_victim and abs(arrival.sec - drop[0]) <= window
            ])
        }
        return [drop for drop, distance in away.items() if distance == min(away.values())]

    def _eliminations(
        self, view: TimelineView, by_second: Mapping[int, Observation],
        feed_new: Sequence[FeedArrival], item: RoundPromotion,
        report: SecondFeatureReport, stats: dict[str, Any],
    ) -> None:
        """Elimination order from the top-bar alive counts (#153 top_bar reader).

        The top bar is visible in the own view and while spectating, so every
        elimination of the Round shows up as a drop of one team's count. Each drop
        becomes a ``kill`` Event at the first second the lower count is read; the
        recorder's own death (the timeline's ``player_death``) takes the ally drop it
        matches. The kill feed is used only to name the recorder as the killer.
        """
        assert item.start is not None and item.end is not None
        combat = list(range(item.start.time_sec, item.end.time_sec + 1))
        stable: dict[int, tuple[int, int]] = {}
        for second in combat:
            pair = _bar_pair(by_second.get(second))
            if pair is not None and any(
                _bar_pair(by_second.get(second + d)) == pair for d in (-1, 1)
            ):
                stable[second] = pair
        coverage = len(stable) / max(1, len(combat))
        stats["top_bar_coverage"] = round(coverage, 3)
        if coverage < self.policy.top_bar_min_coverage:
            report.rejected["top_bar_coverage_too_low"] += 1
            return
        seconds = sorted(stable)
        opening = [s for s in seconds if s - item.start.time_sec <= 10]
        if not opening or stable[opening[0]] != (5, 5):
            report.rejected["top_bar_not_full_at_start"] += 1
            return
        # Drops: (lower bracket second, upper second, team, count).
        drops: list[tuple[int, int, str, int]] = []
        previous, previous_at = (5, 5), opening[0]
        for second in seconds:
            pair = stable[second]
            if pair == previous:
                previous_at = second
                continue
            if pair[0] > previous[0] or pair[1] > previous[1]:
                held = all(
                    stable.get(second + d) == pair
                    for d in range(self.policy.alive_increase_hold_sec)
                )
                if not held:
                    report.rejected["top_bar_increase_unconfirmed"] += 1
                    continue
                report.counts["top_bar_revives"] += 1
            for team, slot in (("ally", 0), ("enemy", 1)):
                if pair[slot] < previous[slot]:
                    drops.append((previous_at, second, team, previous[slot] - pair[slot]))
            previous, previous_at = pair, second
        units = [
            (index, number) for index, drop in enumerate(drops) for number in range(drop[3])
        ]
        assigned, highlighted = self._assign_feed(feed_new, drops, units, item, report, stats)

        def unit_order(unit: tuple[int, int]) -> tuple[float, int] | None:
            arrival = assigned.get(unit)
            return None if arrival is None else (feed_new[arrival].sec, feed_new[arrival].row)

        def ordered(a: tuple[int, int], b: tuple[int, int]) -> bool:
            # Two assigned entries are ordered when first read in different reads, or
            # in one read with different killer teams (the upper entry came first).
            # Two new entries of one killer team in one read are interchangeable, so
            # which drop each belongs to, and their order, is not known - unless one
            # is marked as the recorder's death, which tells them apart.
            first, second = assigned.get(a), assigned.get(b)
            if first is None or second is None:
                return False
            x, y = feed_new[first], feed_new[second]
            told_apart = x.killer_team != y.killer_team or any(
                unit in highlighted and feed_new[highlighted[unit]].recorder_victim
                for unit in (a, b)
            )
            return x.sec != y.sec or (told_apart and x.row != y.row)

        # Kills only the feed shows: the enemy was revived before the lower count was read.
        frame_only = [
            i for i in range(len(feed_new))
            if i not in highlighted.values()
            and item.start.time_sec <= (own := feed_new[i]).sec <= item.end.time_sec
            and own.kind == "highlight" and own.recorder_killer
            and own.framed_steadily and not own.framed_before
            and self._recorder_live(view, int(own.sec), int(own.sec))
        ]

        def beside_frame_only(low: int, high: int, arrival: int | None) -> bool:
            """A kill without a drop lies within the bracket, and the feed does not
            say which came first."""
            for i in frame_only:
                own, second = feed_new[i], int(feed_new[i].sec)
                if not (low < second and second - _FRAME_ONLY_KILL_SEC < high):
                    continue
                if arrival is None or (
                    (feed_new[arrival].sec, feed_new[arrival].row) == (own.sec, own.row)
                ):
                    return True
            return False

        def resolved(unit: tuple[int, int], others: Sequence[tuple[int, int]]) -> bool:
            return all(ordered(unit, other) for other in others)

        def overlapping(index: int) -> list[tuple[int, int]]:
            low, high = drops[index][0], drops[index][1]
            return [
                unit for unit in units
                if unit[0] != index and drops[unit[0]][0] < high and low < drops[unit[0]][1]
            ]

        deaths = [e for e in item.events if e["type"] == "player_death"]
        claimed: dict[tuple[int, int], dict[str, Any]] = {}
        complete = True
        for death in deaths:
            when = int(death["time_sec"])
            free = [unit for unit in units if unit not in claimed and drops[unit[0]][2] == "ally"]
            near = [
                unit for unit in free
                if when - self.policy.death_drop_before_sec <= drops[unit[0]][1]
                and drops[unit[0]][0] <= when + self.policy.death_drop_after_sec
            ]
            # The spectator view starts after the death camera, a few seconds after
            # the elimination: a drop the feed names as the recorder's may lie up to
            # death_feed_lookback_sec earlier, if the timeline never observes the
            # recorder's own live view after it.
            named = [
                unit for unit in free
                if unit in highlighted and feed_new[highlighted[unit]].recorder_victim
                and when - self.policy.death_feed_lookback_sec <= drops[unit[0]][1]
                and drops[unit[0]][0] <= when + self.policy.death_drop_after_sec
                and not any(
                    self._own_live(view.row(s))
                    for s in range(drops[unit[0]][1] + 1, when)
                )
            ]
            named_anywhere = [
                unit for unit in free
                if unit in highlighted and feed_new[highlighted[unit]].recorder_victim
            ]
            death["attributes"]["kill_feed_attribution"] = (
                "recorder_victim" if named else "none_assigned"
            )
            if len(named) == 1:
                unit = named[0]
            elif named:
                report.rejected["death_feed_ambiguous"] += 1
                complete = False
                continue
            elif named_anywhere:
                # The feed names the recorder as victim at another drop than the one
                # the timeline death is near: the attribution conflicts.
                death["attributes"]["kill_feed_attribution"] = "conflict"
                report.rejected["death_feed_attribution_conflict"] += 1
                complete = False
                continue
            elif len({u[0] for u in near}) == 1 and drops[near[0][0]][3] == 1:
                unit = near[0]
            else:
                report.rejected[
                    "death_top_bar_unmatched" if not near else "death_top_bar_ambiguous"
                ] += 1
                complete = False
                continue
            index = unit[0]
            low, high, _, count = drops[index]
            same_drop = [u for u in units if u[0] == index and u != unit]
            others = overlapping(index) + same_drop
            earlier = [d for d in drops[:index] if d[1] <= low]
            if others and not resolved(unit, others):
                report.rejected["death_top_bar_order_ambiguous"] += 1
                complete = False
                continue
            if count > 1 and not earlier and not resolved(unit, same_drop):
                report.rejected["death_top_bar_order_ambiguous"] += 1
                complete = False
                continue
            claimed[unit] = death
            provenance = death["attributes"]["evidence_provenance"]
            provenance["elimination_coverage"] = "top_bar_alive_counts"
            provenance["elimination_sec"] = high
            if (order := unit_order(unit)) is not None:
                provenance["feed_sec"], provenance["feed_row"] = order
            refs = provenance["evidence_refs"]
            for ref in (self._refs.get(high), self._feed_refs.get(assigned.get(unit, -1))):
                if ref and ref not in refs:
                    refs.append(ref)
            death["attributes"]["top_bar_coverage"] = stats["top_bar_coverage"]
            report.counts["deaths_with_elimination_order"] += 1
        coverage_kind = "top_bar_alive_counts" if complete else "top_bar_partial"
        if not complete:
            # A recorder death without its drop: the Round's elimination list is not
            # known to be complete, so no first-elimination fact may be derived.
            report.rejected["round_elimination_order_incomplete"] += 1
        for unit in units:
            if unit in claimed:
                continue
            index, number = unit
            low, high, team, count = drops[index]
            others = overlapping(index)
            ambiguous = bool(others) and not resolved(unit, others)
            arrival = assigned.get(unit)
            ambiguous = ambiguous or beside_frame_only(low, high, arrival)
            entry = None if arrival is None else feed_new[arrival]
            mark = highlighted.get(unit)
            actor, attribution = "enemy" if team == "ally" else "unknown", ""
            if (
                team == "enemy" and mark is not None and feed_new[mark].recorder_killer
                and self._recorder_live(view, low, high)
            ):
                actor = "player"
            elif (
                team == "enemy" and mark is None and entry is not None and entry.unframed
                and not any(
                    a.kind == "highlight" and a.recorder_killer
                    and i not in highlighted.values()
                    and low - self.policy.feed_match_window_sec <= a.sec
                    <= high + self.policy.feed_match_window_sec
                    for i, a in enumerate(feed_new)
                )
            ):
                # The feed names a teammate: an ally killer end read twice without the
                # local player's frame, and no framed killer entry near the drop that
                # belongs to no elimination yet.
                actor, attribution = "ally", "teammate_unframed"
            elif (
                team == "enemy" and mark is None
                and self._spectating_since_death(view, deaths, low, high)
                and not self._own_doing(by_second, low, high)
            ):
                actor, attribution = "ally", "recorder_dead"
            attributes: dict[str, Any] = {
                "victim_team": team,
                "drop_bracket_sec": [low, high],
                "order_ambiguous": ambiguous,
                "producer": PRODUCER,
                "promotion_rule": "top_bar_alive_count_drop_in_confirmed_combat",
                "evidence_provenance": {"elimination_coverage": coverage_kind},
            }
            if entry is not None:
                attributes["feed_sec"] = entry.sec
                attributes["feed_row"] = entry.row
                attributes["kill_feed_killer_team"] = entry.killer_team
            if actor == "ally":
                attributes["kill_feed_attribution"] = attribution
                report.counts["kills_by_teammate"] += 1
            feed_ref = None if arrival is None else self._feed_refs.get(arrival)
            refs = tuple(dict.fromkeys(
                ref for ref in (self._refs.get(high), feed_ref) if ref
            ))
            event = TimelinePromoter._event(
                "kill", item.round_no, high, actor=actor,
                confidence=self.policy.kill_confidence,
                attributes=attributes,
                evidence_refs=refs,
            )
            event["event_id"] = f"{event['event_id']}-{team}-{index}-{number}"
            item.events.append(event)
            report.counts["kill_events"] += 1
            if actor == "player":
                report.counts["kills_by_recorder"] += 1
        for i in frame_only:
            own, second = feed_new[i], int(feed_new[i].sec)
            bracket = [second - _FRAME_ONLY_KILL_SEC, second]
            event = TimelinePromoter._event(
                "kill", item.round_no, second, actor="player",
                confidence=self.policy.kill_confidence,
                attributes={
                    "victim_team": "enemy",
                    "drop_bracket_sec": bracket,
                    "order_ambiguous": any(
                        drops[unit[0]][0] < second and bracket[0] < drops[unit[0]][1]
                        and beside_frame_only(
                            drops[unit[0]][0], drops[unit[0]][1], assigned.get(unit))
                        for unit in units
                    ),
                    "feed_sec": own.sec,
                    "feed_row": own.row,
                    "kill_feed_killer_team": "ally",
                    "producer": PRODUCER,
                    "promotion_rule": "own_kill_feed_entry_without_top_bar_drop",
                    "evidence_provenance": {"elimination_coverage": coverage_kind},
                },
                evidence_refs=tuple(r for r in (self._feed_refs.get(i),) if r),
            )
            event["event_id"] = f"{event['event_id']}-enemy-feed-{own.row}"
            item.events.append(event)
            for name in ("kill_events", "kills_by_recorder", "kills_without_top_bar_drop"):
                report.counts[name] += 1
        stats["enemy_weapon_px"] = [
            px for arrival in assigned.values()
            if feed_new[arrival].killer_team == "enemy"
            and (px := feed_new[arrival].weapon_px) is not None
        ]
        stats["kill_events"] = sum(1 for e in item.events if e["type"] == "kill")
        stats["top_bar_drops"] = len(drops)
        stats["top_bar_eliminations"] = len(units)
        stats["ally_eliminations"] = sum(1 for unit in units if drops[unit[0]][2] == "ally")
        stats["elimination_order_complete"] = complete

    def _assign_feed(
        self, feed_new: Sequence[FeedArrival], drops: Sequence[tuple[int, int, str, int]],
        units: Sequence[tuple[int, int]], item: RoundPromotion,
        report: SecondFeatureReport, stats: dict[str, Any],
    ) -> tuple[dict[tuple[int, int], int], dict[tuple[int, int], int]]:
        """Assign each new kill-feed entry to at most one top-bar elimination.

        Highlight arrivals (the recorder as victim or as killer) go first, the pair
        closest in time first: a highlight says whose elimination it is, so with two
        drops within the feed delay it must not go to the earlier one because that
        comes first. A killer highlight that fits no drop within the feed delay goes to
        the nearest enemy drop up to ``_LATE_FRAME_SEC`` before it that has no named
        killer. A highlighted elimination takes the very entry that carries the highlight,
        so the order of the recorder's elimination is that entry's and not a
        teammate's. The others are taken in time order and each takes the earliest
        unused entry whose victim team is the dropping team, within the feed delay of
        the drop interval. Entries left over are phantom reads and name nobody.
        Returns (elimination entry, highlight entry) per elimination.
        """
        assert item.start is not None and item.end is not None
        window = self.policy.feed_match_window_sec
        in_round = [
            i for i, arrival in enumerate(feed_new)
            if item.start.time_sec <= arrival.sec <= item.end.time_sec + window
        ]
        ordered = sorted(units, key=lambda u: (drops[u[0]][1], drops[u[0]][0], u))
        used: set[int] = set()

        def assign(
            kind: str, out: dict[tuple[int, int], int]
        ) -> dict[tuple[int, int], int]:
            for unit in ordered:
                if unit in out:
                    continue
                low, high, team, _ = drops[unit[0]]
                for i in in_round:
                    arrival = feed_new[i]
                    if (
                        i not in used and arrival.kind == kind
                        and arrival.victim_team == team
                        and low - window <= arrival.sec <= high + window
                    ):
                        out[unit] = i
                        used.add(i)
                        break
            return out

        def assign_nearest(kind: str) -> dict[tuple[int, int], int]:
            pairs = []
            for rank, unit in enumerate(ordered):
                low, high, team, _ = drops[unit[0]]
                for i in in_round:
                    arrival = feed_new[i]
                    if (
                        arrival.kind == kind and arrival.victim_team == team
                        and low - window <= arrival.sec <= high + window
                    ):
                        # Drops are whole seconds, and at ``low`` the count was still
                        # the old one: the elimination came after it. On a tie the
                        # earlier drop, since the entry shows after its elimination.
                        second = int(arrival.sec)
                        away = max(low + 1 - second, second - high, 0)
                        pairs.append((away, rank, i, unit))
            out: dict[tuple[int, int], int] = {}
            for _, _, i, unit in sorted(pairs):
                if unit not in out and i not in used:
                    out[unit] = i
                    used.add(i)
            return out

        def assign_entries() -> dict[tuple[int, int], int]:
            """The entries: of a highlighted elimination the marked one, then the rest."""
            marked = {
                unit: entries[place] for unit, i in highlighted.items()
                if (place := (feed_new[i].sec, feed_new[i].row)) in entries
            }
            used.clear()
            used.update(highlighted.values(), marked.values())
            return assign("elimination", marked)

        highlighted = assign_nearest("highlight")
        entries = {
            (feed_new[i].sec, feed_new[i].row): i
            for i in in_round if feed_new[i].kind == "elimination"
        }
        assigned = assign_entries()
        for i in in_round:
            late = feed_new[i]
            if i in used or not late.recorder_killer:
                continue
            # The feed was not read just after this kill: its elimination is the nearest
            # enemy drop before it that names no killer.
            before = [
                unit for unit in ordered
                if drops[unit[0]][2] == "enemy" and unit not in highlighted
                and drops[unit[0]][1] >= late.sec - _LATE_FRAME_SEC
                and drops[unit[0]][0] <= late.sec
                and not (unit in assigned and feed_new[assigned[unit]].unframed)
            ]
            if before:
                highlighted[max(before, key=lambda u: (drops[u[0]][1], u))] = i
                report.counts["feed_highlights_assigned_late"] += 1
                assigned = assign_entries()
        inside = [i for i in in_round if feed_new[i].sec <= item.end.time_sec]
        phantom = [i for i in inside if i not in used]
        eliminations = [i for i in inside if feed_new[i].kind == "elimination"]
        stats["feed_new_entries"] = len(eliminations) + sum(
            1 for i in assigned.values() if feed_new[i].sec > item.end.time_sec
        )
        stats["feed_assigned"] = len(assigned)
        stats["feed_phantom"] = len(phantom)
        report.counts["feed_assigned"] += len(assigned)
        report.counts["feed_highlights_assigned"] += len(highlighted)
        report.counts["feed_phantom"] += len(phantom)
        report.counts["eliminations_without_feed"] += len(units) - len(assigned)
        return assigned, highlighted

    @staticmethod
    def _spectating_since_death(
        view: TimelineView, deaths: Sequence[Mapping[str, Any]], low: int, high: int
    ) -> bool:
        """The recorder died ``_AFTERMATH_SEC`` or longer before and only spectates: not
        even an ability left behind can still be theirs."""
        return any(death["time_sec"] + _AFTERMATH_SEC <= low for death in deaths) and all(
            row is not None
            and (row.camera_value, row.camera_status) == ("SPECTATOR", _OBSERVED)
            for row in (view.row(second) for second in range(low, high + 1))
        )

    @staticmethod
    def _own_doing(by_second: Mapping[int, Observation], low: int, high: int) -> bool:
        """The feed shows an enemy who died by their own doing: an entry with an enemy at
        both ends and no weapon appears near the drop, in two reads. Next to a weapon the
        same colors are a misread killer end."""
        reads = [
            [kill.weapon_px for kill in obs.feed
             if kill.killer_team == kill.victim_team == "enemy"]
            for second in range(low - 2, high + 4)
            if (obs := by_second.get(second)) is not None and obs.feed is not None
        ]
        return not any(px is not None for read in reads for px in read) and any(
            len(before) < min(len(first), len(second))
            for before, first, second in zip(reads, reads[1:], reads[2:], strict=False)
        )

    def _recorder_live(self, view: TimelineView, low: int, high: int) -> bool:
        return any(self._own_live(view.row(s)) for s in range(max(0, low - 3), high + 1))

    def _date_deaths(self, item: RoundPromotion, report: SecondFeatureReport) -> None:
        """Move each matched recorder death to the second of its elimination.

        ``TimelinePromoter`` dates a death at the first spectator second, which comes
        after the death camera: 2 to 5 seconds late. The top-bar drop matched to the
        death is the first second the lower count is read, so the death happened by
        then. The spectator second is kept as ``spectator_view_sec``. A drop before
        the last second the recorder was observed alive cannot be this death: the
        time stays. Runs after the revive check, which looks past the spectator view.

        A kill by the recorder may then share the second. The recorder was observed
        alive up to that second, so the kill came first, also when the kill feed's
        entry for it was read later than the death's (``ordered_after``).
        """
        own_kills = [
            e for e in item.events if e["type"] == "kill" and e["actor"] == "player"
        ]
        for death in (e for e in item.events if e["type"] == "player_death"):
            attributes = death["attributes"]
            eliminated = attributes["evidence_provenance"].get("elimination_sec")
            if eliminated is None or eliminated >= death["time_sec"]:
                continue
            if eliminated < attributes["last_self_alive_sec"]:
                report.rejected["death_time_before_last_alive"] += 1
                continue
            attributes["spectator_view_sec"] = death["time_sec"]
            death["time_sec"] = float(eliminated)
            death["event_id"] = f"{EVENT_ID_PREFIX}player_death-R{item.round_no}-{eliminated}"
            report.counts["deaths_dated_at_elimination"] += 1
            before = [
                kill for kill in own_kills
                if kill["time_sec"] == eliminated <= attributes["last_self_alive_sec"]
            ]
            if before:
                last = max(before, key=_event_order)
                attributes["evidence_provenance"]["ordered_after"] = {
                    "event_id": last["event_id"],
                    "feed_sec": last["attributes"].get("feed_sec"),
                    "feed_row": last["attributes"].get("feed_row", 0),
                }
                report.counts["deaths_after_own_kill_in_one_second"] += 1

    # -- shots (#169) -------------------------------------------------------------------

    def _ammo_reading(self, row: SecondView | None) -> tuple[int, int | None, str] | None:
        """The shared timeline's magazine (and reserve) reading of one second.

        Only a single value with ``ammo_min_confidence`` counts; two readers that
        disagree in one second give no reading.
        """
        if row is None:
            return None

        def single(name: str) -> tuple[int, str] | None:
            values = {
                (int(c["value"]), str(c.get("evidence_ref", "")))
                for c in row.hud.get(name, ())
                if isinstance(c.get("value"), int) and not isinstance(c.get("value"), bool)
                and isinstance(c.get("confidence"), int | float)
                and float(c["confidence"]) >= self.policy.ammo_min_confidence
            }
            if len({v for v, _ in values}) != 1:
                return None
            return min(values)

        magazine = single("ammo_current")
        if magazine is None:
            return None
        reserve = single("ammo_reserve")
        return magazine[0], None if reserve is None else reserve[0], magazine[1]

    @staticmethod
    def _own_inferred(row: SecondView | None) -> bool:
        """The recorder's own live view, at least one part of it only inferred."""
        return (
            row is not None and row.camera_value == "SELF" and row.life_value == "ALIVE"
            and row.camera_status in _KNOWN and row.life_status in _KNOWN
        )

    def _fired_within_second(
        self, reading: tuple[int, int | None, str], keyframe: tuple[int, int | None],
        second: int,
    ) -> bool:
        """The keyframe shows fewer rounds than the timeline's sample of the same second.

        With the same reserve read in both it is the same weapon and no reload, so the
        lower count is the later one: rounds were fired in between. A next second that
        shows more rounds with that reserve contradicts it (a misread).
        """
        magazine, reserve = keyframe
        if reserve is None or reserve != reading[1] or magazine >= reading[0]:
            return False
        after = self._ammo_by_second.get(second + 1)
        return after is None or after[1] != reserve or after[0] <= magazine

    def _fired_before_other_hud(
        self, reading: tuple[int, int | None, str] | None,
        records: Sequence[SecondRecord], owned: Sequence[bool], limits: WeaponLimits,
    ) -> bool:
        """The recorder's last reading of a life, taken before the view changed.

        The timeline samples a second before its keyframe does. When the recorder dies
        in between, the sample shows the recorder's own live view and the keyframe a
        teammate's. The sample counts only when it proves itself the recorder's: fewer
        rounds than the reading just before, with the same reserve.
        """
        if reading is None or reading[1] is None:
            return False
        for index in range(len(records) - 1, len(records) - 1 - _LAST_OWN_READING_SEC, -1):
            if index < 0 or not owned[index]:
                return False
            magazine = records[index].magazine
            if magazine is not None:
                return (
                    0 < magazine - reading[0] <= limits.max_fire_rate * (len(records) - index) + 1
                    and self._nearest_reserve(records, index, -1) == reading[1]
                )
        return False

    def _weapon_at(self, row: SecondView | None) -> str | None:
        if row is None:
            return None
        names = {
            resolved.name
            for c in row.hud.get("weapon", ())
            if isinstance(c.get("confidence"), int | float)
            and float(c["confidence"]) >= self.policy.ammo_min_confidence
            and (resolved := self.knowledge.weapon(str(c.get("value", "")).strip())) is not None
        }
        return next(iter(names)) if len(names) == 1 else None

    def _magazine_size(self, view: TimelineView, second: int) -> int | None:
        """The magazine size of the weapon named in this second, or named the same in
        the seconds on both sides of it."""
        name = self._weapon_at(view.row(second))
        if name is None:
            name = self._weapon_at(view.row(second - 1))
            if name is None or name != self._weapon_at(view.row(second + 1)):
                return None
        weapon = self.knowledge.weapon(name)
        return None if weapon is None else weapon.magazine_size

    def _shots(
        self, view: TimelineView, by_second: Mapping[int, Observation],
        item: RoundPromotion, agent: str | None, report: SecondFeatureReport,
        stats: dict[str, Any],
    ) -> None:
        """Shots from the shared timeline's magazine readings (#169 ``ammo_events``).

        Readings are paired only inside the confirmed Round, in the recorder's own
        observed live view (and, where the HUD agent was read, the recorder's own
        HUD). Readings more than ``MAX_READ_GAP_SEC`` apart show a shot only when the
        reserve was read on both sides and is the same; unless the recorder's kill
        dates it, ``time_uncertain_sec`` gives the interval it lies in.
        ``classify_ammo_change`` separates a shot (magazine down, reserve unchanged)
        from a reload or a weapon switch (reserve changed), so neither becomes a shot.
        The first shot of the Round or after ``shot_pause_sec`` without one is
        ``first_shot``; the 60 fps engagement frames, where read, place it to the frame
        (``first_shot_frame_sec``).
        """
        assert item.start is not None and item.end is not None
        records: list[SecondRecord] = []
        owned: list[bool] = []
        refs: list[str] = []
        sources: list[str] = []
        read_at: list[float] = []  # when the reading was sampled, as far as known
        last_own_seconds: set[int] = set()
        limits = WeaponLimits.from_knowledge(self.knowledge.weapons)
        for second in range(item.start.time_sec, item.end.time_sec + 1):
            row = view.row(second)
            obs = by_second.get(second)
            own = self._own_live(row) and not (
                obs is not None and obs.hud_present and obs.viewed_agent is not None
                and agent is not None and obs.viewed_agent != agent
                and obs.viewed_score >= self.policy.agent_min_score  # else read from no icon
            )
            if not own and self._own_inferred(row) and self._own_hud(obs, agent):
                # The timeline only inferred this second from its neighbours; the
                # recorder's own HUD read on the second's keyframe confirms it.
                own = True
                report.counts["ammo_seconds_confirmed_by_own_hud"] += 1
            last_own = not own and self._own_live(row) and self._fired_before_other_hud(
                self._ammo_reading(row), records, owned, limits)
            if last_own:
                own = True
                last_own_seconds.add(second)
                report.counts["ammo_seconds_before_other_hud"] += 1
            capacity = self._magazine_size(view, second) if own else None
            reading = self._ammo_reading(row) if own else None
            source = "timeline"
            keyframe = self._ammo_by_second.get(second) \
                if own and self._own_hud(obs, agent) else None
            if keyframe is not None and (
                reading is None or self._fired_within_second(reading, keyframe, second)
            ):
                # The same #169 reader on the second's keyframe fills seconds the
                # timeline did not read, in the recorder's own HUD only, and shows
                # rounds fired between the two samples of one second.
                if reading is not None:
                    report.counts["ammo_drops_within_second"] += 1
                reading = (*keyframe, self._refs.get(second, ""))
                source = "features"
            elif (
                reading is not None and reading[1] is None and keyframe is not None
                and keyframe[0] == reading[0]
            ):
                reading = (reading[0], keyframe[1], reading[2])  # the same magazine
            if reading is not None and capacity is not None and reading[0] > capacity:
                # More rounds than the named weapon holds: the count was misread.
                report.rejected["ammo_above_magazine_size"] += 1
                reading = None
            sources.append(source if reading is not None else "")
            read_at.append(obs.sec if source == "features" and obs is not None
                           else float(second))
            records.append(SecondRecord(
                Observation(float(second), True, agent, 1.0, (0.0, 0.0, 0.0, 0.0), None, None),
                None if reading is None else reading[0], None, 0,
                None if reading is None else reading[1],
            ))
            owned.append(own)
            refs.append("" if reading is None else reading[2])
        changes = ammo_events(records, owned, limits, max_gap_sec=math.inf)

        def unread_sec(change: AmmoEvent) -> float:
            return change.sec - records[change.previous_index].observation.sec

        kinds = Counter(c.kind for c in changes if unread_sec(c) <= MAX_READ_GAP_SEC)
        stats["ammo_changes"] = dict(sorted(kinds.items()))
        for kind in ("reload", "weapon_switch", "misread", "rise_unexplained"):
            report.counts[f"ammo_{kind}"] += kinds.get(kind, 0)
        last: float | None = None
        shots = 0
        start = item.start.time_sec
        own_kills = sorted(
            int(e["time_sec"]) for e in item.events
            if e["type"] == "kill" and e["actor"] == "player"
        )
        for change in changes:
            if change.kind != "shot":
                continue
            gap = unread_sec(change) > MAX_READ_GAP_SEC
            if gap and (
                self._nearest_reserve(records, change.previous_index, -1) is None
                or self._nearest_reserve(records, change.index, 1) is None
            ):
                # Over a long gap a drop is a shot only when the reserve proves that
                # it is the same weapon, not reloaded.
                report.rejected["shot_gap_reserve_unread"] += 1
                continue
            before = records[change.previous_index].observation.sec
            held = self._weapon_or_reserve_changed(
                view, records, start, change.previous_index, change.index
            )
            if held is not None:
                # A drop to another weapon's magazine with the reserve unread at one
                # end looks like a shot; the weapon name or the nearest reserve
                # reading on each side shows the switch.
                report.rejected[held] += 1
                continue
            when, dated = change.sec, True
            if gap:
                # The magazine is hidden while another item is held, so the shots lie
                # anywhere in the gap; a kill of the recorder in it dates them.
                kill = next((
                    k for k in own_kills if before <= k <= change.sec + 1 and k != last
                ), None)
                dated = kill is not None
                when = min(float(kill), change.sec) if kill is not None else before + 1.0
                report.counts["shots_over_unread_gap"] += 1
            first = last is None or when - last > self.policy.shot_pause_sec
            last = when
            second = int(when)
            attributes: dict[str, Any] = {
                "first_shot": first,
                "rounds_fired": change.before - change.after,
                "magazine": [change.before, change.after],
                "reading_interval_sec": [before, change.sec],
                "producer": PRODUCER,
                "promotion_rule": "magazine_drop_in_own_live_view",
                "evidence_provenance": {"ammo_source": "shared_timeline_hud_observations"},
            }
            if change.reserve_before is not None and change.reserve_after is not None:
                attributes["reserve"] = [change.reserve_before, change.reserve_after]
            if gap:
                attributes["promotion_rule"] = "magazine_drop_over_unread_gap_same_reserve"
            if not dated:
                attributes["time_uncertain_sec"] = [before, round(read_at[change.index], 3)]
            if second in last_own_seconds:
                attributes["last_own_view_second"] = True
            weapon = self._weapon_at(view.row(second))
            if weapon is not None:
                attributes["weapon"] = weapon
            if first and self._motion:
                # A keyframe reading may lie anywhere in its second, so the frame is
                # looked for up to the next canonical sample - only when that sample
                # still observed the recorder's own live view. Otherwise a death or
                # a switch to spectating may fall inside the second, and the frame
                # is placed no later than the last own-live sample.
                upper = change.sec + 1.0
                if gap:
                    # A later shot may follow at once: only frames before the lower
                    # count was read can show this one.
                    upper = read_at[change.index]
                elif not self._own_live(view.row(second + 1)):
                    upper = change.sec
                    report.counts["first_shot_frame_window_cut_at_view_boundary"] += 1
                frame = first_shot_frame(self._motion, before, upper)
                if frame is not None:
                    attributes["first_shot_frame_sec"] = round(frame, 4)
                    if gap:
                        attributes.pop("time_uncertain_sec", None)
                        last = float(second := int(frame))
                    report.counts["first_shots_frame_located"] += 1
            pair = [sources[change.previous_index], sources[change.index]]
            attributes["ammo_sources"] = pair
            timeline_only = pair == ["timeline", "timeline"]
            report.counts["shots_timeline_readings" if timeline_only
                          else "shots_with_feature_readings"] += 1
            attributes["feature_ammo_check"] = (
                self._feature_drop(before, change.sec) if timeline_only else "feature_sourced"
            )
            evidence = tuple(dict.fromkeys(
                r for r in (refs[change.previous_index], refs[change.index]) if r
            ))
            event = TimelinePromoter._event(
                "shot", item.round_no, second, actor="player",
                confidence=self.policy.shot_confidence, attributes=attributes,
                evidence_refs=evidence,
            )
            item.events.append(event)
            shots += 1
            report.counts["shot_events"] += 1
            report.counts["first_shots"] += int(first)
        own_seconds = {start + index for index, own in enumerate(owned) if own}
        shots += self._shots_before_deaths(view, item, own_seconds, limits, report)
        stats["shot_events"] = shots

    def _shots_before_deaths(
        self, view: TimelineView, item: RoundPromotion, own_seconds: set[int],
        limits: WeaponLimits, report: SecondFeatureReport,
    ) -> int:
        """Shots fired just before the recorder died, from the count on every frame.

        The recorder's HUD goes with the death, so a count that fell after the last
        reading of its second is never seen lower. ``magazine_drops`` reads it on the
        frames around the death; rounds that a shot Event already holds are left out.
        """
        added = 0
        for death in [e for e in item.events if e["type"] == "player_death"]:
            died = float(death["time_sec"])
            shots = [e for e in item.events if e["type"] == "shot"]
            by_second: dict[int, list[MagazineDrop]] = {}
            for drop in magazine_drops(
                between(self._motion, died - BEFORE_DEATH_SEC, died + AFTER_DEATH_SEC),
                own_seconds.__contains__, limits.max_fire_rate,
            ):
                missed = _missed_rounds(drop, shots)
                if missed is not None and int(missed.sec) <= died:
                    by_second.setdefault(int(missed.sec), []).append(missed)
            for second, drops in sorted(by_second.items()):
                fired = sum(d.before - d.after for d in drops)
                report.counts["rounds_found_before_death"] += fired
                same = next((e for e in shots if int(e["time_sec"]) == second), None)
                if same is not None:
                    attributes = same["attributes"]
                    attributes["rounds_fired"] += fired
                    attributes["magazine"] = [attributes["magazine"][0], drops[-1].after]
                    attributes["rounds_before_death"] = fired
                else:
                    earlier = [float(e["time_sec"]) for e in item.events
                               if e["type"] == "shot" and e["time_sec"] < second]
                    first = not earlier or second - max(earlier) > self.policy.shot_pause_sec
                    attributes = {
                        "first_shot": first,
                        "rounds_fired": fired,
                        "magazine": [drops[0].before, drops[-1].after],
                        "reading_interval_sec": [drops[0].previous_sec, drops[-1].sec],
                        "producer": PRODUCER,
                        "promotion_rule": "magazine_drop_on_frames_before_death",
                        "ammo_sources": ["frames", "frames"],
                        "feature_ammo_check": "frame_sourced",
                        "evidence_provenance": {"ammo_source": "magazine_read_on_every_frame"},
                    }
                    if first:
                        attributes["first_shot_frame_sec"] = round(drops[0].sec, 4)
                    weapon = self._weapon_at(view.row(second)) \
                        or self._weapon_at(view.row(second - 1))
                    if weapon is not None:
                        attributes["weapon"] = weapon
                    item.events.append(TimelinePromoter._event(
                        "shot", item.round_no, second, actor="player",
                        confidence=self.policy.shot_confidence, attributes=attributes,
                        evidence_refs=self._timeline_refs.get(second, ()),
                    ))
                    added += 1
                    report.counts["shot_events"] += 1
                    report.counts["shots_before_death"] += 1
                    report.counts["first_shots"] += int(first)
                    for later in shots:  # the fight started here, not at a later shot
                        if later["attributes"]["first_shot"] and \
                                0 < later["time_sec"] - second <= self.policy.shot_pause_sec:
                            later["attributes"]["first_shot"] = False
                            later["attributes"].pop("first_shot_frame_sec", None)
                            report.counts["first_shots"] -= 1
                if second == died:
                    attributes["last_own_view_second"] = True
        return added

    def _engagements(self, item: RoundPromotion, report: SecondFeatureReport) -> None:
        """An ``engagement_start`` at each promoted first shot (the first shot of the
        Round or after a pause), placed at the 60 fps frame when it was located.

        It carries what the first shot shows, that the recorder started firing, and since
        when an enemy in view at that frame had been on the screen, where one was found, and
        whether the recorder stood still or was moving, where the background shows it.
        Peeks, pre-aim and who was seen are not known. Without the attribute an enemy may
        still have been in view: small and half-hidden ones are missed."""
        for shot in [e for e in item.events if e["type"] == "shot"]:
            attributes = shot["attributes"]
            if not attributes.get("first_shot"):
                continue
            when = float(attributes.get("first_shot_frame_sec", shot["time_sec"]))
            found = {
                key: attributes[key] for key in ("time_uncertain_sec",) if key in attributes
            }
            not_inferred = ["enemy_visible", "peek", "preaim", "engagement_end", "opponent"]
            enemy = None
            if attributes.get("first_shot_frame_sec") is not None:
                enemy = enemy_in_view(self._enemies, when)
            if enemy is not None:
                not_inferred.remove("enemy_visible")
                found["enemy_in_view_from_sec"] = round(enemy.since_sec, 4)
                if enemy.from_first_frame:
                    found["enemy_in_view_earlier_too"] = True
                report.counts["engagement_starts_with_enemy_in_view"] += 1
            moved = movement_at_shot(self._movement.get(when, ()), when)
            if moved is not None:
                found["movement_at_shot"] = moved
                report.counts[f"engagement_starts_{moved}"] += 1
            event = TimelinePromoter._event(
                "engagement_start", item.round_no, int(shot["time_sec"]), actor="player",
                confidence=float(shot["confidence"]),
                attributes={
                    "basis": "recorder_first_shot",
                    "observed": "recorder_started_firing",
                    "not_inferred": not_inferred,
                    "first_shot_event_id": shot["event_id"],
                    "start_sec": when,
                    **found,
                    "producer": PRODUCER,
                    "promotion_rule": "first_shot_in_own_live_view",
                    "evidence_provenance": {"derived_from": [shot["event_id"]]},
                },
                evidence_refs=attributes["evidence_provenance"].get("evidence_refs", []),
            )
            item.events.append(event)
            report.counts["engagement_start_events"] += 1

    def _sightings(
        self, view: TimelineView, item: RoundPromotion, frames: Sequence[EnemyFrame],
        report: SecondFeatureReport,
    ) -> None:
        """An ``enemy_spotted`` each time an enemy came into the recorder's own view.

        One Event stands for at least one enemy. Enemies seen through another camera, on
        the minimap or only as a silhouette behind a wall are not meant, and small or
        half-hidden ones are missed: a Round without the Event says nothing."""
        assert item.start is not None and item.end is not None
        start, end = item.start.time_sec, item.end.time_sec
        deaths = [float(e["time_sec"]) for e in item.events if e["type"] == "player_death"]
        shots = [float(e["time_sec"]) for e in item.events if e["type"] == "shot"]
        if deaths and max(deaths) >= max(shots, default=start):
            end = min(end, int(max(deaths)) + 1)
        own = [
            frame for frame in frames
            if start <= frame.sec < end and not self._left_own_view(view.row(int(frame.sec)))
        ]
        for sighting in enemy_sightings(own):
            second = int(sighting.from_sec)
            item.events.append(TimelinePromoter._event(
                "enemy_spotted", item.round_no, second, actor="player",
                confidence=self.policy.enemy_spotted_confidence,
                attributes={
                    "source": "world_view",
                    "count": 1,
                    "count_is_lower_bound": True,
                    "start_sec": round(sighting.from_sec, 3),
                    "last_seen_sec": round(sighting.to_sec, 3),
                    "not_inferred": ["enemy_agent", "enemy_lost", "same_enemy", "noticed"],
                    "producer": PRODUCER,
                    "promotion_rule": "enemy_outline_in_own_view",
                    "evidence_provenance": {"frames": sighting.frames},
                },
                evidence_refs=self._timeline_refs.get(second, ()),
            ))
            report.counts["enemy_spotted_events"] += 1

    def _utility_uses(
        self, view: TimelineView, by_second: Mapping[int, Observation], item: RoundPromotion,
        agent: str | None, report: SecondFeatureReport, stats: dict[str, Any],
    ) -> None:
        """``utility_used`` when an ability slot of the recorder's own HUD goes from
        available to spent inside the confirmed Round's combat.

        The #155 charge readings of a slot must read clearly available
        (``utility_available_charge``; the ultimate also ``ultimate_ready_charge``)
        on two own-HUD seconds and then clearly spent (``utility_spent_charge``) for
        ``utility_spent_hold_sec``. Every second of that span is traced in
        ``hold_trace`` (``_hold_trace``): at least four spent readings, the view the
        recorder's own throughout, at most one missing reading in a row, all inside
        the Round. An icon that comes back within the hold
        (a highlight, a dimmed HUD, a misread) is not a use; a second charge of a
        two-charge ability is missed rather than guessed. A ready ultimate stays ready, so
        no reading of the ``ultimate_ready_hold_sec`` before its use may be lower (a bright
        floor behind the icon reads ready for a moment). Buying and selling happen
        before the Round starts, so only spending is seen here. Each use also
        records, as an ``ability_state``, whether the ultimate was ready just before
        it (``ultimate_available``).
        """
        assert item.start is not None and item.end is not None
        if agent is None:
            return
        start, end = item.start.time_sec, item.end.time_sec
        reads = [
            (second, obs.charges) for second in range(start, end + 1)
            if self._own_live(view.row(second))
            and self._own_hud(obs := by_second.get(second), agent)
            and obs is not None
        ]
        known = self.knowledge.agent(agent)
        uses = 0
        hold = self.policy.utility_spent_hold_sec
        spent_limit = self.policy.utility_spent_charge
        for slot, key in enumerate(("C", "Q", "E", "X")):
            ready = max(self.policy.utility_available_charge, self.policy.ultimate_ready_charge) \
                if key == "X" else self.policy.utility_available_charge
            seconds = [second for second, _ in reads]
            values = [charges[slot] for _, charges in reads]
            for i in range(2, len(reads)):
                a1, a2, b1 = seconds[i - 2], seconds[i - 1], seconds[i]
                if not (values[i - 2] >= ready and values[i - 1] >= ready
                        and values[i] <= spent_limit):
                    continue
                if key == "X" and any(
                    values[j] < ready for j in range(i)
                    if seconds[j] >= b1 - self.policy.ultimate_ready_hold_sec
                ):
                    report.rejected["ultimate_use_not_ready_before"] += 1
                    continue
                trace, why = self._hold_trace(
                    view, by_second, agent, slot, a1, b1, b1 + hold, end, ready
                )
                if why is not None:
                    # Every second from the last available readings to the end of the
                    # hold must be the recorder's own HUD, read spent; a view change,
                    # another HUD or more than one missing reading in a row leaves
                    # the use unproven.
                    report.rejected[why] += 1
                    continue
                ability = None if known is None else known.abilities.get(key)
                ultimate_before = reads[i - 1][1][3] >= self.policy.ultimate_ready_charge
                ultimate_stable = (
                    reads[i - 2][1][3] >= self.policy.ultimate_ready_charge
                ) == ultimate_before
                refs = tuple(dict.fromkeys(r["evidence_ref"] for r in trace if r["evidence_ref"]))
                event = TimelinePromoter._event(
                    "utility_used", item.round_no, b1, actor="player",
                    confidence=self.policy.utility_used_confidence,
                    attributes={
                        "slot": slot, "keybind_role": key,
                        "semantic_role": "ultimate" if key == "X" else "ability",
                        "ability": None if ability is None else ability.name,
                        "agent": agent,
                        "reading_interval_sec": [a2, b1],
                        "hold_sec": [b1, b1 + hold],
                        "hold_trace": trace,
                        "missing_seconds": [r["sec"] for r in trace if r["state"] == "missing"],
                        "producer": PRODUCER,
                        "promotion_rule": "own_hud_ability_slot_spent",
                        "evidence_provenance": {"charge_source": "second_features_charges"},
                    },
                    evidence_refs=refs,
                )
                event["event_id"] = f"{event['event_id']}-{key}"
                item.events.append(event)
                uses += 1
                report.counts[f"utility_used_{'ultimate' if key == 'X' else 'ability'}"] += 1
                if ultimate_stable:
                    state = TimelinePromoter._event(
                        "ability_state", item.round_no, a2, actor="player",
                        confidence=self.policy.utility_used_confidence,
                        attributes={
                            "slot": 3, "keybind_role": "X", "semantic_role": "ultimate",
                            "available": ultimate_before,
                            "producer": PRODUCER,
                            "promotion_rule": "own_hud_ultimate_charge_before_use",
                            "evidence_provenance": {"charge_source": "second_features_charges"},
                        },
                        evidence_refs=tuple(r for r in (self._refs.get(a2),) if r),
                    )
                    state["event_id"] = f"{state['event_id']}-X-before-{key}"
                    item.events.append(state)
                    report.counts["ability_state_events"] += 1
        stats["utility_used"] = uses

    def _smoke_uses(
        self, view: TimelineView, by_second: Mapping[int, Observation], item: RoundPromotion,
        agent: str | None, report: SecondFeatureReport,
    ) -> None:
        """A ``utility_used`` where the full E charge of a checked agent fell to a middle value.

        Spending one of two smoke charges leaves a middle value, which ``_utility_uses``
        does not call a use. The use lies between the last full reading and the first
        fallen one; where the smoke stands and whom it covers are not known. Full
        readings of the buy phase count, since a smoke often follows the start at once.
        """
        assert item.window is not None and item.start is not None and item.end is not None
        if agent not in SMOKE_CHECKED_AGENTS:
            return
        known = self.knowledge.agent(agent)
        ability = None if known is None else known.abilities.get("E")
        reads = [
            (second, obs) for second in range(item.window[0], item.end.time_sec + 1)
            if self._own_or_remote(view.row(second))
            and self._own_hud(obs := by_second.get(second), agent)
            and obs is not None
        ]
        full, low = SMOKE_FULL_CHARGE, SMOKE_FALLEN_CHARGE
        for i in range(2, len(reads) - 1):
            (_, a1), (_, a2), (second, b1), (_, b2) = reads[i - 2:i + 2]
            if second < item.start.time_sec or not (
                a1.charges[2] >= full and a2.charges[2] >= full
                and self.policy.utility_spent_charge < b1.charges[2] <= low
                and b2.charges[2] <= low
                and b1.sec - a2.sec <= SMOKE_MAX_READING_GAP_SEC
            ):
                continue
            event = TimelinePromoter._event(
                "utility_used", item.round_no, second, actor="player",
                confidence=self.policy.utility_used_confidence,
                attributes={
                    "slot": 2, "keybind_role": "E", "semantic_role": "ability",
                    "ability": None if ability is None else ability.name,
                    "agent": agent,
                    "charge_display": [round(a2.charges[2], 3), round(b1.charges[2], 3)],
                    "reading_interval_sec": [float(a2.sec), float(b1.sec)],
                    "producer": PRODUCER,
                    "promotion_rule": SMOKE_FALL_RULE,
                    "evidence_provenance": {"charge_source": "second_features_charges"},
                },
                evidence_refs=tuple(r for r in (self._refs.get(second),) if r),
            )
            event["event_id"] = f"{event['event_id']}-E"
            item.events.append(event)
            report.counts["utility_used_smoke_charge"] += 1

    def _hold_trace(
        self, view: TimelineView, by_second: Mapping[int, Observation], agent: str,
        slot: int, first: int, use: int, last: int, round_end: int, ready: float,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Per-second trace of a use from the last available readings to the end of
        the hold, and why it fails (None when it holds).

        Each second is ``available`` / ``spent`` (an own-HUD reading), or
        ``missing`` (no reading, or the view itself not observed) - never inferred.
        A second observed to leave the recorder's own live view (another camera, not
        alive), a HUD of another agent, a reading that is neither
        clearly spent after the use nor clearly available before it, a run of more
        than one missing second, or a hold running past the Round's end fails.
        """
        trace: list[dict[str, Any]] = []
        if last > round_end:
            return trace, "utility_hold_past_round_end"
        missing_run = 0
        for second in range(first, last + 1):
            obs = by_second.get(second)
            entry: dict[str, Any] = {"sec": second, "evidence_ref": self._refs.get(second)}
            row = view.row(second)
            if not self._own_live(row):
                if self._left_own_view(row):
                    return trace, "utility_hold_view_interrupted"
                # The view is not observed this second (no evidence either way): the
                # second is missing, whatever reading it has, and is never filled.
                missing_run += 1
                if missing_run > 1:
                    return trace, "utility_hold_missing_readings"
                entry.update(state="missing", charge=None, view="unobserved")
                trace.append(entry)
                continue
            if obs is None or not obs.hud_present:
                missing_run += 1
                if missing_run > 1:
                    return trace, "utility_hold_missing_readings"
                entry.update(state="missing", charge=None)
                trace.append(entry)
                continue
            if not self._own_hud(obs, agent):
                return trace, "utility_hold_hud_not_recorder"
            missing_run = 0
            value = float(obs.charges[slot])
            before_use = second < use
            spent_limit = self.policy.utility_spent_charge
            if (before_use and value < ready) or (not before_use and value > spent_limit):
                return trace, "utility_use_not_held"
            entry.update(state="available" if before_use else "spent", charge=round(value, 3))
            trace.append(entry)
        spent = [e for e in trace if e["state"] == "spent"]
        if len(spent) < 4:
            return trace, "utility_hold_too_few_readings"
        return trace, None

    @staticmethod
    def _nearest_reserve(
        records: Sequence[SecondRecord], index: int, step: int
    ) -> int | None:
        """The reserve read at ``index`` or up to 3 s on the ``step`` side of it,
        stopping where the magazine rises (a reload)."""
        magazine = records[index].magazine
        for position in range(index, index + 4 * step, step):
            if not 0 <= position < len(records):
                break
            record = records[position]
            if record.magazine is not None and magazine is not None:
                if (record.magazine - magazine) * step > 0:
                    break
                magazine = record.magazine
            if record.reserve is not None:
                return int(record.reserve)
        return None

    def _weapon_or_reserve_changed(
        self, view: TimelineView, records: Sequence[SecondRecord], start: int,
        before: int, after: int,
    ) -> str | None:
        """Why a magazine drop is not a shot, or None.

        The weapon read at (or one second outside) each end must not differ, and the
        reserve, taken at each end or from the nearest reading within 3 s outside
        the interval, must not differ either. That search stops where the magazine
        rises: past a reload the reserve differs although the weapon is the same.
        """
        def weapon(indices: Sequence[int]) -> str | None:
            for index in indices:
                if 0 <= index < len(records):
                    name = self._weapon_at(view.row(start + index))
                    if name is not None:
                        return name
            return None

        w_before, w_after = weapon((before, before - 1)), weapon((after, after + 1))
        if w_before is not None and w_after is not None and w_before != w_after:
            return "shot_weapon_changed"
        r_before = self._nearest_reserve(records, before, -1)
        r_after = self._nearest_reserve(records, after, 1)
        if r_before is not None and r_after is not None and r_before != r_after:
            return "shot_reserve_changed"
        return None

    def _feature_drop(self, start: float, end: float) -> str:
        """Second reader: do the keyframe magazine readings (#155/#169 features) also
        show the drop between the timeline readings of seconds ``start`` and ``end``?

        A timeline second ``s`` was sampled somewhere in ``[s, s + 1)``. A feature
        drop inside ``(start - 1, end + 1)`` agrees. A feature reading at or before
        ``start`` is surely before the shot and one at or after ``end + 1`` surely
        after it: the same count on both sides disagrees, a rise (reload or switch
        in between) or no such pair leaves it ``undetermined``.
        """
        inside = [m for sec, m in self._magazines if start - 1.0 < sec < end + 1.0]
        if any(b < a for a, b in zip(inside, inside[1:], strict=False)):
            return "agree"
        before = [m for sec, m in self._magazines if start - 2.0 <= sec <= start]
        after = [m for sec, m in self._magazines if end + 1.0 <= sec <= end + 3.0]
        if not before or not after:
            return "undetermined"
        if after[0] < before[-1]:
            return "agree"
        return "disagree" if after[0] == before[-1] else "undetermined"

    # -- economy ---------------------------------------------------------------------------

    def _score_before(
        self, by_second: Mapping[int, Observation], item: RoundPromotion,
        previous_end: int | None,
    ) -> tuple[tuple[int, int], tuple[str, ...]] | None:
        """Top-bar score shown before the Round's result, by stable-read majority.

        The score changes only with a Round's result, so every read from the end of
        the previous confirmed Round (or this Round's buy phase) to just before this
        Round's end shows the score before it. Only reads repeated in the next
        second and adding up to the Round number minus one (the timeline's Round
        number) are votes; the winner needs ``score_min_reads`` votes and
        ``score_min_share`` of them.
        """
        assert item.window is not None and item.end is not None
        votes: Counter[tuple[int, int]] = Counter()
        seconds: dict[tuple[int, int], list[int]] = {}
        first = item.window[0] if previous_end is None else min(item.window[0], previous_end + 2)
        for second in range(first, item.end.time_sec - 1):
            obs, following = by_second.get(second), by_second.get(second + 1)
            score = None if obs is None else obs.score
            if (
                score is None or following is None or following.score != score
                or not all(isinstance(v, int) and not isinstance(v, bool) for v in score)
            ):
                continue
            pair = (int(score[0]), int(score[1]))  # type: ignore[arg-type]
            if sum(pair) != item.round_no - 1:
                continue
            votes[pair] += 1
            seconds.setdefault(pair, []).append(second)
        if not votes:
            return None
        pair, count = votes.most_common(1)[0]
        if (
            count < self.policy.score_min_reads
            or count / sum(votes.values()) < self.policy.score_min_share
        ):
            return None
        refs = tuple(dict.fromkeys(self._refs[s] for s in seconds[pair] if s in self._refs))
        return pair, refs[:3]

    def _enemy_economy(
        self, by_second: Mapping[int, Observation], result: PromotionResult,
        report: SecondFeatureReport,
    ) -> None:
        """``enemy_eco_likely`` from the score chain and the game's credit rules.

        After the half's first Round, every player started that half with
        ``credits_half_start``. If the recorder's team won it, each enemy can carry
        at most the half-start credits, the first loss bonus, the spike-plant bonus
        and the kill rewards of that Round (no spending assumed). When even that
        upper bound of the enemy's average credits is below the cheapest full buy
        (highest rifle cost plus heavy shield), the enemy cannot full-buy and the
        Round gets ``enemy_eco_likely = True``. Nothing proves the opposite (saved
        weapons, uneven credits), so ``False`` is never produced.
        """
        knowledge = self.knowledge
        per_half = int(knowledge.rule("regulation_rounds_per_half"))
        team = int(knowledge.rule("team_size"))
        full_buy = max(
            w.cost for w in knowledge.weapons if w.category == "Rifle" and w.cost
        ) + int(knowledge.rule("heavy_shield_cost"))
        confirmed = {item.round_no: item for item in result.rounds if item.confirmed}
        scores: dict[int, tuple[tuple[int, int], tuple[str, ...]]] = {}
        for number, item in confirmed.items():
            before = confirmed.get(number - 1)
            previous_end = None if before is None or before.end is None else before.end.time_sec
            read = self._score_before(by_second, item, previous_end)
            # The shared timeline's own score consensus (#164 round_meta) comes first;
            # the top-bar reader fills Rounds without it and must not contradict it.
            timeline = item.round_meta.get("score_before")
            if isinstance(timeline, dict) and None not in (
                timeline.get("ally"), timeline.get("enemy")
            ):
                pair = (int(timeline["ally"]), int(timeline["enemy"]))
                if read is not None and read[0] != pair:
                    report.rejected["score_timeline_reader_conflict"] += 1
                    continue
                if read is not None:
                    report.counts["score_timeline_reader_agree"] += 1
                scores[number] = (pair, read[1] if read is not None else ())
            elif read is not None:
                scores[number] = read
        report.counts["rounds_with_score"] = len(scores)
        for number, item in sorted(confirmed.items()):
            half_first = number - 1
            if half_first not in {1, per_half + 1} or number not in scores:
                continue
            (ally, enemy), refs = scores[number]
            previous = scores.get(half_first)
            won = (ally, enemy) == (1, 0) if half_first == 1 else (
                previous is not None and (ally, enemy) == (
                    previous[0][0] + 1, previous[0][1]
                )
            ) or (
                half_first in confirmed
                and confirmed[half_first].round_meta.get("round_result") == "win"
                and ally + enemy == per_half + 1
            )
            if not won:
                report.counts["economy_rounds_not_after_won_pistol"] += 1
                continue
            stats = report.per_round.get(half_first, {})
            kills = stats.get("ally_eliminations")
            if not isinstance(kills, int) or not stats.get("elimination_order_complete"):
                kills = 2 * team  # unread: a generous bound (revives included)
            bound = (
                int(knowledge.rule("credits_half_start"))
                + int(knowledge.rule("round_loss_credits")[0])
                + int(knowledge.rule("spike_plant_credits"))
                + int(knowledge.rule("kill_credits")) * kills / team
            )
            bound = min(bound, float(knowledge.rule("credits_cap")))
            if bound >= full_buy:
                report.counts["economy_bound_not_below_full_buy"] += 1
                continue
            target = next(
                (e for e in item.events if e["type"] == "buy_phase"),
                next((e for e in item.events if e["type"] == "round_start"), None),
            )
            if target is None:
                report.rejected["enemy_eco_no_round_event"] += 1
                continue
            target["attributes"]["enemy_economy"] = {
                "enemy_eco_likely": True,
                "confidence": self.policy.enemy_eco_confidence,
                "enemy_average_credits_upper_bound": round(bound),
                "full_buy_min_cost": full_buy,
                "score_before": [ally, enemy],
                "after_won_round": half_first,
                "ally_eliminations_used": kills,
                "rule_source": "community_economy_references",
                "evidence_refs": list(refs),
            }
            report.counts["enemy_eco_rounds"] += 1
            report.per_round.setdefault(number, {})["enemy_eco_likely"] = True
        self._enemy_economy_from_history(confirmed, scores, knowledge, full_buy, report)

    def _enemy_economy_from_history(
        self, confirmed: Mapping[int, RoundPromotion],
        scores: Mapping[int, tuple[tuple[int, int], tuple[str, ...]]],
        knowledge: Any, full_buy: int, report: SecondFeatureReport,
    ) -> None:
        """``enemy_eco_likely`` as a likelihood from the half's Round history
        (``facts.enemy_economy``): who won each Round, how many enemies survived and
        how many allies they killed. Rounds the credit upper bound already called
        keep that value."""
        per_half = int(knowledge.rule("regulation_rounds_per_half"))
        rules = {
            key: knowledge.rule(key) for key in (
                "team_size", "round_win_credits", "round_loss_credits", "kill_credits",
                "spike_plant_credits", "credits_cap", "credits_half_start",
            )
        }

        known = sorted(scores)

        def result(number: int) -> str | None:
            """From the nearest scores before and after the Round: known when every
            Round between them went to the same team (a Round between two read
            scores need not be confirmed itself)."""
            before = max((n for n in known if n <= number), default=None)
            after = min((n for n in known if n > number), default=None)
            if before is not None and after is not None:
                (a0, e0), (a1, e1) = scores[before][0], scores[after][0]
                rounds = after - before
                if (a1 - a0, e1 - e0) == (rounds, 0):
                    return "win"
                if (a1 - a0, e1 - e0) == (0, rounds):
                    return "loss"
                return None
            item = confirmed.get(number)
            value = None if item is None else item.round_meta.get("round_result")
            return value if value in {"win", "loss"} else None

        def history(number: int) -> RoundHistory:
            stats = report.per_round.get(number, {})
            total, allies = stats.get("top_bar_eliminations"), stats.get("ally_eliminations")
            item = confirmed.get(number)
            side = None if item is None else item.round_meta.get("side")
            known = isinstance(total, int) and isinstance(allies, int)
            return RoundHistory(
                number, result(number),
                allies if isinstance(allies, int) and known else None,
                total - allies if isinstance(total, int) and isinstance(allies, int) else None,
                None if side not in {"attack", "defense"} else side == "defense",
            )

        estimates: list[EcoEstimate] = []
        for half_start in (1, per_half + 1):
            numbers = list(range(half_start, half_start + per_half))
            estimates += estimate_half(
                [history(n) for n in numbers], rules, half_start=half_start,
                full_buy=full_buy,
            )
        estimates += [
            EcoEstimate(n, False, "overtime_fixed_credits", None, None)
            for n in sorted(confirmed) if n > 2 * per_half
        ]
        observed = {}
        for number in confirmed:
            if number in {1, per_half + 1} or number > 2 * per_half:
                continue  # pistol Rounds and overtime: every buy is fixed
            seen = weapon_evidence(report.per_round.get(number, {}).get("enemy_weapon_px", []))
            if seen is not None:
                observed[number] = seen
        for index, estimate in enumerate(estimates):
            seen = observed.pop(estimate.number, None)
            if seen is None:
                continue
            if estimate.enemy_eco_likely not in (None, seen[0]):
                report.counts["enemy_eco_history_vs_kill_feed_disagree"] += 1
            elif estimate.enemy_eco_likely is not None:
                report.counts["enemy_eco_history_vs_kill_feed_agree"] += 1
            estimates[index] = EcoEstimate(
                estimate.number, seen[0], seen[1], estimate.enemy_average_credits,
                estimate.enemy_kept_weapons, observed=True,
            )
        estimates += [
            EcoEstimate(number, seen[0], seen[1], None, None, observed=True)
            for number, seen in observed.items()
        ]
        for estimate in estimates:
            if estimate.number not in confirmed:
                continue
            if estimate.enemy_eco_likely is None:
                report.counts["enemy_eco_undecided"] += 1
                continue
            item = confirmed[estimate.number]
            target = next(
                (e for e in item.events if e["type"] == "buy_phase"),
                next((e for e in item.events if e["type"] == "round_start"), None),
            )
            if target is None:
                report.rejected["enemy_eco_no_round_event"] += 1
                continue
            if "enemy_economy" in target["attributes"]:
                continue  # the credit upper bound already called this Round
            target["attributes"]["enemy_economy"] = {
                "enemy_eco_likely": estimate.enemy_eco_likely,
                "confidence": (
                    self.policy.enemy_eco_feed_confidence if estimate.observed
                    else self.policy.enemy_eco_history_confidence
                ),
                "method": "kill_feed_weapons" if estimate.observed else "round_history_estimate",
                "enemy_weapon_px": report.per_round.get(estimate.number, {}).get(
                    "enemy_weapon_px", []),
                "reason": estimate.reason,
                "enemy_average_credits_estimate": estimate.enemy_average_credits,
                "enemy_kept_weapons": estimate.enemy_kept_weapons,
                "full_buy_min_cost": full_buy,
                "rule_source": "community_economy_references",
            }
            report.counts[
                "enemy_eco_likely_rounds" if estimate.enemy_eco_likely
                else "enemy_eco_unlikely_rounds"
            ] += 1

    # -- revive and DOWNED ----------------------------------------------------------------

    def _revives_and_downed(
        self, view: TimelineView, by_second: Mapping[int, Observation], item: RoundPromotion,
        report: SecondFeatureReport, stats: dict[str, Any],
    ) -> None:
        assert item.window is not None and item.end is not None
        downed = sum(1 for row in view.seconds[item.window[0]:item.window[1]]
                     if row.life_value == "DOWNED")
        report.counts["downed_seconds"] += downed
        stats["downed_seconds"] = downed
        for death in (e for e in item.events if e["type"] == "player_death"):
            second = int(death["time_sec"])
            run = best = 0
            revived_at: int | None = None
            for row in view.seconds[second + 1:item.end.time_sec]:
                run = run + 1 if self._own_live(row) else 0
                if run > best:
                    best = run
                if run >= self.policy.revive_min_live_sec and revived_at is None:
                    revived_at = row.index - run + 1
            if revived_at is not None:
                death["attributes"]["revived_at_sec"] = revived_at
                report.counts["revives"] += 1
                # A revive raises the recorder's team on the top bar; a misread
                # spectator view does not. Only a corroborated revive explains live
                # own HUD after the death.
                pairs = [
                    pair for s in range(second - 2, revived_at + 2)
                    if (pair := _bar_pair(by_second.get(s))) is not None
                ]
                rose = any(b[0] > a[0] for a, b in zip(pairs, pairs[1:], strict=False))
                death["attributes"]["revive_corroborated_by_top_bar"] = rose
                report.counts["revives_corroborated" if rose else "revives_uncorroborated"] += 1
        stats["revives"] = sum(
            1 for e in item.events
            if e["type"] == "player_death" and "revived_at_sec" in e["attributes"]
        )


def _missed_rounds(
    drop: MagazineDrop, shots: Sequence[Mapping[str, Any]],
) -> MagazineDrop | None:
    """The part of a drop that no shot Event holds. The one-per-second readings of a shot
    were taken up to a second after the seconds they are filed under."""
    before = drop.before
    for shot in shots:
        attributes = shot["attributes"]
        start, end = attributes["reading_interval_sec"]
        high, low = attributes["magazine"]
        if start <= drop.sec <= end + 1.0 and high >= before > low:
            before = low
    return replace(drop, before=before) if before > drop.after else None


def _event_order(event: Mapping[str, Any]) -> tuple[float, float, int, int]:
    """Time order; a death matched to a top-bar drop sits at that drop's second, so
    FactBuilder reads the elimination order from the list order. Within one second
    an elimination with an assigned kill-feed entry is ordered by that entry (its
    read, then its row in that read), and a death known to follow the recorder's own
    kill (``ordered_after``) right after that kill."""
    attributes = event.get("attributes") or {}
    provenance = attributes.get("evidence_provenance") or {}
    when = float(provenance.get("elimination_sec", event["time_sec"]))
    feed = provenance.get("feed_sec", attributes.get("feed_sec"))
    row = int(provenance.get("feed_row", attributes.get("feed_row", 0)))
    if attributes.get("last_own_view_second"):
        return when, -math.inf, 0, 1  # fired before the death read in that second
    if (after := provenance.get("ordered_after")) is not None:
        feed, row = after["feed_sec"], int(after["feed_row"])
        return when, float(feed) if feed is not None else math.inf, row, 4
    rank = {"round_start": 0, "buy_phase": 1, "player_death": 2, "kill": 3}.get(
        str(event["type"]), 4 if event["type"] != "round_end" else 9
    )
    return when, float(feed) if feed is not None else math.inf, row, rank


def _first_elimination(death: Mapping[str, Any], kills: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the death precedes every kill Event in the promoted order."""
    mine = _event_order(death)
    return not any(_event_order(kill) < mine for kill in kills)


def _bar_pair(obs: Observation | None) -> tuple[int, int] | None:
    """Top-bar alive counts as read (both teams 0..5), or None."""
    if obs is None:
        return None
    ally, enemy = obs.ally_alive, obs.enemy_alive
    if (
        isinstance(ally, int) and isinstance(enemy, int)
        and not isinstance(ally, bool) and not isinstance(enemy, bool)
        and 0 <= ally <= 5 and 0 <= enemy <= 5
    ):
        return ally, enemy
    return None


def _alive_pair(obs: Observation | None) -> tuple[int, int] | None:
    if obs is None:
        return None
    ally, enemy = obs.ally_alive, obs.enemy_alive
    if (
        isinstance(ally, int) and isinstance(enemy, int)
        and not isinstance(ally, bool) and not isinstance(enemy, bool)
        and 1 <= ally <= 5 and 0 <= enemy <= 5
    ):
        return ally, enemy
    return None


def _utility_count(obs: Observation) -> int:
    return sum(1 for value in obs.charges[:3] if float(value) >= _CHARGE_AVAILABLE)


def _empty_snapshot(second: int) -> dict[str, Any]:
    return {
        "time_sec": float(second),
        "ally_alive": None,
        "enemy_alive": None,
        "hp": None,
        "armor": None,
        "weapon": None,
        "spike_state": "unknown",
        "round_time_remaining_sec": None,
        "utility_available_count": None,
        "player_location": {"zone_id": None, "zone_name": None},
        "known_enemy_locations": [],
        "spatial_context": {
            "cover_available": None,
            "escape_route_available": None,
            "line_of_sight_state": "unknown",
            "exposed_directions_count": None,
            "view_target_zone_id": None,
        },
        "score_ally": None,
        "score_enemy": None,
        "source_confidence": {},
    }


__all__ = [
    "FORMAL_QUALIFICATION",
    "PRODUCER",
    "SecondFeaturePolicy",
    "SecondFeaturePromoter",
    "SecondFeatureReport",
    "load_records",
    "records_source_sha256",
]
