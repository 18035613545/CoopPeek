# -*- mode: python ; coding: utf-8 -*-

import sys

if SPECPATH not in sys.path:
    sys.path.insert(0, SPECPATH)

from scripts.pyinstaller_common import build_onedir_spec

a, pyz, exe, coll = build_onedir_spec(
    analysis_cls=Analysis,
    pyz_cls=PYZ,
    exe_cls=EXE,
    collect_cls=COLLECT,
    script='host.py',
    name='cooppeek-host',
    pathex=['vendor'],
    extra_hiddenimports=['dxcam', 'comtypes'],
    required_pure_modules=('dxcam', 'comtypes'),
)
