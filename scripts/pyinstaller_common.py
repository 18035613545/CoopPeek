# -*- coding: utf-8 -*-
"""PyInstaller 共享打包规则：供 cooppeek-host.spec 与 cooppeek-viewer.spec 共同调用。

集中维护 PyAV 收集、启动图资源、PySide6 瘦身剔除、Conda ICU 73 遮蔽防护、
Qt 平台插件硬校验以及 onedir 产物构建模板，避免双 spec 漂移。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

# 启动图 splash.png 内嵌进 exe：cooppeek/ui/splash.py 冻结时从 sys._MEIPASS/assets 读取
SPLASH_DATAS: tuple[tuple[str, str], ...] = (("assets/splash.png", "assets"),)

# 仅按需保留运行期用到的三个 PySide6 核心子模块
QT_HIDDENIMPORTS: tuple[str, ...] = (
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
)

# 基础非运行期依赖排除列表（测试、构建工具、科学计算与其他 GUI 框架）
BASE_EXCLUDES: tuple[str, ...] = (
    "unittest",
    "doctest",
    "pydoc",
    "test",
    "lib2to3",
    "distutils",
    "setuptools",
    "pkg_resources",
    "pip",
    "wheel",
    "IPython",
    "jupyter",
    "pytest",
    "matplotlib",
    "scipy",
    "pandas",
    "PyQt5",
    "PyQt6",
    "PySide2",
    "wx",
)

# v3.0 瘦身：不再调用 collect_all('PySide6')（会吸进 ~350MB 未使用的 WebEngine/QML/3D/Multimedia）。
# 改为由 PyInstaller 内置 QtCore/QtGui/QtWidgets hook 按需收集，并在 excludes 与二进制过滤层双保险剔除重模块。
QT_EXCLUDES: tuple[str, ...] = (
    "tkinter",
    "_tkinter",
    "PySide6.QtWebEngine",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebChannel",
    "PySide6.QtWebSockets",
    "PySide6.QtWebView",
    "PySide6.QtQuick",
    "PySide6.QtQuick3D",
    "PySide6.QtQuickWidgets",
    "PySide6.QtQuickControls2",
    "PySide6.QtQml",
    "PySide6.QtQmlModels",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DAnimation",
    "PySide6.Qt3DExtras",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtSpatialAudio",
    "PySide6.QtSql",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtCharts",
    "PySide6.QtGraphs",
    "PySide6.QtGraphsWidgets",
    "PySide6.QtDataVisualization",
    "PySide6.QtDesigner",
    "PySide6.QtHelp",
    "PySide6.QtUiTools",
    "PySide6.QtBluetooth",
    "PySide6.QtNfc",
    "PySide6.QtPositioning",
    "PySide6.QtLocation",
    "PySide6.QtNetwork",
    "PySide6.QtNetworkAuth",
    "PySide6.QtHttpServer",
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "PySide6.QtPrintSupport",
    "PySide6.QtRemoteObjects",
    "PySide6.QtScxml",
    "PySide6.QtSensors",
    "PySide6.QtSerialPort",
    "PySide6.QtStateMachine",
    "PySide6.QtSvg",
    "PySide6.QtSvgWidgets",
    "PySide6.QtTest",
    "PySide6.QtTextToSpeech",
    "PySide6.QtVirtualKeyboard",
    "PySide6.QtXml",
    "PySide6.QtDBus",
    "PySide6.QtConcurrent",
    "PySide6.QtAxContainer",
)

# 阶段 B1 + v3.0 PySide6 精准剔除未使用的重型二进制与翻译数据
B1_PRUNE: tuple[str, ...] = (
    "cv2\\opencv_videoio_ffmpeg",
    "pil\\_avif",
    "pil\\_webp",
    "pyside6\\qt6webengine",
    "pyside6\\qt6quick",
    "pyside6\\qt6qml",
    "pyside6\\qt6pdf",
    "pyside6\\qt6designer",
    "pyside6\\qt63d",
    "pyside6\\qt6multimedia",
    "pyside6\\qt6charts",
    "pyside6\\qt6graphs",
    "pyside6\\qt6shadertools",
    "pyside6\\qt6sql",
    "pyside6\\qt6network",
    "pyside6\\qt6opengl",
    "pyside6\\qt6virtualkeyboard",
    "pyside6\\opengl32sw.dll",
    "pyside6\\d3dcompiler",
    "pyside6\\avcodec-",
    "pyside6\\avformat-",
    "pyside6\\avutil-",
    "pyside6\\swresample-",
    "pyside6\\swscale-",
    "pyside6\\translations\\",
    "pyside6\\qml\\",
    # Conda 环境的 ICU 73（icuuc.dll + icudt73.dll ~33MB）带 _73 符号后缀，会遮蔽 Windows
    # System32\icuuc.dll，导致 Qt6Core.dll 导入无后缀 ucnv_open 报 WinError 127 崩溃。
    "icuuc.dll",
    "icudt",
    "icuin",
)

# 兼容别名（便于与历史 spec 命名对照）
_QT_EXCLUDES = QT_EXCLUDES
_B1_PRUNE = B1_PRUNE
_splash_datas = list(SPLASH_DATAS)

CollectAllFn = Callable[[str], tuple[list[Any], list[Any], list[str]]]


def collect_av_assets(
    collect_all_fn: CollectAllFn | None = None,
) -> tuple[list[Any], list[Any], list[str]]:
    """收集 PyAV（FFmpeg DLL 位于 av.libs），用于 H.264/HEVC 视频编解码。

    延迟导入 PyInstaller，使单元测试在不安装 PyInstaller 的环境下也能导入本模块。
    """
    if collect_all_fn is None:
        from PyInstaller.utils.hooks import collect_all

        return collect_all("av")
    return collect_all_fn("av")


def prune_toc(entries: Sequence[Any], patterns: Sequence[str] = B1_PRUNE) -> list[Any]:
    """按路径子串规则过滤 PyInstaller TOC（binaries / datas）。"""
    return [
        entry
        for entry in entries
        if not any(p in entry[0].lower().replace("/", "\\") for p in patterns)
    ]


def assert_required_pure_modules(pure: Sequence[Any], required_modules: Sequence[str]) -> None:
    """dist-025 硬校验：确保指定纯 Python 模块（如共享端 dxcam/comtypes）进入 PYZ。"""
    if not required_modules:
        return
    missing = [m for m in required_modules if not any(p[0] == m for p in pure)]
    if missing:
        raise SystemExit(
            "[错误] 产物分析缺 %s：共享端 DXGI 采集后端不可用（运行期会静默退回 mss，独占全屏"
            "黑屏）。请把 dxcam/comtypes 装入 vendor 目录后重跑 build_exe.bat。" % "/".join(missing)
        )


def assert_qt_platform_plugin(binaries: Sequence[Any]) -> None:
    """硬校验：Qt 平台插件 platforms\\qwindows.dll 必须存在，缺一会导致双击无反应。"""
    qt_platform = [
        b for b in binaries if b[0].lower().replace("/", "\\").endswith("platforms\\qwindows.dll")
    ]
    if not qt_platform:
        raise SystemExit(
            "[错误] 产物缺 Qt 平台插件 platforms\\qwindows.dll：GUI 窗口将无法创建。"
            "请确认 PySide6 已装入 fps-screen 环境后重跑 build_exe.bat。"
        )


def build_onedir_spec(
    *,
    analysis_cls: Callable[..., Any],
    pyz_cls: Callable[..., Any],
    exe_cls: Callable[..., Any],
    collect_cls: Callable[..., Any],
    script: str,
    name: str,
    pathex: Sequence[str] = (),
    extra_hiddenimports: Sequence[str] = (),
    required_pure_modules: Sequence[str] = (),
    collect_all_fn: CollectAllFn | None = None,
) -> tuple[Any, Any, Any, Any]:
    """按共享规则构建 CoopPeek Windows onedir PyInstaller 产物。"""
    av_datas, av_binaries, av_hiddenimports = collect_av_assets(collect_all_fn)

    a = analysis_cls(
        [script],
        pathex=list(pathex),
        binaries=list(av_binaries),
        datas=list(av_datas) + list(SPLASH_DATAS),
        hiddenimports=[*extra_hiddenimports, *QT_HIDDENIMPORTS, *av_hiddenimports],
        hookspath=[],
        hooksconfig={},
        runtime_hooks=[],
        excludes=[*BASE_EXCLUDES, *QT_EXCLUDES],
        noarchive=False,
        optimize=0,
    )

    assert_required_pure_modules(a.pure, required_pure_modules)

    a.binaries = prune_toc(a.binaries)
    a.datas = prune_toc(a.datas)

    assert_qt_platform_plugin(a.binaries)

    pyz = pyz_cls(a.pure)

    exe = exe_cls(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name=name,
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
        version="version_info.txt",
        icon=["assets\\app.ico"],
    )

    coll = collect_cls(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name=name,
    )

    return a, pyz, exe, coll
