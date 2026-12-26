"""Spike plant time and site on Rounds confirmed by ``TimelinePromoter`` (draft, opt-in).

Input is one recording's Round table from ``scripts/audio/spike_audio.py run``
(``spike_audio_rounds_PRIVATE.csv``): the top-bar plant bracket and minimap site of
``temporal/round_context`` (#209/#210) joined with the spike beeps and the audio site of
``audio/`` (#208). Nothing is recognised here; this step only decides which of those
development readings may become a formal ``spike_planted`` Event on a confirmed Round.

Plant time
  The top bar's bracket (``plant_after_sec``, ``plant_by_sec``) gives the time. The
  bracket must be at most ``max_plant_bracket_sec`` wide and inside the confirmed Round
  window. With ``require_audio_train`` (default), a spike beep train must also have been
  heard in the Round (``plant_check == "both"``): the top bar alone had 17 false plants
  out of 514 before #210. Audio-only plants are not promoted.

Plant site
  Agreed order (#208/#209 threads): gold icon > defender marker > beeps > recorder on
  site. When the beeps and the recorder's position name different sites the site is
  ``UNKNOWN`` (``audio_recorder_conflict``). When the beeps name another site than the
  minimap icon, ``minimap_audio_conflict`` decides: ``unknown`` (default) gives
  ``UNKNOWN`` (``minimap_audio_conflict``), ``minimap`` keeps the icon. Of the 11 such
  Rounds in the 36 recordings, the 3 checked in the video were all icon errors. Each
  source can be switched off in ``config/timeline_promotion_v1.json``
  (``spike_plant.site_sources``); a switched-off source leaves the site ``UNKNOWN``
  and is counted as ``withheld`` so the effect of switching it on can be read from the
  report. ``audio_beeps`` is on (155/160 agreement with the minimap on recordings the
  audio model never saw); ``recorder_on_site`` alone is not checked and stays off.

Without that table (``augment_from_screen``)
  The per-second readings of ``extract_second_features.py`` show the same top bar. A
  plant is there a run of red spike icons that replaces the Round clock: the combat clock
  of the confirmed start is not read any more while the icon stands. A red screen effect,
  or the clock's own red last ten seconds, leaves the clock readable or lasts only a
  moment. The site stays ``UNKNOWN``. In 655 confirmed Rounds of 30 DEVELOPMENT matches
  this found 390 plants, all of them also in the table above, and missed 12, each
  planted in the last four seconds of its Round.

The plant Event is promoted with or without a site; the site is an attribute
(``attributes.site``) and ``round_meta.plant_site``. Values are development-calibrated
(``promoted_from_shared_timeline``), not ``independently_qualified``.
"""

from __future__ import annotations

import csv
import json
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from valorant_ai_coach.events.source_contract import EventSourceContract
from valorant_ai_coach.facts.second_feature_promotion import _event_order
from valorant_ai_coach.facts.timeline_promotion import (
    EVENT_ID_PREFIX,
    FORMAL_QUALIFICATION,
    PromotionError,
    PromotionResult,
    RoundPromotion,
    TimelineView,
    round_clock,
)
from valorant_ai_coach.file_io import sha256_file
from valorant_ai_coach.knowledge import load_game_knowledge
from valorant_ai_coach.resources import resource_path
from valorant_ai_coach.rules.development_readiness import Observation

VERSION = "spike_plant_promotion_v1"
UNKNOWN = "UNKNOWN"
SCREEN_CHECK = "screen"  # ``plant_check`` of a plant without the audio table
# Agreed priority, highest first.
SITE_SOURCES = ("gold_icon", "defender_marker", "audio_beeps", "recorder_on_site")
MINIMAP_SOURCES = frozenset({"gold_icon", "defender_marker"})
CONFLICT_REASON = "audio_recorder_conflict"
MINIMAP_CONFLICT_REASON = "minimap_audio_conflict"
DEVELOPMENT_QUALIFICATIONS = frozenset({"development_only", "development_only_held_out"})


