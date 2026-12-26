# -*- coding: utf-8 -*-
"""发布打包约束测试：版本一致性、spec PySide6 瘦身与硬校验、installer 卸载安全、零 tkinter 守卫。"""

import os
import re
import unittest
from pathlib import Path

from cooppeek.core.constants import APP_VERSION

ROOT = Path(__file__).resolve().parents[2]


class TestPackagingContracts(unittest.TestCase):
    def test_version_consistent_across_constants_version_info_and_installer(self) -> None:
        self.assertEqual(APP_VERSION, "3.0.0")
        parts = tuple(int(p) for p in APP_VERSION.split(".")) + (0,)

        vi_text = (ROOT / "version_info.txt").read_text(encoding="utf-8")
        self.assertIn("filevers=%r" % (parts,), vi_text)
        self.assertIn("prodvers=%r" % (parts,), vi_text)
        self.assertIn("u'FileVersion', u'%s'" % APP_VERSION, vi_text)
        self.assertIn("u'ProductVersion', u'%s'" % APP_VERSION, vi_text)

        iss_text = (ROOT / "installer.iss").read_text(encoding="utf-8")
        self.assertIn("CoopPeek v%s" % APP_VERSION, iss_text.splitlines()[0])
        self.assertIn("AppVersion=%s" % APP_VERSION, iss_text)
        self.assertIn("OutputBaseFilename=CoopPeek-Setup-%s" % APP_VERSION, iss_text)

    def test_installer_uninstall_safety_and_valid_directives(self) -> None:
        iss_text = (ROOT / "installer.iss").read_text(encoding="utf-8")
        # 禁止不存在的 Inno 指令
        for line in iss_text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(";"):
                continue
            self.assertNotIn("UninstallablePathsDataFiles", stripped)

        # [UninstallDelete] 段不得删除两端共用的 {localappdata}\CoopPeek
        sec = iss_text.split("[UninstallDelete]", 1)[1]
        for line in sec.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(";"):
                continue
            self.assertNotIn("{localappdata}\\CoopPeek", stripped)
        self.assertIn('{app}\\cooppeek-host\\config.json', sec)
        self.assertIn('{app}\\cooppeek-viewer\\config.json', sec)

    def test_specs_slim_pyside6_and_keep_mandatory_guards(self) -> None:
        from scripts import pyinstaller_common as common

        helper_text = (ROOT / "scripts" / "pyinstaller_common.py").read_text(encoding="utf-8")
        helper_code = "\n".join(
            line for line in helper_text.splitlines() if not line.lstrip().startswith("#")
        )
        # 共享规则模块不得全量收集 PySide6（防吸入 ~350MB WebEngine/QML/3D）
        self.assertNotIn("collect_all('PySide6')", helper_code)
        self.assertNotIn('collect_all("PySide6")', helper_code)
        self.assertRegex(helper_code, r"""collect_all\(\s*["']av["']\s*\)""")
        self.assertIn("platforms\\\\qwindows.dll", helper_code)

        # 校验共享排除项与裁剪规则完整存在
        self.assertEqual(len(common.BASE_EXCLUDES), 20)
        self.assertEqual(len(common.QT_EXCLUDES), 58)
        self.assertEqual(len(common.B1_PRUNE), 29)
        self.assertIn("PySide6.QtWebEngine", common.QT_EXCLUDES)
        self.assertIn("tkinter", common.QT_EXCLUDES)
        self.assertIn("cv2\\opencv_videoio_ffmpeg", common.B1_PRUNE)
        # 防止 Conda ICU 73 遮蔽 Windows System32\icuuc.dll 导致冻结版 Qt6Core 加载失败
        self.assertIn("icuuc.dll", common.B1_PRUNE)
        self.assertIn("icudt", common.B1_PRUNE)
        self.assertIn("icuin", common.B1_PRUNE)
        self.assertIn(("assets/splash.png", "assets"), common.SPLASH_DATAS)

        # 两个 spec 文件必须瘦身为薄入口并委托给 scripts.pyinstaller_common.build_onedir_spec
        for spec_name in ("cooppeek-host.spec", "cooppeek-viewer.spec"):
            text = (ROOT / spec_name).read_text(encoding="utf-8")
            code_only = "\n".join(
                line for line in text.splitlines() if not line.lstrip().startswith("#")
            )
            self.assertIn("SPECPATH", code_only, spec_name)
            self.assertIn("from scripts.pyinstaller_common import build_onedir_spec", code_only)
            self.assertIn("build_onedir_spec(", code_only, spec_name)
            self.assertNotIn("collect_all('PySide6')", code_only, spec_name)
            self.assertNotIn('collect_all("PySide6")', code_only, spec_name)
            self.assertNotIn("_QT_EXCLUDES", code_only, spec_name)
            self.assertNotIn("_B1_PRUNE", code_only, spec_name)

        host_spec = (ROOT / "cooppeek-host.spec").read_text(encoding="utf-8")
        self.assertIn("'dxcam'", host_spec)
        self.assertIn("'comtypes'", host_spec)

        viewer_spec = (ROOT / "cooppeek-viewer.spec").read_text(encoding="utf-8")
        self.assertNotIn("'dxcam'", viewer_spec)
        self.assertNotIn("'comtypes'", viewer_spec)

    def test_spec_execution_and_shared_guards_behavior(self) -> None:
        from typing import Any
        from unittest.mock import patch

        from scripts import pyinstaller_common as common

        class FakeAnalysis:
            def __init__(self, scripts: list[str], **kwargs: Any) -> None:
                self.scripts = scripts
                self.kwargs = kwargs
                self.pure = [("dxcam", "", "PYMODULE"), ("comtypes", "", "PYMODULE")]
                self.binaries = [
                    ("PySide6/plugins/platforms/qwindows.dll", "qwindows.dll", "BINARY"),
                    ("av.libs/avcodec-61.dll", "avcodec-61.dll", "BINARY"),
                    ("PySide6/Qt6WebEngineCore.dll", "Qt6WebEngineCore.dll", "BINARY"),
                    ("cv2/opencv_videoio_ffmpeg4100_64.dll", "ffmpeg.dll", "BINARY"),
                    ("icuuc.dll", "icuuc.dll", "BINARY"),
                ]
                self.datas = [
                    ("assets/splash.png", "assets/splash.png", "DATA"),
                    ("PySide6/translations/qt_zh_CN.qm", "qt_zh_CN.qm", "DATA"),
                ]

        def run_spec(spec_name: str, analysis_cls: type[FakeAnalysis]) -> dict[str, Any]:
            spec_text = (ROOT / spec_name).read_text(encoding="utf-8")
            recorded: dict[str, Any] = {}

            def fake_pyz(pure: Any) -> dict[str, Any]:
                recorded["pyz_pure"] = pure
                return {"kind": "pyz", "pure": pure}

            def fake_exe(*args: Any, **kwargs: Any) -> dict[str, Any]:
                recorded["exe_args"] = args
                recorded["exe_kwargs"] = kwargs
                return {"kind": "exe", "kwargs": kwargs}

            def fake_collect(*args: Any, **kwargs: Any) -> dict[str, Any]:
                recorded["collect_args"] = args
                recorded["collect_kwargs"] = kwargs
                return {"kind": "collect", "kwargs": kwargs}

            ns: dict[str, Any] = {
                "SPECPATH": str(ROOT),
                "Analysis": analysis_cls,
                "PYZ": fake_pyz,
                "EXE": fake_exe,
                "COLLECT": fake_collect,
            }
            fake_av = (
                [("av/data.txt", "av/data.txt", "DATA")],
                [("av.libs/avutil-59.dll", "avutil-59.dll", "BINARY")],
                ["av.video"],
            )
            with patch.object(common, "collect_av_assets", return_value=fake_av) as mock_av:
                exec(compile(spec_text, spec_name, "exec"), ns)
                mock_av.assert_called_once()
            recorded["a"] = ns["a"]
            return recorded

        # 1) 验证 host spec 完整参数与裁剪
        host_res = run_spec("cooppeek-host.spec", FakeAnalysis)
        host_a: FakeAnalysis = host_res["a"]
        self.assertEqual(host_a.scripts, ["host.py"])
        self.assertEqual(host_a.kwargs["pathex"], ["vendor"])
        self.assertEqual(
            host_a.kwargs["hiddenimports"],
            [
                "dxcam",
                "comtypes",
                "PySide6.QtCore",
                "PySide6.QtGui",
                "PySide6.QtWidgets",
                "av.video",
            ],
        )
        self.assertIn(("assets/splash.png", "assets"), host_a.kwargs["datas"])
        self.assertEqual(
            [b[0] for b in host_a.binaries],
            ["PySide6/plugins/platforms/qwindows.dll", "av.libs/avcodec-61.dll"],
        )
        self.assertEqual([d[0] for d in host_a.datas], ["assets/splash.png"])
        self.assertEqual(host_res["exe_kwargs"]["name"], "cooppeek-host")
        self.assertEqual(host_res["exe_kwargs"]["version"], "version_info.txt")
        self.assertEqual(host_res["exe_kwargs"]["icon"], ["assets\\app.ico"])
        self.assertIs(host_res["exe_kwargs"]["upx"], False)
        self.assertIs(host_res["exe_kwargs"]["console"], False)
        self.assertEqual(host_res["collect_kwargs"]["name"], "cooppeek-host")

        # 2) 验证 viewer spec 不携带 vendor/dxcam/comtypes，但保留共享裁剪与校验
        viewer_res = run_spec("cooppeek-viewer.spec", FakeAnalysis)
        viewer_a: FakeAnalysis = viewer_res["a"]
        self.assertEqual(viewer_a.scripts, ["viewer.py"])
        self.assertEqual(viewer_a.kwargs["pathex"], [])
        self.assertEqual(
            viewer_a.kwargs["hiddenimports"],
            ["PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets", "av.video"],
        )
        self.assertEqual(viewer_res["exe_kwargs"]["name"], "cooppeek-viewer")
        self.assertEqual(viewer_res["collect_kwargs"]["name"], "cooppeek-viewer")

        # 3) 验证 host spec 缺失 dxcam 或 comtypes 时触发 SystemExit
        class MissingDxcamAnalysis(FakeAnalysis):
            def __init__(self, scripts: list[str], **kwargs: Any) -> None:
                super().__init__(scripts, **kwargs)
                self.pure = [("comtypes", "", "PYMODULE")]

        with self.assertRaises(SystemExit) as ctx_dx:
            run_spec("cooppeek-host.spec", MissingDxcamAnalysis)
        self.assertIn("dxcam", str(ctx_dx.exception))

        # 4) 验证缺失 platforms\qwindows.dll 时触发 SystemExit
        class MissingQtPlatformAnalysis(FakeAnalysis):
            def __init__(self, scripts: list[str], **kwargs: Any) -> None:
                super().__init__(scripts, **kwargs)
                self.binaries = [("av.libs/avcodec-61.dll", "avcodec-61.dll", "BINARY")]

        with self.assertRaises(SystemExit) as ctx_qt:
            run_spec("cooppeek-viewer.spec", MissingQtPlatformAnalysis)
        self.assertIn("platforms\\qwindows.dll", str(ctx_qt.exception))

    def test_zero_tkinter_imports_in_production_code(self) -> None:
        pattern = re.compile(r"^\s*(import|from)\s+tkinter\b", re.MULTILINE)
        targets = [ROOT / "host.py", ROOT / "viewer.py"]
        for dirpath, _dirs, filenames in os.walk(ROOT / "cooppeek"):
            for fn in filenames:
                if fn.endswith(".py"):
                    targets.append(Path(dirpath) / fn)
        for path in targets:
            txt = path.read_text(encoding="utf-8")
            self.assertIsNone(pattern.search(txt), "生产代码中残留 tkinter 引用: %s" % path)

    def test_zero_legacy_teamview_url_in_active_code(self) -> None:
        targets = [ROOT / "scripts" / "ui_shots.py"]
        for dirpath, _dirs, filenames in os.walk(ROOT / "cooppeek"):
            for fn in filenames:
                if fn.endswith(".py"):
                    targets.append(Path(dirpath) / fn)
        for path in targets:
            txt = path.read_text(encoding="utf-8")
            self.assertNotIn(
                "dly2303/teamview",
                txt,
                "活跃源码或截图脚本中残留旧仓库发布页地址: %s" % path,
            )

    def test_ci_test_workflow_is_read_only_and_free_of_release_packaging(self) -> None:
        wf = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
        self.assertRegex(wf, r"(?m)^permissions:\s*\n\s+contents:\s*read\s*$")
        self.assertNotIn('tags: ["v*"]', wf)
        self.assertNotRegex(wf, r"(?m)^  package:\s*$")
        self.assertIn("branches: [main]", wf)
        self.assertIn("pull_request:", wf)
        self.assertIn("workflow_dispatch:", wf)
        self.assertIn("requirements-dev.txt", wf)
        self.assertIn("path: ${{ runner.temp }}/pre-commit-cache", wf)
        self.assertIn("PRE_COMMIT_HOME: ${{ runner.temp }}/pre-commit-cache", wf)
        self.assertIn(".mypy_cache", wf)
        self.assertIn("actions/cache@", wf)
        self.assertIn("pre-commit run --all-files", wf)
        self.assertNotIn("ruff check host.py viewer.py gen_assets.py cooppeek scripts tests", wf)
        self.assertNotIn("ruff format --check", wf)
        self.assertIn("python -m mypy", wf)
        self.assertIn("cmd /c run_tests.bat", wf)

        precommit_cfg = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        self.assertIn("ruff-check", precommit_cfg)
        self.assertIn("ruff-format", precommit_cfg)

        req_dev = (ROOT / "requirements-dev.txt").read_text(encoding="utf-8")
        self.assertIn("pre-commit==4.6.2", req_dev)
        self.assertIn("ruff==0.16.8", req_dev)
        self.assertIn("mypy==1.17.1", req_dev)

    @staticmethod
    def _find_disallowed_runner_context_in_env(wf_text: str) -> list[tuple[int, str, str]]:
        """用标准库检测工作流级或 job 级 env 块中误用的 runner.* 上下文表达式。

        GitHub Actions 仅在步骤级（steps.*）允许引用 runner 上下文；若在顶层 env 或
        jobs.<job_id>.env 中使用 ${{ runner.* }}，工作流会在解析阶段直接 0 秒失败。
        """
        violations: list[tuple[int, str, str]] = []
        in_jobs = False
        job_indent: int | None = None
        current_job: str | None = None
        prop_indent: int | None = None
        skip_block_indent: int | None = None
        active_env_scope: str | None = None
        active_env_indent: int | None = None

        block_scalar_re = re.compile(r":\s*[|>][+-]?\d*\s*(?:#.*)?$")
        job_key_re = re.compile(r"^([A-Za-z0-9_-]+):\s*(?:#.*)?$")
        env_key_re = re.compile(r"^env:(.*)$")
        expr_re = re.compile(r"\$\{\{(.*?)\}\}")
        runner_ctx_re = re.compile(r"\brunner\.")

        def _strip_unquoted_comment(text: str) -> str:
            in_single = False
            in_double = False
            for idx, ch in enumerate(text):
                if ch == "'" and not in_double:
                    in_single = not in_single
                elif ch == '"' and not in_single:
                    in_double = not in_double
                elif ch == "#" and not in_single and not in_double:
                    if idx == 0 or text[idx - 1].isspace():
                        return text[:idx]
            return text

        def _check_line(lineno: int, scope: str, text: str) -> None:
            code_part = _strip_unquoted_comment(text)
            for match in expr_re.finditer(code_part):
                if runner_ctx_re.search(match.group(1)):
                    violations.append((lineno, scope, text.strip()))
                    return

        for lineno, line in enumerate(wf_text.splitlines(), 1):
            stripped = line.lstrip(" ")
            indent = len(line) - len(stripped)

            if skip_block_indent is not None:
                if not stripped or indent > skip_block_indent:
                    continue
                skip_block_indent = None

            if not stripped or stripped.startswith("#"):
                continue

            if active_env_indent is not None:
                if indent > active_env_indent:
                    assert active_env_scope is not None
                    _check_line(lineno, active_env_scope, stripped)
                    continue
                active_env_indent = None
                active_env_scope = None

            if indent == 0:
                in_jobs = bool(re.match(r"^jobs:\s*(?:#.*)?$", stripped))
                job_indent = None
                current_job = None
                prop_indent = None
                env_match = env_key_re.match(stripped)
                if env_match:
                    active_env_scope = "workflow.env"
                    active_env_indent = 0
                    inline_val = env_match.group(1).strip()
                    if inline_val:
                        _check_line(lineno, active_env_scope, inline_val)
                    continue
                if block_scalar_re.search(stripped):
                    skip_block_indent = indent
                continue

            if in_jobs:
                if job_indent is None:
                    job_indent = indent
                if indent == job_indent:
                    match = job_key_re.match(stripped)
                    if match:
                        current_job = match.group(1)
                        prop_indent = None
                elif current_job is not None and indent > job_indent:
                    if prop_indent is None:
                        prop_indent = indent
                    if indent == prop_indent:
                        env_match = env_key_re.match(stripped)
                        if env_match:
                            active_env_scope = "jobs.%s.env" % current_job
                            active_env_indent = prop_indent
                            inline_val = env_match.group(1).strip()
                            if inline_val:
                                _check_line(lineno, active_env_scope, inline_val)
                            continue

            if block_scalar_re.search(stripped):
                skip_block_indent = indent

        return violations

    def test_workflows_forbid_runner_context_in_workflow_and_job_env(self) -> None:
        wf_dir = ROOT / ".github" / "workflows"
        wf_files = sorted(wf_dir.glob("*.yml"))
        self.assertGreaterEqual(len(wf_files), 2)
        for wf_path in wf_files:
            violations = self._find_disallowed_runner_context_in_env(
                wf_path.read_text(encoding="utf-8")
            )
            self.assertEqual(
                violations,
                [],
                "%s 在 workflow/job 级 env 中使用了非法的 runner.* 上下文: %r"
                % (wf_path.name, violations),
            )

        # 验证守卫本身能拦截工作流级与 job 级 env 中的 runner.*，并放行步骤级 env/with
        bad_wf = (
            "name: bad\n"
            "env:\n"
            "  TOP_TMP: ${{ runner.temp }}/top\n"
            "jobs:\n"
            "  unit:\n"
            "    runs-on: windows-latest\n"
            "    env:\n"
            "      PRE_COMMIT_HOME: ${{ runner.temp }}/pre-commit-cache\n"
            "    steps:\n"
            "      - name: Allowed step\n"
            "        env:\n"
            "          PRE_COMMIT_HOME: ${{ runner.temp }}/pre-commit-cache\n"
            "        run: echo ok\n"
        )
        detected = self._find_disallowed_runner_context_in_env(bad_wf)
        self.assertEqual(len(detected), 2)
        self.assertEqual(detected[0][1], "workflow.env")
        self.assertEqual(detected[1][1], "jobs.unit.env")

        good_wf = (
            "name: good\n"
            "env:\n"
            "  REF_NAME: ${{ github.ref_name }}\n"
            "jobs:\n"
            "  unit:\n"
            "    runs-on: windows-latest\n"
            "    env:\n"
            "      # 注释中的 ${{ runner.temp }} 不应误报\n"
            "      MODE: ci\n"
            "    steps:\n"
            "      - uses: actions/cache@0057852bfaa89a56745cba8c7296529d2fc39830\n"
            "        with:\n"
            "          path: ${{ runner.temp }}/pre-commit-cache\n"
            "      - name: Run\n"
            "        env:\n"
            "          PRE_COMMIT_HOME: ${{ runner.temp }}/pre-commit-cache\n"
            "        run: echo ok\n"
        )
        self.assertEqual(self._find_disallowed_runner_context_in_env(good_wf), [])

    @staticmethod
    def _parse_workflow_job_timeouts(wf_text: str) -> dict[str, str | None]:
        """用标准库解析工作流 jobs: 下每个 job 的顶层 timeout-minutes 原始值。"""
        jobs: dict[str, str | None] = {}
        in_jobs = False
        job_indent: int | None = None
        current_job: str | None = None
        prop_indent: int | None = None
        block_indent: int | None = None

        block_scalar_re = re.compile(r":\s*[|>][+-]?\d*\s*(?:#.*)?$")
        job_key_re = re.compile(r"^([A-Za-z0-9_-]+):\s*(?:#.*)?$")
        timeout_re = re.compile(r"^timeout-minutes:\s*(.+?)\s*(?:#.*)?$")

        for line in wf_text.splitlines():
            stripped = line.lstrip(" ")
            indent = len(line) - len(stripped)

            if block_indent is not None:
                if not stripped or indent > block_indent:
                    continue
                block_indent = None

            if not stripped or stripped.startswith("#"):
                continue

            if indent == 0:
                in_jobs = bool(re.match(r"^jobs:\s*(?:#.*)?$", stripped))
                job_indent = None
                current_job = None
                prop_indent = None
                if block_scalar_re.search(stripped):
                    block_indent = indent
                continue

            if in_jobs:
                if job_indent is None:
                    job_indent = indent
                if indent == job_indent:
                    match = job_key_re.match(stripped)
                    if match:
                        current_job = match.group(1)
                        prop_indent = None
                        jobs[current_job] = None
                elif current_job is not None and indent > job_indent:
                    if prop_indent is None:
                        prop_indent = indent
                    if indent == prop_indent:
                        timeout_match = timeout_re.match(stripped)
                        if timeout_match:
                            jobs[current_job] = timeout_match.group(1)

            if block_scalar_re.search(stripped):
                block_indent = indent

        return jobs

    def test_workflows_define_pr_concurrency_and_job_timeouts(self) -> None:
        test_wf = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
        self.assertRegex(
            test_wf,
            r"(?m)^concurrency:\s*\n"
            r"  group:\s*\$\{\{\s*github\.workflow\s*\}\}-\$\{\{\s*github\.ref\s*\}\}\s*\n"
            r"  cancel-in-progress:\s*\$\{\{\s*github\.event_name == 'pull_request'\s*\}\}\s*$",
        )
        unit_section = test_wf[test_wf.index("\n  unit:\n") :]
        self.assertRegex(unit_section, r"(?m)^    timeout-minutes:\s*15\s*$")

        release_wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertRegex(
            release_wf,
            r"(?m)^concurrency:\s*\n"
            r"  group:\s*\$\{\{\s*github\.workflow\s*\}\}-\$\{\{\s*github\.ref\s*\}\}\s*\n"
            r"  cancel-in-progress:\s*false\s*$",
        )
        pkg_idx = release_wf.index("\n  package:\n")
        pub_idx = release_wf.index("\n  publish:\n")
        pkg_section = release_wf[pkg_idx:pub_idx]
        pub_section = release_wf[pub_idx:]
        self.assertRegex(pkg_section, r"(?m)^    timeout-minutes:\s*30\s*$")
        self.assertRegex(pub_section, r"(?m)^    timeout-minutes:\s*10\s*$")

        # 所有工作流的每个 job 都必须显式声明正整数 timeout-minutes，避免落回 360 分钟默认值
        wf_dir = ROOT / ".github" / "workflows"
        wf_files = sorted(wf_dir.glob("*.yml"))
        self.assertGreaterEqual(len(wf_files), 2)
        for wf_path in wf_files:
            job_timeouts = self._parse_workflow_job_timeouts(wf_path.read_text(encoding="utf-8"))
            self.assertGreater(len(job_timeouts), 0, "%s 未定义任何 job" % wf_path.name)
            for job_name, raw_timeout in job_timeouts.items():
                self.assertIsNotNone(
                    raw_timeout,
                    "%s 的 job %r 缺少 timeout-minutes" % (wf_path.name, job_name),
                )
                assert raw_timeout is not None
                self.assertRegex(
                    raw_timeout,
                    r"^\d+$",
                    "%s 的 job %r 的 timeout-minutes 必须为正整数: %r"
                    % (wf_path.name, job_name, raw_timeout),
                )
                self.assertGreater(
                    int(raw_timeout),
                    0,
                    "%s 的 job %r 的 timeout-minutes 必须大于 0: %s"
                    % (wf_path.name, job_name, raw_timeout),
                )

    def test_release_workflow_permissions_attestation_and_draft_publish(self) -> None:
        wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        # 顶层触发与只读权限
        self.assertIn('tags: ["v*"]', wf)
        self.assertIn("workflow_dispatch:", wf)
        self.assertRegex(wf, r"(?m)^permissions:\s*\n\s+contents:\s*read\s*$")

        # 拆分为 package 与 publish 两个 job，写权限仅出现在 publish 中
        pkg_idx = wf.index("\n  package:\n")
        pub_idx = wf.index("\n  publish:\n")
        self.assertLess(pkg_idx, pub_idx)
        pkg_section = wf[pkg_idx:pub_idx]
        pub_section = wf[pub_idx:]

        for write_perm in ("contents: write", "id-token: write", "attestations: write"):
            self.assertNotIn(write_perm, pkg_section)
            self.assertIn(write_perm, pub_section)

        # package 阶段：tag 对齐校验、单测门禁、产物/体积守卫、精确版本文件名、SHA256SUMS.txt、无签名密钥
        self.assertIn("APP_VERSION", pkg_section)
        self.assertRegex(
            pkg_section,
            r"(?m)^\s+app_version:\s*\$\{\{\s*steps\.[^}]+\.outputs\.app_version\s*\}\}\s*$",
        )
        self.assertIn("cmd /c run_tests.bat", pkg_section)
        self.assertIn("TV_CI_NO_CONDA", pkg_section)
        self.assertLess(
            pkg_section.index("Install deps"),
            pkg_section.index("cmd /c run_tests.bat"),
        )
        self.assertLess(
            pkg_section.index("cmd /c run_tests.bat"),
            pkg_section.index("Build exes"),
        )
        self.assertIn("cooppeek-host", pkg_section)
        self.assertIn("cooppeek-viewer", pkg_section)
        self.assertIn("_internal", pkg_section)
        self.assertIn("python*.dll", pkg_section)
        self.assertIn("av*.dll", pkg_section)
        self.assertIn("av.libs", pkg_section)
        self.assertIn("1048576", pkg_section)
        self.assertIn("94371840", pkg_section)
        self.assertIn("CoopPeek-Setup-$($env:APP_VERSION).exe", pkg_section)
        self.assertIn(
            "dist/CoopPeek-Setup-${{ steps.version-meta.outputs.app_version }}.exe",
            pkg_section,
        )
        self.assertNotIn("CoopPeek-Setup-*.exe", wf)
        self.assertIn("SHA256SUMS.txt", pkg_section)
        self.assertIn("actions/upload-artifact@", pkg_section)
        self.assertIn("github.ref_name", pkg_section)
        self.assertIn("github.run_id", pkg_section)
        self.assertNotIn("TEAMVIEW_PFX", pkg_section)

        # publish 阶段：依赖 package、仅 v* tag 运行、下载产物、SHA256 校验、溯源证明、草稿发布
        self.assertIn("needs: [package]", pub_section)
        self.assertIn("if: startsWith(github.ref, 'refs/tags/v')", pub_section)
        self.assertIn("actions/download-artifact@", pub_section)
        self.assertIn("sha256sum -c SHA256SUMS.txt", pub_section)
        self.assertIn("actions/attest-build-provenance@", pub_section)
        self.assertIn("needs.package.outputs.app_version", pub_section)
        self.assertIn("CoopPeek-Setup-${APP_VERSION}.exe", pub_section)
        self.assertIn(
            "release-assets/CoopPeek-Setup-${{ needs.package.outputs.app_version }}.exe",
            pub_section,
        )
        self.assertLess(
            pub_section.index("actions/download-artifact@"),
            pub_section.index("sha256sum -c SHA256SUMS.txt"),
        )
        self.assertLess(
            pub_section.index("sha256sum -c SHA256SUMS.txt"),
            pub_section.index("actions/attest-build-provenance@"),
        )
        self.assertIn("--draft", pub_section)
        self.assertIn("SHA256SUMS.txt", pub_section)

        # 防止命令注入：run: 脚本块内不得直接插值 ${{ github.ref_name }}
        in_run_block = False
        run_indent = 0
        for line in wf.splitlines():
            stripped = line.lstrip()
            indent = len(line) - len(stripped)
            if in_run_block:
                if stripped and indent <= run_indent:
                    in_run_block = False
                else:
                    self.assertNotIn(
                        "github.ref_name",
                        line,
                        "run 脚本块内禁止直接插值 github.ref_name: %s" % line,
                    )
                    continue
            if re.match(r"^run:\s*\|", stripped):
                in_run_block = True
                run_indent = indent
            elif stripped.startswith("run:"):
                self.assertNotIn(
                    "github.ref_name",
                    stripped,
                    "run 单行命令禁止直接插值 github.ref_name: %s" % line,
                )

    def test_workflows_pin_actions_to_full_commit_shas(self) -> None:
        wf_dir = ROOT / ".github" / "workflows"
        wf_files = sorted(wf_dir.glob("*.yml"))
        self.assertGreaterEqual(len(wf_files), 2)
        uses_re = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)(.*)$")
        sha_re = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
        for wf_path in wf_files:
            found_uses = 0
            for lineno, line in enumerate(wf_path.read_text(encoding="utf-8").splitlines(), 1):
                match = uses_re.match(line)
                if not match:
                    continue
                found_uses += 1
                ref = match.group(1)
                self.assertRegex(
                    ref,
                    sha_re,
                    "%s:%d 的 uses 未钉到 40 位 commit SHA: %s" % (wf_path.name, lineno, ref),
                )
            self.assertGreater(found_uses, 0, "%s 未包含任何 uses 步骤" % wf_path.name)

    def test_release_workflow_pins_packaging_dependencies_and_dependabot_exists(self) -> None:
        release_wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        # DXcam 必须钉到 40 位 commit SHA，comtypes 必须精确钉版本，innosetup 必须带 --version
        self.assertRegex(
            release_wf,
            r"git\+https://github\.com/ra1nty/DXcam@[0-9a-f]{40}",
        )
        self.assertRegex(release_wf, r"\bcomtypes==\d+\.\d+(?:\.\d+)?\b")
        self.assertRegex(
            release_wf,
            r"choco install innosetup\s+--version\s+6\.\d+(?:\.\d+)?\b",
        )

        dependabot = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
        self.assertRegex(dependabot, r"(?m)^version:\s*2\s*$")
        self.assertIn('package-ecosystem: "github-actions"', dependabot)
        self.assertIn('interval: "weekly"', dependabot)

    def test_sign_exe_enforces_https_timestamp_and_cert_cleanup(self) -> None:
        raw = (ROOT / "sign_exe.ps1").read_bytes()
        # Windows PowerShell 5.1 依赖 UTF-8 BOM 正确解析含中文的脚本
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "sign_exe.ps1 必须保留 UTF-8 BOM")
        text = raw.decode("utf-8-sig")

        # 1) 默认时间戳服务器必须为 HTTPS，禁止残留明文 http://timestamp.digicert.com
        self.assertIn("https://timestamp.digicert.com", text)
        self.assertNotIn("http://timestamp.digicert.com", text)
        self.assertIn("UriSchemeHttps", text)
        self.assertIn("Assert-ReleaseTimestampConfig", text)

        # 2) -Release 下禁止静默去掉时间戳重签，并优先支持 signtool.exe RFC 3161 时间戳
        self.assertIn("signtool.exe", text)
        self.assertIn("'/fd', 'SHA256'", text)
        self.assertIn("'/tr', $TimestampUrl, '/td', 'SHA256'", text)
        self.assertIn("TimeStamperCertificate", text)
        self.assertRegex(
            text,
            r"if\s*\(\$Release\)\s*\{[^}]*throw\b",
        )
        # 去掉 TimestampServer 重签必须在 -Release 守卫之后
        guard_idx = text.index("-Release 模式禁止去掉时间戳降级重签")
        strip_idx = text.index("$splat.Remove('TimestampServer')")
        self.assertLess(guard_idx, strip_idx)

        # 3) PFX 私钥优先内存加载（EphemeralKeySet），回退导入时仅清理本次新增指纹
        self.assertIn("X509KeyStorageFlags]::EphemeralKeySet", text)
        self.assertIn("existingThumbprints", text)
        self.assertIn("-notin $existingThumbprints", text)
        self.assertIn("Remove-ImportedCodeSigningCert", text)
        self.assertIn("} finally {", text)

    @staticmethod
    def _normalize_pkg_name(name: str) -> str:
        """按 PEP 503 归一化包名（小写并折叠 [-_.] 为单连字符）。"""
        return re.sub(r"[-_.]+", "-", name).lower()

    @classmethod
    def _parse_hashed_lockfile(cls, text: str) -> dict[str, tuple[str, list[str]]]:
        """解析带 SHA-256 哈希的 pip 锁文件；发现未钉死或缺失哈希的条目立即抛出 ValueError。"""
        logical_lines: list[tuple[int, str]] = []
        buf = ""
        start_lineno = 0
        for lineno, raw_line in enumerate(text.splitlines(), 1):
            stripped = raw_line.strip()
            if not buf:
                if not stripped or stripped.startswith("#"):
                    continue
                start_lineno = lineno
            if stripped.endswith("\\"):
                buf += stripped[:-1].rstrip() + " "
                continue
            buf += stripped
            logical_lines.append((start_lineno, buf.strip()))
            buf = ""
        if buf.strip():
            logical_lines.append((start_lineno, buf.strip()))

        pin_re = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9.+!_-]*)$")
        hash_re = re.compile(r"^--hash=sha256:([0-9a-f]{64})$")
        parsed: dict[str, tuple[str, list[str]]] = {}

        for lineno, entry in logical_lines:
            # 去掉行尾注释（如 uv 输出的 # via ...）
            code_part = entry.split("#", 1)[0].strip()
            if not code_part:
                continue
            tokens = code_part.split()
            spec = tokens[0]
            pin_match = pin_re.match(spec)
            if not pin_match:
                raise ValueError("第 %d 行未使用精确 == 锁定: %r" % (lineno, spec))

            pkg_name = cls._normalize_pkg_name(pin_match.group(1))
            version = pin_match.group(2)
            if pkg_name in parsed:
                raise ValueError("第 %d 行重复锁定依赖: %s" % (lineno, pkg_name))

            hashes: list[str] = []
            for token in tokens[1:]:
                hash_match = hash_re.match(token)
                if not hash_match:
                    raise ValueError("第 %d 行包含非法哈希参数: %r" % (lineno, token))
                hashes.append(hash_match.group(1))

            if not hashes:
                raise ValueError("第 %d 行依赖 %s==%s 缺少 --hash=sha256" % (lineno, pkg_name, version))

            parsed[pkg_name] = (version, hashes)

        return parsed

    def test_release_lockfile_pins_hashes_and_excludes_vendored_packages(self) -> None:
        lock_path = ROOT / "requirements.lock"
        self.assertTrue(lock_path.is_file(), "缺少发布锁文件 requirements.lock")
        raw = lock_path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "requirements.lock 不得带 UTF-8 BOM")
        lock_text = raw.decode("utf-8")

        locked = self._parse_hashed_lockfile(lock_text)
        self.assertGreaterEqual(len(locked), 8, "requirements.lock 至少应包含全部 8 个直接运行依赖")

        # 校验 requirements.txt 保留全部 8 个直接依赖的上下界约束，且不含 dxcam/comtypes
        req_text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        range_re = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*>=[^,\s]+,\s*<[^,\s]+$")
        direct_pkgs: set[str] = set()
        for line in req_text.splitlines():
            code = line.split("#", 1)[0].strip()
            if not code:
                continue
            match = range_re.match(code)
            self.assertIsNotNone(
                match,
                "requirements.txt 依赖必须保留上下界 (>=...,<...): %r" % code,
            )
            assert match is not None
            direct_pkgs.add(self._normalize_pkg_name(match.group(1)))

        expected_direct = {
            "mss",
            "pyside6",
            "opencv-python-headless",
            "numpy",
            "pillow",
            "pywin32",
            "av",
            "cryptography",
        }
        self.assertEqual(direct_pkgs, expected_direct)

        for pkg in expected_direct:
            self.assertIn(pkg, locked, "requirements.lock 缺少直接运行依赖: %s" % pkg)

        for vendored in ("dxcam", "comtypes"):
            self.assertNotIn(vendored, direct_pkgs, "requirements.txt 不得包含 vendored 依赖: %s" % vendored)
            self.assertNotIn(vendored, locked, "requirements.lock 不得包含 vendored 依赖: %s" % vendored)

        # 负向校验：解析器必须拒绝未锁定版本、范围约束与缺失哈希的条目
        with self.assertRaises(ValueError):
            self._parse_hashed_lockfile("mss>=9.0.1,<11 --hash=sha256:" + "a" * 64)
        with self.assertRaises(ValueError):
            self._parse_hashed_lockfile("mss==10.2.0")
        with self.assertRaises(ValueError):
            self._parse_hashed_lockfile("mss==10.2.0 --hash=sha256:not-a-valid-hex")

    def test_release_workflow_uses_hashed_lockfile_and_pyinstaller_matches_build_bat(self) -> None:
        release_wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertRegex(
            release_wf,
            r"(?m)^\s+cache-dependency-path:\s*requirements\.lock\s*$",
        )
        self.assertRegex(
            release_wf,
            r"(?m)^\s+run:\s*pip install --require-hashes --no-deps -r requirements\.lock\s*$",
        )
        self.assertNotRegex(
            release_wf,
            r"(?m)^\s+run:\s*pip install\s+-r\s+requirements\.txt\s*$",
        )

        # release.yml 与 build_exe.bat 必须锁定完全相同的 PyInstaller 版本
        wf_pyinstaller = re.findall(r"\bpyinstaller==([0-9]+(?:\.[0-9]+)*)\b", release_wf)
        self.assertEqual(
            len(wf_pyinstaller),
            1,
            "release.yml 应精确声明一处 pyinstaller==<ver>: %r" % wf_pyinstaller,
        )

        bat_raw = (ROOT / "build_exe.bat").read_bytes()
        self.assertFalse(bat_raw.startswith(b"\xef\xbb\xbf"), "build_exe.bat 不得带 UTF-8 BOM")
        bat_text = bat_raw.decode("cp936")
        self.assertRegex(bat_text.splitlines()[1], r"(?i)^\s*chcp\s+936\b")

        bat_pyinstaller = re.findall(
            r"(?m)^\s*python\s+-m\s+pip\s+install\b[^\r\n]*\bpyinstaller==([0-9]+(?:\.[0-9]+)*)\b",
            bat_text,
        )
        self.assertEqual(
            bat_pyinstaller,
            wf_pyinstaller,
            "build_exe.bat 的 pyinstaller 版本 (%r) 与 release.yml (%r) 不一致"
            % (bat_pyinstaller, wf_pyinstaller),
        )
        self.assertNotRegex(
            bat_text,
            r"(?m)^\s*python\s+-m\s+pip\s+install\b[^\r\n]*\bpyinstaller(?:\s|$)",
            "build_exe.bat 不得存在未锁定版本的 pyinstaller 安装命令",
        )

    def test_release_workflow_smoke_tests_installed_viewer(self) -> None:
        release_wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        smoke_idx = release_wf.index("- name: Smoke test")
        sha_idx = release_wf.index("- name: Generate SHA256SUMS.txt")
        self.assertLess(smoke_idx, sha_idx)
        smoke_section = release_wf[smoke_idx:sha_idx]

        # 保留既有共享端 --console 冒烟，同时校验安装后的观看端可执行文件
        self.assertIn(r"cooppeek-host\cooppeek-host.exe", smoke_section)
        self.assertIn("--console", smoke_section)
        self.assertIn(r"cooppeek-viewer\cooppeek-viewer.exe", smoke_section)
        self.assertIn("--smoke-test", smoke_section)
        self.assertIn("Test-Path -LiteralPath $viewerExe -PathType Leaf", smoke_section)
        self.assertIn("tv-viewer-data", smoke_section)
        self.assertIn(r"CoopPeek\logs", smoke_section)
        self.assertIn("app_*.log", smoke_section)

        # 观看端冒烟必须在 finally 中兜底清理超时残留进程
        viewer_start_idx = smoke_section.index("--smoke-test")
        viewer_section = smoke_section[viewer_start_idx:]
        self.assertIn("} finally {", viewer_section)
        self.assertIn("Stop-Process -Id $viewerProc.Id", viewer_section)


if __name__ == "__main__":
    unittest.main()
