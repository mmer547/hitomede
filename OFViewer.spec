# -*- mode: python ; coding: utf-8 -*-
# 画面用の OFViewer.exe と、スクリプト・AI用の ofviewer-cli.exe を、同じフォルダに作る

options = dict(
    datas=[('ofviewer/schemas', 'ofviewer/schemas'), ('ofviewer/_build.txt', 'ofviewer')],
    hiddenimports=['vtkmodules.util.data_model', 'vtkmodules.util.execution_model'],
    excludes=['matplotlib', 'tkinter', 'PIL'],
)
gui = Analysis(['main.py'], **options)
cli = Analysis(['cli.py'], **options)


def program(analysis, name, console):
    return EXE(PYZ(analysis.pure), analysis.scripts, [], exclude_binaries=True, name=name, upx=True, console=console)


coll = COLLECT(
    program(gui, 'OFViewer', False), gui.binaries, gui.datas,
    program(cli, 'ofviewer-cli', True), cli.binaries, cli.datas,
    name='OFViewer',
)
