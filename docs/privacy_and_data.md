# Privacy / Data Guide

この文書は法的なPrivacy Policyではありません。現在の実装が技術的にどのデータを
ローカルへ保存し、どの情報をremote APIへ送信し得るかをユーザー向けに整理したものです。

## まず知っておくこと

- 元動画全体をOpenAI APIへuploadする実装ではありません。
- Mock AIではAI CoachのOpenAI API送信を行いません。
- 実AIでは選択されたtext dataとframe画像が、OpenAI API、またはCodex CLIを通してChatGPTへ
  送信され得ます。
- Visual Semanticは別のopt-in画像送信経路です。
- API requestでは `store=False` を指定しています。
- `store=False` を指定している事実を超えて、「外部で絶対に保存されない」とは
  このrepositoryから断定しません。
- selected frameには画面内のprivate informationが映り込む可能性があります。

## Localに保存するもの

標準data directory:

`%LOCALAPPDATA%\ValorantAICoach`

主な内容は次です。

| データ | 目的 |
| --- | --- |
| `settings.json` | アプリ設定。API keyは含みません。 |
| `app.db` | match、round package、evaluation、checkpoint、clip metadata等。 |
| `clips\` | GOOD / IMPROVE等で生成された根拠clip。 |
| `matches\<match-id>\analysis.json` | match単位の保存結果。 |
| `matches\<match-id>\evidence\` | 解析根拠として抽出・保存されたframe。 |
| `cache\ai\` | 検証済みAI結果JSONのcache。画像やAPI keyを保存する目的ではありません。 |
| `logs\` | rotation log。 |
| `temp\` | 一時処理data。既定では解析後に削除する設定です。 |
| `timeline-work\<match-id>\` | 共通タイムライン（試験中）の途中の画像と計測値（38分の録画で数GB）。解析が終わると削除します。中断した解析の分は、再開のために残り、履歴を削除すると消えます。 |
| `visual-semantic-budget.sqlite` | Semantic Visionを利用する場合のcall/result budget状態。 |

`settings.json` は標準SettingsStore（既定では `%LOCALAPPDATA%\\ValorantAICoach\\settings.json`）に残り、そこに設定された `data_dir` をDB、clip、match/evidence、cache、log、temp等のruntime保存先として使用します。

### 元動画

元動画はユーザーが選んだ元の場所に残ります。アプリは元動画へのpathを記録し、解析のため
読み取りますが、元動画全体をdata directoryへ複製する通常contractではありません。

### API credential

API keyは `settings.json` へ保存しません。

Windowsではkeyringを通してWindows Credential Managerへ保存します。保存済みcredentialが
取得できない場合に限り、`OPENAI_API_KEY` 環境変数をfallbackとして参照します。

API keyをlog、diagnostic、issue、support chatへ貼らないでください。

## Evidence frame

解析では評価根拠として一部frameを
`matches\<match-id>\evidence\` に保存します。

これはraw video全体とは別の抽出画像ですが、gameplay画面そのものなのでplayer name、
chat、minimap、overlay等を含む可能性があります。localで扱う場合もprivacy-sensitiveな
dataとして扱ってください。

履歴削除ではそのmatchのevidence directoryも削除対象になります。

## Remote: AI Coach

Mock AIをOFFにした実AIでは、OpenAI Responses APIへ主に次の情報を送信します。

- local pathを安定化したRound Package
- 選択された候補ruleとそのpolicy情報
- deterministic decisions / Factsに由来する構造化情報
- 選択されたevidence frame画像の、名前を隠した写し（AI Coach側は最大34枚。守りのRoundの開幕の2枚は、名前を隠したあとにミニマップだけを切り出して拡大したもの）
- Schemaに従うための要求情報

元動画全体を送信しません。text payloadではsource video pathをbasenameへ置き換え、
frame pathもremote用の安定名へ置き換えます。

OpenAI requestには `store=False` を指定します。

「AIの呼び出し方」でCodex CLIを選んだときも、送る情報は同じです。違いは次のとおりです。

- 送り先は、Codex CLIにログインしているChatGPTのアカウントです。送ったデータの扱いは、APIではなく
  ChatGPTの設定と規約に従います。
- 依頼の文章と画像は一時フォルダに書き出し、返事が来たら消します。Codex CLIには会話の記録を
  残さない指定（`--ephemeral`）をします。Codex CLI自身のログの内容は、このアプリでは管理しません。

## Remote: Semantic Vision

Visual Semanticは既定OFFのopt-in機能です。現在のservice構築では、実HUDを使用し、
Mock AIがOFFで、Visual Semanticを有効にし、API keyとVisual専用modelが設定されている
場合にremote adapterが作られます。

Semantic Visionでは選択されたframe画像の名前を隠した写し、対応timestamp、visible factを返すための
Schema/instructionが送信されます。こちらも `store=False` を指定します。

## Known privacy limitation: SEC-07

raw video全体は送りません。選択されたframe画像は、送る直前に写しを作り、名前を隠してから
送ります（`ai/image_privacy.py`）。PCに保存したevidence画像は変わりません。

隠すもの:

- キルフィードの名前（蘇生の行、出てくる途中の行、消えかけの上の行を含む。消えかけの行では武器も消えることがあります）
- 戦闘レポート、購入画面、スコアボード、エージェント紹介画面の名前
- 左下のチャット欄（消えかけの行を含む）、味方の一覧、観戦中のプレイヤー名
- 味方の頭上などに出る、白い小さな文字の名前（購入時間は、重なった名前と、印で途切れた名前も探します）
- 購入時間に味方の近くに出るカードの名前（薄い緑の文字と、カードの細い線から探します）
- スコアボードとその周りに透けて見えるカードの名前
- 左上に出るDiscordの名前、名前の横の札、アイコン、通知

採点に使うため、残すもの:

- キルフィードの顔、武器、ヘッドショットなどの印、チームの色、自分の黄色い枠
- 戦闘レポートのダメージと命中箇所
- HP、弾数、アビリティ、クレジット、スコア、残り時間、ミニマップ

**完全な匿名化ではありません。** 次のものは送る画像に残ることがあります。

- 明るい背景に重なった薄い名前、戦闘中に味方の足元などに出る白い名前の一部、とても小さい名前、白や薄い緑以外の色の名前
- 購入時間に味方の近くに出るカードのうち、ほかのカード、スコアボードの文字、画面の端などに
  重なって、一部だけ見えている名前
- 上に挙げた場所以外に出る、ほかのアプリの表示
- プレイヤーカードの絵や称号

購入時間とスコアボードの表示中は、名前を残さないことを優先するため、背景の一部、
味方のカードの所持品、スコアボードのRoundの勝敗の印も隠れます。残り時間と場所の名前は残します。
照準の中心、キルフィード、与えたダメージは、名前と重なっていても残します。
ミニマップの上では、カードの名前を隠す帯が地図や印にかかることがあります。

ミニマップに重なったDiscordの名前を隠すと、その下の地図は少しぼけます。Discordの表示を
消すか、ミニマップから離しておくと、名前も送られず、地図もそのまま使えます。

16:9でない画像と読めない画像は、名前の場所を決められないため送りません。

設定画面の上の説明にも、画像を送ることと、名前が残りうることを書いています。

画像を送りたくない場合は、Mock AIをONにするとAI CoachのOpenAI送信を避けられます。Semantic Visionもremote画像送信を
避けたい場合はOFFのまま使用してください。

この制約の技術的な正本は [Security review](security_review.md) のSEC-07です。

## 自動的には共有しないもの

現在の通常remote AI経路／diagnostic policyから、次を「そのまま自動共有する」設計では
ありません。

- raw source video全体
- `app.db`
- `settings.json`
- OS credential store内のAPI key
- application log全体
- Validation Pack
- arbitrary local files

ただし、selected frame内に視覚的に含まれる情報は前節のSEC-07の対象です。

## Diagnostics

source/support向けdiagnostic bundleはallowlist-onlyです。含み得るのは次です。

- sanitized `manifest.json`
- sanitized `performance.json`
- sanitized `dependency_snapshot.json`
- bounded/redacted `recent.log`

policy上除外するもの:

- raw video
- screenshots / HUD crop
- Validation Pack
- database
- full environment dump
- API credentials
- raw API response
- private profile image
- arbitrary user files

diagnostic生成機能が除外しているfileを手動で追加しないでください。
詳しくは [Observability](observability.md) を参照してください。

## Delete

GUIの **選択した履歴を削除** は、そのmatchのDB data、unshared clip、
`matches\<match-id>` 以下のanalysis/evidenceを削除します。元動画は削除しません。

## Upgrade / Uninstall

Installer upgradeではapplication filesを更新しますが、
`%LOCALAPPDATA%\ValorantAICoach` はInstaller管理外なので保持されます。

Uninstallもapplication binaries / shortcutを削除しますが、user dataは既定では残します。
API credentialもInstallerのuser data削除対象ではありません。

完全削除を行いたい場合、この文書ではrecursive delete commandを提示しません。
まずアプリ内の履歴削除を使い、残っているsettings、DB、clip、evidence、credentialの必要性を
確認してください。組織管理環境では管理者方針に従ってください。

配布contractの正本は [Windows distribution](windows_distribution.md) です。

## Backupの考え方

解析履歴を保持したい場合は、アプリを終了してからdata directory全体をバックアップ対象として
扱うのが最も分かりやすい方法です。ただしAPI keyはdata directoryではなくOS credential
storeにあるため、data directoryのcopyだけでcredentialまでbackupされるわけではありません。
