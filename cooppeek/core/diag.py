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
from typing import IO, Any, TextIO

from cooppeek.core.config import cfg_section, register_policy
from cooppeek.core.constants import APP_ID, APP_NAME, APP_VERSION
from cooppeek.core.logging import LOG_NAME_RE

_SECRET_PARTS = ("password", "passwd", "token", "secret", "credential", "private")
_SECRET_KEYS = {"user", "username", "dk", "hash", "proof"}
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")
# 兜底脱敏常见凭据与邀请码格式，覆盖已轮转或来自外部启动器的未知密钥；
# 单行规则仅匹配水平空白 [ \t]，保证日志原始换行符（\r\n / \n）不被改写。
_SAKURA_FLAG_RE = re.compile(
    r"""((?:^|[ \t'"(\[])-f['"]?(?:[ \t]*,[ \t]*|[ \t]+)['"]?)([^\s:'",]+)(:(?![\\/])[^\s'",\])]+)""",
    re.MULTILINE,
)
_INVITE_CODE_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])CP3:[A-Za-z0-9_-]+")
_BEARER_RE = re.compile(r"(?i)(\bBearer[ \t]+)([^\s,;'\")\]\r\n]+)")
_KV_SECRET_RE = re.compile(
    r"""(?i)"""
    r"""((?:^|[ \t,;{(&?'"\[])"""
    r"""(?:[A-Za-z0-9_.-]*(?:password|passwd|token|secret|credential|private_key|api_key|access_key)[A-Za-z0-9_.-]*|username)"""
    r"""['"]?[ \t]*(?:=|:)[ \t]*)"""
    r"""(?:"([^"\r\n]*)"|'([^'\r\n]*)'|([^\s,;'"&)}\]\r\n]+))""",
    re.MULTILINE,
)
_LOGIN_USER_RE = re.compile(r"((?:以用户|登录用户)[ \t]+)(\S+)")
_FALLBACK_FILES = 6
_MAX_PEM_BUFFER_CHARS = 65536
_STREAM_BATCH_BYTES = 65536


class _CurrentPidSentinel:
    """区分未传 pid（默认当前进程）与显式传入 pid=None（跨进程收集）。"""


_CURRENT_PID = _CurrentPidSentinel()


def _is_secret_key(key: object) -> bool:
    # 凭据字段可能带前缀或后缀（如 password_enc），只匹配完整字段名会漏掉它们。
    name = str(key).casefold()
    return name in _SECRET_KEYS or any(part in name for part in _SECRET_PARTS)


def redact(obj: object) -> object:
    """复制配置容器并遮蔽凭据，避免改变运行中的配置。"""
    if isinstance(obj, dict):
        return {key: "***" if _is_secret_key(key) else redact(value) for key, value in obj.items()}
    if isinstance(obj, (tuple, list)):
        return [redact(value) for value in obj]
    return obj


def _pid_matches(path: Path, pid: int) -> bool:
    match = LOG_NAME_RE.fullmatch(path.name)
    return match is not None and match[2] == str(pid)


def recent_log_files(
    logs_dir: str | os.PathLike[str] | None,
    days: int = 2,
    now: float | None = None,
    pid: int | None = None,
) -> list[str]:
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


def _collection_note(
    logs_dir: str | os.PathLike[str] | None, pid: int | None, collected: list[Path]
) -> str:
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
        scope,
        len(collected),
        "\n  ".join(path.name for path in collected),
    )


def build_report_text(
    config: dict[str, Any] | None, extra_text: str = "", role: str = "host"
) -> str:
    """静态配置与运行态附注沿用原报告口径，便于版本间对照排障。"""
    lines = [
        "%s 诊断报告（生成于 %s）" % (APP_NAME, time.strftime("%Y-%m-%d %H:%M:%S")),
        "版本: %s" % APP_VERSION,
        "Python: %s" % sys.version.replace("\n", " "),
    ]
    if role == "viewer":
        lines.append("角色: 观看端")
    else:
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
        lines.extend(
            (
                "监听形态: %s:%s" % (listen_form, host.get("port", "")),
                "账户准入: %s" % ("开启" if auth.get("enabled", False) else "关闭"),
                "注册策略: %s" % register_policy(auth),
                "公网地址: %s" % cfg_section(host, "frp").get("public_addr", ""),
                "延迟 P95: 由观看端统计",
            )
        )
    if extra_text:
        lines.extend(("", extra_text.rstrip()))
    return _redact_text("\n".join(lines) + "\n", _secret_pattern(config))


