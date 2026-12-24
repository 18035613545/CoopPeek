# -*- coding: utf-8 -*-
"""导出必要的排障资料，默认优先收集指定进程而不是混合两端日志。"""

import json
import os
import re
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from cooppeek.core.config import cfg_section, register_policy
from cooppeek.core.constants import APP_ID, APP_NAME, APP_VERSION
from cooppeek.core.logging import LOG_NAME_RE

_SECRET_PARTS = ("password", "passwd", "token", "secret", "credential", "private")
_SECRET_KEYS = {"user", "username", "dk", "hash", "proof"}
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_FALLBACK_FILES = 6


def _is_secret_key(key: object) -> bool:
    # 凭据字段可能带前缀或后缀（如 password_enc），只匹配完整字段名会漏掉它们。
    name = str(key).casefold()
    return name in _SECRET_KEYS or any(part in name for part in _SECRET_PARTS)


def redact(obj: object) -> object:
    """复制配置容器并遮蔽凭据，避免改变运行中的配置。"""
    if isinstance(obj, dict):
        return {key: "***" if _is_secret_key(key) else redact(value)
                for key, value in obj.items()}
    if isinstance(obj, (tuple, list)):
        return [redact(value) for value in obj]
    return obj


def _pid_matches(path: Path, pid: int) -> bool:
    match = LOG_NAME_RE.fullmatch(path.name)
    return match is not None and match[2] == str(pid)


def recent_log_files(logs_dir: str | os.PathLike[str] | None, days: int = 2,
                     now: float | None = None, pid: int | None = None) -> list[str]:
    if not logs_dir or days <= 0:
        return []
    today = datetime.fromtimestamp(time.time() if now is None else now).date()
    cutoff = (today - timedelta(days=days - 1)).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")
    candidates: list[tuple[float, Path]] = []
    try:
        for path in Path(logs_dir).iterdir():
            match = LOG_NAME_RE.fullmatch(path.name)
            if match is None or not cutoff <= match[1] <= end:
                continue
            try:
                if not path.is_symlink() and path.is_file():
                    candidates.append((path.stat().st_mtime, path))
            except OSError:
                continue
    except OSError:
        return []
    selected = sorted(str(path) for _, path in candidates if pid is None or _pid_matches(path, pid))
    if selected or pid is None:
        return selected
    # 重启后当前 PID 可能没有日志，回退到有限份历史日志并在报告里明确声明。
    return [str(path) for _, path in sorted(candidates, reverse=True)[:_FALLBACK_FILES]]


def _collection_note(logs_dir: str | os.PathLike[str] | None,
                     pid: int | None, collected: list[Path]) -> str:
    if not logs_dir:
        return "诊断包日志：未指定日志目录，本次未收集任何日志"
    if not collected:
        return "诊断包日志：时间窗内未收集到可读日志"
    if pid is None:
        scope = "未指定 PID，可能包含同机另一端日志"
    elif any(_pid_matches(path, pid) for path in collected):
        scope = "本进程（PID %d）" % pid
    else:
        scope = "本进程（PID %d）无日志，已回退，可能包含同机另一端日志" % pid
    return "诊断包日志：%s，共 %d 份\n  %s" % (
        scope, len(collected), "\n  ".join(path.name for path in collected))


def build_report_text(config: dict[str, Any] | None, extra_text: str = "") -> str:
    """静态配置与运行态附注沿用原报告口径，便于版本间对照排障。"""
    host = cfg_section(config, "host")
    auth = cfg_section(host, "auth")
    listen = host.get("listen_host")
    target = listen.strip() if isinstance(listen, str) else ""
    if not target:
        listen_form = "127.0.0.1（回环/指定地址，非法值兜底）"
    elif target in ("0.0.0.0", "::"):
        listen_form = "%s（全网卡）" % target
    else:
        listen_form = "%s（回环/指定地址）" % target
    lines = ["%s 诊断报告（生成于 %s）" % (APP_NAME, time.strftime("%Y-%m-%d %H:%M:%S")),
             "版本: %s" % APP_VERSION, "Python: %s" % sys.version.replace("\n", " "),
             "监听形态: %s:%s" % (listen_form, host.get("port", "")),
             "账户准入: %s" % ("开启" if auth.get("enabled", False) else "关闭"),
             "注册策略: %s" % register_policy(auth),
             "公网地址: %s" % cfg_section(host, "frp").get("public_addr", ""),
             "延迟 P95: 由观看端统计"]
    if extra_text:
        lines.extend(("", extra_text.rstrip()))
    return "\n".join(lines) + "\n"


def _secret_pattern(config: object) -> re.Pattern[str] | None:
    # 已知凭据可能出现在日志或附注中；按字面值替换，不能识别配置外的未知秘密。
    secrets: set[str] = set()

    def collect(value: object, sensitive: bool = False) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                collect(child, sensitive or _is_secret_key(key))
        elif isinstance(value, (tuple, list)):
            for child in value:
                collect(child, sensitive)
        elif sensitive and isinstance(value, str) and value:
            secrets.add(value)

    collect(config)
    if not secrets:
        return None
    # 重叠时优先匹配长值，也避免重复扫描并改动新生成的遮蔽标记。
    return re.compile("|".join(re.escape(value) for value in sorted(secrets, key=len, reverse=True)))


def build_report_zip(dest_dir: str | os.PathLike[str], *, config: dict[str, Any] | None,
                     logs_dir: str | os.PathLike[str] | None = None,
                     extra_text: str = "", pid: int | None = None) -> Path:
    """最终文件原子发布；单份日志轮转或被占用不影响诊断包。"""
    directory = Path(dest_dir)
    directory.mkdir(parents=True, exist_ok=True)
    name = "%s-diag-%s-%d-pid%d.zip" % (APP_ID, time.strftime("%Y%m%d-%H%M%S"),
                                        time.time_ns(), os.getpid())
    dest = directory / name
    pattern = _secret_pattern(config)
    fd, temp = tempfile.mkstemp(suffix=".part", dir=directory)
    try:
        os.close(fd)
        with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as archive:
            collected: list[Path] = []
            for item in recent_log_files(logs_dir, pid=pid):
                path = Path(item)
                try:
                    # 二进制读取保留原日志的换行符，便于与本地日志对照。
                    data = path.read_bytes()
                except OSError:
                    continue
                text = data.decode("utf-8", "surrogateescape")
                text = _PEM_PRIVATE_KEY_RE.sub("***", text)
                if pattern is not None:
                    text = pattern.sub("***", text)
                data = text.encode("utf-8", "surrogateescape")
                archive.writestr("logs/" + path.name, data)
                collected.append(path)
            note = _collection_note(logs_dir, pid, collected)
            report = build_report_text(config, "\n".join(filter(None, (extra_text.rstrip(), note))))
            report = _PEM_PRIVATE_KEY_RE.sub("***", report)
            if pattern is not None:
                report = pattern.sub("***", report)
            archive.writestr("report.txt", report.encode("utf-8", "replace"))
            dump = json.dumps(redact(config or {}), ensure_ascii=False, indent=2)
            archive.writestr("config.json", dump.encode("utf-8", "backslashreplace"))
        os.replace(temp, dest)
    finally:
        try:
            os.unlink(temp)
        except OSError:
            pass
    return dest
