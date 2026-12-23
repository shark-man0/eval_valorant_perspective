# 確認済みの負のHUD効果を正式経路へ渡すオプション

`--formal-status-effects` は既定で無効。個別レビュー済みの元ネイティブ画像に限り、
確定Roundへ `tl-` の `status_effect` を追加する。FactBuilderの既存処理が
`disadvantageous_effect_active` を生成する。ルール定義、必須Fact、既存トリガーは
変更しない。状態異常だけでDEC-03のトリガーを作ることはない。

## 品質と適用範囲

レビュー元は、現在のRecordingCatalogで開発利用が許可された録画でなければならない
（DEVELOPMENT、または利用者の許可 `user_authorized_development_use` がある録画）。
外部フォントから作成した固定字形bankと既定の認識パラメーターを使い、全標本の
フルHD画像、元索引、タイムライン、確定Round、モデル出力を再照合する。
集計値だけを受け取る形式は使わない。

固定cohortの全候補を、予測閲覧前に固定したAI暫定または人手ラベルと比較する。
候補の正解は元の矩形ごとに判定し、別の場所の負の語で誤候補を救済しない。
候補適合率と「全候補が正しい正例フレーム」のWilson 95%下限が、
両方0.90以上でなければ全体を拒否する（[敵存在](reviewed_enemy_presence.md)と同じ基準）。
2語が並んだときに片方を見逃しても、「不利な効果を受けている」という主張は誤りに
ならない。見逃しは `missed` と `fully_read_frames`（全語を読めたフレーム）に残し、
その下限も報告する。見逃しがあるフレームは昇格させない。
この基準は、第1・第2バッチの採点後、第3バッチの取得前に決めた。
誤りを先に除外して品質を計算しない。UNKNOWNは別に数え、正式昇格から除く。
正例は物理試合群・Roundごとに最大1点とする。

過去の固定バッチと、事前に明示した追加バッチをすべて照合する。
追加確認でも先の標本を分母から外さない。バッチをまたぐ同一標本の再利用と、
同じ物理試合群・Round内の正例の重複を拒否する。学習分割が未割当でも、
catalogの同一試合は別々に数えない。
過去に予測を閲覧した標本の再利用は独立検証ではない。レビューはprovisional、
独立認定0件を明記し、成功しても未確認のフレームや別録画へ一般化しない。

品質を通過しても、各点には次の条件を要求する。

- 整数秒の元native PTS、source、索引、タイムライン、全画素が一致すること。
  再取得画像は新しい標本として保持し、画素が異なれば元標本の本人資格を使わない。
- 確定Roundの半開戦闘区間にあり、当該秒と次秒のSELF・ALIVE・ACTIVEがOBSERVED。
  当該秒が元native標本を参照していること。
- 同じ元native標本のCamera/Lifeが、証拠IDを持つ現在観測のSELF/ALIVE。
  複数仮説、持ち越し、推論、近傍秒の状態では置き換えない。

1 Roundあたり最大1 Eventとする。`affected_side=player` は本人HUDと本人観測が
揃った点だけに付ける。正確な効果名、継続時間、付与者、非検出時の不在は推測しない。
Eventには標本、画素、モデル、レビュー、索引、タイムラインの照合情報を残す。

## 実行

画像、PTS、モデル、暫定ラベル、source識別子、マニフェストはGit外に置く。
レビューschemaは `reviewed_negative_status_v1`。各ファイル参照は `{path, sha256}`。
`development_recordings`、各sourceの `bindings`（`index` と `rounds`）、
`batches`（`frozen_protocol`、`scoring_protocol`、`cohort`、`labels`、`label_pin`）を保持する。
ラベル固定証跡はモデル・cohort・採点手順のhashを結ぶ。
語名が読めず負の語群だけ判別できる場合は、可視語をUNKNOWNに保ち、別の
`visible_negative_family_top_to_bottom` に語群のラベルを記録する。
正確な語名が既知の場合は、その語と矛盾する語群ラベルを拒否する。

