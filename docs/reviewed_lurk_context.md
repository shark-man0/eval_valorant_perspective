# 確認済みのラーク状況を正式評価へ渡すオプション

`--formal-lurk-context` は既定で無効で、`--formal-map-positions` と一緒に使う。
ADV-04（ラーク）の必須Fact `lurk_context_observed` を、次の状況を確認できた秒にだけ `true` で渡す。

> 本人の正式Map位置から、見えている味方（2人以上）のうち最も近い人まで、
> 参照地図上の直線距離で 20m（`MIN_NEAREST_ALLY_M`）以上ある。

これは「ラークを判断できる状況が観測された」という意味で、ラークしたか、それが良いか悪いかは
主張しない。20m は計測の前に固定した値で、録画に合わせて調整していない（2026-12-17、
利用者が距離で決める方式を選択）。歩く経路の長さではなく2Dの直線距離である。
味方の位置は、その秒の画素で地図との登録を確かめたもの（`per_frame_verified`）だけを使い、
本人の位置と同じ参照地図であることを確かめる。
ルール定義、必須Fact、トリガー、読み取りの閾値は変更しない。

## 味方がいないことの扱い

「味方が本人の地域にいない」は、読み取りの見逃しで簡単に作れてしまう。そこで、その秒の
ミニマップの切り出しを読み取り結果を見ずに目視でラベルし、次をすべて満たす画像だけを使う。

- ラベルした味方すべてを固定済みの読み取り器が見つけ、余分な読みもないこと（誤読0・見逃し0・UNKNOWN 0）。
- 判別できない領域（`unknown_boxes`）や画像全体の判別不能がないこと。

確認の母数全体で、7px 以内の一対一対応で数えたマーカー適合率の Wilson 95% 下限が 0.90 以上
であることも求める（[reviewed_ally_entry.md](reviewed_ally_entry.md) と同じ検査、スキーマは
`reviewed_lurk_context_v1`）。

## 共通タイムラインの条件

- その秒が確定Roundの戦闘区間内で、その秒と次の秒の SELF・ALIVE・ACTIVE が OBSERVED。
- 標本がその秒の `sample_refs` にあり、ネイティブの Camera/Life が現在観測の SELF/ALIVE。
- 同じ標本が正式Mapの位置Eventの親であること（その観測の座標を本人の位置に使う）。

1 Roundあたり最大1件。Factの `provenance_event_ids` は正式Mapの位置Eventを指す。

## 確認用の画像の選び方

`scripts/ally_entry/prepare_entry_review.py prepare-lurk` が、録画ごとに次を選ぶ。

- Roundごとに最大1枚：本人に正式Mapの位置があり、読み取り器が2人以上の味方を見て、
  最も近い味方が 20m 以上離れている秒（読み取りの正例）。順序は標本hashで決める。
- 録画ごとに1枚：20m 未満に味方がいる秒（対照）。

正例を多く含む選び方なので、無作為な母集団での精度や見逃し率は示さない。
入力の `OWN_POSITIONS.json` は、同じタイムラインを `--formal-map-positions` 付きで評価した
`evaluate_timeline(...).packages` を `reviewed_lurk.own_positions_from_packages` に渡して作る。
`--source` には参照地図の px/m も渡す（`RID=BUNDLE,DECODE,OVERLAY,OWN_POSITIONS,PX_PER_M`）。
以降のラベルと `pin` は味方進入の確認と同じ。

```sh
PYTHONPATH=src python -m valorant_ai_coach.application.timeline_evaluation evaluate \
  --timeline PRIVATE/timeline.json --output PRIVATE/new_evaluation --match-id DEV-LURK \
  --formal-map-positions ...（正式Mapの入力） \
  --formal-lurk-context --formal-lurk-review PRIVATE/lurk_review/manifest.json \
  --formal-lurk-catalog PRIVATE/catalog
```

JSONの `lurk_context_promotion` に品質と、見送りの理由ごとの件数を残す。
ラベルは AI_VISUAL の暫定で、人手GT・独立認定は0件。

## 開発確認と正式経路の実測（2026-12-17）

実装コミット `67fbf977a2a1f9d0279e4dcf3b69902a2e111659` で、DEVELOPMENT の12録画から44枚
（正例33・対照11）を選び、読み取り結果と正例・対照の区別を見ずに、画像の順番を混ぜてラベルした。

| 項目 | 結果 |
| --- | --- |
| ラベルした味方 / 判別不能の領域 | 155 / 2 |
| 正読 / 誤読 / 見逃し / UNKNOWN | 139 / 1 / 16 / 0 |
| 適合率の Wilson 95% 下限 | 0.961 |
| 全員を確認できた画像 | 30（正例21・対照9） |

下限は読んだマーカーの正しさで、見逃し（155人中16人）は含まない。見逃しや判別不能の
ある画像は使わないので、正例33枚のうち12枚は外れた。

開発用25試合・確定371 Round を、37ルールの計測のオプションにこのオプションを加えて再計測した。
オプションなしの37ルールは録画ごとの件数まで前回と一致し、ADV-04 が 98 Round のうち
16 Round（8録画）で `ready_for_api` になって 38/44 になった。16 Round のうち7 Round は1録画に
集中している。30枚の内訳は、昇格16、本人視点・生存の観測がそろわない8、20m 未満に味方6。
有料API採点は実行していない。ラベルは AI_VISUAL の暫定で、人手GT・独立認定は0件。

## 地域で決める案の結果（2026-12-17、採用せず）

最初は「本人と味方全員のZone名の地域（A/B/C）が異なる」で定義した。12録画で条件に合う画像は
1枚だけで（本人の正式Map位置548件のうちZone名が付くのは19件）、目視では全員正しかったが
Wilson 下限 0.439 で基準に届かなかった。本人側に callout の地域を使っても1 Roundにとどまる
ため、距離で決める方式に切り替えた。
