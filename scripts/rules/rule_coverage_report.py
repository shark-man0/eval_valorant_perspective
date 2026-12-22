"""Print the 44-rule count: the formal number first, then the per-rule table.

The official number is the formal path (rules whose trigger and required facts the
formal path promotes to ``tl-`` Events/Facts). The development maturity column is
kept for reference only.

    PYTHONPATH=src python3 scripts/rules/rule_coverage_report.py
    # how many rules a branch adds over main
    PYTHONPATH=src python3 scripts/rules/rule_coverage_report.py --base origin/main
    # compare a real-recording measurement with the code count, and record it
    PYTHONPATH=src python3 scripts/rules/rule_coverage_report.py \\
        --measurement OUT/summary_PRIVATE.json \\
        --options spike-plant spike-audio-cues save-economy-context [--record]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
from pathlib import Path
from typing import Any

from valorant_ai_coach.rules.coverage import (
    STATUS_FILE,
    blocker_ranking,
    coverage,
    formal_evaluable,
    headline,
    measured_evaluable,
    measurement_gap,
    validate_producer_status,
)

ROOT = Path(__file__).resolve().parents[2]
RULES_FILE = "config/valorant_evaluation_rules_v4.json"
DEV_MARK = {"none": "なし", "contract": "契約のみ", "development": "開発観測", "qualified": "認定"}
FORMAL_MARK = {"none": "×", "option": "○（オプション）", "default": "○"}


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True,
                          encoding="utf-8").stdout.strip()


def _at(ref: str, path: str) -> dict[str, Any] | None:
    try:
        return dict(json.loads(_git("show", f"{ref}:{path}")))
    except subprocess.CalledProcessError:
        return None


def base_evaluable(ref: str) -> tuple[list[str] | None, str]:
    """Formal rules at ``ref``. Before the v2 status file there was no formal column;
    the last recorded measurement is the only comparable number then."""
    status = _at(ref, STATUS_FILE)
    rules = _at(ref, RULES_FILE)
    if status is None or rules is None:
        return None, f"{ref} に {STATUS_FILE} がない（正式経路の欄を足す前のコミット）"
    rows = coverage("formal", list(rules["rules"]), validate_producer_status(status))
    return formal_evaluable(rows), ref


def format_headline(info: dict[str, Any]) -> str:
    text = (f"正式経路で評価できるルール: {info['formal_evaluable']}/{info['rules']}"
            f"（既定 {info['default']}・オプションが要るもの {info['option']}）")
    if info["option_rules"]:
        text += f"\n  オプションが要るルール: {', '.join(info['option_rules'])}"
    return text


def table(formal: list[Any], development: list[Any]) -> list[str]:
    dev = {row.rule_id: row for row in development}
    lines = ["| ルール | 項目 | 判定方式 | 正式経路 | 必要なオプション | 正式経路の阻害要因 "
             "| 開発観測（参考） |", "|---|---|---|---|---|---|---|"]
    for row in formal:
        lines.append(
            f"| {row.rule_id} | {row.item} | {row.label_mode} | {FORMAL_MARK[row.readiness]} "
            f"| {', '.join(row.options) or '-'} | {', '.join(row.blocking) or '-'} "
            f"| {DEV_MARK[dev[row.rule_id].readiness]} |")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", help="比べる git の参照（例 origin/main）")
    parser.add_argument("--measurement", type=Path,
                        help="measure_formal_promotion.py の summary_PRIVATE.json")
    parser.add_argument("--options", nargs="*", default=[],
                        help="計測で渡したオプション。先頭の -- を省いて書く（例 spike-plant）")
    parser.add_argument("--record", action="store_true",
                        help="--measurement の結果を status ファイルの formal_measurement に書く")
    parser.add_argument("--no-table", action="store_true")
    args = parser.parse_args(argv)
    if args.record and not args.measurement:
        parser.error("--record には --measurement が要ります")

    status_path = ROOT / STATUS_FILE
    status = validate_producer_status(json.loads(status_path.read_text("utf-8")))
    formal = coverage("formal", status=status)
    development = coverage("development", status=status)
    info = headline(formal)
    print(format_headline(info))

    if args.base:
        before, label = base_evaluable(args.base)
        if before is None:
            print(f"比較: {label}")
        else:
            now = set(info["evaluable_rules"])
            added, removed = sorted(now - set(before)), sorted(set(before) - now)
            print(f"比較: {label} の {len(before)} → {len(now)}（{len(now) - len(before):+d}）")
            print(f"  増えた: {', '.join(added) or 'なし'}")
            print(f"  減った: {', '.join(removed) or 'なし'}")

    recorded = status["formal_measurement"]
    gap = measurement_gap(formal, recorded)
    print(f"計測で確認: {len(recorded['rules_evaluable'])}ルール"
          f"（{recorded['commit']}、{recorded['inputs']}試合・確定{recorded['rounds_confirmed']}Round、"
          f"オプション {' '.join(recorded['options']) or 'なし'}）")
    for key, label in (("code_only", "コードでは成立・計測で未確認"),
                       ("measured_only", "計測でのみ成立（status の formal 欄が古い）"),
                       ("unmeasured", "計測待ちとして記録済み")):
        if gap[key]:
            print(f"  {label}: {', '.join(gap[key])}")

    if args.measurement:
        summary = json.loads(args.measurement.read_text("utf-8"))
        measured = measured_evaluable(summary)
        new = {"rules_evaluable": measured}
        fresh = measurement_gap(formal, new)
        print(f"今回の計測: {len(measured)}ルール")
        for key in ("code_only", "measured_only"):
            if fresh[key]:
                print(f"  {key}: {', '.join(fresh[key])}")
        if args.record:
            status["formal_measurement"] = {
                "source": f"measure_formal_promotion.py ({args.measurement.name})",
                "commit": _git("rev-parse", "--short", "HEAD"),
                "date": dt.date.today().isoformat(),
                "inputs": int(summary.get("inputs", 0)),
                "rounds_confirmed": int((summary.get("totals") or {}).get("rounds_confirmed", 0)),
                "options": ["--" + name.lstrip("-") for name in args.options],
                "rules_evaluable": measured,
                "unmeasured": {},
            }
            status_path.write_text(json.dumps(status, ensure_ascii=False, indent=1) + "\n",
                                   encoding="utf-8")
            print(f"{STATUS_FILE} の formal_measurement を更新しました")

    if not args.no_table:
        print()
        print("\n".join(table(formal, development)))
        print()
        print("正式経路の阻害要因:", blocker_ranking(formal)[:10])
        dev = {level: 0 for level in DEV_MARK}
        for row in development:
            dev[row.readiness] += 1
        print("開発観測（参考、正式な数ではない）:", dev)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
