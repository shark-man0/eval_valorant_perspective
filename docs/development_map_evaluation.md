# 開発用評価経路：Map位置候補の接続

#194・#197 の Map 位置候補（`development_map_position_candidates`）を、評価機能の開発用経路に接続します。正式経路の候補・判定・保存・表示は変えません。Map 候補は正式 Fact として扱いません。

モジュール：`application/development_map_evaluation.py`

## 経路

1. 正式経路は、これまでどおり Round パッケージを作り、候補を選び、判定して保存します。
2. 開発用経路は、確定 Round ごとに、正式パッケージの写しへ開発用の Map Fact と Event を加えます。
3. その写しで RuleSelector を動かし、各候補の準備状況（必要 Fact がそろったか、不足 Fact は何か）だけを数えます。採点、AI コーチ、保存、GUI 表示はしません。
4. 正式経路と開発用経路の準備状況を、ルールごとに並べて報告します。

## 読み込む候補

- `qualification: development_candidate`、`formal_outputs: 0`、連続軌跡と瞬間速度を推測していない候補ファイルだけを読みます。
- 候補の `timeline_sha256` が、評価する共通タイムライン（スリム版では元の JSON）の SHA-256 と一致しなければ止まります。
- 使うのは `eligible` の位置だけです（確定 Round、本人視点、2方法の一致か前後1秒の裏付け、較正した確信度0.60以上）。候補の Round 番号と秒の両方が、その Round の範囲に入るものだけを使います。

## 加える Fact と Event

| 候補 | 開発用の Fact／Event |
| --- | --- |
| 本人位置（秒ごと） | `spatial_context_available = true`（確信度は較正値） |
| Zone 付きの本人位置 | `zone_id`。Map 担当の検証済み Zone を先に使い、なければ本人位置が内側にある未検証のコールアウト領域（#199）を使います。どちらかを `zone_layer`（`verified`・`callout_unverified`）に残します。推測で埋めません |
| 位置の保持 | Event `position_hold` |
| 位置の変化 | Event `position_change`（最初と最後の位置、Zone、変位だけ） |
| サイト進入 | Event `site_entry`（直前と直後の秒の両方が Round 内にあるときだけ） |

- すべて `dev-map-` の ID と `qualification: development_only` を持ちます。`split_development_candidates` で正式経路から取り除かれることを、Round ごとに確かめます。取り除けなければ止まります。
- RuleSelector は、Round のどこかにある Fact で条件を満たしたとみなします。位置について粗いため、ルールごとに、きっかけの Event の時刻から1秒以内に本人位置があるかも数えます（`map_alignment`）。

## 使い方

```
python -m valorant_ai_coach.application.timeline_evaluation evaluate \
    --timeline <timeline> --output <dir> --match-id <id> \
    --development-map-facts <録画>__map_position_candidates_PRIVATE.json
python scripts/measure_formal_promotion.py ... --map-facts <録画>=<候補ファイル>
```

レポートの `development_evaluation` に、正式と開発用の準備状況、新たに評価可能になるルール、不足 Fact、時刻の一致を載せます。

## 全36試合の結果（2026-12-01、候補 v4）

使った候補：本人位置 14,599秒（Zone 付き 12,092秒：検証済み 816、未検証のコールアウト 11,276）、位置の保持 566件、位置の変化 967件、サイト進入 85件。

| 項目 | 正式経路 | 開発用経路（Map候補を追加） |
| --- | ---: | ---: |
| 判定できる候補（必要 Fact がそろった） | 4,787 | 7,262 |
| 不足 Fact の候補 | 2,041 | 2,677 |
| 評価可能なルール | 20 | 27 |

- 正式経路の値は、接続前の main と完全に一致しました。
- 評価可能だった20ルールは、開発用経路でもすべて評価可能です。判定可の数は ROLE-07（29→67）、DEC-02（266→269）、WPN-01（11→13）で増え、ほかの17ルールは同じでした。
- 新たに評価可能になったルール：POS-01、POS-03、INFO-04、MOV-03、MOV-04、ROLE-06、ROLE-08。
  - POS-01 は必須条件 `spatial_context_available` を Map 候補が満たしたものです（判定可 515、不足 9）。きっかけの Event 2,338件のうち2,211件で、1秒以内に本人位置があります。
  - ほかの6ルールは必須条件がなく、Map の `position_change`・`position_hold` がきっかけになったものです。補助 Fact（`cover_available`、`uncleared_zone_ahead` など）はまだありません。
- `zone_id` は AIM-01・MOV-03 の補助 Fact なので、判定できるかどうかは変えません。`site_entry` をきっかけにするルールはまだありません。
- 不足 Fact は、位置の変化がきっかけで候補になった ADV-04 の `lurk_context_observed`（497）と DEC-04 の `enemy_spotted_count`（466）が大半です。