def _mask_kv_secret(match: re.Match[str]) -> str:
    prefix = match.group(1)
    dq_val = match.group(2)
    if dq_val is not None:
        return prefix + ('""' if dq_val == "" else '"***"')
    sq_val = match.group(3)
    if sq_val is not None:
        return prefix + ("''" if sq_val == "" else "'***'")
    return prefix + "***"


def _has_kv_hint(lowered: str) -> bool:
    return (
        "token" in lowered
        or "password" in lowered
        or "secret" in lowered
        or "passwd" in lowered
        or "credential" in lowered
        or "private_key" in lowered
        or "api_key" in lowered
        or "access_key" in lowered
        or "username" in lowered
    )


def _has_single_line_hint(text: str, lowered: str) -> bool:
    # 利用 C 层 str.__contains__ 预过滤，洁净日志行直接跳过 5 条单行正则，避免 _KV_SECRET_RE 回溯。
    return (
        "-f" in text
        or _has_kv_hint(lowered)
        or "cp3:" in lowered
        or "bearer" in lowered
        or "用户" in text
    )


def _redact_single_line_patterns(line: str) -> str:
    """对单行文本按需执行 5 条单行脱敏正则，命中预过滤关键字时才触发对应规则。"""
    lowered = line.lower()
    if not _has_single_line_hint(line, lowered):
        return line
    if "-f" in line and ":" in line:
        line = _SAKURA_FLAG_RE.sub(r"\1***\3", line)
    if "cp3:" in lowered:
        line = _INVITE_CODE_RE.sub("CP3:***", line)
    if "bearer" in lowered:
        line = _BEARER_RE.sub(r"\1***", line)
    if ("=" in line or ":" in line) and _has_kv_hint(lowered):
        line = _KV_SECRET_RE.sub(_mask_kv_secret, line)
    if "以用户" in line or "登录用户" in line:
        line = _LOGIN_USER_RE.sub(r"\1***", line)
    return line


def _redact_non_pem_chunk(chunk: str, pattern: re.Pattern[str] | None = None) -> str:
    if pattern is not None:
        chunk = pattern.sub("***", chunk)
    if len(chunk) <= _STREAM_BATCH_BYTES:
        if not _has_single_line_hint(chunk, chunk.lower()):
            return chunk
        return "".join(
            _redact_single_line_patterns(line) for line in chunk.splitlines(keepends=True)
        )
    parts: list[str] = []
    pos = 0
    total = len(chunk)
    while pos < total:
        end = min(pos + _STREAM_BATCH_BYTES, total)
        if end < total:
            nl = chunk.find("\n", end)
            end = total if nl == -1 else nl + 1
        piece = chunk[pos:end]
        if not _has_single_line_hint(piece, piece.lower()):
            parts.append(piece)
        else:
            parts.extend(
                _redact_single_line_patterns(line) for line in piece.splitlines(keepends=True)
            )
        pos = end
    return "".join(parts)


def _redact_text(text: str, pattern: re.Pattern[str] | None = None) -> str:
    """统一脱敏文本报告与日志：先替换已知配置字面值与 PEM 私钥，再按模式兜底清理。"""
    if not text:
        return text
    if "-----BEGIN " in text:
        text = _PEM_PRIVATE_KEY_RE.sub("***", text)
    return _redact_non_pem_chunk(text, pattern)


