# -*- mode: python ; coding: utf-8 -*-

from PyInstaller.utils.hooks import collect_all

# 收集 PyAV（FFmpeg DLL 位于 av.libs）：H.264 视频解码
_av_datas, _av_binaries, _av_hiddenimports = collect_all('av')

# v2.1（UI 迁至 PySide6）：Qt 必须**完整收集**——平台插件 platforms/qwindows.dll
# 缺一个字节的表现是"双击 exe 毫无反应"，而且 exe 里看不出任何错误。
# 这里收集全部，再靠下方 excludes 精确剔除用不到的 Qt 模块（体积与稳定性分开处理：
# 该收的收全，该剔的按名字剔，不靠"收集时漏掉"来省体积——那是脆弱的）。
_pyside_datas, _pyside_binaries, _pyside_hiddenimports = collect_all('PySide6')

# 启动图 splash.png 内嵌进 exe：splash.py 冻结时从 sys._MEIPASS/assets 读取，
# 程序自带启动图，不再依赖 exe 同级的 assets 目录。
_splash_datas = [('assets/splash.png', 'assets')]

a = Analysis(
    ['viewer.py'],
    pathex=[],
    binaries=_av_binaries + _pyside_binaries,
    datas=_av_datas + _pyside_datas + _splash_datas,
    hiddenimports=_av_hiddenimports + _pyside_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 阶段 B1（优化方案 2026-09-17）：同 cooppeek-host.spec——排除用不到的重模块做防御；
    # viewer.py 的 UI 依赖 PySide6，**不得**再排除它（v2.1 之前这里排除过，因为当时 UI 是 Tk）。
    excludes=[
        'unittest', 'doctest', 'pydoc', 'test', 'lib2to3',
        'distutils', 'setuptools', 'pkg_resources', 'pip', 'wheel',
        'IPython', 'jupyter', 'pytest',
        'matplotlib', 'scipy', 'pandas', 'PyQt5', 'PyQt6', 'PySide2', 'wx',
    ],
    noarchive=False,
    optimize=0,
)

# 阶段 B1（优化方案 2026-09-17）：剔除明确用不到的大二进制，理由见 cooppeek-host.spec——
# cv2 的 FFMPEG videoio 后端（~31MB）与 Pillow 的 AVIF/WebP 插件（~8MB）。
_B1_PRUNE = ('cv2\\opencv_videoio_ffmpeg', 'pil\\_avif', 'pil\\_webp')
a.binaries = [b for b in a.binaries
              if not any(p in b[0].lower().replace('/', '\\') for p in _B1_PRUNE)]

# v2.1（UI 迁至 PySide6）：平台插件硬校验，理由与 cooppeek-host.spec 同——
# 缺 platforms\qwindows.dll 时进程能起来但窗口永不出现，是"双击没反应"最贵的形态。
_qt_platform = [b for b in a.binaries
                if b[0].lower().replace('/', '\\').endswith('platforms\\qwindows.dll')]
if not _qt_platform:
    raise SystemExit(
        "[错误] 产物缺 Qt 平台插件 platforms\\qwindows.dll：GUI 窗口将无法创建（进程会静默"
        "退出，用户看到的是「双击 exe 没反应」）。请确认 requirements.txt 里的 PySide6 已装入"
        " fps-screen 环境后重跑 build_exe.bat。")

pyz = PYZ(a.pure)

# 第 131 条：由 onefile 改为 onedir（COLLECT），理由见 cooppeek-host.spec——
# 去掉"解压到 %TEMP% 再从临时目录执行"的启发式误报链，并显著缩短冷启动。
# 仍然禁止 UPX。
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='cooppeek-viewer',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version='version_info.txt',
    icon=['assets\\app.ico'],
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='cooppeek-viewer',
)
