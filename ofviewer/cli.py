"""コマンドライン。標準出力はJSON 1件だけ、経過は標準エラーに出す。終了値は結果の exit_code と同じ。"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys

from . import api
from .foam import LoadError


class _Usage(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # argparse標準の終了値2は「品質基準に不合格」と紛らわしい
        raise _Usage(message)


def _parser():
    parser = _Parser(prog=api.COMMAND, description="OpenFOAMの結果から、画面を出さずに画像と評価値を作る")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    def add(name, text):
        p = commands.add_parser(name, help=text, description=text)
        p.add_argument("--json", action="store_true", help="結果をJSONで出す (常にJSONなので、省略してもよい)")
        return p

    add("capabilities", "できることと制限を表示する")
    add("schema", "入出力のJSON Schemaを表示する").add_argument("name", choices=api.SCHEMA_NAMES)
    p = add("inspect", "ケースに入っている時刻・量・境界面を調べる")
    p.add_argument("case")
    p.add_argument("--time", type=float, help="調べる時刻 (省略時は最後)")
    p.add_argument("--load", action="store_true", help="メッシュも読み、寸法と値の範囲を加える")
    for name, text in (("validate", "要求を検査する (メッシュは読まない)"), ("run", "要求を実行し、画像と評価値を作る")):
        p = add(name, text)
        p.add_argument("request", help="要求のJSONファイル")
        p.add_argument("--tracking-id", help="要求を識別できないときに、エラーに付ける呼び出し側のID")
        p.add_argument("--parent", help="条件を変える元にした実行のフォルダ")
        p.add_argument("--reason", help="条件を変えた理由")
    return parser


def _inspect(args) -> dict:
    try:
        return api.inspect(args.case, args.time, args.load)
    except LoadError as e:
        issue = api._load_issue(e, None)
    except api.Stop as e:
        issue = e.issues[0]
    except OSError as e:
        issue = api.Issue("system.io_error", f"ファイルを読めません: {e}", None, "ファイルの権限を確認してください。")
    return api.intake_error(issue)


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):  # 日本語Windowsの標準 (cp932) では「m²」などを出せない
        stream.reconfigure(encoding="utf-8", errors="backslashreplace", newline="\n")
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = _parser().parse_args(argv)
        if args.command == "capabilities":
            out = api.capabilities()
        elif args.command == "schema":
            out = api.schema(args.name)
        elif args.command == "inspect":
            out = _inspect(args)
        else:
            if args.tracking_id is not None and not api.IDENTIFIER.fullmatch(args.tracking_id):
                raise _Usage("--tracking-id は、英数字で始まり、英数字と _ . - だけにしてください。")
            out = api.execute(args.request, args.command, parent=args.parent, reason=args.reason,
                              tracking_id=args.tracking_id, invocation=subprocess.list2cmdline([api.COMMAND, *argv]),
                              log=lambda line: print(line, file=sys.stderr, flush=True))
    except _Usage as e:
        out = api.intake_error(api.IntakeError("cli.usage", f"コマンドの指定が正しくありません: {e}", f"{api.COMMAND} --help を参照してください。"))
    print(json.dumps(out, ensure_ascii=False, indent=2, allow_nan=False), flush=True)
    return out.get("exit_code", 0)