@dataclass(frozen=True, slots=True)
class SpikePlantPolicy:
    max_plant_bracket_sec: float
    require_audio_train: bool
    plant_confidence: float
    site_sources: Mapping[str, bool]
    site_confidence: Mapping[str, float]
    min_audio_margin: float
    minimap_audio_conflict: str = "unknown"
    source_sha256: str = ""
    screen_min_run_sec: float = 3.0
    screen_max_gap_sec: float = 2.1

    @classmethod
    def load(cls, path: Path | None = None) -> SpikePlantPolicy:
        source = path or resource_path("config/timeline_promotion_v1.json")
        raw = json.loads(Path(source).read_text(encoding="utf-8"))["spike_plant"]
        enabled = {name: bool(raw["site_sources"][name]) for name in SITE_SOURCES}
        confidence = {name: float(raw["site_confidence"][name]) for name in SITE_SOURCES}
        policy = cls(
            max_plant_bracket_sec=float(raw["max_plant_bracket_sec"]),
            require_audio_train=bool(raw["require_audio_train"]),
            plant_confidence=float(raw["plant_confidence"]),
            site_sources=enabled,
            site_confidence=confidence,
            min_audio_margin=float(raw["min_audio_margin"]),
            minimap_audio_conflict=str(raw.get("minimap_audio_conflict", "unknown")),
            source_sha256=sha256_file(Path(source)),
            screen_min_run_sec=float(raw["screen_min_run_sec"]),
            screen_max_gap_sec=float(raw["screen_max_gap_sec"]),
        )
        if policy.minimap_audio_conflict not in ("unknown", "minimap"):
            raise PromotionError("spike_plant.minimap_audio_conflict は unknown か minimap です")
        for name, value in [("plant_confidence", policy.plant_confidence),
                            *((f"site_confidence.{k}", v) for k, v in confidence.items())]:
            if not 0.0 < value <= 1.0:
                raise PromotionError(f"spike_plant.{name} は (0, 1] で指定してください")
        return policy

    def with_sources(self, **enabled: bool) -> SpikePlantPolicy:
        """A copy with some site sources switched on or off (for measurement)."""
        unknown = set(enabled) - set(SITE_SOURCES)
        if unknown:
            raise PromotionError(f"未知の設置サイトの出所です: {sorted(unknown)}")
        return SpikePlantPolicy(
            self.max_plant_bracket_sec, self.require_audio_train, self.plant_confidence,
            {**self.site_sources, **enabled}, self.site_confidence, self.min_audio_margin,
            self.minimap_audio_conflict, self.source_sha256, self.screen_min_run_sec,
            self.screen_max_gap_sec)


# ------------------------------------------------------------------------- input


@dataclass(frozen=True, slots=True)
class PlantRow:
    """One Round of ``spike_audio_rounds_PRIVATE.csv`` (only the columns used here)."""

    source_id: str
    round_index: str
    side: str
    plant_after_sec: float | None
    plant_by_sec: float | None
    minimap_site: str
    minimap_reason: str
    audio_spike: bool
    audio_first_beep_sec: float | None
    audio_site: str
    audio_site_reason: str
    audio_site_margin: float | None
    plant_check: str
    qualification: str
    audio_model: str = ""  # version that decided the audio site; empty in older tables

    @classmethod
    def from_csv(cls, row: Mapping[str, str]) -> PlantRow:
        return cls(
            source_id=row["source_id"], round_index=row["round_index"],
            side=row.get("side", UNKNOWN) or UNKNOWN,
            plant_after_sec=_number(row.get("plant_after_sec")),
            plant_by_sec=_number(row.get("plant_by_sec")),
            minimap_site=row.get("plant_site") or UNKNOWN,
            minimap_reason=row.get("plant_site_reason") or "",
            audio_spike=str(row.get("audio_spike", "")).lower() == "true",
            audio_first_beep_sec=_number(row.get("audio_first_beep_sec")),
            audio_site=row.get("audio_site") or UNKNOWN,
            audio_site_reason=row.get("audio_site_reason") or "",
            audio_site_margin=_number(row.get("audio_site_margin")),
            plant_check=row.get("plant_check") or "",
            qualification=row.get("qualification") or "",
            audio_model=row.get("audio_model") or "",
        )