```sh
PYTHONPATH=src python -m valorant_ai_coach.application.timeline_evaluation evaluate \
  --timeline PRIVATE/timeline.json --output PRIVATE/status_evaluation --match-id DEV-STATUS \
  --database PRIVATE/app.db \
  --formal-status-effects --formal-status-review PRIVATE/status_review.json \
  --formal-status-catalog PRIVATE/catalog --formal-status-bank PRIVATE/font-bank
```

必要入力の不足、フラグなしの専用入力、`--no-promotion`・`--replay`との併用は拒否する。
既存Map・敵存在・設置などのオプションと併用できる。
`status_effect_promotion` に品質と昇格・棄権件数を残す。
正式候補の成立と有料APIによるGOOD/IMPROVE採点は別である。

## 実測状況

以前の固定45画像は正例24/24、Wilson下限0.8620で品質条件未達だった。
モデルと閾値を変えず、現在の字形調整・確認用の録画とは別のDEVELOPMENT 6試合から
12,078 native点を取得した。確定Roundごとに最大1正例と録画ごとに1対照を固定し、
10画像のAI暫定ラベルを予測閲覧前に確定した。追加の正例は4/4、対照は6点だった。

旧標本も含む27録画・55画像で再認識すると、正例28/28、誤候補0、見逃し0、
UNKNOWN候補0だった。候補適合率・正例フレーム全語正解のWilson下限はいずれも
0.8794で、目標0.90に届かず、実ローダーが拒否した。正式追加0件、条件付き35/44を
維持する。ここでの見逃しは選定した画像・対象7語の範囲であり、未確認時刻の再現率や
他の状態異常の不在を示さない。人手GT・独立認定は0件である。

この失敗結果は保持する。追加の開発用録画を確認する場合も、モデルと閾値を固定し、
新しいラベルを予測閲覧前に固定する。後続の開発測定は
[PR #236](https://github.com/shark-man0/eval_valorant_perspective/pull/236) に記録する。
実データの品質通過と既存トリガーへの
接続を確認するまでは、DEC-03を正式追加済みに数えない。

## マークを含む別バージョン

`word_scope=negative_words_with_marked_v1` をレビューmanifestで明示した場合だけ、
別の読み取り器 `MarkedStatusBadgeReader` を使う。フェイドのマークは、影響を受けた
人物の移動経路が敵に追跡される負の効果である。
[効果の説明](https://wiki.playvalorant.com/en-us/Vitality#Terror_Trails)。
日本語のTRAIN画像で実際に見える表記「マークした」を対象とし、別表記へ読み替えない。

既存の外部フォントbankを使い、字形一致0.90・他の全語との差0.08を両方満たす
明確な「マークした」だけを追加する。従来の7語の読み取り器・bank・既定値は変更しない。
本人・付与者・継続時間は候補から推測しない。

新モデルのfingerprintと語群は従来と異なる。旧7語の品質結果や、マークを対象外として
記録したラベルを流用して合格させない。新しい固定モデル・採点手順・ラベルに、
同じ `word_scope` と対応するhashが必要である。品質のWilson下限0.90、元画素、
現在のnative本人観測、確定Round、既存トリガーの条件は維持する。

録画の画面で確かめたところ、「マークした」は敵のフェイドのホーントやナイトフォールを
受けた側の画面に、残り時間のバーと一緒に赤い帯で出る。足元から伸びる赤黒い跡が
同時に見える画像があり、中央に「位置を特定（ホウント）」が出ている画像もあった。
利用者の判断（2026-12-23）で不利な状態に含める。位置が正確にバレているのに、
ポジションを変えずに打ち合うのは良くないためで、この方針はDEC-03の `human_policy` に加えた。

第1・第2バッチ（27録画・85画像、2026-12-15）は、候補34/34が正しく、全候補が正しい
正例フレームは31/31、全語を読めたフレームは29/31だった。候補のWilson下限0.8985、
全候補が正しいフレームの下限0.8897で、どちらも0.90に届かず拒否された。
