# 正式Map位置のオプション

`--formal-map-positions` を指定した場合だけ、既存のMap候補から証拠を確認した
`position_hold` / `position_change` と、その親位置の `spatial_context_available` /
`zone_id` を正式な `tl-` Event・Factへ渡す。既定では無効。
ルールの定義・必須Fact・判定条件は変更しない。

## 採用する証拠

- 最新のRecordingCatalogで、レビュー対象がすべてDEVELOPMENTのままであること。
- 元動画、タイムライン、Mapレポート、候補、参照地図がレビュー時のhashと一致すること。
- 予測を伏せて固定した本人マーカーの円形外周ラベルから、座標誤差を再計算すること。
  方向を示す三角形は中心に含めない。誤差上限2.5m以内を正解とし、
  正解率のWilson 95%下限が0.90以上であること。
- レビュー標本はRoundごとに最大1点。実際にレビューされたsourceだけを対象とする。
- 各イベントの親位置すべてで、Map ライブラリ（`map_library_rim`）と本人マーカーの読み取りが
  一致すること。読み取りは、閉じた輪（`self_ring`）か、学習した5Hzの追跡
  （`self_marker_track`、[設計](map_self_trajectory.md)）のどちらか。
- その読み取り方自身のレビュー標本だけで、Wilson 95%下限が0.90以上であること。
  輪のレビューを追跡の位置へ流用しない（`position_reader_not_reviewed` として数える）。
- 親位置の元ネイティブ全画面を再現し、元の画素hashが一致すること。
  minimap ROIも全画面の該当領域と一致させる。近い時刻の画面で置き換えない。
- 確定Roundの戦闘区間内で、前後の秒がSELF/ALIVEかつOBSERVEDであること。
  イベントの区間全体でも本人視点・生存の観測を必要とする。

親が1つでも不足したイベントは全体を見送る。途中の親を削って短いイベントへ
作り替えない。Zoneは既存候補で `inside` と確認されたものだけを使う。
各Factは実際に昇格したイベントIDを参照し、イベントは観測位置、PTS、画素hash、
各入力とレビューのhashを保持する。

これは利用者が承認した開発上の採用条件である。AIラベルは
`ai_visual/provisional`、独立認定は0件。移動状態、移動中の射撃、ピーク、射線数、
遮蔽物、逃走経路、セーブ判断を位置列から補って生成することはない。

## 入力の準備と評価

画像・録画・PTS・ラベル・レビューと元動画のhashはGitの外へ保存する。
レビュー形式 `development_map_position_review_v1` は、事前固定したcohort、labels、
results、protocolと、sourceごとのreport/candidatesを `{path, sha256}` で結ぶ。
スカラーの「正解数」だけは受け付けず、元画素とラベルから再計算する。
ラベル手順は [Map座標と移動参照のレビュー](map_coordinate_and_motion_review.md) を参照。

ネイティブ証拠を新しい非公開ディレクトリへ再生成する例：

```sh
PYTHONPATH=src python scripts/map_canonical/prepare_formal_evidence.py \
  --catalog PRIVATE/catalog --recording RECORDING_ID \
  --index PRIVATE/native_index.json --report PRIVATE/map_report.json \
  --candidates PRIVATE/map_candidates.json --output PRIVATE/new_native_evidence
```

この準備は正式イベントを生成しない。復元不能な親は欠落のまま記録する。
レビュー済みの同じ入力を評価へ接続する例：

```sh
PYTHONPATH=src python -m valorant_ai_coach.application.timeline_evaluation evaluate \
  --timeline PRIVATE/timeline.json --output PRIVATE/new_evaluation --match-id DEV-MAP \
  --formal-map-positions --formal-map-report PRIVATE/map_report.json \
  --formal-map-candidates PRIVATE/map_candidates.json \
  --formal-map-evidence PRIVATE/new_native_evidence/evidence_PRIVATE.json \
  --formal-map-review PRIVATE/quality_manifest.json --formal-map-catalog PRIVATE/catalog
```

通常の昇格が必要で、replay入力や `--no-promotion` との併用は拒否する。
追加されたルールの他の必須Factを得るには、既存のsecond-features等も必要になる。
ADV-07には `--save-economy-context` とその既存入力も必要。