def _number(value: str | None) -> float | None:
    if value is None or value in ("", UNKNOWN):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def load_plant_rows(path: Path, source_id: str) -> list[PlantRow]:
    """Rows of one recording. Every row must be a development reading."""
    with path.open(encoding="utf-8", newline="") as handle:
        rows = [PlantRow.from_csv(r) for r in csv.DictReader(handle)
                if r.get("source_id") == source_id]
    if not rows:
        raise PromotionError(f"{path.name} に {source_id} の Round がありません")
    bad = {r.qualification for r in rows} - DEVELOPMENT_QUALIFICATIONS
    if bad:
        raise PromotionError(f"開発用でない行があります: {sorted(bad)}")
    return rows


def round_context_source(path: Path) -> tuple[str, str]:
    """(source_id, source SHA-256) of ``round_context_summary_PRIVATE.json``."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("formal_outputs") != 0:
        raise PromotionError("Round の値の要約が開発用ではありません")
    source_id, sha = doc.get("source_id"), doc.get("source_sha256")
    if not source_id or not sha:
        raise PromotionError("Round の値の要約に元動画の SHA-256 がありません")
    if doc.get("timeline_source_sha256") not in (None, sha):
        raise PromotionError("Round の値が別の元動画のタイムラインから作られています")
    return str(source_id), str(sha)


# ---------------------------------------------------------------------- decisions


@dataclass(frozen=True, slots=True)
class SiteDecision:
    site: str
    source: str  # one of SITE_SOURCES, or the reason it stays UNKNOWN
    withheld: str | None = None  # a switched-off source that would have named a site
    audio_disagrees: bool = False


def decide_site(row: PlantRow, policy: SpikePlantPolicy) -> SiteDecision:
    """Plant site by the agreed priority; switched-off sources are skipped, not trusted."""
    enabled = policy.site_sources
    audio = row.audio_site
    if (audio != UNKNOWN and row.audio_site_margin is not None
            and row.audio_site_margin < policy.min_audio_margin):
        audio = UNKNOWN
    if row.minimap_reason in MINIMAP_SOURCES and row.minimap_site != UNKNOWN:
        disagree = audio not in (UNKNOWN, row.minimap_site)
        if disagree and policy.minimap_audio_conflict == "unknown":
            # Checked regardless of whether the beeps may name a site on their own: the
            # beeps are evidence against the icon even while switched off as a source.
            return SiteDecision(UNKNOWN, MINIMAP_CONFLICT_REASON, audio_disagrees=True)
        if enabled[row.minimap_reason]:
            return SiteDecision(row.minimap_site, row.minimap_reason, audio_disagrees=disagree)
        return SiteDecision(UNKNOWN, f"{row.minimap_reason}_disabled",
                            withheld=row.minimap_reason, audio_disagrees=disagree)
    recorder = row.minimap_site if row.minimap_reason == "recorder_on_site" else UNKNOWN
    if audio != UNKNOWN:
        if recorder not in (UNKNOWN, audio):
            return SiteDecision(UNKNOWN, CONFLICT_REASON)
        if enabled["audio_beeps"]:
            return SiteDecision(audio, "audio_beeps")
        if recorder != UNKNOWN and enabled["recorder_on_site"]:
            return SiteDecision(recorder, "recorder_on_site", withheld="audio_beeps")
        return SiteDecision(UNKNOWN, "audio_beeps_disabled", withheld="audio_beeps")
    if recorder != UNKNOWN:
        if enabled["recorder_on_site"]:
            return SiteDecision(recorder, "recorder_on_site")
        return SiteDecision(UNKNOWN, "recorder_on_site_disabled", withheld="recorder_on_site")
    return SiteDecision(UNKNOWN, row.minimap_reason or "no_site")


@dataclass(slots=True)
class SpikePlantReport:
    counts: Counter[str] = field(default_factory=Counter)
    abstentions: Counter[str] = field(default_factory=Counter)
    sites: Counter[str] = field(default_factory=Counter)
    withheld: Counter[str] = field(default_factory=Counter)
    per_round: dict[int, dict[str, Any]] = field(default_factory=dict)
    policy_sha256: str = ""
    enabled_sources: tuple[str, ...] = ()
    audio_models: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": VERSION, "qualification": FORMAL_QUALIFICATION,
            "policy_sha256": self.policy_sha256,
            "enabled_site_sources": list(self.enabled_sources),
            "audio_models": list(self.audio_models),
            "counts": dict(sorted(self.counts.items())),
            "abstentions": dict(sorted(self.abstentions.items())),
            "site_sources": dict(sorted(self.sites.items())),
            "withheld_site_sources": dict(sorted(self.withheld.items())),
            "per_round": {str(k): v for k, v in sorted(self.per_round.items())},
        }


class SpikePlantPromoter:
    """Add ``spike_planted`` Events (and the plant site) to confirmed Rounds."""

    def __init__(self, policy: SpikePlantPolicy | None = None) -> None:
        self.policy = policy or SpikePlantPolicy.load()
        self.contract = EventSourceContract.load(
            resource_path("config/event_source_contract_v1.json"))
        self.round_seconds = int(load_game_knowledge().rule("round_time_limit_sec"))

    def augment(self, result: PromotionResult, rows: Sequence[PlantRow], *,
                timeline_sha256: str | None, rows_sha256: str | None,
                audio_view: TimelineView | None = None) -> SpikePlantReport:
        if not timeline_sha256 or rows_sha256 != timeline_sha256:
            raise PromotionError("設置の値と共通タイムラインの元動画（SHA-256）が一致しません")
        report = SpikePlantReport(
            policy_sha256=self.policy.source_sha256,
            audio_models=tuple(sorted({r.audio_model for r in rows if r.audio_model})),
            enabled_sources=tuple(s for s in SITE_SOURCES if self.policy.site_sources[s]))
        planted = [r for r in rows if r.plant_by_sec is not None
                   or r.plant_check == "audio_only"]
        report.counts["rows_with_plant"] = len(planted)
        used: set[str] = set()
        for item in result.rounds:
            if not item.confirmed:
                continue
            assert item.window is not None
            low, high = item.window
            inside = [r for r in planted
                      if r.plant_by_sec is not None and low <= r.plant_by_sec <= high + 1]
            audio_only = [r for r in planted if r.plant_by_sec is None
                          and r.audio_first_beep_sec is not None
                          and low <= r.audio_first_beep_sec <= high + 1]
            if not inside:
                if audio_only:
                    self._abstain(item, report, "audio_only_plant")
                continue
            if len(inside) > 1:
                self._abstain(item, report, "several_plants_in_window")
                continue
            row = inside[0]
            if row.round_index in used:
                self._abstain(item, report, "plant_row_reused")
                continue
            used.add(row.round_index)
            prior_plants = report.counts["spike_planted_events"]
            self._promote(item, row, report, timeline_sha256)
            if audio_view is not None and report.counts["spike_planted_events"] > prior_plants:
                self._audio_cue(item, row, report, audio_view, timeline_sha256)
        return report

    def augment_from_screen(
        self, view: TimelineView, result: PromotionResult, observations: Sequence[Observation],
        *, source_sha256: str, frame_refs: Mapping[float, str] | None = None,
    ) -> SpikePlantReport:
        """Plants from the per-second top-bar readings alone, corroborated by the Round
        clock that the icon replaces. ``SecondFeaturePromoter`` has checked that the
        readings belong to the timeline's recording."""
        report = SpikePlantReport(policy_sha256=self.policy.source_sha256)
        ordered = sorted(
            (o for o in observations if o.spike_planted is not None), key=lambda o: o.sec)
        for item in result.rounds:
            if not item.confirmed:
                continue
            assert item.start is not None and item.end is not None
            low, high = item.start.time_sec, item.end.time_sec
            inside = [o for o in ordered if low <= o.sec < high]
            runs = self._icon_runs(inside)
            long = [run for run in runs if run[-1] - run[0] >= self.policy.screen_min_run_sec]
            plants = [run for run in long
                      if not self._clock_read(view, low, run[0] + 2, run[-1])]
            report.counts["screen_icon_runs"] += len(long)
            report.abstentions["round_clock_still_read"] += len(long) - len(plants)
            if not plants:
                continue
            icon = plants[0]
            # A flash can hide the icon for a moment: it had already replaced the clock.
            for earlier in reversed(runs[:runs.index(icon)]):
                if len(earlier) < 2 or self._clock_read(view, low, earlier[0] + 2, icon[0]):
                    break
                icon = [*earlier, *icon]
            first = icon[0]
            before = [o.sec for o in inside if o.sec < first]
            row = PlantRow(
                source_id="", round_index=str(item.round_no), side=UNKNOWN,
                plant_after_sec=before[-1] if before else None, plant_by_sec=first,
                minimap_site=UNKNOWN, minimap_reason="site_not_read", audio_spike=False,
                audio_first_beep_sec=None, audio_site=UNKNOWN, audio_site_reason="",
                audio_site_margin=None, plant_check=SCREEN_CHECK,
                qualification="development_only",
            )
            refs = [ref for sec in icon[:2] if (ref := (frame_refs or {}).get(sec))]
            self._promote(item, row, report, source_sha256, frame_evidence=refs)
        report.abstentions += Counter()  # drop zero entries
        return report

    def _icon_runs(self, readings: Sequence[Observation]) -> list[list[float]]:
        """Stretches of readings that show the red icon."""
        runs: list[list[float]] = []
        open_run = False
        for reading in readings:
            if not reading.spike_planted:
                open_run = False
            elif open_run and reading.sec - runs[-1][-1] <= self.policy.screen_max_gap_sec:
                runs[-1].append(reading.sec)
            else:
                runs.append([reading.sec])
                open_run = True
        return runs

    def _clock_read(self, view: TimelineView, start: int, low: float, high: float) -> bool:
        """Whether a second in [low, high) reads the combat clock of the Round."""
        zero = start - 1 + self.round_seconds
        for second in range(math.floor(low), math.floor(high)):
            row = view.row(second)
            reading = None if row is None else round_clock(row)
            if reading is not None and abs(second + reading - zero) <= 1:
                return True
        return False

    def _abstain(self, item: RoundPromotion, report: SpikePlantReport, reason: str) -> None:
        item.abstentions[f"spike_planted:{reason}"] += 1
        report.abstentions[reason] += 1

    def _promote(
        self, item: RoundPromotion, row: PlantRow, report: SpikePlantReport,
        source_sha256: str, frame_evidence: Sequence[str] = (),
    ) -> None:
        policy = self.policy
        from_screen = row.plant_check == SCREEN_CHECK
        assert row.plant_by_sec is not None and item.window is not None
        if row.plant_after_sec is None:
            self._abstain(item, report, "no_plant_bracket")
            return
        bracket = row.plant_by_sec - row.plant_after_sec
        if not 0 <= bracket <= policy.max_plant_bracket_sec:
            self._abstain(item, report, "plant_bracket_too_wide")
            return
        if policy.require_audio_train and not row.audio_spike and not from_screen:
            self._abstain(item, report, "no_beeps_heard")
            return
        second = math.floor(row.plant_by_sec)
        if item.start is not None and second <= item.start.time_sec:
            self._abstain(item, report, "plant_before_round_start")
            return
        decision = decide_site(row, policy)
        if decision.withheld:
            report.withheld[decision.withheld] += 1
        if decision.audio_disagrees:
            report.counts["minimap_audio_disagree"] += 1
        confidence = policy.plant_confidence
        attributes: dict[str, Any] = {
            "plant_bracket_sec": [row.plant_after_sec, row.plant_by_sec],
            "plant_time_source": "top_bar",
            "site_source": decision.source,
            "evidence_provenance": {
                "source": "shared_timeline",
                "evidence_refs": [
                    f"round-context:{source_sha256}:R{row.round_index}:"
                    f"{row.plant_after_sec}-{row.plant_by_sec}",
                ] if not from_screen else [
                    f"second-features:{source_sha256}:{row.plant_after_sec}-{row.plant_by_sec}",
                    *frame_evidence,
                ],
                "plant_source": ("second_features_top_bar" if from_screen
                                 else "round_context_top_bar"),
                "corroboration": ("spike_beeps" if row.audio_spike
                                  else "round_clock_replaced" if from_screen else None),
                "audio_first_beep_sec": row.audio_first_beep_sec,
                "round_context_round_index": row.round_index,
                "development_row_qualification": row.qualification,
            },
        }
        if decision.site != UNKNOWN:
            attributes["site"] = decision.site
            confidence = min(confidence, policy.site_confidence[decision.source])
            report.sites[decision.source] += 1
            item.round_meta["plant_site"] = decision.site
            item.round_meta["plant_site_source"] = decision.source
        else:
            report.sites[f"UNKNOWN:{decision.source}"] += 1
        if decision.audio_disagrees:
            attributes["audio_site_disagrees"] = True
        side = item.round_meta.get("side")
        actor = {"attack": "team", "defense": "enemy"}.get(str(side), "unknown")
        event: dict[str, Any] = {
            "event_id": f"{EVENT_ID_PREFIX}spike_planted-R{item.round_no}-{second}",
            "time_sec": float(second),
            "type": "spike_planted",
            "actor": actor,
            "attributes": {
                "qualification": FORMAL_QUALIFICATION,
                "producer": VERSION,
                **attributes,
            },
            "confidence": round(float(confidence), 4),
        }
        self.contract.validate_event(event, "hud_analyzer")
        objective_attributes: dict[str, Any] = {
            **event["attributes"],
            "objective_state": "spike_planted",
            "evidence_provenance": {
                **attributes["evidence_provenance"],
                "evidence_refs": [
                    *attributes["evidence_provenance"]["evidence_refs"],
                    event["event_id"],
                ],
            },
        }
        # Only an already promoted reading at this exact second can supply the clock.
        snapshot = next((s for s in item.snapshots if s["time_sec"] == second), None)
        if snapshot is not None and (
            snapshot.get("source_confidence", {}).get("round_time_remaining_sec", 0) >= 0.9
            and snapshot.get("round_time_remaining_sec") is not None
        ):
            objective_attributes["round_time_remaining_sec"] = snapshot["round_time_remaining_sec"]
            for existing in item.events:
                if existing["type"] == "state_snapshot" and existing["time_sec"] == second:
                    objective_attributes["evidence_provenance"]["evidence_refs"].append(
                        existing["event_id"])
        objective = {
            **event,
            "event_id": f"{EVENT_ID_PREFIX}objective_state-R{item.round_no}-{second}",
            "type": "objective_state",
            "attributes": objective_attributes,
        }
        self.contract.validate_event(objective, "derived_event_builder")
        item.events.extend([event, objective])
        item.events.sort(key=_event_order)
        report.counts["objective_state_events"] += 1
        report.counts["spike_planted_events"] += 1
        report.per_round[item.round_no] = {
            "time_sec": second, "site": decision.site, "site_source": decision.source,
            "round_context_round_index": row.round_index,
        }


    def _audio_cue(
        self, item: RoundPromotion, row: PlantRow, report: SpikePlantReport,
        view: TimelineView, source_sha256: str,
    ) -> None:
        second = row.audio_first_beep_sec
        assert item.start is not None and item.end is not None
        if (not row.audio_spike or second is None or not math.isfinite(second)
                or not item.start.time_sec <= second < item.end.time_sec):
            report.abstentions["audio_cue_outside_active_round"] += 1
            return
        state = view.row(math.floor(second))
        if (state is None or state.camera_status != "OBSERVED" or state.camera_value != "SELF"
                or state.life_status != "OBSERVED" or state.life_value != "ALIVE"):
            report.abstentions["audio_cue_not_own_live"] += 1
            return
        event = {
            "event_id": f"{EVENT_ID_PREFIX}audio_cue-R{item.round_no}-{second:.3f}",
            "time_sec": second, "type": "audio_cue", "actor": "system",
            "confidence": self.policy.plant_confidence,
            "attributes": {
                "qualification": FORMAL_QUALIFICATION, "producer": VERSION,
                "cue_type": "spike_beep",
                "evidence_provenance": {
                    "source": "shared_timeline",
                    "evidence_refs": [
                        *state.evidence_refs,
                        f"spike-audio:{source_sha256}:R{row.round_index}:{second}",
                    ],
                },
            },
        }
        self.contract.validate_event(event, "audio_analyzer")
        item.events.append(event)
        item.events.sort(key=_event_order)
        report.counts["audio_cue_events"] += 1
