# AGENTS.md

联机一眼 CoopPeek —— Windows 平台的联机队友实时画面共享小工具（队友端采集并做 H.264/HEVC 编码，主控端解码播放）。v3.0.0（分层包架构 + 纯 PySide6 界面 + CP03 纯挑战应答协议）。

## 环境与命令

- 安装依赖: `setup.bat`（建 conda 环境 `fps-screen` / Python 3.10 + `pip install -r requirements.txt`）；国内镜像用 `setup.bat --mirror`；开发与 CI 质量门禁工具链（`pre-commit`/`ruff`/`mypy`）执行 `pip install -r requirements-dev.txt`
- 发布锁文件: 重新生成 Windows Python 3.10 带 SHA-256 哈希锁文件执行 `uv pip compile requirements.txt --python-platform x86_64-pc-windows-msvc --python-version 3.10 --generate-hashes -o requirements.lock`；发布构建安装命令为 `pip install --require-hashes --no-deps -r requirements.lock`（`requirements.lock` 与 `requirements.txt` 均不包含 `dxcam`/`comtypes`，二者继续由发布流水线以 `--no-deps` 单独 vendor 到 `vendor/`）
- 提交前钩子: 在 `fps-screen` 环境中执行 `pip install -r requirements-dev.txt && pre-commit install` 注册本地 Git 钩子；手工全量校验执行 `pre-commit run --all-files`（含 `ruff` 与 `actionlint` 对 `.github/workflows/*.yml`/`.yaml` 工作流的静态校验）
- 运行: `python host.py`（共享端，默认监听 127.0.0.1:5700；加 `--console` 无界面运行）/ `python viewer.py`（主控端；可带 `--addr host:port`，加 `--smoke-test` 运行非阻塞启动自检）
- 打包: `build_exe.bat` → `build_installer.bat` → `sign_exe.ps1`（可选；仅当配置 `TEAMVIEW_PFX` 时签名，否则跳过）
- 测试: `run_tests.bat`
- Lint: `ruff check host.py viewer.py gen_assets.py cooppeek scripts tests`（与 CI 保持一致，无历史 `per-file-ignores` 豁免）
- 格式化: `ruff format host.py viewer.py gen_assets.py cooppeek scripts tests`（检查口径与 CI 一致：`ruff format --check host.py viewer.py gen_assets.py cooppeek scripts tests`）
- 类型检查: `python -m mypy`（覆盖 `cooppeek/` 全包及根入口 `host.py`、`viewer.py`，启用 `check_untyped_defs = true` 与 `disallow_untyped_defs = true`）
- 界面预览截图: `python scripts/ui_shots.py`（输出至 `docs/ui-preview/rendered/`，使用原生字体 + `WA_DontShowOnScreen`）

## 目录结构（v3.0）

- `cooppeek/` —— 核心分层 Python 包（全部模块 100% PEP 484 严格类型注解，零 Tkinter 依赖）：
  - `cooppeek/core/` —— `constants.py`、`paths.py`、`logging.py`、`config.py`、`win32.py`、`diag.py`、`update.py`
  - `cooppeek/protocol/` —— `messages.py`（`Act` 枚举、统一 `RoomState`、`QualityFeedback`）、`framing.py`（游标压缩 `RecvBuffer`、v3 `CP03/OK03` 握手与消息泵）、`auth.py`（PBKDF2 + HMAC-SHA256 挑战应答与 `AccountStore`）、`invite.py`（`CP3:` 邀请码编解码与 frpc 配置解析）
  - `cooppeek/media/` —— `capture.py`（DXGI + mss 采集与几何追踪）、`codec.py`（低延迟切片线程解码 + NVENC/QSV/AMF/x264 编码）、`pipeline.py`（四阶段流水线 + 静止门控）、`share.py`（队友按需上行共享会话）
  - `cooppeek/host/` —— `client.py`（令牌桶限速与慢客户端独立发送）、`frp.py`（SakuraFrp 生命周期与存活性复位）、`runtime.py`（并发状态、单发送者合并房间广播）、`server.py`（TCP 服务端、v3 认证、零拷贝路由、ABR）
  - `cooppeek/viewer/` —— `port.py`（UI 端口协议）、`channel.py`（事件驱动接收/解码/延迟 P50-P95/反馈）、`hotkeys.py`（Win32 全局热键）、`controller.py`（无头频道/布局/去抖落盘控制器）
  - `cooppeek/ui/` —— KOOK/Discord 精修暗色 PySide6 界面：`tokens.py`（WCAG 对比度锁）、`theme.py`、`dpi.py`、`splash.py`、`widgets.py`（含自绘零分配 `VideoCanvas` 与 `ToggleSwitch`）、`dialogs.py`（含 `WA_ShowWithoutActivating` 邀请条）、`overlay.py`、`viewer_panel.py`、`viewer_app.py`、`host_console.py`
