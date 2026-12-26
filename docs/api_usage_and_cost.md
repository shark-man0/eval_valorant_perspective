# AI API使用量・推定費用

## 目的・既存機能との関係

OpenAI Coachの実際に受け取った`response.usage.input_tokens/output_tokens`を記録する。Semantic Visionの既存予算管理は変更・重複実装しない。

## 保存モデル

SQLite`api_usage_events`。記録時刻、機能名、モデル、応答状態、実usage token数（欠損はNULL）、cache hit、repair attempt、retry attempt。送信内容・APIキー・画像・モデル出力全文は保存しない。Codex CLIでの採点は、モデル名に`codex-cli`を付けて記録する（APIの料金はかからないので、単価と一致させない）。cache hitは利用した応答キャッシュであり新規請求を意味しない。通信失敗でusageが取得できないときは費用不明であり、0円と断言しない。

## GUIと価格設定

「履歴・統計ツール」→「API使用量・費用」。単価はユーザーが`api_prices.json`で明示指定する。形式:

```json
{"prices":{"モデルID":{"input_per_million":1.0,"output_per_million":2.0,"currency":"USD"}},"monthly_budget":20.0}
```

数値は**形式説明用の仮値**であり公式価格ではない。単価未設定なら推定料金「不明」。実usageと概算を区別し、通貨が異なれば合算しない。月間予算は目安の警告のみ。強制停止や請求額の保証は行わない。月の境界はUTC基準。

## テスト・制約

`test_non_video_features.py`と`test_non_video_dialog.py`。usage有無、cache hit、エラー、再起動保持、単価欠損を検証。Semantic Visionを含め全課金を網羅する台帳ではない。ツール内の予算はユーザー提示の目安に限られる。

## 集計対象の限界

当月（UTC）と全期間の件数・推定額は、`api_usage_events`の全件をSQLで集計します。件数の
上限はありません。履歴の表は表示だけを250件ずつのページに分けており、合計には影響しません。

推定額は既知usageと既知単価による**部分合計**です。token数が欠けた記録（通信失敗など）と
単価未設定のモデルの記録は「費用不明」として件数を示し、0円とは数えません。キャッシュ利用は
新規請求ではないため、費用不明とは分けて数えます。過去の月の記録も、いま設定されている単価で
計算します。Total tokenは、入力・出力の両方が得られた場合のみ、その和として表示し、
片方でも欠ける場合は「不明」とします。

集計対象はこのアプリが記録できたOpenAI Coachの呼び出しだけです。Semantic Visionや、記録に
失敗した呼び出しは含みません。請求書やプラットフォームの利用明細が正本です。
