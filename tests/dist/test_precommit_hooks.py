# -*- coding: utf-8 -*-
"""pre-commit 门禁配置契约与本地校验脚本的单元测试：覆盖配置钩子声明、.bat 编码、.py 编码头与敏感文件拦截。"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from scripts.check_bat_encoding import check_bat_file
from scripts.check_bat_encoding import main as bat_main
from scripts.check_py_encoding import check_py_file
from scripts.check_py_encoding import main as py_main
from scripts.check_sensitive_files import check_sensitive_path
from scripts.check_sensitive_files import main as sensitive_main

ROOT = Path(__file__).resolve().parents[2]


class TestCheckBatEncoding(unittest.TestCase):
    """验证 .bat 文件的 GBK (cp936) 编码与 chcp 936 校验。"""

    def test_valid_gbk_with_chcp_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ok.bat"
            p.write_bytes("@echo off\r\nchcp 936 >nul\r\necho 联机一眼\r\n".encode("cp936"))
            self.assertEqual(check_bat_file(p), [])
            self.assertEqual(bat_main([str(p)]), 0)

    def test_utf8_bom_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bom.bat"
            p.write_bytes(b"\xef\xbb\xbf@echo off\r\nchcp 936 >nul\r\n")
            errors = check_bat_file(p)
            self.assertTrue(errors)
            self.assertIn("UTF-8 BOM", errors[0])
            self.assertEqual(bat_main([str(p)]), 1)

    def test_missing_chcp_936_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "nochcp.bat"
            p.write_bytes("@echo off\r\nrem chcp 936 仅在注释里不算数\r\necho hi\r\n".encode("cp936"))
            errors = check_bat_file(p)
            self.assertTrue(errors)
            self.assertIn("chcp 936", errors[0])
            self.assertEqual(bat_main([str(p)]), 1)

    def test_invalid_cp936_bytes_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad_bytes.bat"
            # 0x80 在 cp936 中为非法单字节序列
            p.write_bytes(b"@echo off\r\nchcp 936 >nul\r\necho \x80\r\n")
            errors = check_bat_file(p)
            self.assertTrue(errors)
            self.assertIn("cp936", errors[0])
            self.assertEqual(bat_main([str(p)]), 1)


class TestCheckPyEncoding(unittest.TestCase):
    """验证 .py 文件的 UTF-8 无 BOM 与首行编码声明校验。"""

    def test_valid_py_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ok.py"
            p.write_bytes("# -*- coding: utf-8 -*-\nprint('中文')\n".encode())
            self.assertEqual(check_py_file(p), [])
            self.assertEqual(py_main([str(p)]), 0)

    def test_utf8_bom_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bom.py"
            p.write_bytes(b"\xef\xbb\xbf# -*- coding: utf-8 -*-\npass\n")
            errors = check_py_file(p)
            self.assertTrue(errors)
            self.assertIn("UTF-8 BOM", errors[0])
            self.assertEqual(py_main([str(p)]), 1)

    def test_missing_coding_header_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "no_header.py"
            p.write_bytes(b"print('hello')\n")
            errors = check_py_file(p)
            self.assertTrue(errors)
            self.assertIn("# -*- coding: utf-8 -*-", errors[0])
            self.assertEqual(py_main([str(p)]), 1)

    def test_non_utf8_bytes_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "gbk.py"
            p.write_bytes("# -*- coding: utf-8 -*-\n# 中文\n".encode("cp936"))
            errors = check_py_file(p)
            self.assertTrue(errors)
            self.assertIn("UTF-8", errors[0])
            self.assertEqual(py_main([str(p)]), 1)


class TestCheckSensitiveFiles(unittest.TestCase):
    """验证敏感产物与本地缓存路径拦截规则。"""

    def test_blocked_paths(self) -> None:
        blocked = [
            "image-request-test.json",
            "image-request-v2.json",
            "config.json",
            "config.json.corrupt-123",
            "config.json.1234.5678.tmp",
            "accounts.json",
            "accounts.json.bootstrap-used",
            "config.json.e2e_bak",
            ".mypy_cache/3.10/host.meta.json",
            "certs/selfsigned.pfx",
            "certs\\dev.key",
            "logs/cooppeek.log",
            "dist/CoopPeek.exe",
            "build/temp.obj",
            "docs/ui-preview/rendered/main.png",
            "frpc.exe",
            "_tmp_debug.py",
        ]
        for path in blocked:
            with self.subTest(path=path):
                self.assertIsNotNone(check_sensitive_path(path))
                self.assertEqual(sensitive_main([path]), 1)

    def test_allowed_paths(self) -> None:
        allowed = [
            "host.py",
            "setup.bat",
            "config.example.json",
            "tests/dist/test_packaging.py",
            "tests/dist/test_precommit_hooks.py",
            "cooppeek/core/config.py",
            "docs/README.md",
        ]
        for path in allowed:
            with self.subTest(path=path):
                self.assertIsNone(check_sensitive_path(path))
                self.assertEqual(sensitive_main([path]), 0)


class TestPreCommitConfigContracts(unittest.TestCase):
    """验证 .pre-commit-config.yaml 与 CI 门禁保持一致（仅使用标准库，不依赖 PyYAML）。"""

    def _read_config(self) -> str:
        return (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")

    def test_precommit_hooks_include_yaml_and_toml_checks(self) -> None:
        cfg = self._read_config()
        hooks_idx = cfg.index("repo: https://github.com/pre-commit/pre-commit-hooks")
        ruff_idx = cfg.index("repo: https://github.com/astral-sh/ruff-pre-commit")
        self.assertLess(hooks_idx, ruff_idx)
        hooks_block = cfg[hooks_idx:ruff_idx]

        for hook_id in (
            "detect-private-key",
            "check-merge-conflict",
            "check-added-large-files",
            "check-yaml",
            "check-toml",
        ):
            with self.subTest(hook_id=hook_id):
                self.assertRegex(
                    hooks_block,
                    rf"(?m)^\s*-\s*id:\s*{re.escape(hook_id)}\s*$",
                )

    def test_ruff_hooks_include_check_and_readonly_format(self) -> None:
        cfg = self._read_config()
        ruff_idx = cfg.index("repo: https://github.com/astral-sh/ruff-pre-commit")
        local_idx = cfg.index("repo: local")
        self.assertLess(ruff_idx, local_idx)
        ruff_block = cfg[ruff_idx:local_idx]

        self.assertRegex(ruff_block, r"(?m)^\s*-\s*id:\s*ruff-check\s*$")
        self.assertRegex(
            ruff_block,
            r'(?m)^\s*-\s*id:\s*ruff-format\s*\n\s+args:\s*\[[^\]]*"--check"[^\]]*\]\s*$',
        )

    def test_actionlint_hook_is_pinned_and_targets_workflows(self) -> None:
        cfg = self._read_config()
        ruff_idx = cfg.index("repo: https://github.com/astral-sh/ruff-pre-commit")
        actionlint_idx = cfg.index("repo: https://github.com/Mateusz-Grzelinski/actionlint-py")
        local_idx = cfg.index("repo: local")
        self.assertLess(ruff_idx, actionlint_idx)
        self.assertLess(actionlint_idx, local_idx)
        actionlint_block = cfg[actionlint_idx:local_idx]

        self.assertRegex(
            actionlint_block,
            r"(?m)^\s+rev:\s*[0-9a-f]{40}\b",
        )
        self.assertRegex(actionlint_block, r"(?m)^\s*-\s*id:\s*actionlint\s*$")
        files_match = re.search(
            r"(?m)^\s+files:\s*(\S+)\s*(?:#.*)?$",
            actionlint_block,
        )
        self.assertIsNotNone(files_match, "actionlint 钩子必须显式声明 files 匹配工作流路径")
        assert files_match is not None
        pattern = re.compile(files_match.group(1))
        for workflow_path in (
            ".github/workflows/test.yml",
            ".github/workflows/release.yml",
            ".github/workflows/extra.yaml",
        ):
            with self.subTest(workflow_path=workflow_path):
                self.assertRegex(workflow_path, pattern)
        for non_workflow_path in (
            ".pre-commit-config.yaml",
            "docs/example.yml",
            ".github/dependabot.yml",
        ):
            with self.subTest(non_workflow_path=non_workflow_path):
                self.assertNotRegex(non_workflow_path, pattern)

    def test_local_hooks_are_preserved(self) -> None:
        cfg = self._read_config()
        local_idx = cfg.index("repo: local")
        local_block = cfg[local_idx:]

        for hook_id in ("check-bat-encoding", "check-py-encoding", "check-sensitive-files"):
            with self.subTest(hook_id=hook_id):
                self.assertRegex(
                    local_block,
                    rf"(?m)^\s*-\s*id:\s*{re.escape(hook_id)}\s*$",
                )


if __name__ == "__main__":
    unittest.main()
