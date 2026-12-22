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
| `src/valorant_ai_coach/ally_entry/minimap_markers.py` | 画素レベルの味方マーカー読み取り（現在は `development_ally_marker_reader_v3`）。teal の細い輪が周囲の大半を囲み、内側に肖像らしい模様があるものだけを採る。塗りつぶしの teal 図形、暗いアビリティアイコン、床だけを囲む輪、灰色のアイコン（v2）、録画を通して同じ場所にある teal の図形（v3）は理由コード付きで棄却。閾値は凍結した `MarkerParameters`（SHA を出力に記録） |
| `src/valorant_ai_coach/ally_entry/pixel_detector.py` | `MarkerDetector` の実物。本人判定は既存の本人リング読み取りが一意で、候補が十分離れているときだけ FALSE、それ以外は UNKNOWN。登録はそのフレームの床画素で検証できたときだけ PER_FRAME_VERIFIED、できなければ位置なし・Zone UNKNOWN。重なりは occluded と相互参照 |
| `scripts/ally_entry/detect_recording.py` | 録画1本分の実行。カタログで DEVELOPMENT かつ開発許可済みでなければ何も開かずに止まる。canonical pass の画素検証済みミニマップ切り出し、1秒タイムライン、registration mode、Zone、callout cells、確定 Round を使い、本人視点・生存中・確定 Round 内のフレームだけを読む |
| `tests/unit/test_ally_entry_markers.py` | 合成画像のテスト（輪＋肖像は採用、塗りつぶし・暗いアイコン・床だけの輪・灰色のアイコンは棄却、本人判定、未検証登録で Zone UNKNOWN、マーカーなしは棄権） |
| `src/valorant_ai_coach/ally_entry/static_fixtures.py` | v2 で追加。録画の確定 Round の 80% 以上・読んだフレームの 10% 以上で同じ地点（0.8m 格子と近傍）に読みがある場所を、地図に固定された物（テレポーター端など）とみなす。ラベルは使わない。同じ map reference の録画すべてに適用し、1.25m 以内の読みを `static_map_fixture` で棄権にする |
| `scripts/ally_entry/find_fixtures.py` | v2 で追加。1回目の実行結果（`fixtures_found`）を map reference ごとにまとめ、private の固定物ファイルを作る。DEVELOPMENT 以外のバンドルや閾値の違うバンドルは拒否する |
| `tests/unit/test_ally_entry_fixtures.py` | 固定物検出の合成テスト（毎 Round 同じ地点は固定物、動く味方は違う、Round 数や頻度が足りなければ何も出さない） |

## 品質計測（開発用、AI_VISUAL 暫定ラベル）

DEVELOPMENT 12録画を事前に調整用6本・確認用6本に分け、確認用は凍結した読み取りを走らせる前に目視ラベルを付けた。
ラベルは AI_VISUAL（暫定）で人手 GT ではない。判別できない印は don't-care とし、負例に数えていない。

| 項目 | 調整用 | 確認用 |
|---|---|---|
| 適合率（7px 以内） | 0.942 | 0.902 |
| ラベル済みマーカーの再現率 | 0.956 | 0.926 |
| 2.5m 以内に味方ラベルがある割合（Wilson 95% 下限） | – | 0.922（0.868） |
| 本人を味方と読んだ件数 | 0 | 0（上限 0.024） |
| 中心誤差 中央値 / p90 | – | 0.47m / 0.95m |

参考条件（2.5m 以内・下限 0.90）には届いていない。誤検出の多くは lotus のテレポーター端の固定位置と、teal 輪付きのアビリティ。

### v2（`development_ally_marker_reader_v2`）

v1 からの変更は2つ。内側に暖色（肌・赤）の画素がほぼなく彩度も低いものを `grey_icon_interior` で棄却する。
地図の固定物を上の `static_fixtures` で棄権にする。どちらもラベルを見ずに決める規則で、閾値は評価の前に凍結した。

v1 のラベルは閾値を決めるときに見たので、新しい評価データとして、12録画それぞれで v1 のラベルにも進入候補にも使っていない
Round を1つずつ取り置き、各5フレーム（計60）を v2 の出力を見ずに目視ラベルした（AI_VISUAL、暫定）。
重なって判別できないフレーム14件は除き、46フレームで計測した。未使用の DEVELOPMENT 録画は画素検証済みの切り出しが
なかったため、録画ではなく Round の取り置きになっている。録画単位の取り置きより弱い確認である。

| 取り置き Round（46フレーム） | v1 | v2 |
|---|---|---|
| 採用した読み | 133 | 128 |
| 2.5m 以内に味方ラベルがある割合（Wilson 95% 下限） | 0.872（0.805） | 0.906（0.843） |
| 本人を味方と読んだ件数 | 0 | 0 |
| ラベル済みの味方で読めなかった数 | 5 / 121 | 5 / 121 |
| 中心誤差 中央値 / p90 | 0.45m / 0.91m | 0.45m / 0.91m |

