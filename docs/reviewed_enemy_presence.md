# 確認済みの敵存在を正式評価へ渡すオプション

`--formal-enemy-presence` は既定で無効。元画素と暫定ラベルを照合済みの
ミニマップ観測点に限り、確定Roundへ `tl-` の `enemy_spotted` を追加する。
既存のFactBuilderが `enemy_spotted_count` を生成し、DEC-04の既存条件へ渡す。
ルール定義、必須Fact、判定条件は変更しない。

## 適用範囲

- 最新RecordingCatalogですべてのレビュー元がDEVELOPMENTであること。
- 事前固定したモデル・パラメーター・公式画像・読み取り実装を再現すること。
  このオプションは `EnemyPortraitParameters(similarity_min=0.84)` を使う。
  開発用検証器の既定パラメーターは変更しない。
- 予測を伏せて固定したラベルを使い、全標本の元ネイティブ全画面から再計測すること。
  候補を正解中心へ8px以内で一対一対応させる。UNKNOWNは未確定として残す。
  候補適合率と「全候補が正しい正例フレーム」のWilson 95%下限を両方0.90以上とする。
  モデル正例はsource・Roundごとに最大1点。誤候補を消してから品質を計算しない。
- 品質確認を通っても、正式に使えるのは実際にレビューされ、全候補が正解かつ
  UNKNOWN候補を含まない観測点だけ。未確認の時刻や別録画には一般化しない。
- source、タイムライン、ネイティブ標本、索引、地図登録、参照画像、全画素を照合する。
  索引にある整数秒の元PTSだけを使い、近傍フレームや補間で置き換えない。
- 確定Roundの半開戦闘区間内で、前後の秒のSELF・ALIVE・ACTIVEがすべてOBSERVEDで
  あること。元のネイティブCamera/Lifeも、証拠IDを持つ現在観測のSELF/ALIVEであること。

1 Roundあたり最大1 Event、`count=1`という存在の下限だけを渡す。
複数肖像が見えても、敵チームの総人数や人物の同一性は主張しない。
非検出から不在や `enemy_lost` を作らない。視認の継続時間も補わない。
Eventはモデル・レビュー・索引・画素のhashと標本参照を保持する。

## 開発確認（2026-12-14）

固定した厳格設定を、新しい126枚・63 Round・11録画で確認した。
全126枚で元の全画素を再現し、AIの暫定ラベルを予測閲覧前に固定した。
正検出63、誤検出0、見逃し12、UNKNOWN候補0。
全候補が正しい正例フレームは63/63で、両方のWilson 95%下限は0.9425だった。

現在の閾値調整に使った13録画とは別だが、この11録画は以前の読み取り器の開発で
使用済みであり、Roundも過去の全作業から独立していない。モデル正例と対照を選んだ
標本なので、無作為な母集団の再現率でもない。人手GT・独立認定は0件。
以前の失敗結果とラベルは保持し、新設定の確認結果で上書きしない。

## 入力と実行

画像、PTS、ラベル、sourceのhash、各マニフェストはGit外に保存する。
レビューのschemaは `reviewed_enemy_presence_v1`。以下を保持する。

- `label_source`、`status=provisional`、`independently_qualified=0`。
- `development_recordings`（IDからsource SHAへの対応）。
- `frozen_protocol`、`scoring_protocol`、`cohort`、`labels`、`label_pin`。
  各参照は `{path, sha256}`。ラベル固定の証跡もcohortとprotocolのhashを結ぶ。
- `bindings`：各sourceの `index`、`report`、`rounds`、`atlas` を同形式で参照する。
- `frames_directory`：cohortの番号に対応する元全画面 `native-NNN.png` を格納する。

集計済みの正解数だけを渡す形式は受け付けない。読み取り器を再実行し、
固定cohortの出力と画素を照合してから品質を再計算する。

```sh
PYTHONPATH=src python -m valorant_ai_coach.application.timeline_evaluation evaluate \
  --timeline PRIVATE/timeline.json --output PRIVATE/new_evaluation --match-id DEV-ENEMY \
  --database PRIVATE/app.db \
  --formal-enemy-presence --formal-enemy-review PRIVATE/quality_manifest.json \
  --formal-enemy-catalog PRIVATE/catalog --formal-enemy-assets PRIVATE/verified-official-assets
```

`--formal-map-positions` など既存のオプションと併用できる。
`--no-promotion` や `--replay` との併用、入力不足、フラグなしの専用入力は拒否する。
JSONの `enemy_observation_promotion` に品質と昇格・棄権件数を残す。
正式評価の候補になっても、判断時の根拠が不足すれば従来どおりUNSCOREDとする。
