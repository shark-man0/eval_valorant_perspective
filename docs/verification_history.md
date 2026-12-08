# 検証記録の要点

これまでの調査・検証・レビューの記録は [docs/archive/](archive/README.md) に移しました。
この文書は、同じ主題の記録が複数あったもの（43件）の要点を主題ごとにまとめた正本です。
数値や判断の根拠を確かめるときは、各項目のリンク先の原文を読んでください。原文の内容は変えていません。

現行の仕様・手順は、[README.md](../README.md) と [FILES.md](../FILES.md) が案内する文書を参照してください。

## 計画と全体レビュー

- 初期の実装計画は、ZIP 内の `schemas/`、`config/`、`tests/cases/` を正本として保持し、HUD 座標だけを未確定にして Mock Round Package で本番と同じパイプラインを通す方針でした。実装は 8 段階（Schema 読み込み、決定論 Rule Engine、38 ケース評価、FFmpeg/OpenCV/SQLite、OpenAI API、Round 統合、PySide6 UI、PyInstaller）で、Windows での exe 確認は Windows 環境で行う前提です。原文: [IMPLEMENTATION_PLAN.md](archive/IMPLEMENTATION_PLAN.md)
- Claude と Gemini による外部レビューの反映内容は、引き続きルートの [REVIEW_FIXES.md](../REVIEW_FIXES.md) が正本です。

## HUD

- HUD v2 パッチへの外部レビュー反映（責務境界、spectator 検出契約、confidence の意味の分離など）は、ルートの [HUD_REVIEW_FIXES.md](../HUD_REVIEW_FIXES.md) が正本です。
- 2026-09-28 のレビュー 8 項目の修正（round_start 欠落時の部分ラウンド保持、スコア/バナーと Feed の時間窓結合、smoke の断定回避、長時間録画の分割抽出、死亡・状態異常の重複抑止、ラウンド境界の半開区間化など）は実装と回帰テストの記録で、実録画での認識精度を保証するものではありません。原文: [HUD_REVIEW_IMPLEMENTATION_20260928.md](archive/HUD_REVIEW_IMPLEMENTATION_20260928.md)
- 2026-10-01〜10-02 の Windows E2E 上流診断では、Spectator の自己照合不一致、Weapon/Ammo の識別、panel 位置変更時の誤 absence、geometry と identity の分離を順に修正しました。原文: [HUD_DIAGNOSTICS_REVIEW.md](archive/HUD_DIAGNOSTICS_REVIEW.md)
- 値読み取り（HP、armor、弾数、timer、score など 13 欄）は、clean run で live 観測 166 件に対して値が 0 件でした。原因は読み取り器の前処理と注釈の誤りで、注釈は画素に照らして直す必要があります。原文: [hud_value_reader_review.md](archive/hud_value_reader_review.md)、数値: [hud_numeric_transfer_metrics.json](archive/hud_numeric_transfer_metrics.json)
- 数字読み取りの安全性レビューでは、注釈 hash の数え方の誤りを正し（重複を除いた件数は 274/298/322 ではなく 268/291/315）、Ammo の holdout を凍結して評価しました。原文: [hud_numeric_safety_review.md](archive/hud_numeric_safety_review.md)、数値: [hud_numeric_safety_review_metrics.json](archive/hud_numeric_safety_review_metrics.json)
- 証拠の追跡調査（geometry、数字ラベル、portrait の有無）では、広い Otsu 二値化は正答を減らし、狭い候補のほうが正答を保つことを確かめました。原文: [hud_evidence_followup.md](archive/hud_evidence_followup.md)、数値: [hud_evidence_followup_metrics.json](archive/hud_evidence_followup_metrics.json)
- 文脈の安全性の追跡（Ammo の端点、Buy の close-X 分類の再生、画像のみの文脈監査）は、本番の解析コードを変えずに診断だけを足した記録です。原文: [hud_context_safety_followup.md](archive/hud_context_safety_followup.md)

## E2E の現況

- E2E Validation Pack v3 の導入状況（2026-09-29〜10-02）。最後に共有された Windows 結果は 21 passed / 57 failed / 4 not evaluated で、HUD unknown が 3891/3929、Visual events 0、Map resolved 0 でした。原文: [E2E_VALIDATION_STATUS.md](archive/E2E_VALIDATION_STATUS.md)
- E2E 失敗分析の結論は、最大の阻害要因が round package の範囲・所属（55 FAIL 中 29 件）であることです。次に着手すべきは round lifecycle の縦断契約（phase/境界の実画像証拠から native package、trace の actor・round 所属まで）の完成で、geometry 単独が原因と示せる FAIL は 0 件でした。原文: [e2e_failure_analysis.md](archive/e2e_failure_analysis.md)
- Windows への移行検証の判断は「WINDOWS PARITY CONFIRMED; PI UNVERIFIED」です。移行の手順と現行の扱いは [cross_platform_e2e_migration.md](cross_platform_e2e_migration.md) を参照してください。原文: [cross_platform_e2e_windows_verification.md](archive/cross_platform_e2e_windows_verification.md)、数値: [cross_platform_e2e_windows_parity_v1.json](archive/cross_platform_e2e_windows_parity_v1.json)

## 死亡判定

- R2 の録画には死亡の意味を決めるのに必要な情報が映っています。必要なのは、資格のある source producer と所有・イベント契約で、報告検出の閾値を下げたり期待値をイベントへ写したりすることではありません。原文: [death_current_source_gap.md](archive/death_current_source_gap.md)
- 戦闘レポートの数値は、元の表示文字列と欄ごとの確信度・ROI を保ったまま、未認定の候補として残すようにしました。原文: [death_report_readings.md](archive/death_report_readings.md)
- 凍結したレポート候補は後のフレームにも通用し、レポートが出ていない自然な対照を棄却しました。ただし正例がすべて同じ値・同じ死亡場面なので、damage の Fact としては採用していません。原文: [death_report_prospective_holdout.md](archive/death_report_prospective_holdout.md)
- 切り出し範囲を静的に広げる案は、正しかった R2 の値が unknown になるため棄却しました。原文: [death_report_crop_comparison.md](archive/death_report_crop_comparison.md)

