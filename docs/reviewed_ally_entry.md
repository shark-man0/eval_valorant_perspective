# 確認済みの味方サイト進入を正式評価へ渡すオプション

`--formal-ally-entry` は既定で無効。開発用の味方マーカー読み取り
（[ALLY_ENTRY_READER.md](ALLY_ENTRY_READER.md)、`development_ally_marker_reader_v3`）が出した
進入候補のうち、両端の画像を個別に確認できたものだけを、確定Roundの `tl-` の
`ally_entry_start` にする。既存のFactBuilderが `ally_entry_active` を作り、TEAM-02・ADV-05 の
既存条件へ渡す。ルール定義、必須Fact、トリガー、読み取りの閾値は変更しない。

## 適用範囲

- 最新RecordingCatalogで、レビュー元がすべてDEVELOPMENTであること。
- 読み取りのパラメーター（`MarkerParameters` のSHA）と、`ally_entry` の実装ファイルのhashが、
  ラベルを固定する前に記録したものと同じであること。
- 対象の録画のバンドルにある**すべての進入候補**の両端（最後のサイト外・最初のサイト内）を
  確認の母数に入れること。誤った候補を先に除いてから品質を計算しない。
- 各画像は canonical pass の元のミニマップ切り出しで、バンドルに記録した画素hashと一致すること。
  固定した読み取り器をその画素で再実行し、採点するマーカーがすべて再現されること。
- 味方マーカーの中心と肖像の区別（同じ味方には同じキー）を、読み取り器の出力を見る前に
  付けて固定すること。判別できない領域は UNKNOWN とし、正解にも誤りにも数えない。
- 7px 以内の一対一対応で数えたマーカー適合率の Wilson 95% 下限が 0.90 以上であること。

品質を満たしても、正式に使えるのは、両端のマーカーがどちらもラベル済みの味方に一致し、
両端で同じ肖像キーだった進入だけ。確認していない時刻・録画・候補には広げない。

さらに、共通タイムラインで次をすべて満たす必要がある。

- 両端の秒が同じ確定Roundの戦闘区間内にあること。
- 両端とも、その秒と次の秒の SELF・ALIVE・ACTIVE が OBSERVED であること。
- 両端の標本がその秒の `sample_refs` にあり、ネイティブの Camera/Life が現在観測の SELF/ALIVE であること。

1 Roundあたり最大1件（最初の進入）だけを渡す。進入の瞬間は補間せず、
`crossing_interval_sec` に [最後のサイト外, 最初のサイト内] を残す。
戦術的な意図、味方の人物・エージェント、人数、移動経路は主張しない。

## 入力と実行

画像、ラベル、バンドル、hash、各マニフェストはGitの外に置く。

1. 対象録画ごとに、`scripts/ally_entry/detect_recording.py` を `--fixtures` と
   `--overlay-out PRIVATE/overlay.npy` を付けて実行する。
2. `scripts/ally_entry/prepare_entry_review.py prepare` で新しい非公開ディレクトリを作る。
   元の切り出し `crop-NNN.png` と、読み取り結果を描かない格子付きの `sheet-NNN.png` ができる。
3. `sheet-NNN.png` だけを見て `labels_template.json` を埋める（AI_VISUAL、暫定）。
4. `prepare_entry_review.py pin` でラベルを固定し、`manifest.json` を作る。
5. 評価に渡す。

```sh
PYTHONPATH=src python -m valorant_ai_coach.application.timeline_evaluation evaluate \
  --timeline PRIVATE/timeline.json --output PRIVATE/new_evaluation --match-id DEV-ALLY \
  --formal-ally-entry --formal-ally-review PRIVATE/review/manifest.json \
  --formal-ally-catalog PRIVATE/catalog
```

既存の `--formal-map-positions`・`--formal-enemy-presence` などと併用できる。
`--no-promotion` や `--replay` との併用、入力不足、フラグなしの専用入力は拒否する。
JSONの `ally_entry_promotion` に品質と昇格・棄権の件数を残す。

ラベルは AI_VISUAL の暫定で、人手GT・独立認定は0件。

## 開発確認と正式経路の実測（2026-12-17）

実装コミット `005b2093d3c8d877b741e940812bcf4d80e151b2` で、カタログで DEVELOPMENT の12録画を
凍結済みの設定で読み直した。観測・候補・棄権は 2026-12-11 の v3 の結果と一致し、進入候補は24件。
候補が0件の3録画は確認する画像がないので含めず、残り9録画の全24候補の両端48枚を確認した。

| 項目 | 結果 |
| --- | --- |
| ラベルした味方マーカー | 178（UNKNOWN 0） |
| 正読 / 誤読 / 見逃し | 167 / 2 / 11 |
| 適合率の Wilson 95% 下限 | 0.9579 |
| 両端で同じ味方と確認できた進入 | 20 / 24 |

残り4件は前後で別の味方に見えたため外した。ラベルは固定後に直していない。
ただし、ラベルの前に 2026-12-12 の開発メモ（取り違えの疑い2件・重なり2件の診断）を
読んでいたので、完全に予備知識のないラベルではない。48枚は候補が出た場面だけで、
過去の開発で使った録画であり、未知の試合での精度や進入の見逃し率は示さない。

開発用25試合・確定371 Round を、既存の設置・音・セーブ予算・Map・敵存在のオプションに
このオプションを加えて再計測した。オプションなしの35ルールはルール別の件数まで 2026-12-14 と一致し、
TEAM-02・ADV-05 が新たに成立して 37/44 になった（どちらも7 Roundで `ready_for_api`）。
確認済み20件のうち昇格7件、棄権13件（本人視点・生存の観測が両端でそろわない12件、
ネイティブの本人視点が現在観測でない1件）。有料API採点は実行していない。
