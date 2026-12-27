# User Guide

このガイドは、配布版VALORANT AI CoachのGUI操作を説明します。開発用コマンドやE2E検証は
通常利用には必要ありません。

## ホーム画面

ホーム画面には主に次の操作があります。

- **録画を選択**: 解析する動画を選択します。
- **解析を開始**: 選択済み動画の解析を開始します。metadata取得成功後に有効になります。
- **選択した解析を再開**: 履歴で再開可能な項目を選んだ場合に有効になります。
- **選択した履歴を削除**: 選択した解析結果を削除します。
- **解析履歴（ダブルクリックで開く）**: 保存済み結果を開きます。
- **再生 / 一時停止** とseek bar: 選択した元動画をホーム画面で再生します。
- mode表示: `Mock AI / Mock HUD`、または現在のOpenAI modelかCodex CLIのモデル / 実HUDを表示します。
- メニューバーの **設定**: API、HUD、FFmpeg、data directory等を変更します。

## 非動画領域の履歴・統計ツール

メニューバーから **履歴・統計ツール** を開けます。検索・比較、統計、
レポート、設定プロファイル、API使用量の5つのタブがあります。

- 検索: 日付、Match、Rule、Category、評価ラベル、キーワードの組合せで50件ずつ検索
- 比較: 2 MatchのGOOD/IMPROVE/UNSCORED件数、Rule別件数、不完全状態を確認
- 統計: 期間・Category・Rule別の分布と傾向を確認（分母を明示）
- レポート: HTML/CSV/JSONで保存（結果画面の「レポート出力」からも可能）
- プロファイル: APIキーとデータ保存先を除く設定を作成・切替・インポート/エクスポート
- API使用量: 実際に取得したusageと、ユーザー設定単価からの推定費用を確認

各評価カードから **妥当 / 不適切 / 判断保留** とメモを保存できます。
これは利用者の意見であり、AIが保存した評価ラベル・Fact・根拠は変更しません。
詳細は[評価フィードバック](evaluation_feedback.md)を参照してください。

## 動画選択と動画情報

**録画を選択** からMP4 / MKV / MOV / AVI / WebMを選択できます。

選択後、ffprobeが動画を確認します。成功すると次の情報が表示されます。

- 解像度
- fps
- 長さ
- video codec
- 音声の有無
- ファイルサイズ

確認中は別の解析開始はできません。失敗すると **動画を開けません** ダイアログと
**動画メタデータを取得できませんでした** が表示されます。

## 解析を開始する

**解析を開始** を押すと進捗画面に移動します。

実AI設定でAPI keyを取得できない場合は **APIキーが必要です** と表示され、
解析は始まりません。Mock AIならAPI keyは不要です。Codex CLIを使う設定では、Codex CLIが
見つからないときと、ChatGPTのアカウントでログインしていないときに **Codex CLIを使えません** と
表示され、解析は始まりません。

進捗画面には次が表示されます。

- 現在の処理説明
- 0〜100%のprogress bar
- 最大200件までの画面内処理ログ
- **キャンセル** ボタン

キャンセルすると安全な区切りで停止を試みます。アプリ終了時に動画確認または解析が
動作中の場合も、終了確認後にbackground workerを止めてから閉じます。

## 履歴

履歴には作成時刻、元動画ファイル名、動画長、statusが表示されます。

ダブルクリックで保存済み結果を開きます。

### Resume

**選択した解析を再開** は、保存済みcheckpointとresume identityがあり、statusが
`analyzing`、`generating_clips`、`cancelled`、`failed`、`partial` のいずれか
である場合に有効になります。

再開時には元動画が現在も存在する必要があります。また、保存されたsource fingerprintと
設定fingerprintが現在の動画・設定と一致することが前提です。元動画が見つからない場合は
**解析を再開できません** と表示されます。

設定fingerprintにはアプリの版番号と実装も含まれます。アプリを更新すると、以前の版で途中まで
進めた解析は再開できず、前回の版と今の版が表示されます。動画を選び直して、最初から
解析してください。保存済みの結果はそのまま開けます。

完了済み解析は通常resume対象ではありません。

### Delete

**選択した履歴を削除** は確認後に次を削除します。

- SQLite上のそのmatchの解析データ
- そのmatchだけが参照している生成クリップ
- `matches\<match-id>` 配下の `analysis.json` と根拠フレーム等

**元の録画ファイルは削除しません。** UIにも
「元の録画ファイルは削除しません。この操作は取り消せません。」と表示されます。

## 結果画面