## 外部 AI による非画像解析

- 非画像解析パイプラインは、実装・回帰テスト・Linux と Windows の CI まで完了しています（2026-10-09）。判断が残った点は、評価 confidence の上限超過、範囲違反・文脈不足、同じ Fact の `unscored` の扱いです。原文: [external_ai_non_vision_progress_and_plan.md](archive/external_ai_non_vision_progress_and_plan.md)、中間報告: [external_ai_non_vision_report.md](archive/external_ai_non_vision_report.md)
- 利用者の決定により、同じ Fact が複数ルールの決定論ラベルを生む場合は両方を出し、低 confidence は評価 0 件にせず明示的な `unscored` にしました（2026-10-07）。原文: [external_ai_non_vision_report.md](archive/external_ai_non_vision_report.md)
- 評価基準 Excel と `config/valorant_evaluation_rules_v4.json` は 44 ルールすべてで一致しました。差は表記と、JSON にあってコードが読まない方針だけで、ルールの変更は不要と判断しました。原文: [external_ai_rules_criteria_diff.md](archive/external_ai_rules_criteria_diff.md)
- state_snapshot 由来の Fact の confidence を、package 全体の集約値から個々の観測値へ変えました。原文: [external_ai_snapshot_source_confidence.md](archive/external_ai_snapshot_source_confidence.md)、計測: [before](archive/external_ai_snapshot_confidence_measurement_before.json) / [after](archive/external_ai_snapshot_confidence_measurement_after.json)
- Vision 側には未解決の所見はありません。`player_specific_hud_valid=false` のときの `spike_state` は後段で安全側にマスクしています。原文: [external_ai_vision_findings.md](archive/external_ai_vision_findings.md)

## ラウンドの開始・終了（Lifecycle）

- 購入フェーズの静的な証拠は、現行コードと native 画像でも保たれています。ただし timer と UI 遷移の裏付けがまだないため、Round を認定できません。原文: [lifecycle_phase_current_native.md](archive/lifecycle_phase_current_native.md)
- 資格レポートだけでは本番の producer は有効になりません。対になる資格レポートを読み込めたときだけ、scene/UI の証拠 producer が未導入であることを起動時の診断に出すようにしました。原文: [lifecycle_runtime_readiness.md](archive/lifecycle_runtime_readiness.md)
- timer の証拠と結合分割の監査では、物理的な成分間の漏れが見つかり、資格付けに限界があることを記録しました。原文: [lifecycle_timer_current_native.md](archive/lifecycle_timer_current_native.md)
- 凍結した 5 つの native 区間を現行の解析器で再生し、UI 開始の追跡を検証しました。本番コードや閾値は変えていません。原文: [lifecycle_ui_current_native.md](archive/lifecycle_ui_current_native.md)

## タイマーの読み取り

- タイマーの表示文字列（`01:05` など）を、読み取り器から HUD、native snapshot、trace まで保つ契約を足しました。新しい欄は任意で、Schema の版は変えていません。原文: [timer_display_contract.md](archive/timer_display_contract.md)、数値: [timer_reader_contract_metrics.json](archive/timer_reader_contract_metrics.json)
- 読み取り器が unknown を返しても、欄が存在しないことの証拠にはなりません。原文: [timer_control_source_review.md](archive/timer_control_source_review.md)
- 現行の timer 読み取りは、得点や HP の近くにある 8 つの欄を正しく棄却しました。原文: [timer_type_control_native_replay.md](archive/timer_type_control_native_replay.md)
- 上部バーの得点・タイマー認識の現行の説明は [top_bar_score_timer.md](top_bar_score_timer.md) にあります。

## 観戦判定（Spectator）

- 観戦中の portrait が薄くなったときの誤った absence を防ぐため、checked-absence の証拠に限って表現を変えました（`CHANGE REPRESENTATION`）。Ability 側の判断は `NEED MORE EVIDENCE` のままです。原文: [spectator_absence_review.md](archive/spectator_absence_review.md)、数値: [spectator_absence_metrics.json](archive/spectator_absence_metrics.json)、[spectator_clean_audit_metrics.json](archive/spectator_clean_audit_metrics.json)
- 文脈と identity のレビューでは、遮りと判定された 118 件を Buy グリッドや close-X などの文脈信号で分類しました。これは検出器が棄却した理由の説明で、実際に遮られていたことの証明にはなりません。原文: [spectator_context_identity_review.md](archive/spectator_context_identity_review.md)、証拠: [spectator_context_identity_review_v1.json](archive/spectator_context_identity_review_v1.json)、[spectator_context_followup_evidence_v1.json](archive/spectator_context_followup_evidence_v1.json)、[spectator_close_anchor_new_challenge_evidence_v1.json](archive/spectator_close_anchor_new_challenge_evidence_v1.json)
- 遮りの判定経路と Report 側の阻害要因を、実際の経路に沿って再現しました。原文: [spectator_obscuration_review.md](archive/spectator_obscuration_review.md)、数値: [spectator_obscuration_review_metrics.json](archive/spectator_obscuration_review_metrics.json)
- native snapshot に `spectator_primary_state` 欄を足しました。この欄だけでは該当の assertion は PASS しません。原文: [spectator_primary_snapshot_contract.md](archive/spectator_primary_snapshot_contract.md)
