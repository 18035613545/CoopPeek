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

    def test_viewer_report_omits_host_only_fields_and_preserves_redaction(self) -> None:
        cfg = {
            "host": {
                "listen_host": "0.0.0.0",
                "port": 5700,
                "auth": {"enabled": True, "allow_register": "open"},
                "frp": {"public_addr": "example.test:5700", "token": "VIEWER_SECRET_TOK"},
            }
        }
        report = diag.build_report_text(
            cfg,
            extra_text="频道状态:\n *[0] 主房 (127.0.0.1:5700) token=VIEWER_SECRET_TOK",
            role="viewer",
        )
        self.assertIn("版本:", report)
        self.assertIn("Python:", report)
        self.assertIn("角色: 观看端", report)
        self.assertIn("频道状态:", report)
        self.assertNotIn("VIEWER_SECRET_TOK", report)
        for host_field in (
            "监听形态",
            "账户准入",
            "注册策略",
            "公网地址",
            "延迟 P95: 由观看端统计",
        ):
            self.assertNotIn(host_field, report)

    def test_viewer_report_zip_uses_viewer_mode_report(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logs = root / "logs"
            logs.mkdir()
            dest = root / "out"
            result = diag.build_report_zip(
                dest,
                config={"host": {"listen_host": "0.0.0.0", "port": 5700}},
                logs_dir=logs,
                extra_text="频道状态:\n *[0] 主房",
                role="viewer",
            )
            with zipfile.ZipFile(result) as archive:
                report = archive.read("report.txt").decode("utf-8")
            self.assertIn("角色: 观看端", report)
            self.assertIn("频道状态:", report)
            for host_field in (
                "监听形态",
                "账户准入",
                "注册策略",
                "公网地址",
                "延迟 P95: 由观看端统计",
            ):
                self.assertNotIn(host_field, report)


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
        orig_open = Path.open

        def open_checked(path: Path, *args: object, **kwargs: object) -> object:
            if path == unreadable:
                raise PermissionError("日志正在轮转")
            return orig_open(path, *args, **kwargs)  # type: ignore[arg-type]

        with (
            mock.patch.object(time, "time", return_value=self.now),
            mock.patch.object(Path, "open", open_checked),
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

    def test_streaming_flushes_unclosed_pem_at_eof_and_handles_inline_pem(self) -> None:
        inline_and_unclosed = (
            b"before\r\n"
            b"-----BEGIN PRIVATE KEY-----abc-----END PRIVATE KEY-----\r\n"
            b"-----BEGIN RSA PRIVATE KEY-----\r\n"
            b"unclosed body token=LEAKED_TOKEN_999\r\n"
            b"trailing line\r\n"
        )
        log_file = self._log(88, data=inline_and_unclosed)
        with mock.patch.object(time, "time", return_value=self.now):
            result = diag.build_report_zip(
                self.dest,
                config={},
                logs_dir=self.logs,
                pid=88,
            )
        with zipfile.ZipFile(result) as archive:
            raw = archive.read("logs/" + log_file.name).decode("utf-8")
        self.assertIn("before\r\n***\r\n", raw)
        self.assertIn("-----BEGIN RSA PRIVATE KEY-----\r\n", raw)
        self.assertIn("unclosed body token=***\r\n", raw)
        self.assertIn("trailing line\r\n", raw)
        self.assertNotIn("LEAKED_TOKEN_999", raw)
        self.assertEqual(raw.count("\r\n"), 5)

    def test_redact_text_30mib_completes_under_one_second(self) -> None:
        clean_line = (
            "2026-10-24 12:34:56,789 INFO [host.server] "
            "frame=123456 fps=59.8 bitrate_kbps=4500 clients=2 rtt_ms=12.4\r\n"
        )
        secret_line = (
            "2026-10-24 12:34:56,789 INFO [host.frp] "
            "token=ROTATED_BENCH_SECRET_12345 invite=CP3:benchCode_99\r\n"
        )
        target_bytes = 30 * 1024 * 1024
        repeat = (target_bytes // len(clean_line)) + 10
        lines = [secret_line if idx % 10000 == 0 else clean_line for idx in range(repeat)]
        payload = "".join(lines)
        self.assertGreaterEqual(len(payload), target_bytes)

        pattern = diag._secret_pattern({"host": {"frp": {"token": "ACTIVE_BENCH_TOKEN_777"}}})
        t0 = time.perf_counter()
        redacted = diag._redact_text(payload, pattern)
        elapsed = time.perf_counter() - t0

        self.assertLess(elapsed, 1.0, "30 MiB 日志脱敏耗时 %.3fs，超过 1 秒上限" % elapsed)
        self.assertNotIn("ROTATED_BENCH_SECRET_12345", redacted)
        self.assertNotIn("benchCode_99", redacted)
        self.assertEqual(redacted.count("\r\n"), repeat)

    def test_host_console_export_diag_passes_current_pid_and_redacts_fallback(self) -> None:
        from cooppeek.ui import host_console

        statuses: list[tuple[str, bool]] = []
        copied: list[str] = []
        btn_states: list[bool] = []

        class _FakeClipboard:
            def setText(self, text: str) -> None:
                copied.append(text)

        class _FakeButton:
            def setEnabled(self, enabled: bool) -> None:
                btn_states.append(enabled)

        class _SyncPool:
            def submit(self, fn: object) -> None:
                assert callable(fn)
                fn()

        class _FakeSignal:
            def __init__(self, owner: object) -> None:
                self._owner = owner

            def emit(self, ok: bool, msg: str, fallback_text: str) -> None:
                host_console.HostConsoleWindow._on_diag_export_done(
                    self._owner,  # type: ignore[arg-type]
                    ok,
                    msg,
                    fallback_text,
                )

        class _FakeRuntime:
            cfg = {"host": {"frp": {"token": "INERT_HOST_TOKEN_55555"}}}

            def get_snapshot(self) -> dict[str, object]:
                return {"clients": [{}]}

        class _FakeConsole:
            def __init__(self) -> None:
                self.runtime = _FakeRuntime()
                self._shutting_down = False
                self._diag_export_in_flight = False
                self._diag_btn = _FakeButton()
                self._worker_pool = _SyncPool()
                self.sig_diag_export_done = _FakeSignal(self)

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
        self.assertIsNot(mock_zip.call_args.kwargs.get("config"), fake.runtime.cfg)
        self.assertEqual(btn_states, [False, True])
        self.assertFalse(fake._diag_export_in_flight)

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
        self.assertEqual(btn_states, [False, True, False, True])
        self.assertTrue(statuses[-1][1])
