# 味方位置・サイト進入の読み取り（開発用、ally_entry）

引き渡し文書「味方位置とサイト進入の読み取り（開発用）」（2026-12-11）に基づく、
独立した開発用サブパッケージ `valorant_ai_coach.ally_entry`。TEAM-02 / ADV-05 のための `ally_entry_start` 候補を、
本人以外の味方マーカーの観測から作る。

**不変条件**：`qualified=false`、`formal_outputs=0`。このパッケージは正式Event/Factを
一切出さない。ルール定義・トリガー・必須Factは変更しない。本人Mapの学習モデル・
既存Zone・共通タイムラインの状態判定にも触れていない。

## 実装した範囲

| 部品 | 内容 |
|---|---|
| `src/valorant_ai_coach/ally_entry/models.py` | 出力契約の型（観測・進入候補・棄権・バンドル）。qualified/formal_outputs は型レベルで固定 |
| `schemas/ally_entry_observation_v1.json` | 契約の JSON Schema（版1）。変更時は版を上げる |
| `src/valorant_ai_coach/ally_entry/tracking.py` | 時系列の対応付け。補間なし、長い欠落で系列を切る、重なり後の identity 交換が曖昧なら両系列を閉じて棄権、Roundをまたがない |
| `src/valorant_ai_coach/ally_entry/crossing.py` | 進入候補の生成。両端で ALLY・本人でないこと・証拠あり・SELF/ALIVE/OBSERVED・フレーム単位で検証済みの登録・画素照合一致・Zone判明を要求。通過時刻は区間 `[最後のサイト外, 最初のサイト内]` のまま保持。tactical_intent は常に UNKNOWN |
| `src/valorant_ai_coach/ally_entry/detector.py` | 画素レベルの検出器の差し込み口（Protocol）と、常に棄権する NullDetector |
| `src/valorant_ai_coach/ally_entry/cli.py` | 再現CLI。観測JSON → バンドルJSON の変換と、Schema の出力 |
| `tests/unit/test_ally_entry.py`、`tests/unit/test_ally_entry_cli.py` | 合成観測だけのテスト（正常進入、最初から内側、本人マーカー、多数決登録の拒否、観戦区間の拒否、画素照合不能の拒否、欠落をまたがない、Roundをまたがない、重なり後の交換棄権、formal出力ゼロ）と、実例からのバンドルが Schema に適合し qualified=false を保つことの確認 |
| `tests/fixtures/ally_entry/observations_example.json` | adapter担当向けの実例（正常・不明・棄権の3パターン入り） |

## まだ実装していない範囲（正直な線引き）

- **画素レベルのマーカー検出そのもの**（`MarkerDetector` の実物）。味方肖像／アビリティ設置物／ピン／死体の印の区別、色だけに頼らない本人判定、登録の実装は、DEVELOPMENT の実フレームで閾値を測りながら作る必要があり、未検証の推測コードを置くことはしない。差し込み口と、偽の観測を作らない NullDetector だけが入っている。
- 実データでの品質計測（本人混入率、座標誤差、identity交換率、進入の誤検出／見逃し、棄権率）。検出器の実物ができてから、引き渡し文書の手順（調整用標本の事前選択 → blindラベル分離 → 固定した規則で未使用区間の確認）で測る。
- （済）テストの実行確認：2026-12-11 に Mac 上で10件成功。tracking の同一フレーム連結の不具合を修正済み。

## 使い方

```sh
python -m valorant_ai_coach.ally_entry.cli print-schema
python -m valorant_ai_coach.ally_entry.cli build-bundle \
  --observations observations.json \
  --site-zones zone_a_main,zone_b_main \
  --source-sha256 <元動画のSHA> --timeline-sha256 <タイムラインのSHA> \
  --map-id <map> --reference-sha256 <canonical referenceのSHA> \
  --decoder-fingerprint <復号器の指紋> \
  --zone-version <版> --zone-hash <hash> \
  --out bundle.json
```

入力は DEVELOPMENT 分割だけを使う。QUALIFICATION・FINAL_HOLDOUT の映像・派生成果・
ラベル・成績は使わない。動画・フレーム・privateパスは Git に入れない（このパッケージ
自体、private入力への参照はハッシュのみ）。

## adapter担当への申し送り

- 形式の版は `ally_entry_observation_v1`、版は schema_version=1。
- 候補の `proposed_type` は常に `ally_entry_start`。`ally_enter_site` だけでは
  FactBuilder は `ally_entry_active` を導かないため、初期接続はこの形に合わせている。
- 候補ゼロ件でもバンドルの `abstentions` に理由コード付きで残る。理由コードは
  `tracking.py` / `crossing.py` の ReasonCode を参照。
- 正式接続（確定Roundへの promoter）は現在の担当の作業であり、このパッケージの
  範囲外。検出器の実物と品質計測がそろってから別途判断する。
