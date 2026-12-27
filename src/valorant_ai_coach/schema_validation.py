from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError

from .resources import resource_path


class ContractValidationError(ValueError):
    """Raised when data violates a canonical schema or cross-field contract."""


# The coach reads times rounded to 3 digits (``ai/payload.py``) and may copy one of the very
# edge of a Round or a window, so every time it writes may lie this far outside.
_TIME_TOLERANCE_SEC = 0.05

# What ``validate_ai_output`` and the analysis-scope check require beyond the JSON
# Schema. The coach sends these lines with every request: keep them in step with the checks.
AI_OUTPUT_RULES: tuple[str, ...] = (
    "primary_rule_id と related_rule_ids には candidate_rule_ids のルールだけを使う。",
    "fact_refs には round_package.deterministic_facts にある fact_id だけを書く。",
    "confidence は、fact_refs で参照した fact の confidence の最小値を超えない。",
    "evidence_range と display_clip は round_window の内側に収め、end_sec > start_sec にする。",
    "evidence の time_sec は、すべて evidence_range の内側（両端を含む）に収める。"
    "ラベルが unscored でも、evidence を書くなら evidence_range が必要。"
    "evidence_range を null にするなら evidence は空にする。",
    "good と improve では evidence_range と display_clip が必須で、"
    "display_clip は evidence_range 全体を含む。",
    "analysis_scopes の scope が event_windows のルールを good か improve にするときは、"
    "evidence_range 全体を windows_sec のどれか1つの内側に収める。",
    "analysis_scopes の missing_context が空でないルールは good や improve にせず、"
    "unscored にする。related_rule_ids に入れる場合も同じ。",
    "ルールが求める場面が画像にも Fact にもないとき、またはその場面が human_exceptions に"
    "当たるときは、そのルールを evaluations に書かない。unscored は、場面はあるのに"
    "良し悪しを決める材料が足りないときだけに使う。",
    "evaluations の primary_rule_id にも related_rule_ids にも入れなかった candidate_rule_ids の"
    "ルールは、1つも省かずに not_evaluated へ1件ずつ書く。reason_code は次から選ぶ。"
    "no_scene は、求める場面が画像にも Fact にもない。human_exception は、その場面が"
    "human_exceptions に当たる。ordinary_play は、場面はあるが、明確な良い点も改善点もない。"
    "same_scene は、同じ場面をほかの評価で扱った。other は、どれにも当たらない。"
    "detail には根拠を1文で書き、場面があるときはその絶対動画時刻も書く。"
    "場面はあるのに材料が足りないルールは、not_evaluated ではなく unscored の評価にする。",
    "analysis_scopes の level が match のルールは、試合全体の判定に使う場面の記録である。"
    "この Round で見えた撃ち合いごとに1件ずつ、早い順に最大4件書き、それぞれ good か improve に"
    "する。1つの撃ち合いを2件に分けない。良い場面も、改善したい場面と同じように書く。"
    "撃ち合いとは、敵プレイヤーに照準を向けた場面である。スイッチ、壁、設置物などを撃った場面は"
    "書かない。"
    "ほかの Round がないことを unscored の理由にしない。"
    "試合全体の判定は、全 Round の記録がそろってから別に行う。"
    "ルールの説明の「全体を通して」は、この判定を指す。"
    "文章にはその場面のことだけを書き、傾向や癖とは書かない。"
    "related_rule_ids は空にし、ほかの評価の related_rule_ids にも入れない。",
    "AIM-02（プリエイム）では、スイッチ、壁、設置物など、敵以外を狙って撃っていた間の照準を"
    "良し悪しの根拠にしない。events の shot と engagement_start は撃ったことだけを示し、"
    "敵を撃ったとは限らないので、何を狙ったかは画像で確かめる。"
    "除くのはその射撃の間だけである。角へ入るときや敵と出会う前など、撃っていない場面の照準は"
    "ほかのルールと同じように評価し、材料が足りなければ unscored にする。"
    "敵が出そうな位置へ照準を合わせておく場面と、そこへの決め撃ちは、敵が見えていなくても"
    "評価の対象である。"
    "AIM-02 の場面が敵以外を撃った場面しかないときは、AIM-02 を evaluations に書かない。"
    "related_rule_ids に入れる場合も同じ。",
    "engagement_start の enemy_in_view_from_sec は、撃ち始めたときに見えていた敵が、画面に"
    "見え始めた絶対動画時刻である。enemy_in_view_earlier_too が true なら、もっと前から見えて"
    "いたかもしれない。AIM-02 では、敵が見え始める直前と見え始めたときの照準の位置を、この時刻に"
    "近い画像で確かめる。この値がないことは、敵が見えていなかったことを意味しない。",
    "engagement_start の movement_at_shot は、初弾を撃つ直前に本人が動いていたかを、背景の動きから"
    "測った結果である。still は止まっていた、moving は動きながら撃ったことを示す。"
    "MOV-02（ストッピング）で、撃つ直前に止まっていたかは、この値があれば画像の印象より優先する。"
    "この値がないのは、止まりかけ、しゃがみ、ジャンプなどで測り分けられなかったときである。"
    "moving でも、敵以外を撃った場面や human_exceptions に当たる場面でないことを画像で確かめて"
    "から improve にする。ほかのルールの根拠には使わない。",
    "enemy_spotted は、敵が本人の画面に映ったことを示す。start_sec は映り始めた絶対動画時刻、"
    "last_seen_sec は最後に映っていた時刻で、そのあと倒したのか隠れたのかは示さない。"
    "本人が気づいたとは限らないので、気づいたかどうかは画像とほかの events で確かめる。"
    "count は、少なくとも何人見えたかである。"
    "この Event がないことは、敵が見えなかったことを意味しない。",
    "evaluation_id と clip_id は、評価ごとに違う値にする。",
)


