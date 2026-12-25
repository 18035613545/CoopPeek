# -*- coding: utf-8 -*-
"""验证诊断包的脱敏、日志归属和原子导出。"""

import json
import os
import tempfile
import time
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from cooppeek.core import diag


class TestRedaction(unittest.TestCase):
    def test_nested_case_insensitive_keys_without_mutating_config(self) -> None:
        cfg = {
            "channels": [
                {"Username": "测试账号", "auth": {"PASSWORD_ENC": "密文"}},
                {"frp_token_v2": "令牌", "public_addr": "example.test:5700"},
            ],
            "SecretKeys": {"nested": "密钥"},
        }
        self.assertEqual(
            diag.redact(cfg),
            {
                "channels": [
                    {"Username": "***", "auth": {"PASSWORD_ENC": "***"}},
                    {"frp_token_v2": "***", "public_addr": "example.test:5700"},
                ],
                "SecretKeys": "***",
            },
        )
        self.assertIn("密文", repr(cfg))
        self.assertIn("令牌", repr(cfg))

    def test_report_preserves_listen_and_policy_meaning(self) -> None:
        report = diag.build_report_text(
            {
                "host": {
                    "listen_host": " 0.0.0.0 ",
                    "port": 5700,
                    "auth": {"enabled": True, "allow_register": "坏策略"},
                }
            }
        )
        self.assertIn("监听形态: 0.0.0.0（全网卡）:5700", report)
        self.assertIn("账户准入: 开启", report)
        self.assertIn("注册策略: closed", report)
        self.assertIn("127.0.0.1（回环/指定地址，非法值兜底）", diag.build_report_text({}))