この取り置きでは v2 も参考条件（下限 0.90）に届いていない。ただし、ここで「設置物」と見ていた誤検出の多くはラベルの誤りだった（v3 の節）。

進入候補は 24 件（v1 の 23 件はすべて残り、1件増えた）。増えた1件は、重なった2人の味方の間で対応付けが入れ替わっていた。
v1 で見つけたアビリティアイコン由来の3件も残っている。24件中 20件が妥当。

12録画の実行：観測 19,887 件（フレーム検証済み登録 98%）、進入候補 23 件。候補を全件目視し、20件は「同じ味方がサイト多角形へ入る」と読めたが、
3件はアビリティアイコンを味方と読んでいた（確認用で 15/18、Wilson 下限 0.61）。進入の見逃しは母数が分からないので出していない。
同じ録画を再実行するとバンドルのハッシュは一致した。

### v3（`development_ally_marker_reader_v3`）

v2 からの変更は1つ。録画ごとに読んだフレームから最大300枚を等間隔に取り、各画素が teal である割合を出す。
候補の輪の帯（半径 7〜11px）の 10% 以上が「半分以上のフレームで teal」の画素なら、地図に描かれた線の端などとみなして
`static_teal_overlay` で棄却する。ラベルは使わない。閾値は v1 のラベルと下の取り置き Round（CHECK2）で決めたので、
CHECK2 の数字は調整に使ったデータでの値である。

CHECK2 を見直したところ、私（AI_VISUAL）のラベルに誤りがあった。白黒の仮面やフードの肖像に teal 輪と向きの印が付いた印を
「teal 輪付きのアイコン」として味方から外していたが、これは味方の肖像だった（7フレーム前後）。v2 の節で「設置物」と書いた
誤検出の多くはこれで、本当の誤検出は地図の線の端と、地図の外の読み1件だった。CHECK2 の表はラベルを直さずに載せている。

新しい評価データとして、v1 のラベル・進入候補・CHECK2 のどれにも使っていない Round を 12録画それぞれから3つ取り置き、
各 Round から2フレーム（計72）を、v2・v3 の出力を見る前に目視ラベルした（CHECK3、AI_VISUAL、暫定。ラベルファイルの
SHA-256 を評価前に記録）。重なって判別できないフレーム9件を除き、63フレームで計測した。仮面やフードの肖像のうち、
判別に自信がないもの（濃紺のフードの肖像）は don't-care にした。

| CHECK3（63フレーム、未使用） | v1 | v2 | v3 |
|---|---|---|---|
| 採用した読み | 184 | 173 | 170 |
| 2.5m 以内に味方ラベルがある割合（Wilson 95% 下限） | 0.913（0.863） | 0.954（0.911） | 0.953（0.910） |
| 本人を味方と読んだ件数 | 0 | 0 | 0 |
| ラベル済みの味方で読めなかった数 | 8 / 175 | 11 / 175 | 14 / 175 |
| 中心誤差 中央値 / p90 | 0.45m / 0.95m | 0.45m / 0.91m | 0.45m / 0.91m |

| CHECK2（調整に使用、ラベル未修正） | v1 | v2 | v3 |
|---|---|---|---|
| 2.5m 以内に味方ラベルがある割合（Wilson 95% 下限） | 0.872（0.805） | 0.906（0.843） | 0.928（0.869） |

未使用の CHECK3 では v2・v3 とも参考条件（下限 0.90）を上回った。ただし余裕は小さく（下限 0.910）、録画単位ではなく
Round 単位の取り置きで、ラベルは AI_VISUAL の暫定である。v3 の規則は CHECK3 では誤検出を減らさず、静止していた味方を
3件読まなくなった（読めなかった数 11→14、棄権であり負例には数えない）。v3 が効くのは地図に線が描かれた録画で、CHECK3 には
その誤検出がもともと少なかった。CHECK3 の誤検出8件のうち5件は1フレームに集中しており、背景（空や水）が青緑で画面全体に
teal の候補が出るフレームで、地図の暗い部分の模様を肖像と読んでいた。この種類は今の規則では消えない。

v3 の進入候補は 24 件で、v2 と同じだった。12録画の実行：読んだフレーム 6,858、観測 18,763 件。

## まだ実装していない範囲

- 味方の生存表示と死亡後の表示の区別（死亡印は teal 輪でないため現状は読まれないが、計測はしていない）。
- 背景が青緑のフレームで画面全体に teal の候補が出るときの抑制（CHECK3 の誤検出の半分以上）。
- 録画単位の取り置きでの確認（未使用の DEVELOPMENT 録画に画素検証済みの切り出しがない）。
- 重なった味方どうしの対応付けの入れ替わりの抑制。
- identity 交換率のラベルによる計測。
- 正式採用の判断。このパッケージの出力は常に qualified=false / formal_outputs=0。個別に確認した進入だけを正式に渡す既定オフのオプションは [reviewed_ally_entry.md](reviewed_ally_entry.md)。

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