def evaluated_rule_ids(evaluations: Iterable[Mapping[str, Any]]) -> set[str]:
    """Every rule that an evaluation names, as its primary or as a related rule."""
    return {
        str(rule_id)
        for item in evaluations
        for rule_id in (item.get("primary_rule_id"), *(item.get("related_rule_ids") or ()))
    }


def evaluation_location(index: int, evaluation: Mapping[str, Any]) -> str:
    """Names one evaluation by its position, which the model can find in its own output."""
    return f"evaluations[{index}]（{evaluation.get('primary_rule_id')}）"


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContractValidationError(f"JSONを読み込めません: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ContractValidationError(f"JSON objectが必要です: {path}")
    return value


@dataclass(frozen=True, slots=True)
class ContractSchemas:
    round_package: dict[str, Any]
    ai_output: dict[str, Any]
    assertions: dict[str, Any]
    hud_observation: dict[str, Any]

    @classmethod
    def load_canonical(cls) -> ContractSchemas:
        return cls(
            round_package=_load_json(resource_path("schemas/round_package_schema_v2.json")),
            ai_output=_load_json(resource_path("schemas/ai_coach_output_schema_v3.json")),
            assertions=_load_json(resource_path("schemas/test_assertion_schema_v1.json")),
            hud_observation=_load_json(resource_path("schemas/hud_observation_schema_v2.json")),
        )


class SchemaValidator:
    """Validate JSON plus invariants that JSON Schema cannot express safely."""

    def __init__(self, schemas: ContractSchemas | None = None) -> None:
        self.schemas = schemas or ContractSchemas.load_canonical()
        for schema in (
            self.schemas.round_package,
            self.schemas.ai_output,
            self.schemas.assertions,
            self.schemas.hud_observation,
        ):
            try:
                Draft202012Validator.check_schema(schema)
            except SchemaError as exc:
                raise ContractValidationError(f"正本Schema自体が不正です: {exc.message}") from exc
        self._round = Draft202012Validator(
            self.schemas.round_package, format_checker=FormatChecker()
        )
        self._output = Draft202012Validator(self.schemas.ai_output, format_checker=FormatChecker())
        self._assertions = Draft202012Validator(
            self.schemas.assertions, format_checker=FormatChecker()
        )
        self._hud_observation = Draft202012Validator(
            self.schemas.hud_observation, format_checker=FormatChecker()
        )
        self._visual = {
            name: Draft202012Validator(
                _load_json(resource_path(f"config/visual_v2/schemas/visual_{name}_schema_v2.json"))
            )
            for name in ("observation", "event_candidate")
        }
        self._zone = Draft202012Validator(
            _load_json(resource_path("config/map_zone_v3/schemas/zone_resolution_schema_v2.json"))
        )

    def validate_zone_resolution(self, value: dict[str, Any]) -> dict[str, Any]:
        self._validate_finite_numbers(value, "Zone Resolution")
        self._raise_errors(self._zone, value, "Zone Resolution")
        return value

    def validate_visual_observation(self, value: dict[str, Any]) -> dict[str, Any]:
        self._validate_finite_numbers(value, "Visual Observation")
        self._raise_errors(self._visual["observation"], value, "Visual Observation")
        if (
            value["analysis_eligibility"]["player_mechanics"]
            and value["hud_primary_state"] != "live_first_person"
        ):
            raise ContractValidationError("特殊視点でplayer mechanicsを許可できません")
        target = value["aiming"]["primary_target_ref"]
        if value["aiming"]["head_alignment_error_norm"] is not None and target is None:
            raise ContractValidationError("head alignmentにはprimary targetが必要です")
        spatial = value["spatial"]
        if (
            spatial["exposed_directions_count"] is not None
            and spatial["exposed_directions_source"] != "static_peek_registry"
        ):
            raise ContractValidationError("exposure countには静的registryが必要です")
        return value

    def validate_visual_candidate(self, value: dict[str, Any]) -> dict[str, Any]:
        self._validate_finite_numbers(value, "Visual Candidate")
        self._raise_errors(self._visual["event_candidate"], value, "Visual Candidate")
        if value["end_sec"] < value["start_sec"]:
            raise ContractValidationError("Visual Candidateの終了時刻が開始より前です")
        return value

    @staticmethod
    def _raise_errors(validator: Draft202012Validator, value: object, label: str) -> None:
        errors = sorted(validator.iter_errors(value), key=lambda error: list(error.absolute_path))
        if not errors:
            return
        formatted = []
        for error in errors[:12]:
            location = "/".join(str(part) for part in error.absolute_path) or "<root>"
            formatted.append(f"{location}: {error.message}")
        suffix = f" (+{len(errors) - 12}件)" if len(errors) > 12 else ""
        details = "; ".join(formatted)
        raise ContractValidationError(f"{label}がSchemaに違反しています: {details}{suffix}")

    @staticmethod
    def _validate_finite_numbers(value: object, label: str, path: str = "<root>") -> None:
        if isinstance(value, float) and not math.isfinite(value):
            raise ContractValidationError(f"{label}.{path} は有限値である必要があります")
        if isinstance(value, dict):
            for key, item in value.items():
                SchemaValidator._validate_finite_numbers(item, label, f"{path}.{key}")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                SchemaValidator._validate_finite_numbers(item, label, f"{path}[{index}]")

    def validate_round_package(self, value: dict[str, Any]) -> dict[str, Any]:
        self._validate_finite_numbers(value, "Round Package")
        self._raise_errors(self._round, value, "Round Package")
        start = float(value["round_window"]["start_sec"])
        end = float(value["round_window"]["end_sec"])
        duration = float(value["source_video"]["duration_sec"])
        if not all(math.isfinite(number) for number in (start, end, duration)):
            raise ContractValidationError("動画時刻は有限値である必要があります")
        if end <= start or end > duration + 0.05:
            raise ContractValidationError("round_windowが動画範囲外、または終了<=開始です")
        lifecycle = value.get("round_lifecycle")
        if lifecycle is not None:
            from valorant_ai_coach.rounds.boundaries import BoundaryObservation

            for name, kind in (("start", "round_start"), ("end", "round_end")):
                endpoint = lifecycle[name]
                if endpoint["status"] == "confirmed" and not any(
                    item["event_id"] == endpoint["formal_event_id"]
                    and item["type"] == kind for item in value["events"]
                ):
                    raise ContractValidationError("confirmed boundary requires its formal event")
                if endpoint["status"] == "provisional":
                    try:
                        boundary = BoundaryObservation.from_dict(endpoint["candidate"])
                    except ValueError as exc:
                        raise ContractValidationError(str(exc)) from exc
                    if (boundary.kind != kind or boundary.boundary_time_sec is None
                            or not start <= boundary.boundary_time_sec <= end):
                        raise ContractValidationError(
                            "provisional boundary kind or package range mismatch"
                        )
            if any(lifecycle[name]["status"] != "confirmed" for name in ("start", "end")):
                quality = value["observation_quality"]
                if any(quality[key] != 0 for key in
                       ("hud_confidence", "visual_confidence", "timeline_completeness")):
                    raise ContractValidationError(
                        "uncertain boundary cannot claim full-round confidence"
                    )
        event_ids: set[str] = set()
        event_confidence: dict[str, float] = {}
        for event in value["events"]:
            event_id = str(event["event_id"])
            if event_id in event_ids:
                raise ContractValidationError(f"event_idが重複しています: {event_id}")
            event_ids.add(event_id)
            event_confidence[event_id] = float(event["confidence"])
            if not start <= float(event["time_sec"]) <= end:
                raise ContractValidationError(f"イベントがラウンド範囲外です: {event_id}")
        for index, snapshot in enumerate(value["state_snapshots"]):
            self._validate_timer_display(snapshot)
            snapshot_time = float(snapshot["time_sec"])
            if not math.isfinite(snapshot_time):
                raise ContractValidationError(
                    f"state_snapshots[{index}].time_sec は有限値である必要があります"
                )
            if not start <= snapshot_time <= end:
                raise ContractValidationError(
                    f"state_snapshots[{index}].time_sec がラウンド範囲外です"
                )
            for field in ("hp", "armor"):
                if field in snapshot.get("source_confidence", {}) and snapshot[field] is None:
                    raise ContractValidationError(
                        f"state_snapshots[{index}] は{field}の値がないのに信頼度を持っています"
                    )
        fact_ids: set[str] = set()
        for fact in value["deterministic_facts"]:
            fact_id = str(fact["fact_id"])
            if fact_id in fact_ids:
                raise ContractValidationError(f"fact_idが重複しています: {fact_id}")
            fact_ids.add(fact_id)
            unknown = set(fact["provenance_event_ids"]) - event_ids
            if unknown:
                raise ContractValidationError(
                    f"{fact_id} が未知のevent_idを参照しています: {sorted(unknown)}"
                )
            cited = [event_confidence[i] for i in fact["provenance_event_ids"]]
            if cited and float(fact["confidence"]) > min(cited) + 1e-9:
                raise ContractValidationError(
                    f"{fact_id} のconfidenceが根拠eventの最小confidence({min(cited):.3f})より高く"
                    "なっています。confidenceを引き上げることはできません"
                )
            fact_time = fact.get("time_sec")
            if fact_time is not None:
                fact_time = float(fact_time)
                if not math.isfinite(fact_time):
                    raise ContractValidationError(
                        f"{fact_id}.time_sec は有限値である必要があります"
                    )
                if not start <= fact_time <= end:
                    raise ContractValidationError(f"{fact_id}.time_sec がラウンド範囲外です")
            fact_range = fact.get("time_range")
            if fact_range is not None:
                fact_start = float(fact_range["start_sec"])
                fact_end = float(fact_range["end_sec"])
                if not math.isfinite(fact_start) or not math.isfinite(fact_end):
                    raise ContractValidationError(
                        f"{fact_id}.time_range は有限値である必要があります"
                    )
                if fact_end <= fact_start:
                    raise ContractValidationError(f"{fact_id}.time_range の終了<=開始です")
                if fact_start < start or fact_end > end:
                    raise ContractValidationError(f"{fact_id}.time_range がラウンド範囲外です")
                if fact_time is not None and not fact_start <= fact_time <= fact_end:
                    raise ContractValidationError(f"{fact_id}.time_sec がtime_range外です")
        for index, frame in enumerate(value["frames"]):
            frame_time = float(frame["time_sec"])
            if not math.isfinite(frame_time):
                raise ContractValidationError(
                    f"frames[{index}].time_sec は有限値である必要があります"
                )
            if not start <= frame_time <= end:
                raise ContractValidationError(f"frames[{index}].time_sec がラウンド範囲外です")
        return value

    @staticmethod
    def _validate_timer_display(values: dict[str, Any]) -> None:
        if not any(key.startswith("round_time_remaining_display") for key in values):
            return
        from .hud.models import timer_display_evidence

        try:
            timer_display_evidence(values)
        except ValueError as exc:
            raise ContractValidationError(str(exc)) from exc

    def validate_hud_observation(self, value: dict[str, Any]) -> dict[str, Any]:
        """Validate the patch intermediate without changing Round Package v2."""

        self._validate_finite_numbers(value, "HUD Observation")
        self._raise_errors(self._hud_observation, value, "HUD Observation")
        self._validate_timer_display(value["values"])
        if value["values"].get("combat_report_readings") is not None:
            from .hud.models import _validate_report_readings

            try:
                _validate_report_readings(value["values"])
                if value["values"]["combat_report_readings"]["source_pts_sec"] != value["time_sec"]:
                    raise ValueError("combat report reading must belong to the current frame")
            except ValueError as exc:
                raise ContractValidationError(str(exc)) from exc
        if value["primary_state"] != "remote_control_view":
            remote_type = value["view_context"]["remote_view_type"]
            if remote_type != "none":
                raise ContractValidationError(
                    "remote_control_view以外ではremote_view_type=noneが必要です"
                )
        blocked_view = value["primary_state"] != "live_first_person" or bool(
            set(value["state_flags"])
            & {"vision_obscured_smoke", "vision_obscured_flash", "visual_transition"}
        )
        if blocked_view and value["view_context"]["is_player_world_view_trustworthy"]:
            raise ContractValidationError(
                "特殊画面をplayer world viewとして信頼することはできません"
            )
        player_valid = value["values"].get("player_specific_hud_valid", True)
        if value["primary_state"] == "spectator_first_person" and player_valid:
            raise ContractValidationError(
                "spectator_first_personではplayer_specific_hud_valid=falseが必要です"
            )
        if not player_valid:
            for key in ("hp", "armor", "ammo_current", "ammo_reserve", "weapon_text"):
                if value["values"].get(key) is not None:
                    raise ContractValidationError(
                        f"player_specific_hud_valid=falseでは{key}=nullが必要です"
                    )
            for slot in value["values"].get("ability_slots", []):
                if slot.get("available") is not None or slot.get("charges") is not None:
                    raise ContractValidationError(
                        "player_specific_hud_valid=falseではability値を確定できません"
                    )
        return value

    def validate_ai_output(
        self,
        value: dict[str, Any],
        *,
        round_package: dict[str, Any] | None = None,
        candidate_rule_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        self._validate_finite_numbers(value, "AI Coach出力")
        self._raise_errors(self._output, value, "AI Coach出力")
        if round_package is None:
            return value
        self._validate_finite_numbers(round_package, "Round Package")
        if value["match_id"] != round_package["match_id"]:
            raise ContractValidationError("AI出力のmatch_idが入力と一致しません")
        if value["round_no"] != round_package["round_no"]:
            raise ContractValidationError("AI出力のround_noが入力と一致しません")
        facts_by_id = {
            str(item["fact_id"]): item for item in round_package["deterministic_facts"]
        }
        round_start = float(round_package["round_window"]["start_sec"])
        round_end = float(round_package["round_window"]["end_sec"])
        seen_evaluation_ids: set[str] = set()
        seen_clip_ids: set[str] = set()
        # Every problem is collected with its position, so one repair turn can fix them all.
        problems: list[str] = []
        for index, evaluation in enumerate(value["evaluations"]):
            found: list[str] = []
            self._check_evaluation(
                evaluation, found, facts_by_id=facts_by_id,
                round_window=(round_start, round_end), candidate_rule_ids=candidate_rule_ids,
                seen_evaluation_ids=seen_evaluation_ids, seen_clip_ids=seen_clip_ids,
            )
            where = evaluation_location(index, evaluation)
            problems += [f"{where}: {problem}" for problem in found]
        self._check_not_evaluated(value, problems, candidate_rule_ids)
        if problems:
            raise ContractValidationError("\n".join(problems))
        return value

    @staticmethod
    def _check_not_evaluated(
        value: dict[str, Any], problems: list[str], candidate_rule_ids: set[str] | None
    ) -> None:
        """A reason belongs to one candidate rule that no evaluation names.

        A candidate without a reason is not a problem here: it is reported as such.
        """
        seen = evaluated_rule_ids(value["evaluations"])
        for index, item in enumerate(value.get("not_evaluated", [])):
            rule_id = str(item["rule_id"])
            if rule_id in seen:
                problems.append(
                    f"not_evaluated[{index}]（{rule_id}）: 評価済みか、理由が重複しています"
                )
            if candidate_rule_ids is not None and rule_id not in candidate_rule_ids:
                problems.append(f"not_evaluated[{index}]（{rule_id}）: 候補外のルールです")
            seen.add(rule_id)

    @staticmethod
    def _check_evaluation(
        evaluation: dict[str, Any],
        problems: list[str],
        *,
        facts_by_id: dict[str, dict[str, Any]],
        round_window: tuple[float, float],
        candidate_rule_ids: set[str] | None,
        seen_evaluation_ids: set[str],
        seen_clip_ids: set[str],
    ) -> None:
        """Append every rule this evaluation breaks (``AI_OUTPUT_RULES`` states them)."""
        round_start, round_end = round_window
        evaluation_id = str(evaluation["evaluation_id"])
        if evaluation_id in seen_evaluation_ids:
            problems.append(f"evaluation_idが重複しています: {evaluation_id}")
        seen_evaluation_ids.add(evaluation_id)
        primary = str(evaluation["primary_rule_id"])
        if candidate_rule_ids is not None:
            if primary not in candidate_rule_ids:
                problems.append(f"候補外ルールが出力されました: {primary}")
            unknown_related = set(evaluation["related_rule_ids"]) - candidate_rule_ids
            if unknown_related:
                problems.append(
                    f"候補外related_rule_idsが出力されました: {sorted(unknown_related)}"
                )
        fact_refs = [str(fact_id) for fact_id in evaluation["fact_refs"]]
        unknown_facts = set(fact_refs) - set(facts_by_id)
        if unknown_facts:
            problems.append(f"未知のfact_idを参照しています: {sorted(unknown_facts)}")
        known_refs = [fact_id for fact_id in fact_refs if fact_id in facts_by_id]
        if known_refs:
            maximum_confidence = min(
                float(facts_by_id[fact_id]["confidence"]) for fact_id in known_refs
            )
            if float(evaluation["confidence"]) > maximum_confidence + 1e-9:
                problems.append(
                    f"confidenceが参照factの最小confidence({maximum_confidence:.3f})を超えています"
                )
        for key in ("evidence_range", "display_clip"):
            interval = evaluation[key]
            if interval is None:
                continue
            interval_start = float(interval["start_sec"])
            interval_end = float(interval["end_sec"])
            if interval_end <= interval_start:
                problems.append(f"{key} の終了<=開始です")
            if (
                interval_start < round_start - _TIME_TOLERANCE_SEC
                or interval_end > round_end + _TIME_TOLERANCE_SEC
            ):
                problems.append(
                    f"{key} がラウンド範囲外です（{round_start:g}〜{round_end:g}秒）"
                )
        evidence_range = evaluation["evidence_range"]
        display_clip = evaluation["display_clip"]
        if evaluation["label"] in {"good", "improve"}:
            if evidence_range is None or display_clip is None:
                problems.append("採点済み評価にはevidence_rangeとdisplay_clipが必要です")
            elif (
                float(display_clip["start_sec"])
                > float(evidence_range["start_sec"]) + _TIME_TOLERANCE_SEC
                or float(display_clip["end_sec"])
                < float(evidence_range["end_sec"]) - _TIME_TOLERANCE_SEC
            ):
                problems.append("evidence_range がdisplay_clipに含まれていません")
        for number, evidence in enumerate(evaluation["evidence"]):
            evidence_time = float(evidence["time_sec"])
            if not (
                round_start - _TIME_TOLERANCE_SEC
                <= evidence_time
                <= round_end + _TIME_TOLERANCE_SEC
            ):
                problems.append(
                    f"evidence[{number}].time_sec({evidence_time:g}) がラウンド範囲外です"
                )
            elif evidence_range is None or not (
                float(evidence_range["start_sec"]) - _TIME_TOLERANCE_SEC
                <= evidence_time
                <= float(evidence_range["end_sec"]) + _TIME_TOLERANCE_SEC
            ):
                problems.append(
                    f"evidence[{number}].time_sec({evidence_time:g}) がevidence_range外です"
                )
        clip_id = evaluation["clip_id"]
        if clip_id is not None:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", str(clip_id)):
                problems.append("clip_id に使用できない文字が含まれています")
            if clip_id in seen_clip_ids:
                problems.append(f"clip_idが重複しています: {clip_id}")
            seen_clip_ids.add(clip_id)

    def validate_assertions(self, value: dict[str, Any]) -> dict[str, Any]:
        self._validate_finite_numbers(value, "Test Assertion")
        self._raise_errors(self._assertions, value, "Test Assertion")
        return value
