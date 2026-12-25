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

## 新しい録画を自動で取り込む（段階3）

`scripts/learning/auto_intake.py` は、カタログに登録された開発用の録画のうち、サイクルに要る入力がまだない録画を見つけて、動画の読み取りから順に作ります。新しく使える録画が増えたときだけ、最後に自動改善サイクルを1回動かします。

```sh
python scripts/learning/auto_intake.py plan --config auto_intake_PRIVATE.json     # 録画ごとの段階の状態
python scripts/learning/auto_intake.py run --config auto_intake_PRIVATE.json      # 足りない段階を作り、サイクルを動かす
python scripts/learning/auto_intake.py status --config auto_intake_PRIVATE.json   # 動いている実行の進み具合
python scripts/learning/auto_intake.py stop --config auto_intake_PRIVATE.json     # 今の段階が終わったら止める
python scripts/learning/auto_intake.py run --config auto_intake_PRIVATE.json --stages tones --cycle never  # 決めた段階だけ
```

ほかの重い処理に Mac を譲るときは `stop` を使います。今動いている段階が終わったところで止まり、次の `run` で続きから進みます。すぐに止めたいときは、実行中のプロセスに SIGTERM を送ります。動いていた段階はその場で止まり、失敗の回数には数えません。

段階は設定ファイルに書いた順に、録画ごとに進めます。次の4つは組み込みです。独立評価と同じ共通タイムラインを、開発用として動かします。

| 段階 | 作るもの |
| --- | --- |
| `acquisition` | `runs/<録画>/acquisition/`（動画のデコードと画面の読み取り。途中で止まってもチェックポイントから続ける。大きな JSON は gzip で残す） |
| `camera_panel` | `runs/<録画>/camera_panel_PRIVATE.json` |
| `spike_icon` | `runs/<録画>/spike_icon_PRIVATE.json` |
| `decimal_timer` | `runs/<録画>/decimal_timer_PRIVATE.json` |

音の特徴など、ほかの入力はコマンドの雛形として設定に書きます。書き方は `valorant_ai_coach.learning.intake` の先頭にあります。段階は、作るファイルがすべてそろっていれば済んだものとして扱います。手で作った既存のファイルもそのまま使うので、同じ録画を読み直すことはありません。

決まりごとは次のとおりです。

- 対象はカタログの `learning_view` が渡す開発用の録画だけです。FINAL_HOLDOUT は除き、段階を始める前に毎回カタログで開発用に使えるか確かめます。
- 同時に動くのは1つだけです。動いている間にもう一度起動すると、何もせずに終わります。
- ディスクの空きが `min_free_gb`（既定 12GB）より少ないと、次の段階を始めずに止まります。
- 失敗した段階は、次の実行で `max_attempts` 回まで試し直します。その録画だけが待ち、ほかの録画は先に進みます。
- macOS では、実行中は `caffeinate` でスリープを抑えます。ふたを閉じると止まるので、電源につないでふたを開けておきます。止まっても、次の実行で済んだ段階を飛ばして続きから進みます。
- 実行のたびに `<workspace>/intake/` に記録が残ります。`status.json`（進み具合）、`intake.log`（段階ごとの開始と終了）、`intake_latest.md`（日本語の要約）、`stage_logs/`（段階ごとの出力）です。
- `<workspace>/intake/development_policy_PRIVATE.json` に、対象の録画すべてを許可する開発用のポリシーを書きます。サイクルの設定の `temporal_thresholds.policy` にこのファイルを指定すると、新しい録画も書き出しに使えます。
- Round・Life・Camera の閾値調整には正解ラベルが要ります。ラベルのない録画は、サイクルの報告で「入力がそろっていない録画」に載ります。

### 毎日決まった時刻に動かす（macOS）

`launchd` は LaunchAgent の設定を画面に出すだけで、入れはしません。入れるかどうかは利用者が決めます。

```sh
python scripts/learning/auto_intake.py launchd --config auto_intake_PRIVATE.json --hour 3 --max-hours 20 \
  > ~/Library/LaunchAgents/com.valorant-ai-coach.auto-intake.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.valorant-ai-coach.auto-intake.plist
```

止めるときは次のコマンドです。

```sh
launchctl bootout gui/$(id -u)/com.valorant-ai-coach.auto-intake
rm ~/Library/LaunchAgents/com.valorant-ai-coach.auto-intake.plist
```

毎日3時に1回起動し、20時間を過ぎたら次の段階を始めずに終わります。終わらなかった分は翌日の実行が続けます。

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

1. 録画ごとに保存済みの取得結果（`acquisition/timeline_PRIVATE.json[.gz]`）から、候補の閾値でタイムラインの書き出しをやり直します。動画のデコードはしません。結果は録画と閾値の組ごとに、1秒ごとの3つの状態だけを保存し（書き出しそのものは1本 1.5〜2 GB あるので消します）、同じ組は計算し直しません。書き出しに使うコード（`temporal`・`hud`・`knowledge`・`maps` と閾値の定義）や補助の結果が変わると、保存した状態は使わずに書き出し直します。古いコードの結果と新しいコードの結果を混ぜて比べないためです。
2. 正解ラベルのある秒で、Round・Life・Camera の答えを比べます。`UNSURE` は数えません。`OUT_OF_ROUND` と `NA` の秒で何かを断定したら誤りとして数えます（独立評価の採点と同じ約束）。
   状態は秒の頭の画面で決め、正解は秒の真ん中の画面で付けています。その間に場面が切り替わり、次の秒では正しく答えている誤りは「切り替わりの0.5秒の差」として別に数え、報告の「誤判定の内訳」に分けて載せます。誤りの数には含めたままなので、閾値の選び方と採否の基準は変わりません（2026-12-25、このままにすると決めた扱い）。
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
