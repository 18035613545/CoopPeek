# -*- coding: utf-8 -*-
"""樱花 frpc 子进程与外部托管服务生命周期管理。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from typing import Any

from cooppeek.core.config import cfg_section
from cooppeek.core.logging import get_logger, mask_secret
from cooppeek.core.paths import app_dirs, exe_dir


def sanitize_secret(text: str, secret: str) -> str:
    """将日志与错误信息中出现的明文 token 替换为脱敏串。"""
    if not text or not secret:
        return text
    return text.replace(secret, mask_secret(secret))


class FrpManager:
    """frpc 隧道子进程管理器：无 tasklist 进程扫描、启动验活与可靠停机。"""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self._proc: subprocess.Popen[str] | None = None
        self._external_running = False
        self._ext_probe_at = 0.0
        self._ext_probe_ok = False
        self._last_frpc_line = ""
        self._lock = threading.Lock()

    @staticmethod
    def _iter_process_names() -> list[str]:
        """用 Win32 Toolhelp32 快照枚举进程映像名，不拉起 tasklist 子进程。"""
        if sys.platform != "win32":
            return []
        try:
            import ctypes
            from ctypes import wintypes
        except Exception:
            return []

        th32cs_snapprocess = 0x00000002
        max_path = 260

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * max_path),
            ]

        names: list[str] = []
        snapshot: Any = None
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
            kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
            kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
            kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            snapshot = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
            if not snapshot or snapshot == wintypes.HANDLE(-1).value:
                return []
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
                return []
            while True:
                names.append(str(entry.szExeFile))
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
        except Exception:
            return []
        finally:
            if snapshot:
                try:
                    ctypes.windll.kernel32.CloseHandle(snapshot)
                except Exception:
                    pass
        return names

    @classmethod
    def _sakura_service_running(cls) -> bool:
        try:
            return any(name.lower() == "sakurafrpservice.exe" for name in cls._iter_process_names())
        except Exception:
            return False

    @staticmethod
    def _resolve_sakura_credentials(frp_token: Any, frp_tunnels: Any) -> tuple[str, str]:
        token = "" if frp_token is None else str(frp_token).strip()
        tunnel_ids = "" if frp_tunnels is None else str(frp_tunnels).strip()
        if token and tunnel_ids:
            return token, tunnel_ids

        candidates: list[str] = []
        program_data = os.environ.get("ProgramData")
        if program_data:
            candidates.append(os.path.join(program_data, "SakuraFrpService", "config.json"))
        for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA", "ProgramW6432"):
            base = os.environ.get(env_name)
            if base:
                candidates.append(os.path.join(base, "SakuraFrpLauncher", "config.json"))

        for path in candidates:
            try:
                with open(path, encoding="utf-8") as stream:
                    data = json.load(stream)
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            if not token:
                token = str(data.get("token") or "").strip()
            if not tunnel_ids:
                ids = data.get("auto_start_tunnels") or []
                id_list: list[str] = []
                if isinstance(ids, list):
                    for item in ids:
                        if isinstance(item, bool):
                            continue
                        if isinstance(item, (int, float)):
                            id_list.append(str(int(item)))
                        elif isinstance(item, str) and item.strip().isdigit():
                            id_list.append(item.strip())
                tunnel_ids = ",".join(id_list)
            if token and tunnel_ids:
                break
        return token, tunnel_ids

    @staticmethod
    def _locate_frpc(raw_path: str) -> str:
        frpc_path = raw_path or "frpc.exe"
        if not os.path.isabs(frpc_path):
            candidate = os.path.join(exe_dir(), frpc_path)
            if os.path.exists(candidate):
                return candidate
        if os.path.exists(frpc_path):
            return frpc_path
        search_dirs: list[str] = []
        raw_dir = os.path.dirname(frpc_path)
        if raw_dir:
            search_dirs.append(raw_dir if os.path.isabs(raw_dir) else os.path.join(exe_dir(), raw_dir))
        search_dirs.extend(app_dirs())
        for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA", "ProgramW6432"):
            base = os.environ.get(env_name)
            if base:
                search_dirs.append(os.path.join(base, "SakuraFrpLauncher"))
        for directory in search_dirs:
            for alt_name in ("frpc.exe", "frpc_windows_amd64.exe", "frpc_windows_386.exe"):
                alt = os.path.join(directory, alt_name)
                if os.path.exists(alt):
                    return alt
        return frpc_path

    _READY_MARKERS: tuple[str, ...] = (
        "start proxy success",
        "login to server success",
        "proxy added",
        "启动成功",
        "映射启动成功",
        "连接节点成功",
        "已连接到节点",
    )
    _ERROR_MARKERS: tuple[str, ...] = (
        "error",
        "failed",
        "失败",
        "错误",
    )

    @classmethod
    def _is_ready_output(cls, line: str) -> bool:
        """判断 frpc 输出行是否表示隧道已健康就绪，排除含错误关键字的行。"""
        lower = line.lower()
        if any(err in lower for err in cls._ERROR_MARKERS):
            return False
        return any(marker in lower for marker in cls._READY_MARKERS)

    def start(self) -> tuple[bool, str]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return True, "frpc 已在运行"
            if self._sakura_service_running():
                self._external_running = True
                self._ext_probe_at = time.monotonic()
                self._ext_probe_ok = True
                return True, "已检测到 SakuraFrpService 正在运行，隧道由樱花启动器管理"
            frp = cfg_section(cfg_section(self.cfg, "host"), "frp")
            token, tunnel_ids = self._resolve_sakura_credentials(
                frp.get("token", ""), frp.get("tunnel_ids", ""),
            )
            if not token or not tunnel_ids:
                return False, "host.frp 缺少 token 或 tunnel_ids，请先在隧道设置中填写"
            frpc_path = self._locate_frpc(str(frp.get("frpc_path", "frpc.exe") or "frpc.exe"))
            if not os.path.exists(frpc_path):
                return False, "未找到 frpc 程序: %s" % frpc_path
            try:
                proc = subprocess.Popen(
                    [frpc_path, "-f", "%s:%s" % (token, tunnel_ids)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            except Exception as exc:
                return False, "启动 frpc 失败: %s" % sanitize_secret(str(exc), token)
            # 自持有子进程与外部托管互斥，立即复位 latch 防孤儿进程无法停止。
            self._external_running = False
            self._last_frpc_line = ""
            self._proc = proc

        ready_evt = threading.Event()
        eof_evt = threading.Event()
        wake_evt = threading.Event()
        reader = threading.Thread(
            target=self._read_output,
            args=(proc, token, ready_evt, eof_evt, wake_evt),
            daemon=True,
        )
        reader.start()

        # 事件驱动等待：收到健康启动输出或进程退出即提前唤醒，仍以 1.0s 为上限兜底。
        deadline = time.monotonic() + 1.0
        if proc.stdout is None:
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        else:
            while not ready_evt.is_set() and proc.poll() is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                if eof_evt.is_set():
                    try:
                        proc.wait(timeout=min(0.2, remaining))
                    except subprocess.TimeoutExpired:
                        pass
                    break
                wake_evt.wait(timeout=remaining)

        if proc.poll() is not None:
            reader.join(timeout=0.5)
            with self._lock:
                if self._proc is proc:
                    self._proc = None
            detail = self._last_frpc_line or "详见日志（常见为 token 或隧道 ID 错误）"
            return False, "frpc 启动后立即退出（rc=%s）：%s" % (proc.returncode, detail)
        return True, "frpc 已启动（隧道: %s）" % tunnel_ids

    def _read_output(
        self,
        proc: subprocess.Popen[str],
        token: str,
        ready_evt: threading.Event | None = None,
        eof_evt: threading.Event | None = None,
        wake_evt: threading.Event | None = None,
    ) -> None:
        log = get_logger()
        if proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                cleaned = line.rstrip()
                if not cleaned:
                    continue
                safe = sanitize_secret(cleaned, token)
                self._last_frpc_line = safe
                log.info("frpc: %s", safe)
                if ready_evt is not None and not ready_evt.is_set() and self._is_ready_output(safe):
                    ready_evt.set()
                    if wake_evt is not None:
                        wake_evt.set()
        except Exception as exc:
            log.debug("frpc 输出读取结束: %s", sanitize_secret(str(exc), token))
        finally:
            if eof_evt is not None:
                eof_evt.set()
            if wake_evt is not None:
                wake_evt.set()

    def stop(self) -> str:
        log = get_logger()
        with self._lock:
            external = self._external_running
            proc = self._proc
        if external and self.is_running():
            log.info("SakuraFrpService 正在管理隧道，未停止外部樱花服务")
            return "樱花启动器正在托管隧道，未停止外部服务"
        if proc is None:
            return "frpc 未在运行"
        if proc.poll() is not None:
            with self._lock:
                if self._proc is proc:
                    self._proc = None
            log.info("frpc 已终止")
            return "frpc 已终止"
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass
        if proc.poll() is None:
            log.warning("未能停止 frpc（PID %s），进程仍在运行", proc.pid)
            return "未能停止 frpc（PID %s）" % proc.pid
        with self._lock:
            if self._proc is proc:
                self._proc = None
        log.info("frpc 已终止")
        return "frpc 已终止"

    def is_running(self) -> bool:
        with self._lock:
            if not self._external_running:
                return self._proc is not None and self._proc.poll() is None
            now = time.monotonic()
            if (now - self._ext_probe_at) < 2.0:
                return self._ext_probe_ok
        alive = self._sakura_service_running()
        with self._lock:
            self._ext_probe_at = time.monotonic()
            self._ext_probe_ok = alive
            if not alive:
                self._external_running = False
        if not alive:
            get_logger().info("SakuraFrpService 已停止运行，外部托管标记复位")
        return alive