結果画面の見出しにはGOOD / 改善 / UNSCOREDの件数が表示されます。partial / failedでは
その状態も表示されます。

見出しの「画面表示」が「保存」より少ないのは、同じルールの評価を数件だけ選んで出すためです。
試合全体で判定するルールは、場面ごとの評価を1件にまとめて出します。すべての評価は
**レポート出力** で確認できます。

表示filterは次です。

- 評価（GOOD / 改善）
- GOOD
- 改善
- 要確認（低信頼）
- 診断: UNSCORED
- すべて
- category
- round

各cardには、利用可能な範囲でrule ID、category、round、decision source、confidence、
状況、根拠、理由、改善案、不足情報、採点しなかった理由等が表示されます。Fact IDや診断codeは、
「使った事実」や「採点しなかった理由」にマウスを重ねると出ます。

GOOD / IMPROVEでもconfidenceが0.75未満の場合は
**要確認: 信頼度0.75未満の参考評価です** と表示されます。

## GOOD / IMPROVE / UNSCORED

### GOOD

候補ルールについて、現在のevidence contractで肯定的な判定を出せた項目です。
「プレイ全体が完璧」という意味ではありません。

### IMPROVE

候補ルールについて、観測根拠から改善対象として判定された項目です。cardには改善案が
表示されます。

### UNSCORED

候補にはなったものの採点に必要な根拠を確定できなかった項目です。
**IMPROVEより悪い評価ではなく、採点しなかった状態**です。

現在のschemaではUNSCOREDに不足情報とreason codeが必要で、表示clipや改善案は持ちません。
reason codeには、たとえばvisual/HUD evidence不足、required Fact不足、曖昧な例外、
low confidence等があります。

### UNKNOWN / calibration_requiredとの違い

`unknown` はHUD / Visual等で値や状態を確定できなかった観測状態です。
`calibration_required` は実HUDの校正条件が満たされていないdiagnosticです。
どちらもGOOD / IMPROVE / UNSCOREDという評価ラベルそのものではありません。

## Evidence

cardの **根拠** は、評価が参照した時刻・Fact等を人が読める形にした表示です。

解析中には、AI/評価の再現性のため選択されたframeがlocalの
`matches\<match-id>\evidence` に保存されます。これは元動画全体とは別の抽出画像です。
画面情報を含むためprivacy-sensitiveになり得ます。

remote送信との関係は [Privacy / Data Guide](privacy_and_data.md) を参照してください。

## Clipと動画再生

GOOD / IMPROVEでclip生成が成功した項目には **根拠クリップを再生** が表示されます。
押すと結果画面のplayerでclipを再生します。

clipが見つからない場合は **クリップを再生できません** /
**クリップファイルが見つかりません** と表示されます。

### 元動画の場面を見る

**元動画で根拠の場面を見る（時刻）** を押すと、同じplayerで元の録画を根拠の時刻から再生します。
再生中の **この場面の頭から** で、その時刻に戻れます。

- 飛ぶ先は、保存した `evidence_range` の始まりです。使える範囲がないときは、根拠の中で一番早い
  時刻を使います。clipの表示範囲 `display_clip` は使いません。
- 根拠の時刻がない評価（多くのUNSCORED）では、ボタンが
  **元動画で Round N の始まりを見る（時刻）** になります。根拠の場面ではなく、Roundの始まりです。
- 元動画が見つからない、読めない、保存した時刻より短い、開くのに15秒以上かかるときは、
  その理由を表示します。保存した評価とclipは変わりません。

### clipの保存内容

生成clipは元動画のvideo trackと、存在するaudio trackを保持するようFFmpegへ要求します。
containerやQt backendの対応状況により再生可能trackは異なる場合があります。

## Audio track

動画に複数のaudio trackがある場合、再生画面にtrack選択が表示されます。選択したstream
indexは設定へ保存されます。

優先順位は概ね次です。

1. 保存済みpreferred trackが現在のmediaに存在する
2. container default
3. 先頭track

利用可能なtrack情報をplayer側で一致させられない場合、選択UIは無効になることがあります。

## 設定

メニューバーの **設定** では現在次を変更できます。

- Mock AI
- AIの呼び出し方（OpenAI API / Codex CLI）
- OpenAI APIキー
- OpenAIモデル
- Codex CLIのモデル
- Codex CLI（場所）
- HUD解析（Mock Round Package / 実HUD / 共通タイムライン（試験中））
- 共通タイムラインの素材設定
- Mockケース
- Visualプロファイル
- Visual Semantic
- Map選択
- Map検証用build
- Visual専用モデル
- HUDレイアウト
- FFmpeg
- FFprobe
- データ保存先
- 一時フレームを削除
- デバッグログ
- 再生する音声トラック（複数track等で必要な場合）

