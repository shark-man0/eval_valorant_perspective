# 確認済みのラーク状況を正式評価へ渡すオプション

`--formal-lurk-context` は既定で無効で、`--formal-map-positions` と一緒に使う。
ADV-04（ラーク）の必須Fact `lurk_context_observed` を、次の状況を確認できた秒にだけ `true` で渡す。

> 本人の正式Map位置の地域（Zone名が示すサイト A/B/C）と、見えている味方（2人以上）の
> 地域がすべて異なる。

これは「ラークを判断できる状況が観測された」という意味で、ラークしたか、それが良いか悪いかは
主張しない。地域は既存のZone名（`zone_role`）だけから読み、距離の閾値は新しく作らない。
mid・スポーン・不明のZoneは地域なしとして扱い、本人か味方のどちらかが地域なしなら見送る。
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
- 同じ標本が正式Mapの位置Eventの親で、同じ秒に正式の `zone_id` があること。

1 Roundあたり最大1件。Factの `provenance_event_ids` は正式Mapの位置Eventを指す。

## 確認用の画像の選び方

`scripts/ally_entry/prepare_entry_review.py prepare-lurk` が、録画ごとに次を選ぶ。

- 確定Roundごとに最大1枚：本人に正式Mapの地域があり、読み取り器が2人以上の味方を見て、
  そのすべてが別の地域にある秒（読み取りの正例）。順序は標本hashで決める。
- 録画ごとに1枚：味方が本人と同じ地域にいる秒（対照）。

正例を多く含む選び方なので、無作為な母集団での精度や見逃し率は示さない。
入力の `OWN_REGIONS.json` は、同じタイムラインを `--formal-map-positions` 付きで評価した
`evaluate_timeline(...).packages` を `reviewed_lurk.own_regions_from_packages` に渡して作る。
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
