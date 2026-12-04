# -*- mode: python ; coding: utf-8 -*-

from PyInstaller.utils.hooks import collect_all

# 收集 PyAV（FFmpeg DLL 位于 av.libs）：H.264/HEVC 硬件与软件视频编码
_av_datas, _av_binaries, _av_hiddenimports = collect_all('av')

# 启动图 splash.png 内嵌进 exe：cooppeek/ui/splash.py 冻结时从 sys._MEIPASS/assets 读取
_splash_datas = [('assets/splash.png', 'assets')]

# v3.0 瘦身：不再调用 collect_all('PySide6')（会吸进 ~350MB 未使用的 WebEngine/QML/3D/Multimedia）。
# 改为由 PyInstaller 内置 QtCore/QtGui/QtWidgets hook 按需收集，并在 excludes 与二进制过滤层双保险剔除重模块。
_QT_EXCLUDES = [
    'tkinter', '_tkinter',
    'PySide6.QtWebEngine', 'PySide6.QtWebEngineCore', 'PySide6.QtWebEngineWidgets',
    'PySide6.QtWebEngineQuick', 'PySide6.QtWebChannel', 'PySide6.QtWebSockets',
    'PySide6.QtWebView', 'PySide6.QtQuick', 'PySide6.QtQuick3D', 'PySide6.QtQuickWidgets',
    'PySide6.QtQuickControls2', 'PySide6.QtQml', 'PySide6.QtQmlModels',
    'PySide6.Qt3DCore', 'PySide6.Qt3DRender', 'PySide6.Qt3DInput', 'PySide6.Qt3DLogic',
    'PySide6.Qt3DAnimation', 'PySide6.Qt3DExtras',
    'PySide6.QtMultimedia', 'PySide6.QtMultimediaWidgets', 'PySide6.QtSpatialAudio',
    'PySide6.QtSql', 'PySide6.QtPdf', 'PySide6.QtPdfWidgets', 'PySide6.QtCharts',
    'PySide6.QtGraphs', 'PySide6.QtGraphsWidgets', 'PySide6.QtDataVisualization',
    'PySide6.QtDesigner', 'PySide6.QtHelp', 'PySide6.QtUiTools',
    'PySide6.QtBluetooth', 'PySide6.QtNfc', 'PySide6.QtPositioning', 'PySide6.QtLocation',
    'PySide6.QtNetwork', 'PySide6.QtNetworkAuth', 'PySide6.QtHttpServer',
    'PySide6.QtOpenGL', 'PySide6.QtOpenGLWidgets', 'PySide6.QtPrintSupport',
    'PySide6.QtRemoteObjects', 'PySide6.QtScxml', 'PySide6.QtSensors', 'PySide6.QtSerialPort',
    'PySide6.QtStateMachine', 'PySide6.QtSvg', 'PySide6.QtSvgWidgets', 'PySide6.QtTest',
    'PySide6.QtTextToSpeech', 'PySide6.QtVirtualKeyboard', 'PySide6.QtXml',
    'PySide6.QtDBus', 'PySide6.QtConcurrent', 'PySide6.QtAxContainer',
]

a = Analysis(
    ['host.py'],
    pathex=['vendor'],
    binaries=_av_binaries,
    datas=_av_datas + _splash_datas,
    hiddenimports=[
        'dxcam',
        'comtypes',
        'PySide6.QtCore',
        'PySide6.QtGui',
        'PySide6.QtWidgets',
    ] + _av_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'unittest', 'doctest', 'pydoc', 'test', 'lib2to3',
        'distutils', 'setuptools', 'pkg_resources', 'pip', 'wheel',
        'IPython', 'jupyter', 'pytest',
        'matplotlib', 'scipy', 'pandas', 'PyQt5', 'PyQt6', 'PySide2', 'wx',
    ] + _QT_EXCLUDES,
    noarchive=False,
    optimize=0,
)

# dist-025 硬校验：确保 DXGI 依赖（dxcam/comtypes）真正进入 PYZ
_missing = [m for m in ('dxcam', 'comtypes') if not any(p[0] == m for p in a.pure)]
if _missing:
    raise SystemExit(
        "[错误] 产物分析缺 %s：共享端 DXGI 采集后端不可用（运行期会静默退回 mss，独占全屏"
        "黑屏）。请把 dxcam/comtypes 装入 vendor 目录后重跑 build_exe.bat。" % "/".join(_missing))

# 阶段 B1 + v3.0 PySide6 精准剔除未使用的重型二进制与翻译数据
_B1_PRUNE = (
    'cv2\\opencv_videoio_ffmpeg',
    'pil\\_avif',
    'pil\\_webp',
    'pyside6\\qt6webengine',
    'pyside6\\qt6quick',
    'pyside6\\qt6qml',
    'pyside6\\qt6pdf',
    'pyside6\\qt6designer',
    'pyside6\\qt63d',
    'pyside6\\qt6multimedia',
    'pyside6\\qt6charts',
    'pyside6\\qt6graphs',
    'pyside6\\qt6shadertools',
    'pyside6\\qt6sql',
    'pyside6\\qt6network',
    'pyside6\\qt6opengl',
    'pyside6\\qt6virtualkeyboard',
    'pyside6\\opengl32sw.dll',
    'pyside6\\d3dcompiler',
    'pyside6\\avcodec-',
    'pyside6\\avformat-',
    'pyside6\\avutil-',
    'pyside6\\swresample-',
    'pyside6\\swscale-',
    'pyside6\\translations\\',
    'pyside6\\qml\\',
    # Conda 环境的 ICU 73（icuuc.dll + icudt73.dll ~33MB）带 _73 符号后缀，会遮蔽 Windows
    # System32\icuuc.dll，导致 Qt6Core.dll 导入无后缀 ucnv_open 报 WinError 127 崩溃。
    'icuuc.dll',
    'icudt',
    'icuin',
)
a.binaries = [
    b for b in a.binaries
    if not any(p in b[0].lower().replace('/', '\\') for p in _B1_PRUNE)
]
a.datas = [
    d for d in a.datas
    if not any(p in d[0].lower().replace('/', '\\') for p in _B1_PRUNE)
]

# 硬校验：Qt 平台插件 platforms\qwindows.dll 必须存在，缺一会导致双击无反应
_qt_platform = [
    b for b in a.binaries
    if b[0].lower().replace('/', '\\').endswith('platforms\\qwindows.dll')
]
if not _qt_platform:
    raise SystemExit(
        "[错误] 产物缺 Qt 平台插件 platforms\\qwindows.dll：GUI 窗口将无法创建。"
        "请确认 PySide6 已装入 fps-screen 环境后重跑 build_exe.bat。")

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='cooppeek-host',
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
    name='cooppeek-host',
)
