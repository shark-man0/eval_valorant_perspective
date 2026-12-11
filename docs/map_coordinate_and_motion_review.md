# Map座標と移動参照の開発用レビュー

正式昇格を判断する前に、本人の選択、座標の誤差、画素の再現、棄権を別々に確認するための道具である。どちらのモジュールも正式Fact/Event、移動ラベル、認識器の独立認定を作らない。

## マーカー中心の範囲

`temporal.map_coordinate_review` は、予測を見ずに付けた輪の外周のラベルを扱う。本人マーカーの円形の輪を使い、視線方向の三角形の先端は中心に含めない。左右上下の各外周を、元ROIのピクセル座標の下限・上限として記録する。拡大画像は最近傍補間で表示し、座標は元画像のままにする。画像の中心を認識器の予測へ自動的に合わせない。

```python
from valorant_ai_coach.temporal.map_coordinate_review import (
    CentreBounds, coordinate_agreement,
)

# 合成例。実際にはブラインドラベルと入力のhashを先に固定する。
annotation = {
    "label_source": "ai_visual", "identity": "SELF", "status": "provisional",
    "centre_definition": "circular_rim_excluding_direction_wedge",
    "left": [90, 92], "right": [108, 110],
    "top": [190, 192], "bottom": [208, 210],
}
centre = CentreBounds.from_rim(annotation, width=455, height=427)
agreement = coordinate_agreement(
    centre, [100, 200], [[1., 0., 0.], [0., 1., 0.], [0., 0., 1.]],
    reference_px_per_m=1., correct_distance_m=2.5,
)
```

外周の範囲から中心の矩形領域を求め、その全体を地図の参照座標へ逆射影する。予測から最も遠い可能な中心まで2.5m以内の場合だけ`CORRECT`、最も近い可能な中心でも2.5mを超える場合は`REFUTED`、その間は`UNCLEAR`とする。本人を特定できないときは`identity=UNKNOWN`とし、中心を推定しない。不明を成功件数に含めない。分母0のWilson下限は`None`である。

ラベル手順を変更した場合は、旧結果を上書きせず、新しい標本と手順で確認する。座標を見た後に直したラベルを、ブラインドの確認成績へ混ぜない。AIのラベルは`ai_visual/provisional`であり、人手GTとは分ける。元画素を再現できない標本を代替フレームへ置き換えない。

## 5Hz軌跡の画素比較

`temporal.trajectory_pixel_review.review_trajectory_pixels` は、既存の開発用軌跡と、新しく取得した`NativeSourceFrame`を比較する。軌跡のモデル・source・timeline・参照画像と、元の候補ウィンドウに残るマーカーパッチ・床マスクのhashを入力する。元の5Hz候補は各行の全画素hashを持たないため、ローカルな一致を画面全体の一致へ読み替えてはならない。

- source・timeline・参照画像が違う入力、重複PTS、5Hz格子外のPTSは拒否する。
- 前後の秒でSELF/ALIVEがOBSERVEDで、各フレームの登録が確認された候補だけを比較する。区間の多数決による登録は採用しない。
- 新しいフレームは`read_image()`でencoded/pixel hashを確認する。切れたパッチや別候補のパッチで穴を埋めない。
- マーカーパッチ一致、床マスク一致、元の整数秒標本との全画素一致を別々に出す。元の全画素hashがない5Hz点では全画素一致は`None`である。
- パッチが一致しても座標精度は`UNVERIFIED`、移動状態は`UNKNOWN`である。静止、移動中の射撃、ピーク、射線数をこの比較だけから作らない。

録画・モデル・フレーム・PTS・ラベル・結果・元動画のhashはGitの外に保存する。入力を開く前に最新のRecordingCatalogでDEVELOPMENTを確認し、guardと露出記録を行う。これらの道具はカタログの許可を代替しない。
