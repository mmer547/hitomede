# Windows 版の配布前チェック

この手順は Qt と PySide6 を LGPLv3 で動的に利用する配布を想定しています。

1. README の手順で配布専用の新しい仮想環境を作り、`build.ps1` を実行します。
   出力先の `Hitomede/` に本体の `LICENSE`、`THIRD_PARTY_NOTICES.txt`、`licenses/` ができます。
2. 一覧はビルド専用パッケージを含みます。自動収集の対象は Python の LICENSE.txt と
   各パッケージの dist-info 内のライセンス関連ファイルです。件数が 0 の項目を確認し、
   実際の DLL、プラグイン、同梱ライブラリ、PyInstaller のブートローダーと照合してください。
   不足する著作権表示・許諾文は使用した版の配布元から補い、GPL 限定の Qt モジュールが含まれないか確認します。
3. `licenses/` に [LGPLv3](https://www.gnu.org/licenses/lgpl-3.0.txt) と
   [GPLv3](https://www.gnu.org/licenses/gpl-3.0.txt) の全文を含めます。
   同梱する LGPL 対象ライブラリの版・変更に対応する完全なソースとビルド手順を用意し、
   バイナリと同じ配布場所で取得できるようにします。配布ページにも Qt・PySide6 の利用と
   ソースの取得方法を明記してください。
4. 配布フォルダのコピーで Qt の DLL を同じ ABI の互換版に交換し、GUI の起動と CLI の
   `capabilities` を確認します。交換対象の位置と手順を配布物に記載します。
5. 配布フォルダに解析データや個人用ファイルがないことを確認してから、フォルダごと圧縮します。
   再ビルド時には手動で追加したファイルも再確認してください。

ビルド成功だけでは配布条件の確認は完了しません。[Qt 公式の説明](https://www.qt.io/development/open-source-lgpl-obligations)も参照してください。
