# Linux・Windows・ARM の解析結果の比較

Issue [#36](https://github.com/shark-man0/eval_valorant_perspective/issues/36) のうち、Raspberry Pi の実機がなくてもできる部分です。
同じ入力を Linux（x86）、Windows（x86）、ARM の Linux で解析し、結果を値ごとに比べます。
CI の `Analysis parity across platforms` が、解析に関わるファイルを変えた PR と main への push で動きます。

この比較で分かるのは、機種の間で結果が同じかどうかです。読み取りの正しさは調べていません。

## 入力

`scripts/e2e/platform_parity_input.py` が Linux で一度だけ作り、ほかの機種へ同じファイルを渡します。
受け取った側は、全ファイルの SHA-256 を確かめてから解析します。

- `stills.mp4`: 公開の見本画像20枚を1秒ずつ並べた動画（H.264、60 fps）
- `hud.mp4`: 描いた HUD で、購入、ラウンド開始、被弾、ラウンド終了、次のラウンドを再現した6秒の動画
- `pictures/`: 動画の復号がいらない PNG 12枚
- 描いた HUD 用の設定と、数字や画面の見本。非公開の見本の代わりです。

## 段階

`scripts/e2e/platform_parity_record.py` が、段階ごとに本番のコードを呼んで結果を記録します。

| 段階 | 内容 |
|---|---|
| `opencv_frames` | OpenCV の復号と、`VideoService` が書き出す画像 |
| `ffmpeg_frames` | FFmpeg の復号。H.264 の復号直後と、RGB に直した後を別々に記録 |
| `same_pixels` | 同じ PNG を渡したときの読み取り。動画の影響を受けない |
| `second_features` | 1秒ごとの読み取り（得点、時計、弾数、生存人数、スパイク、キルログ、動き） |
| `timeline` | 共通タイムラインの取得、測定、書き出し |
| `application` | アプリの解析全体（HUD、ラウンド、Fact、ルール、保存） |
| `rules` | `tests/cases` の合成ラウンド38件の Fact、候補、判定 |

## 差の種類

| 種類 | 内容 | x86 | ARM |
|---|---|---|---|
| `meaning` | 読み取り、状態、時刻、判定が違う。片方にしか値がない場合も含む | 失敗 | 下記 |
| `number` | 測定値の差が 0.001 を超える（割合でも 0.001 を超える） | 失敗 | 下記 |
| `rounding` | 測定値の差が上の範囲に収まる | 記録 | 記録 |
| `pixels` / `encoded` | 画素や、書き出した画像ファイルのハッシュが違う | 記録 | 記録 |
| `identity` | 1台の中だけで使う指紋（`source_fingerprint`、`config_fingerprint`）が違う | 記録 | 記録 |

ARM では映像の画素が違うと分かっているため、そこから生じた差は件数と場所を表に出し、失敗にはしません。
H.264 の復号、`same_pixels`、`rules` の差は、ARM でも失敗にします。
ARM のジョブが成功していても、結果が一致したという意味ではありません。結論は表の見出しで確かめてください。

途中で止まった段階は「比較できない段階あり」と表示し、失敗にします。
実行のたびに変わる ID と作成時刻は、個数と有無だけを比べます。

## 2026-12-24 の結果

コミット `92f5ada`、[実行 51677845835](https://github.com/shark-man0/eval_valorant_perspective/actions/runs/51677845835)。比べた値は29,795個です。

| | Linux | Windows | ARM の Linux |
|---|---|---|---|
| Python | 3.12.16 | 3.12.10 | 3.12.16 |
| FFmpeg | 8.0.1（Ubuntu） | 9.1（Gyan） | 8.0.1（Ubuntu） |
| NumPy / OpenCV / Shapely | 2.5.4 / 4.14.0.94 / 2.1.2 | 同じ | 同じ |

| 項目 | Windows | ARM の Linux |
|---|---|---|
| H.264 の復号直後の画素（各動画の先頭10フレーム） | 一致 | 一致 |
| RGB に直した後の画素 | 一致 | 不一致（最大2段階） |
| 同じ PNG での読み取り | 一致 | 読み取りは一致（丸めの差8件、縮小後の画素4件が不一致） |
| 1秒ごとの読み取り | 一致 | 不一致（3画面で4件。測定値の差195件） |
| 共通タイムライン | 一致 | 状態は一致（測定値の差8件） |
| アプリの解析全体 | 一致 | 状態と判定は一致（信頼度などの差1,582件） |
| 合成ラウンドのルール判定 | 一致 | 一致 |

Windows の1つ前の実行では、丸めの差が964件出ました。最大の差は 0.000015 で、読み取りと判定は変わっていません。

## 見つかった原因

### Windows の指紋の差

最初の実行では、解析の値はすべて一致し、指紋の7件だけが違いました。

1. **改行コード（修正済み）**: Windows では `.py` と `.json` が CRLF で取り出され、ファイルのハッシュが変わっていました。`.gitattributes` で、どの OS でも LF にしました。
2. **ファイルの並び順とパスの区切り（修正済み）**: `visual/runtime.py` は `Path` の並び順でファイルをハッシュしていましたが、Windows の並び順は大文字と小文字を区別しません。`hud/templates.py` は、パスを `\` 区切りの文字列のままハッシュしていました。この2つを Linux で再現すると、Windows の `config_fingerprint` と同じ値になりました。どちらも、Mac と Linux の並び順と `/` 区切りにそろえました（`resources.portable_order`）。Mac と Linux の値は変わりません。
3. **動画の場所と更新日時（仕様）**: `source_fingerprint` は絶対パスと更新日時を含むので、機種が違えば必ず変わります。

2 の `hud/templates.py` の値は、HUD の承認ファイルとの照合にも使われます。修正の前は、見本画像をサブフォルダーに置いた設定の場合、Mac や Linux で作った承認が Windows では「不一致」として断られました。
この結論は、Windows のパスの扱いを Linux で再現したものと、コードを読んだものです。実際の承認ファイルを Windows に移して確かめてはいません。

### ARM の画素の差

違いが始まるのは、FFmpeg の swscale が YUV を RGB に直すところです。

- H.264 の復号直後の画素は、x86 と ARM で一致しました。
- 正確な変換（`accurate_rnd+bitexact`）を指定すると、同じ版の FFmpeg では RGB も一致しました。FFmpeg 8.0.1 と 9.1 の間では、この指定でも一致しません。
- OpenCV の中の復号でも、同じ大きさの差が出ました。0〜255 のうち最大2、平均で約0.9です。

読み取りが変わったのは次の3画面です。

| 画面 | x86 | ARM | 元の画像 |
|---|---|---|---|
| `r1_round_start_after_004.150s` | 味方の得点 0 | 読めない | 0 |
| `r1_shot_alive_074.250s` | キルログなし | 2件 | なし（緑の建物） |
| `r1_round_end_ui_080.000s` | キルログなし | 1件 | なし（緑の建物） |

どれも、しきい値に近い画面です。`r1_shot_alive_074.250s` は、x86 でも画面を2段階明るくすると誤ったキルログが出ました。
得点は描いた数字などの代わりの見本で読んでいるので、本物の見本での結果は分かりません。

しきい値や見本は、機種をそろえる目的では変えていません。
`second_features` で正確な変換を使えばこの差は消える見込みですが、復号と変換の時間が約1.6倍になり（手元で1,200フレームが3.6秒から5.7秒）、過去に抽出したデータとも画素が変わります。

## Raspberry Pi の実機で確かめること

次の項目は未検証です。

- 実際の録画、本番の HUD 設定、非公開の見本画像を使った比較
- Tesseract（OCR）を使う読み取り
- Raspberry Pi OS の FFmpeg とライブラリでの結果。CI の ARM は Ubuntu のサーバーです。
- 処理時間、メモリー、温度による速度低下
- 共通タイムラインのうち、画面の状態を読む部分。この比較では、代わりの部品を使っています。

## 手元で動かす

Pi でも同じ手順を使えます。入力は1台で作り、フォルダーごと移してください。

```bash
python -m pip install -c constraints-windows.txt -e .
python scripts/e2e/platform_parity_input.py parity/input          # 1台だけで
python scripts/e2e/platform_parity_record.py parity/input parity/linux
python scripts/e2e/platform_parity_record.py parity/input parity/pi   # Pi で
python scripts/e2e/platform_parity_compare.py parity/linux parity/pi --names linux pi --video-differs --output parity/pi.json
```

出力先には、まだないフォルダーを指定します。Windows では `--ffmpeg` と `--ffprobe` で場所を指定できます。

## CI の時間

3つのジョブの合計は約6分（Linux 約2分、Windows 約2分、ARM 約2分）です。
ほかの検査と並んで動き、4分ほどで終わります。main の Basic CI は約18分、Windows verification は約30分なので、実行の空きがあれば全体の待ち時間は延びません。