- 根目录极薄入口: `host.py`、`viewer.py`、`gen_assets.py`、`cooppeek-host.spec`、`cooppeek-viewer.spec`、`installer.iss`、`version_info.txt`
- `tests/` —— 按领域组织的单元测试包（`core/`、`protocol/`、`media/`、`host/`、`viewer/`、`ui/`、`dist/`），以及 4 个不进 CI 的手工压测脚本（`e2e_multiview.py`、`e2e_signalwin.py`、`soak_viewer_8h.py`、`stress_max_clients.py`）
- `assets/` —— `app.ico` 与 `splash.png`，由 `gen_assets.py` 生成并内嵌进可执行产物

## 测试约定

- 统一使用 `python -m unittest discover -s tests -p "test*.py"`（工作目录为仓库根），`tests/` 下每个领域子目录必须保留 `__init__.py`。
- `run_tests.bat` 是测试口径唯一来源，CI 通过 `TV_CI_NO_CONDA=1` 直接调用它。
- 单模块测试示例: `python -m unittest tests.host.test_server`

## 环境陷阱

- **`time.monotonic()` 在 Windows 返回开机秒数**：测试中构造历史时间戳时必须显式传入确定时间戳或 mock，不可依赖宿主机长 uptime。
- **Qt 控件只能在主线程操作**：工作线程一律经 `ViewerPort` / Qt `QueuedConnection` 信号回投主线程。
- **`QImage` 缓冲所有权与 4 字节行对齐**：严禁直接传 numpy 裸指针给 `QImage(...)`（非 4 字节对齐宽度如 `854*3=2562` 会直接触发 `0xC0000409` 访问冲突）。统一通过 `cooppeek/ui/widgets.py` 的 `VideoCanvas` 复用自有 `QImage(w, h, Format_BGR888)` 按 `bytesPerLine()` 写入。
- **DPI 感知复查**：以 `cooppeek/ui/dpi.py` 的 `declared_per_monitor_v2()` 复查实际上下文为准，不可仅凭 `enable_dpi_awareness()` 返回 `True` 下结论。
- **`requirements.txt` 版本上下界**：保持既有上下界约束，不随意移除。

## 编码与风格

- `*.bat` 必须保持 **ANSI / GBK（cp936）** 与 `chcp 936`。
- 其余文本文件均为 **UTF-8 无 BOM**；所有 `.py` 首行保留 `# -*- coding: utf-8 -*-`。
- 注释与文档字符串使用中文并写明原因；日志与异常消息统一使用 `%` 风格并经 `cooppeek.core.logging.get_logger()` 输出。

## 安全与提交

- 敏感与本地产物（`config.json*`、`accounts.json*`、`certs/`、`logs/`、`vendor/`、`dist/`、`frpc.exe`、`image-request*.json`、`*.e2e_bak`、`.mypy_cache/` 等）已被 `.gitignore` 与 `.pre-commit-config.yaml` 双重拦截，任何情况下不入库。
- 首次克隆后务必在 `fps-screen` 环境中执行 `pip install -r requirements-dev.txt && pre-commit install`，提交时自动校验 `ruff-check`、`ruff-format --check`、`check-yaml`、`check-toml`、`actionlint`（`.github/workflows/*.yml`/`.yaml` 工作流静态校验）、私钥、合并冲突标记、大文件、`.bat` GBK（`cp936`）+ `chcp 936`、`.py` UTF-8 无 BOM + 编码头与敏感文件名；手工全量复核可运行 `pre-commit run --all-files`（与 CI 门禁口径一致）。
- 推送前运行 `ruff format --check host.py viewer.py gen_assets.py cooppeek scripts tests`（如需自动格式化请先执行 `ruff format host.py viewer.py gen_assets.py cooppeek scripts tests`）、`ruff check host.py viewer.py gen_assets.py cooppeek scripts tests`、`python -m mypy` 与 `run_tests.bat`；提交信息沿用 conventional commits。
