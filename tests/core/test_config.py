# -*- coding: utf-8 -*-
"""覆盖配置恢复、事务写入和防抖保存。"""

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

from cooppeek.core import config as c


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name, "config.json")
        logger = patch.object(c, "get_logger")
        logger.start()
        self.addCleanup(logger.stop)

    def test_defaults_and_corrupt_recovery(self) -> None:
        first = c.load_config(str(self.path))
        self.assertEqual(json.loads(self.path.read_bytes()), first)
        host = first["host"]
        self.assertEqual((host["listen_host"], host["port"]), ("127.0.0.1", 5700))
        self.assertEqual(host["auth"]["allow_register"], "bootstrap")
        self.assertIs(host["auth"]["enabled"], True)
        self.assertIs(host["perf"]["still"]["enabled"], False)
        self.assertIs(first["update_check"]["enabled"], False)
        self.path.write_bytes(b"[broken")
        self.assertEqual(c.load_config(str(self.path)), first)
        (backup,) = self.path.parent.glob("config.json.corrupt-*")
        self.assertEqual(backup.read_bytes(), b"[broken")
        self.assertEqual(json.loads(self.path.read_bytes()), first)

    def test_section_write_preserves_other_section_and_invalid_baseline(self) -> None:
        path = str(self.path)
        previous = c.load_config(path)
        self.assertTrue(c.save_config({"host": {"fps": 55}}, "host", path))
        previous["viewer"]["alpha"] = 0.6
        self.assertTrue(c.save_config(previous, "viewer", path))
        loaded = c.load_config(path)
        self.assertEqual((loaded["host"]["fps"], loaded["viewer"]["alpha"]), (55, 0.6))
        self.path.write_bytes(b"[]")
        self.assertFalse(c.save_config(previous, "viewer", path))
        self.assertEqual(self.path.read_bytes(), b"[]")

    def test_file_lock_excludes_other_process(self) -> None:
        path = str(self.path)
        fd = c.acquire_file_lock(path, 0)
        self.assertIsNotNone(fd)
        script = (
            "import sys; from cooppeek.core.config import acquire_file_lock; "
            "raise SystemExit(acquire_file_lock(sys.argv[1], 0.05) is None)"
        )
        command = [sys.executable, "-B", "-c", script, path]
        try:
            self.assertEqual(subprocess.run(command, timeout=10).returncode, 1)
            with patch.object(c, "acquire_file_lock", return_value=None):
                self.assertFalse(c.save_config({}, path=path))
                self.assertEqual(c.load_config(path), c.DEFAULT_CONFIG)
            self.assertFalse(self.path.exists())
        finally:
            c.release_file_lock(path, fd)
        self.assertEqual(subprocess.run(command, timeout=10).returncode, 0)

    def test_serialize_failure_cleans_temp(self) -> None:
        self.assertFalse(c.save_config({"token": object()}, path=str(self.path)))
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_invalid_sections_and_nonfinite_values(self) -> None:
        self.path.write_bytes(b'{"host":{"auth":false,"fps":null},"viewer":false}')
        loaded = c.load_config(str(self.path))
        self.assertTrue(loaded["host"]["auth"]["enabled"])
        self.assertEqual(loaded["host"]["fps"], 30)
        self.assertIsInstance(loaded["viewer"], dict)
        for value in (float("nan"), float("inf"), -float("inf"), True):
            with self.subTest(value=value):
                self.assertEqual(c.safe_int(value, 7), 7)
                self.assertEqual(c.safe_float(value, 0.5), 0.5)
        self.assertEqual(c.safe_int("90", 20, hi=60), 60)
        self.assertEqual(c.safe_int("0", 5700, lo=1, clamp=False), 5700)
        self.assertEqual(c.safe_float("2.5", 1, hi=2), 2)
        self.assertEqual(c.register_policy({"allow_register": True}), "closed")
        self.assertEqual(c.cfg_section({"x": []}, "x", {"fallback": 1}), {"fallback": 1})

    def test_negative_region_and_null_merge(self) -> None:
        region = {"left": -120, "top": -60, "width": 120, "height": 60}
        self.assertEqual(c.normalize_region(region), region)
        self.assertIsNone(c.normalize_region(dict(region, width=0)))
        self.assertIsNone(c.normalize_region(dict(region, height=float("inf"))))
        base = {"dict": {"a": []}, "scalar": 1}
        merged = c.deep_merge(base, {"dict": None, "scalar": None})
        self.assertEqual(base, merged)
        self.assertIsNot(base["dict"]["a"], merged["dict"]["a"])

    def test_debounce_latest_snapshot_and_cancel(self) -> None:
        saver = c.DebouncedConfigSaver(delay=30, path=str(self.path))
        self.addCleanup(saver.cancel)
        saver.schedule({"host": {"fps": 11}}, "host")
        snapshot = {"host": {"fps": 22}}
        saver.schedule(snapshot, "host")
        snapshot["host"]["fps"] = 99
        saver.schedule({"viewer": {"alpha": 0.4}}, "viewer")
        self.assertTrue(saver.flush())
        loaded = c.load_config(str(self.path))
        self.assertEqual((loaded["host"]["fps"], loaded["viewer"]["alpha"]), (22, 0.4))
        saver.schedule({"host": {"fps": 99}}, "host")
        saver.cancel()
        self.assertTrue(saver.flush())
        self.assertEqual(c.load_config(str(self.path)), loaded)

    def test_repair_rereads_under_lock_before_overwriting(self) -> None:
        path = str(self.path)
        self.path.write_bytes(b"\xff")
        other = {"extra": "另一实例已修复"}
        acquire = c.acquire_file_lock

        def publish_then_lock(target):
            self.path.write_text(json.dumps(other), encoding="utf-8")
            return acquire(target)

        with patch.object(c, "acquire_file_lock", side_effect=publish_then_lock):
            self.assertEqual(c.load_config(path)["extra"], other["extra"])
        self.assertEqual(json.loads(self.path.read_bytes()), other)
        self.assertEqual(list(self.path.parent.glob("*.corrupt-*")), [])

    def test_replace_failure_preserves_original_and_cleans_temp(self) -> None:
        self.path.write_bytes(b"{}")
        with (
            patch.object(c.os, "replace", side_effect=PermissionError) as replace,
            patch.object(c.time, "sleep") as sleep,
        ):
            self.assertFalse(c.save_config({"value": 1}, path=str(self.path)))
        self.assertEqual(replace.call_count, 5)
        self.assertEqual(sleep.call_count, 4)
        self.assertEqual(self.path.read_bytes(), b"{}")
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_load_normalizes_switches_without_rewriting_valid_json(self) -> None:
        raw = {
            "config_version": 1,
            "host": {"auth": {"enabled": 0, "allow_register": []}},
            "update_check": {"enabled": 1},
            "extra": {"标签": "保留"},
        }
        original = json.dumps(raw, ensure_ascii=False).encode("utf-8")
        self.path.write_bytes(original)
        with patch.object(c, "config_path", return_value=str(self.path)):
            loaded = c.load_config()
        self.assertEqual(loaded["config_version"], c.CONFIG_VERSION)
        self.assertIs(loaded["host"]["auth"]["enabled"], True)
        self.assertEqual(loaded["host"]["auth"]["allow_register"], "closed")
        self.assertIs(loaded["update_check"]["enabled"], False)
        self.assertEqual(loaded["extra"], raw["extra"])
        self.assertEqual(self.path.read_bytes(), original)

    def test_obsolete_timer_does_not_save_and_flush_reports_failure(self) -> None:
        path = str(self.path)
        saver = c.DebouncedConfigSaver(path=path)
        with (
            patch.object(c.threading, "Timer") as timer,
            patch.object(c, "save_config", side_effect=[False, True]) as save,
        ):
            saver.schedule({"host": {}}, "host")
            saver.schedule({"viewer": {"value": 1}})
            saver.schedule({"viewer": {"value": 2}}, "viewer")
            # 已取消的回调仍可能被调度，手动触发即可复现而无需等待。
            _, callback, args = timer.call_args_list[0].args
            callback(*args)
            save.assert_not_called()
            self.assertFalse(saver.flush())
            self.assertEqual(
                save.call_args_list,
                [
                    call({"viewer": {"value": 1}}, None, path),
                    call({"viewer": {"value": 2}}, "viewer", path),
                ],
            )
            self.assertTrue(saver.flush())
            self.assertEqual(save.call_count, 2)

    def test_save_config_encrypts_frp_token_with_dpapi_and_clears_plaintext(self) -> None:
        cfg = copy.deepcopy(c.DEFAULT_CONFIG)
        canary = "SAKURA_FRP_TOKEN_WIN32_CANARY"
        cfg["host"]["frp"]["token"] = canary
        with (
            patch.object(c, "dpapi_encrypt", return_value="ENC_BLOB_B64") as enc,
            patch.object(c, "dpapi_decrypt", return_value=canary) as dec,
        ):
            self.assertTrue(c.save_config(cfg, "host", path=str(self.path)))
            raw_text = self.path.read_text(encoding="utf-8")
            self.assertNotIn(canary, raw_text)
            on_disk = json.loads(raw_text)
            self.assertEqual(on_disk["host"]["frp"]["token"], "")
            self.assertEqual(on_disk["host"]["frp"]["token_enc"], "ENC_BLOB_B64")
            loaded = c.load_config(str(self.path))
            self.assertEqual(c.decrypt_frp_token(loaded["host"]["frp"]), canary)
        enc.assert_called_once_with(canary)
        dec.assert_called_once_with("ENC_BLOB_B64")

    def test_save_config_never_writes_plaintext_frp_token_without_dpapi(self) -> None:
        cfg = copy.deepcopy(c.DEFAULT_CONFIG)
        canary = "SAKURA_FRP_TOKEN_NO_DPAPI_CANARY"
        cfg["host"]["frp"]["token"] = canary
        with patch.object(c, "dpapi_encrypt", return_value=""):
            self.assertTrue(c.save_config(cfg, "host", path=str(self.path)))
        raw_text = self.path.read_text(encoding="utf-8")
        self.assertNotIn(canary, raw_text)
        on_disk = json.loads(raw_text)
        self.assertEqual(on_disk["host"]["frp"]["token"], "")
        # 调用方内存配置不被清空，便于当前进程会话继续使用。
        self.assertEqual(cfg["host"]["frp"]["token"], canary)

    def test_store_frp_token_encrypts_clears_and_preserves_enc_across_unrelated_saves(self) -> None:
        frp: dict[str, str] = {"token": "legacy-plain", "token_enc": ""}
        with patch.object(c, "dpapi_encrypt", return_value="ENC_V1"):
            self.assertTrue(c.store_frp_token(frp, "secret-v1"))
        self.assertEqual(frp["token"], "")
        self.assertEqual(frp["token_enc"], "ENC_V1")

        # 保存其他 host 字段时不得清空已加密的 token_enc。
        cfg = copy.deepcopy(c.DEFAULT_CONFIG)
        cfg["host"]["frp"]["token_enc"] = "ENC_V1"
        cfg["host"]["frp"]["token"] = ""
        self.assertTrue(c.save_config(cfg, "host", path=str(self.path)))
        on_disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["host"]["frp"]["token_enc"], "ENC_V1")

        # 显式清空 token 时同时清空 token 与 token_enc。
        self.assertTrue(c.store_frp_token(frp, ""))
        self.assertEqual(frp["token"], "")
        self.assertEqual(frp["token_enc"], "")

    def test_ensure_cfg_section_attaches_and_preserves_identity(self) -> None:
        logger = c.get_logger.return_value
        logger.warning.reset_mock()

        # 已存在的字典按对象身份原样返回，不触发告警。
        existing = {"fps": 60}
        cfg: dict[str, object] = {"host": existing}
        got = c.ensure_cfg_section(cfg, "host", {"fps": 30})
        self.assertIs(got, existing)
        self.assertIs(cfg["host"], existing)
        logger.warning.assert_not_called()

        # 缺失配置节时深拷贝默认值并挂回父字典，修改返回值不污染默认模板。
        default_tpl: dict[str, object] = {"nested": {"flag": True}}
        created = c.ensure_cfg_section(cfg, "viewer", default_tpl)
        self.assertIs(cfg["viewer"], created)
        self.assertEqual(created, default_tpl)
        self.assertIsNot(created, default_tpl)
        self.assertIsNot(created["nested"], default_tpl["nested"])
        created["nested"]["flag"] = False
        self.assertTrue(default_tpl["nested"]["flag"])
        logger.warning.assert_not_called()

        # 值为 None 时不告警，挂载新字典。
        cfg["empty"] = None
        attached_none = c.ensure_cfg_section(cfg, "empty")
        self.assertEqual(attached_none, {})
        self.assertIs(cfg["empty"], attached_none)
        logger.warning.assert_not_called()

        # 非字典非 None 值时记录告警并替换为深拷贝默认值。
        cfg["broken"] = ["not", "a", "dict"]
        repaired = c.ensure_cfg_section(cfg, "broken", {"fallback": 1})
        self.assertEqual(repaired, {"fallback": 1})
        self.assertIs(cfg["broken"], repaired)
        logger.warning.assert_called_once()

    def test_cfg_section_remains_side_effect_free(self) -> None:
        cfg: dict[str, object] = {"bad": [1, 2]}
        missing = c.cfg_section(cfg, "missing", {"a": 1})
        self.assertEqual(missing, {"a": 1})
        self.assertNotIn("missing", cfg)
        repaired = c.cfg_section(cfg, "bad", {"a": 2})
        self.assertEqual(repaired, {"a": 2})
        self.assertEqual(cfg["bad"], [1, 2])