class TestDiagnosticArchive(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.logs = self.root / "logs"
        self.logs.mkdir()
        self.dest = self.root / "out"
        self.now = datetime(2026, 10, 24, 12).timestamp()

    def _log(
        self,
        pid: int,
        *,
        days_ago: int = 0,
        suffix: str = "",
        data: bytes = b"test\r\n",
        mtime: float = 1_700_000_000.0,
    ) -> Path:
        day = datetime.fromtimestamp(self.now).date() - timedelta(days=days_ago)
        path = self.logs / ("app_%s_pid%d.log%s" % (day.strftime("%Y%m%d"), pid, suffix))
        path.write_bytes(data)
        os.utime(path, (mtime, mtime))
        return path

    def test_log_selection_picks_current_pid_and_rotations_in_date_window(self) -> None:
        own = self._log(1)
        rotated = self._log(1, days_ago=1, suffix=".1")
        other = self._log(11)
        self._log(1, days_ago=2)
        self._log(1, days_ago=-1)
        (self.logs / (own.name + ".tmp")).touch()
        self.assertEqual(
            diag.recent_log_files(self.logs, now=self.now, pid=1), sorted(map(str, (own, rotated)))
        )
        self.assertEqual(
            diag.recent_log_files(self.logs, now=self.now), sorted(map(str, (own, rotated, other)))
        )
        self.assertEqual(diag.recent_log_files(self.root / "missing", now=self.now), [])

    def test_missing_pid_falls_back_to_recent_six_logs_and_reports_scope(self) -> None:
        logs = [self._log(pid, mtime=self.now + pid) for pid in range(1, 9)]
        self._log(9, days_ago=3, mtime=self.now + 99)
        with mock.patch.object(time, "time", return_value=self.now):
            result = diag.build_report_zip(
                self.dest, config={}, logs_dir=self.logs, pid=100, extra_text="最近公网自检: 未运行"
            )
        with zipfile.ZipFile(result) as archive:
            self.assertEqual(
                set(archive.namelist()),
                {"report.txt", "config.json"} | {"logs/" + path.name for path in logs[-6:]},
            )
            report = archive.read("report.txt").decode("utf-8")
            self.assertIn("可能包含同机另一端日志", report)
            self.assertIn("最近公网自检: 未运行", report)

    def test_archive_masks_known_secrets_in_members_and_skips_unreadable_logs(self) -> None:
        config = {
            "host": {
                "frp": {"token": "TOKEN+secret", "public_addr": "example.test:1234"},
                "auth": {"password_enc": "测试凭据"},
            }
        }
        data = "TOKEN+secret 测试凭据\r\n".encode()
        good = self._log(12, data=data)
        unreadable = self._log(12, suffix=".1")
        self._log(13)
        read_bytes = Path.read_bytes

        def read_checked(path: Path) -> bytes:
            if path == unreadable:
                raise PermissionError("日志正在轮转")
            return read_bytes(path)

        with (
            mock.patch.object(time, "time", return_value=self.now),
            mock.patch.object(Path, "read_bytes", read_checked),
        ):
            result = diag.build_report_zip(
                self.dest,
                config=config,
                logs_dir=self.logs,
                pid=12,
                extra_text="最近自检: TOKEN+secret",
            )
        self.assertRegex(result.name, r"-diag-.*-pid[0-9]+\.zip$")
        self.assertEqual(list(self.dest.iterdir()), [result])
        with zipfile.ZipFile(result) as archive:
            self.assertCountEqual(
                archive.namelist(), ["report.txt", "config.json", "logs/" + good.name]
            )
            for name in archive.namelist():
                payload = archive.read(name).decode("utf-8")
                self.assertNotIn("TOKEN+secret", payload)
                self.assertNotIn("测试凭据", payload)
            self.assertEqual(archive.read("logs/" + good.name), b"*** ***\r\n")
            saved = json.loads(archive.read("config.json"))
            self.assertEqual(saved["host"]["frp"]["token"], "***")
            self.assertEqual(saved["host"]["frp"]["public_addr"], "example.test:1234")
            self.assertIn("本进程（PID 12）", archive.read("report.txt").decode("utf-8"))
        self.assertEqual(good.read_bytes(), data)

    def test_missing_logs_and_failed_publish_cleanup(self) -> None:
        result = diag.build_report_zip(self.dest, config=None)
        with zipfile.ZipFile(result) as archive:
            self.assertCountEqual(archive.namelist(), ["report.txt", "config.json"])
            self.assertIn("未指定日志目录", archive.read("report.txt").decode("utf-8"))
        with mock.patch.object(diag.os, "replace", side_effect=PermissionError("不可写")):
            with self.assertRaises(PermissionError):
                diag.build_report_zip(self.dest, config={})
        self.assertEqual(list(self.dest.iterdir()), [result])

    def test_private_keys_excluded_and_redacted_from_diag_zip(self) -> None:
        certs = self.root / "certs"
        certs.mkdir()
        key_pem = "-----BEGIN PRIVATE KEY-----\nMIGHAgEAMBMGByqGSM49AgEG\n-----END PRIVATE KEY-----"
        (certs / "host.key").write_text(key_pem, encoding="utf-8")
        log_file = self._log(77, data=("normal line\n" + key_pem + "\nafter\n").encode("utf-8"))
        with mock.patch.object(time, "time", return_value=self.now):
            result = diag.build_report_zip(
                self.dest,
                config={"host": {"tls_private_key": "SHOULD_REDACT"}},
                logs_dir=self.logs,
                pid=77,
                extra_text="附注:\n" + key_pem,
            )
        with zipfile.ZipFile(result) as archive:
            names = archive.namelist()
            self.assertFalse(any(name.endswith(".key") or "certs/" in name for name in names))
            for name in names:
                text = archive.read(name).decode("utf-8")
                self.assertNotIn("BEGIN PRIVATE KEY", text)
                self.assertNotIn("MIGHAgEAMBMGByqGSM49AgEG", text)
                self.assertNotIn("SHOULD_REDACT", text)
            self.assertIn("logs/" + log_file.name, names)

    def test_build_report_text_redacts_config_and_pattern_secrets_without_over_redacting(
        self,
    ) -> None:
        cfg = {
            "host": {
                "listen_host": "0.0.0.0",
                "port": 5700,
                "frp": {
                    "token": "INERT_ACTIVE_TOKEN_77777",
                    "public_addr": "frp.example.test:25700",
                },
            }
        }
        extra = (
            "diag note token=INERT_ACTIVE_TOKEN_77777\n"
            'rotated token=INERT_ROTATED_FRP_TOKEN_12345 password="SecRet!99"\n'
            "cmd frpc.exe -f EXT_SAKURA_TOKEN_888:12345,67890 -f C:\\frpc.ini\n"
            "invite CP3:eyJhZGRyIjoiZnJwLmV4YW1wbGUuY29tOjIwMDAxIn0 提示 CP3: 邀请码\n"
            "在线客户端数: 2 延迟 P95: 14.2ms\n"
        )
        report = diag.build_report_text(cfg, extra_text=extra)
        self.assertNotIn("INERT_ACTIVE_TOKEN_77777", report)
        self.assertNotIn("INERT_ROTATED_FRP_TOKEN_12345", report)
        self.assertNotIn("SecRet!99", report)
        self.assertNotIn("EXT_SAKURA_TOKEN_888", report)
        self.assertNotIn("eyJhZGRyIjoiZnJwLmV4YW1wbGUuY29tOjIwMDAxIn0", report)
        self.assertIn("监听形态: 0.0.0.0（全网卡）:5700", report)
        self.assertIn("公网地址: frp.example.test:25700", report)
        self.assertIn("延迟 P95: 14.2ms", report)
        self.assertIn("在线客户端数: 2", report)
        self.assertIn("frpc.exe -f ***:12345,67890 -f C:\\frpc.ini", report)
        self.assertIn("invite CP3:*** 提示 CP3: 邀请码", report)

    def test_build_report_zip_defaults_to_current_pid_and_scrubs_rotated_secrets_preserving_crlf(
        self,
    ) -> None:
        own_pid = os.getpid()
        other_pid = own_pid + 99999
        log_payload = (
            "2026-10-24 INFO token=INERT_ROTATED_FRP_TOKEN_12345\r\n"
            "2026-10-24 INFO ['frpc.exe', '-f', 'EXT_TOK_42:99001']\r\n"
            "2026-10-24 INFO invite=CP3:eyJhZGRyIjoiMS4yLjMuNDo1NzAwIn0\r\n"
            "2026-10-24 INFO password: my_old_password\r\n"
            "2026-10-24 INFO 频道[房间A] 以用户 alice_secret 登录成功\r\n"
            "2026-10-24 INFO public_addr=example.test:5700\r\n"
        ).encode()
        own_log = self._log(own_pid, data=log_payload)
        other_log = self._log(other_pid, data=b"other process viewer log\r\n")

        with mock.patch.object(time, "time", return_value=self.now):
            result = diag.build_report_zip(
                self.dest,
                config={"host": {"frp": {"token": ""}}},
                logs_dir=self.logs,
                extra_text="在线客户端数: 1\n",
            )
        with zipfile.ZipFile(result) as archive:
            names = archive.namelist()
            self.assertIn("logs/" + own_log.name, names)
            self.assertNotIn("logs/" + other_log.name, names)
            raw_log = archive.read("logs/" + own_log.name)
            self.assertNotIn(b"INERT_ROTATED_FRP_TOKEN_12345", raw_log)
            self.assertNotIn(b"EXT_TOK_42", raw_log)
            self.assertNotIn(b"eyJhZGRyIjoiMS4yLjMuNDo1NzAwIn0", raw_log)
            self.assertNotIn(b"my_old_password", raw_log)
            self.assertNotIn(b"alice_secret", raw_log)
            self.assertIn(b"public_addr=example.test:5700\r\n", raw_log)
            self.assertIn(b"':99001'"[1:], raw_log)
            self.assertEqual(raw_log.count(b"\r\n"), 6)
            report = archive.read("report.txt").decode("utf-8")
            self.assertIn("本进程（PID %d）" % own_pid, report)

        # 显式传入 pid=None 仍允许跨进程收集
        with mock.patch.object(time, "time", return_value=self.now):
            cross = diag.build_report_zip(
                self.dest,
                config={"host": {"frp": {"token": ""}}},
                logs_dir=self.logs,
                pid=None,
            )
        with zipfile.ZipFile(cross) as archive:
            names = archive.namelist()
            self.assertIn("logs/" + own_log.name, names)
            self.assertIn("logs/" + other_log.name, names)

    def test_host_console_export_diag_passes_current_pid_and_redacts_fallback(self) -> None:
        from cooppeek.ui import host_console

        statuses: list[tuple[str, bool]] = []
        copied: list[str] = []

        class _FakeClipboard:
            def setText(self, text: str) -> None:
                copied.append(text)

        class _FakeRuntime:
            cfg = {"host": {"frp": {"token": "INERT_HOST_TOKEN_55555"}}}

            def get_snapshot(self) -> dict[str, object]:
                return {"clients": [{}]}

        class _FakeConsole:
            runtime = _FakeRuntime()

            def set_status(self, msg: str, error: bool = False) -> None:
                statuses.append((msg, error))

        fake = _FakeConsole()
        fake_logs = self.logs
        with (
            mock.patch.object(
                host_console.QFileDialog, "getExistingDirectory", return_value=str(self.dest)
            ),
            mock.patch.object(host_console, "logs_dir", return_value=fake_logs),
            mock.patch.object(
                host_console, "build_report_zip", return_value=self.dest / "ok.zip"
            ) as mock_zip,
        ):
            host_console.HostConsoleWindow._on_export_diag(fake)  # type: ignore[arg-type]

        mock_zip.assert_called_once()
        self.assertEqual(mock_zip.call_args.kwargs.get("pid"), os.getpid())

        # 打包失败回退剪贴板时，应由 build_report_text 自动脱敏
        with (
            mock.patch.object(
                host_console.QFileDialog, "getExistingDirectory", return_value=str(self.dest)
            ),
            mock.patch.object(host_console, "logs_dir", return_value=fake_logs),
            mock.patch.object(host_console, "build_report_zip", side_effect=OSError("disk full")),
            mock.patch.object(
                host_console.QGuiApplication, "clipboard", return_value=_FakeClipboard()
            ),
        ):
            host_console.HostConsoleWindow._on_export_diag(fake)  # type: ignore[arg-type]

        self.assertEqual(len(copied), 1)
        self.assertNotIn("INERT_HOST_TOKEN_55555", copied[0])
        self.assertIn("在线客户端数: 1", copied[0])
