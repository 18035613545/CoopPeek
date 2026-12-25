# -*- coding: utf-8 -*-
"""校验暂存的 .py 源文件编码与编码声明：必须为无 BOM 的 UTF-8 且首行为 `# -*- coding: utf-8 -*-`。"""

from __future__ import annotations

import sys
from pathlib import Path

_UTF8_BOM = b"\xef\xbb\xbf"
_EXPECTED_HEADER = "# -*- coding: utf-8 -*-"


def check_py_file(path: Path) -> list[str]:
    """检查单个 .py 文件，返回错误描述列表（空列表表示通过）。"""
    errors: list[str] = []
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return [f"{path}: 无法读取文件 ({exc})"]

    if raw.startswith(_UTF8_BOM):
        errors.append(
            f"{path}: 检测到 UTF-8 BOM；.py 文件必须以 UTF-8 无 BOM 编码保存"
        )
        return errors

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        errors.append(
            f"{path}: 无法按 UTF-8 解码（偏移 {exc.start}）；请转换并保存为 UTF-8 无 BOM"
        )
        return errors

    lines = text.splitlines()
    first_line = lines[0] if lines else ""
    if first_line != _EXPECTED_HEADER:
        errors.append(
            f"{path}: 首行必须为 `{_EXPECTED_HEADER}`（当前为 `{first_line}`）"
        )

    return errors


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：检查传入的所有 .py 文件路径。"""
    args = sys.argv[1:] if argv is None else argv
    all_errors: list[str] = []
    for raw_path in args:
        all_errors.extend(check_py_file(Path(raw_path)))

    if all_errors:
        for err in all_errors:
            print(err, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
