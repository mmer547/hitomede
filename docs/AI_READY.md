# スクリプト・AIエージェントからの利用

`ofviewer-cli` は、計算済みの結果から画像と評価値を作り、JSONで返します。画面は出しません。
開発環境では `ofviewer-cli.bat`、配布版では `OFViewer.exe` と同じフォルダの `ofviewer-cli.exe` を使います。

## 手順

```powershell
ofviewer-cli capabilities                    # できることと制限
ofviewer-cli schema parameters               # 指定できる項目、単位、範囲、既定値
ofviewer-cli inspect D:\cases\duct --load    # 時刻、量、単位、境界面、寸法
ofviewer-cli validate request.json           # メッシュを読む前の検査
ofviewer-cli run request.json                # 画像と評価値を作る
```

標準出力はUTF-8のJSON 1件だけです。経過は標準エラーに出ます。

```json
{
  "schema_version": "1.0", "tool": "ofviewer", "operation": "run",
  "case_id": "duct-a", "run_id": "r001", "output_dir": "runs/r001",
  "parameters": {
    "case": "D:/cases/duct",
    "images": [
      {"name": "speed", "field": "U", "show": ["slice", "vectors"],
       "section": {"axis": "y", "position": {"value": 0.05, "unit": "m"}}}
    ],
    "metrics": [
      {"name": "pressure_drop", "statistic": "average", "field": "p",
       "region": {"patch": "inlet"}, "minus": {"patch": "outlet"}},
      {"name": "flow_in", "statistic": "flow_rate", "field": "U", "region": {"patch": "inlet"}}
    ]
  }
}
```

- 相対パスは要求ファイルの場所が基準です。
- `output_dir` は、まだないフォルダにします。既存のフォルダと、OpenFOAMのケースの中は拒否します。
- `validate` と `run` では、`operation`、`run_id`、`output_dir` を変えます。
- 条件を変えて実行するときは、新しい `case_id` にし、`--parent runs/r001 --reason "理由"` を付けると、違いが記録されます。

Pythonからは `ofviewer.api` の `capabilities` / `schema` / `inspect` / `execute` を使います。CLIと同じ処理です。

## 終了値

| 値 | 意味 | 対応 |
|---:|---|---|
| 0 | 完了 | `warnings` を確認する |
| 1 | 指定の誤り | `errors` の `path` の項目を、`hint` に従って直す |
| 2 | 評価値が有限でない、または対象の面がない | 結果を使わない。元の解析を確認する |
| 3 | 読み込みや描画の失敗 | `run.log` を確認する |
| 130 | 中断 | 途中の結果を使わない |

## 出力

| ファイル | 内容 |
|---|---|
| `report.json` | 判定、評価値 (値・単位・定義)、警告、エラー |
| `<name>.png` | 画像 |
| `resolved_input.json` | 省略した項目も埋めた条件。`parameters` に入れると再実行できる |
| `diagnostics.json` | 自動で決まった色の範囲、視点 |
| `manifest.json` | 版、環境、使ったファイルのSHA-256、親の実行との違い |
| `request.json` / `run.log` | 元の要求 / 経過 |

条件を確定する前に拒否した場合、`resolved_input.json` と `manifest.json` は作りません。

## 判定の範囲

次の値は、このツールの役割から固定しています。

| 項目 | 値 | 理由 |
|---|---|---|
| `convergence_status` | `not_evaluated` | 元の解析の収束は、ソルバーのログなどで別に確認する |
| `validation_status` | `not_evaluated` | 実験との照合をしない |
| `eligible_for_ranking` | `false` | 設計案の採否は、解析や最適化の側で決める |

`quality_status` は、評価値が計算できなかった場合だけ `failed` で、ほかは `not_evaluated` です。
品質の合格を示すものではありません。

## 評価値の注意

- 評価値は、結果ファイルのセル値と境界面の値から計算します。画像の色は節点へ平均した値なので、最小・最大は一致しないことがあります。
- 値の単位は換算しません。非圧縮性ソルバーの `p` は m²/s² のままです。
- 単位の記録がない量の評価値は、警告を付けて省きます。分かっている場合は `units` で指定します。
- `flow_rate` は面の流速から計算するため、ソルバーの `phi` の合計とは一致しないことがあります。
- 節点の値しかないVTKファイルでは、それを平均して使い、警告を付けます。

## 適用レベル

CAEツール共通入出力仕様 (基本形式 1.0、capabilities と intake_error は 1.1) に沿った、既存ツールの改修です。
Level 2 (標準) を目標にしています。

| 項目 | 状態 |
|---|---|
| 共通の処理、CLI、API、入出力の仕様、エラーの識別子、履歴 | 対応 |
| GUIとの往復 (条件の保存・読み込み、再実行コマンドのコピー) | **未対応**。このため、まだLevel 2を満たさない |
| progress、evidence | 未対応。経過は標準エラーに出す |
| check 操作 | 除外。保存済みの結果を読むこと自体が run の役割のため |
| ジョブ管理、MCP、REST API、解析の実行 | 除外。結果を見るためのツールのため |

`ofviewer/schemas` の共通スキーマ8点は `LICENSE.schemas.txt` のMITライセンスです。
`parameters.schema.json` と `inspect.schema.json` は OF Viewer 独自のもので、このライセンスの対象ではありません。
共通スキーマの取得元: authoring-guidelines の 3355c4c7f56427b59808375c16303b0704ebe767
