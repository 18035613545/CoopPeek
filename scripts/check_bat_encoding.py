# -*- coding: utf-8 -*-
"""校验暂存的 .bat 脚本编码与代码页：必须为无 BOM 的 GBK（cp936）且包含 chcp 936。"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_UTF8_BOM = b"\xef\xbb\xbf"
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")
# 匹配有效的 chcp 936 指令行（排除 rem / :: 注释，允许行首 @ 与重定向如 >nul）
_CHCP_936_RE = re.compile(r"^\s*@?chcp\s+936(?:\s|>|$)", re.IGNORECASE)


def check_bat_file(path: Path) -> list[str]:
    """检查单个 .bat 文件，返回错误描述列表（空列表表示通过）。"""
    errors: list[str] = []
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return [f"{path}: 无法读取文件 ({exc})"]

    if raw.startswith(_UTF8_BOM):
        errors.append(
            f"{path}: 检测到 UTF-8 BOM；.bat 脚本必须以无 BOM 的 ANSI/GBK (cp936) 编码保存"
        )
        return errors

    if raw.startswith(_UTF16_BOMS):
        errors.append(
            f"{path}: 检测到 UTF-16 BOM；.bat 脚本必须以无 BOM 的 ANSI/GBK (cp936) 编码保存"
        )
        return errors

    try:
        text = raw.decode("cp936")
    except UnicodeDecodeError as exc:
        errors.append(
            f"{path}: 无法按 GBK (cp936) 解码（偏移 {exc.start}）；"
            "请将文件转换为 ANSI/GBK (cp936) 无 BOM 保存"
        )
        return errors

    has_chcp = any(_CHCP_936_RE.match(line) for line in text.splitlines())
    if not has_chcp:
        errors.append(
            f"{path}: 缺少有效的 `chcp 936` 指令（建议放在第 2 行，如 `chcp 936 >nul`）"
        )

    return errors


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：检查传入的所有 .bat 文件路径。"""
    args = sys.argv[1:] if argv is None else argv
    all_errors: list[str] = []
    for raw_path in args:
        all_errors.extend(check_bat_file(Path(raw_path)))

    if all_errors:
        for err in all_errors:
            print(err, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