API key欄はpassword表示です。登録済みkeyを変更しない場合は空欄のまま保存できます。

### Codex CLIで採点する

「AIの呼び出し方」で **Codex CLI** を選ぶと、APIキーの代わりに、このコンピューターの
[Codex CLI](https://developers.openai.com/codex/cli) で採点します。ChatGPTの契約で使える枠を
使います。送る内容と結果の検査は、OpenAI APIのときと同じです。

1. Codex CLIをインストールする。
2. ターミナルで `codex login` を実行し、ChatGPTのアカウントでログインする。
3. 設定で **Mock AI** をオフにし、「AIの呼び出し方」を **Codex CLI** にする。
4. 「Codex CLI」は、ターミナルで `codex` と打って動くなら `codex` のままにする。動かない場合は
   場所を指定する。

- APIキーでログインしたCodex CLIは使いません。環境変数のAPIキーもCodex CLIへ渡しません。
- 初期設定のモデルは `gpt-6.2-sol`、考える深さ（effort）は high です。effortは変えられません。
- 開発用の録画1試合（19 Round）の採点で、1 Roundに1分半〜3分半かかり、Plusの5時間の枠を53%
  使いました。アプリは1 Roundずつ採点するので、試合1つで50分ほどになります。
- 枠を使い切ると、残りのRoundは失敗になります。枠が戻ってから、履歴で **選択した解析を再開** を
  押すと、失敗したRoundだけをやり直します。
- Codex CLIには、ファイル、コマンド、Webを使わせない設定で依頼し、会話の記録を残しません。
- 「API使用量」には、モデル名に `codex-cli` と付けて記録します。料金の推定には入りません。

### 実HUD

実HUDは校正済みlayout/templateや録画条件に依存します。設定画面で実HUDを選んだからと
いって全VALORANT動画が認識できるわけではありません。unsupported evidenceは推測で埋めず、
unknownとして扱う設計です。

詳細な校正作業は一般ユーザー向け必須手順ではありません。必要な場合のみ
[HUD integration](../HUD_INTEGRATION.md) を参照してください。

### 共通タイムライン（試験中）

録画全体から時計、生死、視点、スパイクなどを読み、Roundごとの正式な記録にまとめる解析です。
結果の正しさは独立した録画で確認できていません。既定の解析は変わりません。

- **素材が必要です。** 学習済みモデルや見本画像はアプリに含まれません。場所を書いたJSONを
  「共通タイムラインの素材設定」で指定します。ない場合、この解析は使えません。
- **AI採点は「Mock AI」の設定に従います。** オンの間はAIを呼ばず、AIが必要なルールは採点保留に
  なります。ほとんどのルールが採点保留です。オフにすると、実HUDと同じように、Roundごとの記録と
  画像を設定したモデルへ送って採点します。OpenAI APIでは利用料金がかかります。
- **対応する録画** は、1920×1080で時刻の単位が1/15360秒のもの（60fpsのMP4など）です。
  それ以外は理由を表示して断ります。
- **時間と空き容量:** 38分の録画で、Macでは約33分かかりました。同じ長さの録画に約12GBの空きが
  必要です。
- 途中で止めた解析は、履歴から続きを再開できます。録画か素材が変わっているときは再開を断ります。
- 履歴では「[試験中]」と付き、統計には含めません。

素材設定のJSONは次の形です。相対パスは、このJSONがあるフォルダから数えます。
`recording_catalog` は省略できます。指定すると、評価用に登録された録画の解析を断ります。
`knowledge_cache` に `enemy_outline_v2.npz` と `enemy_outline_v2.json` がないと、敵が見えた時刻は付きません（前の版の `enemy_outline_v1` は使いません）。ほかの解析は同じように進みます。

```json
{
  "schema": "timeline_assets_v1",
  "reader_config": "reader_config.json",
  "label_reference": "label_reference.png",
  "remote_hint": "remote_hint.png",
  "remote_duration": "remote_duration.png",
  "camera_hint": "camera_hint.png",
  "knowledge_cache": "knowledge_cache",
  "recording_catalog": "recording_catalog"
}
```

### Visual Semantic

Visual Semanticは候補画像をremote Vision APIへ送るopt-in機能で、既定OFFです。
現在のservice構築では、**実HUDかつMock AI OFF** の場合にのみadapterが有効になり、
API keyとVisual専用modelが必要です。

privacy制約は [Privacy / Data Guide](privacy_and_data.md) を確認してください。