## 学習した追跡の位置を使うとき

5Hzの追跡で作り直したレポートでは、本人マーカーの読み取りがすべて `self_marker_track` に
なる。以前はこの名前を受け付けず、レビューに合格しても正式なイベントは0件になった。
いまは受け付けるが、レポートと候補のhashが変わるため、新しいレビューが要る。
レビューの前に、増える件数の上限を動画を読まずに確かめられる。

```sh
PYTHONPATH=src python scripts/map_canonical/compare_formal_support.py \
  --catalog PRIVATE/catalog --recordings RECORDING_ID ... \
  --before "PRIVATE/old/{recording}_candidates.json" \
  --after "PRIVATE/new/{recording}_candidates.json"
```

1. 上の比較で、親がすべて2方法一致の `position_hold`・`position_change` と、それがあるRoundの
   増え方を見る。増えなければここで止め、いまの入力を使い続ける。
2. 新しい候補から、Roundごとに最大1点の標本を固定し、予測を伏せて本人マーカーの外周を
   ラベル付けする（手順は [Map座標と移動参照のレビュー](map_coordinate_and_motion_review.md)）。
   全問正解でも、下限0.90には35点以上が要る。
3. 合格したら `prepare_formal_evidence.py` で親の元画素を復元し、下の評価で件数を比べる。

追跡での実録画の件数とレビューはまだない。

## 2026-12-11の開発確認

事前に固定した新規128点のうち、元画素を再現できた70点がすべて誤差上限2.5m以内。
Wilson 95%下限は0.94798で、対象はレビューされた12sourceに限る。
58点は復元不能による棄権であり、正解に含めない。この標本内で本人誤選択と
判定された点は0件だが、AI暫定ラベルであり、未復元点や未レビューsourceの精度は示さない。
別途、イベントの親576フレームを元の全画素hashまで照合した。

実装コミット `94e8b6d50e4fd12bd19dd17638e225e4a9d583e6` の入力と実装hashを固定し、
開発用25試合・確定371Roundを `evaluate_timeline` と `scorability` で再計測した。
既存の設置・音声・セーブ予算オプションを有効にした26件に対し、Map追加で34件。
API採点は行っておらず、以下は `ready_for_api` が得られたRound数である。

| 追加ルール | Round数 |
|---|---:|
| MOV-03 | 29 |
| MOV-04 | 29 |
| POS-01 | 59 |
| POS-03 | 45 |
| INFO-04 | 29 |
| ROLE-06 | 14 |
| ROLE-08 | 3 |
| ADV-07 | 1 |

昇格したイベントはhold 66件、change 32件。空間Factは548件、Zoneは19件。
未検証の親、購入中や本人視点・生存の条件を満たさない位置は見送った。
独立認定やProduction品質の合格を示す計測ではない。

## この時点で残っていた10件

2026-12-11 時点の一覧です。その後、DEC-04、TEAM-02、ADV-05、ADV-04 が、個別に目視で確認した場面に限るオプションで成立しました。現在の数と残りは [成立状況](rule44_coverage.md) を参照してください。

| ルール | 必要な作業 |
|---|---|
| MOV-01、PEEK-01/02/04/05 | 高頻度の本人軌跡と移動・ピーク等の品質確認。パッチ一致だけで移動ラベルや射線を作らない。 |
| TEAM-02、ADV-05 | 別担当の味方進入読み取り器との接続。新規読み取りの開発は別担当の範囲で、正式昇格には品質改善が必要。 |
| ADV-04 | 味方位置の品質とラーク判定の定義。 |
| DEC-04 | 敵の視認・再交戦を根拠付きで読み取る入力。 |
| DEC-03 | 不利な画面効果を通常の壁や視点移動と区別する品質確認。その後 [確認済みの負のHUD効果](reviewed_negative_status.md) で成立。 |

味方読み取り器の現行開発結果は [ALLY_ENTRY_READER.md](ALLY_ENTRY_READER.md) を参照。
5Hz軌跡の画素一致だけでは位置精度・移動状態は未確認である。
画面効果にも、本人視点・戦闘中の通常画面を誤検出する反例が残っている。
これらは正式な入力へ昇格させていない。
