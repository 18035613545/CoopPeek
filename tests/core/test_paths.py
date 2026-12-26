# -*- coding: utf-8 -*-
"""验证源码与打包环境的路径优先级及写入探针。"""

import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import call, patch

from cooppeek.core import paths
from cooppeek.core.constants import APP_ID


class PathTests(unittest.TestCase):
    def setUp(self) -> None:
        cache = patch.object(paths, "_cached_dir", None)
        cache.start()
        self.addCleanup(cache.stop)

    def test_frozen_priority_and_onedir_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            exe = root / "install" / "viewer"
            local = root / "appdata"
            with (
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "executable", str(exe / "viewer.exe")),
                patch.dict(os.environ, LOCALAPPDATA=str(local)),
            ):
                self.assertEqual(paths.app_dirs(), [str(exe), str(exe.parent)])
                self.assertEqual(paths.data_dir(), str(local / "CoopPeek"))
                self.assertEqual(paths.config_path(), str(local / "CoopPeek" / "config.json"))
                self.assertEqual(paths.accounts_path(), str(local / "CoopPeek" / "accounts.json"))
                self.assertEqual(paths.logs_dir(), str(local / "CoopPeek" / "logs"))
            paths.reset_data_dir_cache()
            with patch.object(paths, "exe_dir", return_value=str(exe)):
                self.assertEqual(paths.data_dir(), str(exe))
        self.assertEqual(Path(paths.exe_dir()), Path(__file__).resolve().parents[2])

    def test_probe_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            blocked = Path(temp, "file")
            blocked.touch()
            ok = Path(temp, "ok")
            self.assertIsNone(paths.data_dir([str(blocked)]))
            self.assertEqual(paths.data_dir([str(blocked), str(ok)]), str(ok))
            with ThreadPoolExecutor(max_workers=8) as pool:
                self.assertTrue(all(pool.map(paths.probe_writable, [str(ok)] * 32)))
            self.assertEqual(list(ok.iterdir()), [])

    def test_injected_candidates_do_not_poison_cache(self) -> None:
        with (
            patch.object(paths, "_default_candidates", side_effect=[["a"], ["b"]]),
            patch.object(paths, "probe_writable", return_value=True) as probe,
        ):
            self.assertEqual(paths.data_dir(), "a")
            self.assertEqual(paths.data_dir(["test"]), "test")
            self.assertEqual(paths.data_dir(), "a")
            paths.reset_data_dir_cache()
            self.assertEqual(paths.data_dir(), "b")
            self.assertEqual(probe.call_count, 3)

    def test_unwritable_default_is_retried_and_success_is_cached(self) -> None:
        with (
            patch.object(paths, "_default_candidates", return_value=["candidate"]),
            patch.object(paths, "probe_writable", side_effect=[False, True]) as probe,
        ):
            self.assertIsNone(paths.data_dir())
            self.assertEqual(paths.data_dir(), "candidate")
            self.assertEqual(paths.data_dir(), "candidate")
        self.assertEqual(probe.call_args_list, [call("candidate"), call("candidate")])

    def test_logs_fall_back_to_temp_without_changing_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "data"
            install = root / "install"
            for base in (data, install):
                base.mkdir()
                # 用同名文件阻断目录创建，避免依赖当前用户的权限。
                (base / "logs").touch()
            with (
                patch.object(paths, "_default_candidates", return_value=[str(data)]),
                patch.object(paths, "exe_dir", return_value=str(install)),
                patch.object(paths.tempfile, "gettempdir", return_value=str(root)),
            ):
                logs = root / ("%s-logs" % APP_ID)
                self.assertEqual(paths.logs_dir(), str(logs))
                self.assertEqual(list(logs.iterdir()), [])
                self.assertEqual(paths.data_dir(), str(data))

    def test_probe_never_overwrites_existing_probe_file(self) -> None:
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(paths.threading, "get_ident", return_value=123),
        ):
            existing = Path(temp) / (".wprobe_%d_123" % os.getpid())
            existing.write_bytes(b"existing")
            self.assertFalse(paths.probe_writable(temp))
            self.assertEqual(existing.read_bytes(), b"existing")

    def test_find_bundled_asset_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            meipass = root / "meipass"
            exe = root / "exe"
            repo = root / "repo"
            fake_paths_file = repo / "cooppeek" / "core" / "paths.py"

            meipass_asset = meipass / "assets" / "demo.ico"
            exe_asset = exe / "assets" / "demo.ico"
            repo_asset = repo / "assets" / "demo.ico"
            for asset in (meipass_asset, exe_asset, repo_asset):
                asset.parent.mkdir(parents=True, exist_ok=True)
                asset.write_bytes(b"x")

            with (
                patch.object(paths, "__file__", str(fake_paths_file)),
                patch.object(paths, "exe_dir", return_value=str(exe)),
                patch.object(sys, "_MEIPASS", str(meipass), create=True),
            ):
                self.assertEqual(paths.find_bundled_asset("demo.ico"), str(meipass_asset))

                meipass_asset.unlink()
                self.assertEqual(paths.find_bundled_asset("demo.ico"), str(exe_asset))

                exe_asset.unlink()
                self.assertEqual(paths.find_bundled_asset("demo.ico"), str(repo_asset))

                repo_asset.unlink()
                self.assertIsNone(paths.find_bundled_asset("demo.ico"))

    def test_find_bundled_asset_ignores_invalid_meipass_and_directories(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            exe = root / "exe"
            repo = root / "repo"
            fake_paths_file = repo / "cooppeek" / "core" / "paths.py"

            # 同名目录不应被视为有效资源文件，应继续回退至仓库根。
            (exe / "assets" / "demo.png").mkdir(parents=True)
            repo_asset = repo / "assets" / "demo.png"
            repo_asset.parent.mkdir(parents=True, exist_ok=True)
            repo_asset.write_bytes(b"png")

            for invalid_meipass in ("", None, 123):
                with (
                    self.subTest(meipass=invalid_meipass),
                    patch.object(paths, "__file__", str(fake_paths_file)),
                    patch.object(paths, "exe_dir", return_value=str(exe)),
                    patch.object(sys, "_MEIPASS", invalid_meipass, create=True),
                ):
                    self.assertEqual(paths.find_bundled_asset("demo.png"), str(repo_asset))

            repo_asset.unlink()
            with (
                patch.object(paths, "__file__", str(fake_paths_file)),
                patch.object(paths, "exe_dir", return_value=str(exe)),
            ):
                self.assertIsNone(paths.find_bundled_asset("demo.png"))