def _stream_redacted_log(src: TextIO, dst: IO[bytes], pattern: re.Pattern[str] | None) -> None:
    """按有界行批流式脱敏并写入 zip 成员；仅在 PEM 私钥多行块内做有界缓冲。"""
    pem_buf: list[str] = []
    pem_chars = 0

    def _emit(text: str) -> None:
        if text:
            dst.write(text.encode("utf-8", "surrogateescape"))

    def _flush_pem_chunk(chunk: str) -> None:
        nonlocal pem_chars
        redacted = _PEM_PRIVATE_KEY_RE.sub("***", chunk)
        if "-----BEGIN " in redacted:
            match = _PEM_BEGIN_RE.search(redacted)
            if match is not None:
                prefix = redacted[: match.start()]
                tail = redacted[match.start() :]
                if prefix:
                    _emit(_redact_non_pem_chunk(prefix, pattern))
                pem_buf.append(tail)
                pem_chars = len(tail)
                return
        _emit(_redact_non_pem_chunk(redacted, pattern))

    while True:
        batch = src.readlines(_STREAM_BATCH_BYTES)
        if not batch:
            break
        joined = "".join(batch)
        if not pem_buf and "-----BEGIN " not in joined:
            _emit(_redact_non_pem_chunk(joined, pattern))
            continue

        out_parts: list[str] = []
        for line in batch:
            if pem_buf:
                pem_buf.append(line)
                pem_chars += len(line)
                if "-----END " in line and _PEM_END_RE.search(line) is not None:
                    chunk = "".join(pem_buf)
                    pem_buf.clear()
                    pem_chars = 0
                    if out_parts:
                        _emit("".join(out_parts))
                        out_parts.clear()
                    _flush_pem_chunk(chunk)
                elif pem_chars >= _MAX_PEM_BUFFER_CHARS:
                    chunk = "".join(pem_buf)
                    pem_buf.clear()
                    pem_chars = 0
                    if out_parts:
                        _emit("".join(out_parts))
                        out_parts.clear()
                    _emit(_redact_non_pem_chunk(chunk, pattern))
                continue

            if "-----BEGIN " in line and _PEM_BEGIN_RE.search(line) is not None:
                if out_parts:
                    _emit("".join(out_parts))
                    out_parts.clear()
                if "-----END " in line and _PEM_END_RE.search(line) is not None:
                    _flush_pem_chunk(line)
                else:
                    pem_buf.append(line)
                    pem_chars = len(line)
                continue

            if pattern is not None:
                line = pattern.sub("***", line)
            out_parts.append(_redact_single_line_patterns(line))

        if out_parts:
            _emit("".join(out_parts))

    # 文件末尾未闭合的 BEGIN 缓冲必须刷出，避免丢失日志内容。
    if pem_buf:
        _emit(_redact_non_pem_chunk("".join(pem_buf), pattern))
        pem_buf.clear()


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
    return re.compile(
        "|".join(re.escape(value) for value in sorted(secrets, key=len, reverse=True))
    )


def build_report_zip(
    dest_dir: str | os.PathLike[str],
    *,
    config: dict[str, Any] | None,
    logs_dir: str | os.PathLike[str] | None = None,
    extra_text: str = "",
    pid: int | None | _CurrentPidSentinel = _CURRENT_PID,
    role: str = "host",
) -> Path:
    """最终文件原子发布；默认仅收当前进程日志，单份日志轮转或被占用不影响诊断包。"""
    target_pid: int | None = os.getpid() if isinstance(pid, _CurrentPidSentinel) else pid
    directory = Path(dest_dir)
    directory.mkdir(parents=True, exist_ok=True)
    name = "%s-diag-%s-%d-pid%d.zip" % (
        APP_ID,
        time.strftime("%Y%m%d-%H%M%S"),
        time.time_ns(),
        os.getpid(),
    )
    dest = directory / name
    pattern = _secret_pattern(config)
    fd, temp = tempfile.mkstemp(suffix=".part", dir=directory)
    try:
        os.close(fd)
        with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as archive:
            collected: list[Path] = []
            for item in recent_log_files(logs_dir, pid=target_pid):
                path = Path(item)
                try:
                    # 按行流式读取并保留原日志换行符（newline=""），避免整文件驻留内存。
                    src = path.open("r", encoding="utf-8", errors="surrogateescape", newline="")
                except OSError:
                    continue
                with src, archive.open("logs/" + path.name, "w") as dst:
                    _stream_redacted_log(src, dst, pattern)
                collected.append(path)
            note = _collection_note(logs_dir, target_pid, collected)
            report = build_report_text(
                config, "\n".join(filter(None, (extra_text.rstrip(), note))), role=role
            )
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
