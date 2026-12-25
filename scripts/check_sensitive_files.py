# -*- coding: utf-8 -*-
"""拦截 .gitignore 中登记的敏感产物与本地缓存文件，防止凭据或本机路径误入 Git 历史。"""

from __future__ import annotations

import fnmatch
import sys

# 任意层级目录名命中即拦截（对应 .gitignore 中的缓存、证书、运行期及本地工具目录）
_BLOCKED_DIR_SEGMENTS: tuple[tuple[str, str], ...] = (
    (".mypy_cache", "mypy 缓存 JSON 可能包含本机绝对路径（见 .gitignore）"),
    (".pytest_cache", "pytest 本地缓存目录禁止入库（见 .gitignore）"),
    (".ruff_cache", "ruff 本地缓存目录禁止入库（见 .gitignore）"),
    ("certs", "代码签名证书目录可能包含私钥，禁止入库（见 .gitignore）"),
    ("logs", "运行期日志目录可能包含敏感诊断信息，禁止入库（见 .gitignore）"),
    ("vendor", "第三方依赖本地副本禁止入库（见 .gitignore）"),
    (".workbuddy", "本地工具记忆目录可能包含公网地址/隧道信息，禁止入库（见 .gitignore）"),
    (".archify", "本地 AI 工具会话产物禁止入库（见 .gitignore）"),
)

# 仓库根路径前缀命中即拦截（避免误伤 tests/dist/ 等合法包目录）
_BLOCKED_ROOT_PREFIXES: tuple[tuple[str, str], ...] = (
    ("build/", "构建产物目录 /build/ 禁止入库（见 .gitignore）"),
    ("dist/", "构建产物目录 /dist/ 禁止入库（见 .gitignore）"),
    ("docs/ui-preview/", "本地大体积 UI 预览截图目录禁止入库（见 .gitignore）"),
)

# 文件名通配命中即拦截（不匹配 config.example.json 等合法模板文件）
_BLOCKED_BASENAME_PATTERNS: tuple[tuple[str, str], ...] = (
    (
        "image-request*.json",
        "一次性生图请求体含 OSS AccessKeyId/signature，禁止入库（见 .gitignore）",
    ),
    ("config.json", "运行期配置文件可能含明文 frp token，禁止入库（见 .gitignore）"),
    ("config.json.*", "运行期配置临时/损坏副本可能含明文 frp token，禁止入库（见 .gitignore）"),
    ("accounts.json", "账户表含口令哈希，禁止入库（见 .gitignore）"),
    ("accounts.json.*", "账户表副本/bootstrap 标记禁止入库（见 .gitignore）"),
    ("*.e2e_bak", "压测备份文件可能含真实 config.json 凭据，禁止入库（见 .gitignore）"),
    ("frpc.exe", "本地第三方二进制 frpc.exe 禁止入库（见 .gitignore）"),
    ("_tmp_*.py", "临时调试脚本禁止入库（见 .gitignore）"),
    ("teamvision-promo*.jpg", "本地宣传素材图禁止入库（见 .gitignore）"),
    ("*.pfx", "代码签名 PFX 证书含私钥，禁止入库（见 .gitignore）"),
)


def _normalize_path(raw_path: str) -> str:
    """将路径统一转换为不含前导 ./ 的 POSIX 相对路径。"""
    normalized = raw_path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def check_sensitive_path(raw_path: str) -> str | None:
    """检查单个路径是否命中敏感/本地产物黑名单；命中时返回原因，否则返回 None。"""
    norm = _normalize_path(raw_path)
    lower = norm.lower()
    parts = [p for p in lower.split("/") if p]
    if not parts:
        return None

    for prefix, reason in _BLOCKED_ROOT_PREFIXES:
        if lower.startswith(prefix) or lower == prefix.rstrip("/"):
            return f"{raw_path}: {reason}"

    dir_parts = parts[:-1]
    for seg, reason in _BLOCKED_DIR_SEGMENTS:
        if seg in dir_parts or parts[-1] == seg:
            return f"{raw_path}: {reason}"

    basename = parts[-1]
    for pattern, reason in _BLOCKED_BASENAME_PATTERNS:
        if fnmatch.fnmatch(basename, pattern):
            return f"{raw_path}: {reason}"

    return None


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：检查传入的所有文件路径。"""
    args = sys.argv[1:] if argv is None else argv
    errors: list[str] = []
    for raw_path in args:
        err = check_sensitive_path(raw_path)
        if err is not None:
            errors.append(err)

    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
