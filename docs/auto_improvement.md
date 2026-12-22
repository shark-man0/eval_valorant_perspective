# 自動改善サイクル（開発用の録画が増えるほど認識器を良くする）

開発用の録画を録画カタログに登録したあと、1つのコマンドで、認識器の学び直しと閾値の調整、検証用の録画での採否、報告までを行います。採用するのは開発用の版だけです。正式な認識器への切り替えは、これまでどおり利用者の承認で行います。

```sh
python scripts/learning/auto_cycle.py --config auto_cycle_PRIVATE.json --plan   # 使える録画と足りない入力
python scripts/learning/auto_cycle.py --config auto_cycle_PRIVATE.json          # 1サイクル実行
python scripts/learning/auto_cycle.py --config auto_cycle_PRIVATE.json --rollback spike_site_audio
```

採用中の版を開発用の録画に使うとき（いまは `spike_site_audio` だけ）は、次のように実行します。

```sh
python scripts/learning/auto_cycle.py --config auto_cycle_PRIVATE.json --apply spike_site_audio --out OUT
```

設定ファイルはリポジトリの外に置きます。書き方は `scripts/learning/auto_cycle.py` の先頭にあります。結果は `<workspace>/reports/auto_cycle_latest.md` と `.json` に出ます。

## 流れ

1. 録画カタログの `learning_view` から、開発に使ってよい録画を読みます。TRAIN・VALIDATION・DEV_COMPARISON の割り当ては、物理試合ごとに最初に決まったものを使い、変えません。
2. 入力がそろっていない録画は「入力がそろっていない録画」として報告に載せ、使いません。
3. 各認識器を TRAIN の録画だけで学習・調整します。
4. 候補と、いま採用している版の両方を、同じ VALIDATION の録画で測ります。採否はこの数字だけで決めます。DEV_COMPARISON は報告に載せるだけです。
5. 採用した版の中身は `<workspace>/active/<認識器>.json` に書きます。不採用なら前の版のままです。
6. 設定で `curve_sizes` を指定すると、学習に使う試合数を変えたときの VALIDATION の正答率（学習曲線）も報告します。

## 守っていること

- FINAL_HOLDOUT の録画は、行の中身にかかわらず読みません。混ざっていれば実行を止めます。
- QUALIFICATION の録画は、利用者が開発利用を認めたものだけがカタログから渡されます。
- 採否の判定は VALIDATION の指標しか読みません（`GatePolicy`）。
- VALIDATION か DEV_COMPARISON の録画で学習済みの版は、比較の基準にしません。既存の版（`baseline_model` など）がそうなら登録せず、いま採用中の版がそうなら外して（RETIRED）、報告に理由を書きます。
- 正式な認識器への切り替えは `ModelRegistry.promote_formal` で、未露出の録画での評価と承認者の記録が要ります。
- 調整した閾値は、開発用の実行で明示したときだけ使われます。独立評価の経路は調整値を受け付けません。

## 採用した音の版を開発用で使う

2026-12-23 に、利用者が開発用での利用を承認しました。`--apply spike_site_audio` は、登録簿で採用中の版を読み、入力がそろった開発用の録画すべてに使います。結果は `spike_audio.py run` と同じ形式の Round 表（`spike_audio_rounds_PRIVATE.csv`）と要約です。

- 使う録画は録画カタログの `learning_view` が渡すものだけです。FINAL_HOLDOUT と、開発利用を認めていない録画は使いません。
- Round 表の `audio_model` 列と要約に、使った版の名前が残ります。`timeline_evaluation evaluate --spike-plant` に渡すと、報告の `spike_plant_promotion.audio_models` にも残ります。
- 入力がそろっていない録画は `pending` に理由を付けて出します。
- 採用中の版がなければ止まります。
- `--rollback` で前の版に戻すと、`active/` の写しも前の版に変わります。採用中の版がなくなったときは写しを消します。
- これは開発用の利用です。正式な認識器への切り替えには、これまでどおり未露出の録画での評価と承認が要ります。

## 対象の認識器

| 名前 | 何が変わるか | 正解に使うもの | 採否の条件 |
| --- | --- | --- | --- |
| `spike_site_audio` 設置サイト（音） | 音の大きさと距離の表、判定の余裕（margin） | ミニマップで分かった設置サイト（金アイコン、防衛側の印） | 正答率が 0.005 以上上がり、適合率が下がらない |
| `temporal_thresholds` Round・Life・Camera | `config/tunable_parameters_v1.json` に挙げた閾値 | フレームの正解ラベル（Claude の目視の暫定正解を含む） | 3領域の平均正答率が 0.005 以上上がり、誤判定率が上がらない |
| `portrait_identity` 上部バーの顔からエージェント特定 | 既存の継続学習（`docs/continual_learning.md`） | アビリティ HUD の弱ラベル | 既存のゲートのまま |

### Round・Life・Camera の閾値

認識器そのものは人が組んだ共通タイムラインのままです。`config/tunable_parameters_v1.json` に、変えてよい閾値と試す値を挙げています。既定値はコードの値で、コード側の値と食い違うと読み込みを止めます。

1. 録画ごとに保存済みの取得結果（`acquisition/timeline_PRIVATE.json[.gz]`）から、候補の閾値でタイムラインの書き出しをやり直します。動画のデコードはしません。結果は録画と閾値の組ごとに、1秒ごとの3つの状態だけを保存し（書き出しそのものは1本 1.5〜2 GB あるので消します）、同じ組は計算し直しません。
2. 正解ラベルのある秒で、Round・Life・Camera の答えを比べます。`UNSURE` は数えません。`OUT_OF_ROUND` と `NA` の秒で何かを断定したら誤りとして数えます（独立評価の採点と同じ約束）。
3. 書き出しは設定の `workers` の数だけ並べて動かせます。書き出しのたびに元の録画のハッシュを計算し直すと遅いので、パス・大きさ・更新時刻が変わっていないファイルは、同じ実行の中で一度だけ計算します。
4. 閾値を1つずつ候補の値に変え、TRAIN で「正解の数 − 2 × 誤りの数」が増える値を残します。これを最大2周繰り返します。誤りを棄権より重く数えるのは、誤判定を増やさないためです。

正解ラベルの CSV は `recording_id, second, round, life, camera` の列を持ちます。`label_source` と `status` の列があれば、そのまま残します。2026-12-10 の利用者の決定で、Claude が認識器の出力を見ずに目視で付けた暫定正解（`label_source=claude_visual`、`status=provisional`）を開発用の録画の調整に使えます。正解ラベルのない録画は、報告の「入力がそろっていない録画」に載ります。

採用した閾値を開発用の書き出しで使うときは、次のように指定します。

```sh
python -m valorant_ai_coach.temporal.application export ... \
  --tuned-parameters <workspace>/active/temporal_thresholds.json
```

出力先に `tuned_parameters_PRIVATE.json` として使った閾値の写しが残ります。

## 新しい閾値を調整の対象に足すとき

1. コードの閾値をモジュールの定数にします（関数の既定引数のままだと、実行時に差し替えられません）。
2. `config/tunable_parameters_v1.json` に、名前、モジュール、定数名、型（`int`・`float`・`fraction`）、既定値、試す値、影響する領域を足します。既定値は試す値に含めます。
3. `tests/unit/test_auto_improvement.py` の宣言とコードの一致を確かめるテストが通ることを確認します。
