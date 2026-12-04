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
        for spec_name in ("cooppeek-host.spec", "cooppeek-viewer.spec"):
            text = (ROOT / spec_name).read_text(encoding="utf-8")
            code_only = "\n".join(
                line for line in text.splitlines() if not line.lstrip().startswith("#")
            )
            # 不再全量收集 PySide6（防吸入 ~350MB WebEngine/QML/3D）
            self.assertNotIn("collect_all('PySide6')", code_only, spec_name)
            self.assertIn("collect_all('av')", code_only, spec_name)
            self.assertIn("platforms\\\\qwindows.dll", code_only, spec_name)
            self.assertIn("PySide6.QtWebEngine", code_only, spec_name)
            self.assertIn("'tkinter'", code_only, spec_name)
            self.assertIn("opencv_videoio_ffmpeg", code_only, spec_name)
            # 防止 Conda ICU 73 遮蔽 Windows System32\icuuc.dll 导致冻结版 Qt6Core 加载失败
            self.assertIn("icuuc.dll", code_only, spec_name)

        host_spec = (ROOT / "cooppeek-host.spec").read_text(encoding="utf-8")
        self.assertIn("'dxcam'", host_spec)
        self.assertIn("'comtypes'", host_spec)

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


if __name__ == "__main__":
    unittest.main()
