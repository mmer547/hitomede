# -*- mode: python ; coding: utf-8 -*-
# 画面用の Hitomede.exe と、スクリプト・AI用の hitomede-cli.exe を、同じフォルダに作る

options = dict(
    datas=[('hitomede/schemas', 'hitomede/schemas'), ('hitomede/_build.txt', 'hitomede')],
    hiddenimports=['vtkmodules.util.data_model', 'vtkmodules.util.execution_model'],
    excludes=['matplotlib', 'tkinter', 'PIL'],
)
gui = Analysis(['main.py'], **options)
cli = Analysis(['cli.py'], **options)


def program(analysis, name, console):
    return EXE(PYZ(analysis.pure), analysis.scripts, [], exclude_binaries=True, name=name, upx=True, console=console)


coll = COLLECT(
    program(gui, 'Hitomede', False), gui.binaries, gui.datas,
    program(cli, 'hitomede-cli', True), cli.binaries, cli.datas,
    name='Hitomede',
)
