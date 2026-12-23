"""Readiness of the 44 evaluation rules, computed from producer status.

A rule can produce a scored evaluation only when at least one trigger event and
every required fact are available. Readiness is the weakest of those inputs.
``allow_unscored`` predicates still count as required here: without the fact the
rule can only be emitted as ``unscored``. ``ignore`` predicates are not inputs: they
only rule a scene out when their fact is there.

Two paths are recorded in ``config/rule_producer_status_v2.json``:

* ``formal`` (the official count): whether the formal path promotes the input to a
  ``tl-`` Event/Fact, on the scale none < option < default. A rule counts as
  evaluable when its readiness is ``option`` or ``default``; ``option`` means at
  least one input needs an explicit option (for example ``--spike-plant``).
* ``development`` (reference only): the older development-only maturity scale
  none < contract < development < qualified. It is not the number of rules the
  formal path can evaluate.

``formal_measurement`` records the last real-recording measurement
(``scripts/measure_formal_promotion.py``); the unit tests keep it equal to the code
count, so a change that moves the number has to say so in the same diff.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from valorant_ai_coach.resources import resource_path

LEVELS = ("none", "contract", "development", "qualified")
FORMAL_LEVELS = ("none", "option", "default")
PATHS: dict[str, tuple[str, ...]] = {"development": LEVELS, "formal": FORMAL_LEVELS}
# The lowest level that makes a rule count on each path.
COUNTED_FROM = {"development": "development", "formal": "option"}
STATUS_FILE = "config/rule_producer_status_v2.json"


@dataclass(frozen=True)
class RuleReadiness:
    rule_id: str
    item: str
    label_mode: str
    trigger_level: str
    trigger_best: str | None
    required: dict[str, str]
    blocking: tuple[str, ...]
    readiness: str
    path: str = "formal"
    options: tuple[str, ...] = ()

    @property
    def counted(self) -> bool:
        """True when this rule counts on its path (formal: evaluable)."""
        scale = PATHS[self.path]
        return scale.index(self.readiness) >= scale.index(COUNTED_FROM[self.path])


def load_rules(path: Path | None = None) -> list[dict[str, Any]]:
    source = path or resource_path("config/valorant_evaluation_rules_v4.json")
    return list(json.loads(source.read_text(encoding="utf-8"))["rules"])


def load_producer_status(path: Path | None = None) -> dict[str, Any]:
    source = path or resource_path(STATUS_FILE)
    return validate_producer_status(json.loads(source.read_text(encoding="utf-8")))


def validate_producer_status(data: dict[str, Any]) -> dict[str, Any]:
    for group in ("events", "facts"):
        for key, item in data[group].items():
            for path, scale in PATHS.items():
                if item.get(path) not in scale:
                    raise ValueError(f"{group}.{key}.{path}: unknown level {item.get(path)}")
            if item["formal"] == "option" and not item.get("formal_option"):
                raise ValueError(f"{group}.{key}: formal 'option' needs formal_option")
            if item["formal"] != "none" and not item.get("formal_producer"):
                raise ValueError(f"{group}.{key}: formal level needs formal_producer")
    return dict(data)


def rule_readiness(rule: dict[str, Any], status: dict[str, Any], path: str) -> RuleReadiness:
    scale = PATHS[path]
    rank = {name: index for index, name in enumerate(scale)}
    trigger = rule["trigger"]
    events = status["events"]
    facts = status["facts"]
    best_event, best_level = None, "none"
    for event in trigger["trigger_event_types"]:
        level = events.get(event, {}).get(path, "none")
        if rank[level] > rank[best_level]:
            best_event, best_level = event, level
    required = {
        p["fact_key"]: facts.get(p["fact_key"], {}).get(path, "none")
        for p in trigger["required_state_predicates"]
        if p.get("missing_policy") != "ignore"
    }
    readiness = best_level
    for level in required.values():
        if rank[level] < rank[readiness]:
            readiness = level
    target = max(rank[COUNTED_FROM[path]], rank[readiness])
    blocking = []
    if rank[best_level] < target:
        blocking.append("trigger:" + "/".join(trigger["trigger_event_types"]))
    blocking.extend(f"fact:{k}" for k, v in required.items() if rank[v] < target)
    options: set[str] = set()
    if path == "formal" and readiness == "option":
        if best_event is not None and best_level == "option":
            options.add(str(events[best_event]["formal_option"]))
        options.update(str(facts[k]["formal_option"]) for k, v in required.items()
                       if v == "option")
    return RuleReadiness(rule["id"], rule["item"], trigger["label_mode"], best_level, best_event,
                         required, tuple(blocking), readiness, path, tuple(sorted(options)))


def coverage(path: str = "formal", rules: list[dict[str, Any]] | None = None,
             status: dict[str, Any] | None = None) -> list[RuleReadiness]:
    if path not in PATHS:
        raise ValueError(f"unknown path {path!r}; use one of {sorted(PATHS)}")
    rules = rules if rules is not None else load_rules()
    status = status if status is not None else load_producer_status()
    return [rule_readiness(rule, status, path) for rule in rules]


def summarize(rows: Sequence[RuleReadiness], path: str = "development") -> dict[str, int]:
    counts = {level: 0 for level in PATHS[path]}
    for row in rows:
        counts[row.readiness] += 1
    return counts


def formal_evaluable(rows: Sequence[RuleReadiness]) -> list[str]:
    """Rule ids the formal path can evaluate (the official count)."""
    return [row.rule_id for row in rows if row.path == "formal" and row.counted]


def headline(rows: Sequence[RuleReadiness]) -> dict[str, Any]:
    """The one number to quote: formal rules, split by whether an option is needed."""
    evaluable = formal_evaluable(rows)
    with_option = sorted(row.rule_id for row in rows if row.readiness == "option")
    return {"rules": len(rows), "formal_evaluable": len(evaluable),
            "default": len(evaluable) - len(with_option), "option": len(with_option),
            "option_rules": with_option, "evaluable_rules": sorted(evaluable)}


def blocker_ranking(rows: Sequence[RuleReadiness]) -> list[tuple[str, int]]:
    """Inputs ordered by how many rules they keep from counting on their path."""
    counts: dict[str, int] = {}
    for row in rows:
        if row.counted:
            continue
        for blocker in row.blocking:
            counts[blocker] = counts.get(blocker, 0) + 1
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def measured_evaluable(summary: Mapping[str, Any]) -> list[str]:
    """Rules a ``measure_formal_promotion.py`` summary found evaluable on the formal path.

    A rule is evaluable when at least one confirmed Round left it ``ready_for_api`` or
    ``deterministic_decided`` (the same test as ``rules_evaluable.formal``).
    """
    development = summary.get("development_evaluation") or {}
    from_map_run = (development.get("rules_evaluable") or {}).get("formal")
    per_rule = summary.get("scorability_per_rule") or {}
    found = {rule for rule, c in per_rule.items()
             if c.get("ready_for_api") or c.get("deterministic_decided")}
    if from_map_run is not None:
        found |= set(from_map_run)
    return sorted(found)


def measurement_gap(rows: Sequence[RuleReadiness],
                    measurement: Mapping[str, Any]) -> dict[str, list[str]]:
    """Differences between the code count and the recorded measurement.

    ``unmeasured`` lists rules the code counts but no measurement has confirmed yet;
    each entry carries a reason in the status file and is not a gap.
    """
    code = set(formal_evaluable(rows))
    measured = set(measurement.get("rules_evaluable", []))
    waived = set(measurement.get("unmeasured", {}))
    return {"code_only": sorted(code - measured - waived),
            "measured_only": sorted(measured - code),
            "unmeasured": sorted(waived)}
