# -*- coding: utf-8 -*-
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cooppeek.core import update


class UpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cache = str(Path(temp.name, "update.json"))
        logger = patch.object(update, "get_logger")
        logger.start()
        self.addCleanup(logger.stop)

    def opener(self, releases: object) -> Mock:
        return Mock(return_value=io.BytesIO(json.dumps(releases).encode("utf-8")))

    def test_role_selection_with_shared_cache(self) -> None:
        releases = [
            {"tag_name": "v9.0.0", "prerelease": True},
            {
                "tag_name": "v4.0.0",
                "html_url": "https://example.test/host",
                "assets": [
                    {
                        "name": "CoopPeek-Host-Setup.exe",
                        "browser_download_url": "https://example.test/host.exe",
                    }
                ],
            },
            {
                "tag_name": "v5.0.0",
                "html_url": "file:///secret",
                "assets": [
                    {
                        "name": "CoopPeek-Viewer-Setup.exe",
                        "browser_download_url": "javascript:alert(1)",
                    }
                ],
            },
        ]
        opener = self.opener(releases)
        host = update.check_release("host", now=42, opener=opener, cache_path=self.cache)
        viewer = update.check_release("viewer", now=43, opener=opener, cache_path=self.cache)
        self.assertEqual((host["tag"], viewer["tag"]), ("v4.0.0", "v5.0.0"))
        self.assertEqual(host["download_url"], "https://example.test/host.exe")
        self.assertIsNone(viewer["download_url"])
        self.assertEqual(viewer["url"], update.RELEASES_URL)
        self.assertEqual(json.loads(Path(self.cache).read_bytes())["releases"], releases)
        opener.assert_called_once_with(update.RELEASES_LIST_URL, timeout=update.HTTP_TIMEOUT_S)

    def test_other_role_package_is_excluded(self) -> None:
        opener = self.opener([{"tag_name": "v4.0", "assets": [{"name": "Viewer-Setup.exe"}]}])
        self.assertFalse(
            update.check_release("host", now=42, opener=opener, cache_path=self.cache)["update"]
        )

    def test_clock_rollback_and_ttl_force_refresh(self) -> None:
        Path(self.cache).write_text(
            json.dumps({"checked_at": 100, "releases": [{"tag_name": "v4"}]}), encoding="utf-8"
        )
        offline = Mock(side_effect=OSError("offline"))
        for now in (99, 100 + update.CACHE_TTL_S):
            with self.subTest(now=now):
                result = update.check_release(
                    "host", now=now, opener=offline, cache_path=self.cache
                )
                self.assertEqual(result["tag"], "v4")
        self.assertEqual(offline.call_count, 2)

    def test_invalid_opt_in_and_legacy_single_tag_cache_ignored(self) -> None:
        offline = Mock(side_effect=OSError("offline"))
        for invalid in (
            {},
            {"update_check": {"enabled": "true"}},
            {"update_check": {"enabled": 1}},
        ):
            self.assertIsNone(update.check_update(invalid, opener=offline, cache_path=self.cache))
            self.assertIsNone(update.start_background_check(invalid, Mock()))
        offline.assert_not_called()
        # v3.0 已移除旧版单 tag 缓存兼容，缺少 releases 列表时按缓存无效处理。
        Path(self.cache).write_bytes(
            b'{"checked_at":100,"tag":"v99.0","page":"https://example.test/old"}'
        )
        cfg = {"update_check": {"enabled": True}}
        self.assertIsNone(update.check_update(cfg, now=101, opener=offline, cache_path=self.cache))
        offline.assert_called_once()
        # 合法 releases 缓存：TTL 内直接命中，不打网络；过期且离线时降级使用旧缓存。
        Path(self.cache).write_text(
            json.dumps(
                {
                    "checked_at": 100,
                    "releases": [{"tag_name": "v99.0", "html_url": "https://example.test/v99"}],
                }
            ),
            encoding="utf-8",
        )
        hint_fresh = update.check_update(cfg, now=101, opener=offline, cache_path=self.cache)
        self.assertIn("v99.0", hint_fresh or "")
        self.assertEqual(update.extract_url(hint_fresh), "https://example.test/v99")
        self.assertEqual(offline.call_count, 1)
        hint_stale = update.check_update(
            cfg, now=100 + update.CACHE_TTL_S, opener=offline, cache_path=self.cache
        )
        self.assertIn("v99.0", hint_stale or "")
        self.assertEqual(offline.call_count, 2)

    def test_single_object_response_and_result_contract(self) -> None:
        opener = self.opener({"tag_name": "v99.0", "html_url": "https:///bad"})
        result = update.check_release(
            "host", current="1.0", now=100, opener=opener, cache_path=self.cache
        )
        self.assertEqual(
            result,
            {
                "update": True,
                "version": "99.0",
                "tag": "v99.0",
                "current": "1.0",
                "source": "releases",
                "url": update.RELEASES_URL,
                "download_url": None,
            },
        )
        self.assertEqual(
            json.loads(Path(self.cache).read_bytes()),
            {"checked_at": 100, "releases": [{"tag_name": "v99.0", "html_url": "https:///bad"}]},
        )
        same = update.check_release(
            "viewer", current="99.0.0", now=100, opener=opener, cache_path=self.cache
        )
        self.assertEqual(
            same, {"update": False, "source": "releases", "version": "99.0", "current": "99.0.0"}
        )
        opener.assert_called_once()

    def test_corrupt_cache_and_offline_result(self) -> None:
        Path(self.cache).write_bytes(b"{broken")
        result = update.check_release(
            "host", now=100, opener=Mock(side_effect=OSError("offline")), cache_path=self.cache
        )
        self.assertEqual(result, {"update": False, "source": "none"})

    def test_background_callback_failures_are_contained(self) -> None:
        cfg = {"update_check": {"enabled": True}}
        callback = Mock(side_effect=RuntimeError("callback failed"))
        with (
            patch.object(threading, "excepthook") as uncaught,
            patch.object(update, "check_update", return_value="有新版"),
        ):
            thread = update.start_background_check(cfg, callback)
            assert thread is not None
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertTrue(thread.daemon)
            uncaught.assert_not_called()
        callback.assert_called_once_with("有新版")

    def test_background_hint_and_open_url_policy(self) -> None:
        cfg = {"update_check": {"enabled": True}}
        hint = "版本 - 有新版 - https://example.test/release"
        callback = Mock()
        with patch.object(update, "check_update", return_value=hint) as check:
            thread = update.start_background_check(cfg, callback, role="viewer")
            assert thread is not None
            thread.join(2)
            self.assertFalse(thread.is_alive())
        check.assert_called_once_with(cfg, role="viewer")
        callback.assert_called_once_with(hint)
        self.assertEqual(update.hint_headline(hint), "版本 - 有新版")
        self.assertEqual(update.extract_url(hint), "https://example.test/release")
        with patch.object(update.webbrowser, "open", return_value=True) as browser:
            for url in ("file:///disk", "javascript:alert(1)", "https://", "https://a\nb"):
                self.assertFalse(update.open_url(url))
            self.assertTrue(update.open_url("https://example.test/release"))
        browser.assert_called_once_with("https://example.test/release")

    def test_faq_url_and_force_refresh_bypass_cache(self) -> None:
        self.assertEqual(
            update.FAQ_URL,
            "https://github.com/%s/blob/main/docs/faq.md" % update.REPO,
        )
        Path(self.cache).write_text(
            json.dumps(
                {
                    "checked_at": 100,
                    "releases": [{"tag_name": "v4.0.0", "html_url": "https://example.test/v4"}],
                }
            ),
            encoding="utf-8",
        )
        fresh_opener = self.opener([{"tag_name": "v5.0.0", "html_url": "https://example.test/v5"}])
        # 未开启 force 时命中 24h 缓存，不发网络请求
        cached_res = update.check_release(
            "viewer", current="3.0.0", now=101, opener=fresh_opener, cache_path=self.cache
        )
        self.assertEqual(cached_res.get("tag"), "v4.0.0")
        fresh_opener.assert_not_called()

        # force=True 跳过缓存直接拉取最新列表并刷新缓存
        forced_res = update.check_release(
            "viewer",
            current="3.0.0",
            now=101,
            opener=fresh_opener,
            cache_path=self.cache,
            force=True,
        )
        self.assertEqual(forced_res.get("tag"), "v5.0.0")
        fresh_opener.assert_called_once_with(
            update.RELEASES_LIST_URL, timeout=update.HTTP_TIMEOUT_S
        )

        # force=True 但离线时：有缓存回退缓存，无缓存返回 source=none
        offline = Mock(side_effect=OSError("offline"))
        fallback_res = update.check_release(
            "viewer",
            current="3.0.0",
            now=102,
            opener=offline,
            cache_path=self.cache,
            force=True,
        )
        self.assertEqual(fallback_res.get("tag"), "v5.0.0")
        offline.assert_called_once()

        Path(self.cache).unlink()
        offline_none = update.check_release(
            "viewer",
            current="3.0.0",
            now=103,
            opener=offline,
            cache_path=self.cache,
            force=True,
        )
        self.assertEqual(offline_none, {"update": False, "source": "none"})
