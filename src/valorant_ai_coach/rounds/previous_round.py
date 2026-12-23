"""Results of the Rounds before each Round, from what the Round Packages already hold.

Only observed values are used: a Round's own promoted result, or the difference between
the scores shown before two consecutive Rounds. When both exist and disagree, or neither
exists, the result stays unknown and the Round gets no previous-Round context. Nothing is
said about what anyone could buy.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

RECENT_ROUNDS = 3
type Score = tuple[int, int]


def _score(package: Mapping[str, Any]) -> Score | None:
    raw = (package.get("round_meta") or {}).get("score_before")
    return (int(raw["ally"]), int(raw["enemy"])) if isinstance(raw, Mapping) else None


def round_results(packages: Sequence[Mapping[str, Any]]) -> dict[int, str]:
    """``win`` / ``loss`` per Round number, only where the packages show it."""
    by_no = {int(package["round_no"]): package for package in packages}
    shown = {number: _score(package) for number, package in by_no.items()}
    stated = {
        number: str((package.get("round_meta") or {}).get("round_result", "unknown"))
        for number, package in by_no.items()
    }
    results: dict[int, str] = {}
    for number in range(1, max(by_no, default=0) + 1):
        before, after = shown.get(number), shown.get(number + 1)
        previous, last = shown.get(number - 1), results.get(number - 1)
        if before is None and previous is not None and last is not None:
            # This Round's own score was not read: the one before it plus its result.
            before = (previous[0] + (last == "win"), previous[1] + (last == "loss"))
        found = {stated[number]} & {"win", "loss"} if number in stated else set()
        if before is not None and after is not None:
            step = (after[0] - before[0], after[1] - before[1])
            found.add({(1, 0): "win", (0, 1): "loss"}.get(step, "conflict"))
        if len(found) == 1 and "conflict" not in found:
            results[number] = found.pop()
    return results


def attach_previous_round_context(packages: Sequence[dict[str, Any]]) -> None:
    """Fill ``previous_round_context`` where the previous Round's result is known."""
    results = round_results(packages)
    for package in packages:
        number = int(package["round_no"])
        result = results.get(number - 1)
        if result is None:
            continue
        recent = []
        for earlier in range(number - 1, max(0, number - 1 - RECENT_ROUNDS), -1):
            if earlier not in results:
                break
            recent.append({"round_no": earlier, "result": results[earlier]})
        package["previous_round_context"] = {
            "round_no": number - 1,
            "result": result,
            "economy": {"recent_results": recent},
        }
