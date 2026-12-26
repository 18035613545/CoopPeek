# -*- coding: utf-8 -*-
"""按本机角色检查 GitHub Releases，只提示用户到发布页手动更新。"""

import json
import os
import re
import threading
import time
import urllib.request
import webbrowser
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Literal, Protocol, TypedDict
from urllib.parse import urlsplit

from cooppeek.core.constants import APP_VERSION
from cooppeek.core.logging import get_logger
from cooppeek.core.paths import data_dir

REPO = "18035613545/CoopPeek"
RELEASES_LIST_URL = "https://api.github.com/repos/%s/releases?per_page=10" % REPO
RELEASES_URL = "https://github.com/%s/releases" % REPO
FAQ_URL = "https://github.com/%s/blob/main/docs/faq.md" % REPO
PANEL_URL = "https://console.natfrp.com/"
CACHE_NAME = "update_check.json"
CACHE_TTL_S = 24 * 3600.0
HTTP_TIMEOUT_S = 5.0

_URL_RE = re.compile(r"https?://[^\s，。）)]+", re.I)
_ROLE_TOKENS = {
    "host": re.compile(r"(?<![a-z])host(?![a-z])", re.I),
    "viewer": re.compile(r"(?<![a-z])viewer(?![a-z])", re.I),
}


class ReleaseResponse(Protocol):
    """网络替身只需实现读取和上下文管理，便于离线测试。"""

    def __enter__(self) -> "ReleaseResponse": ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
        /,
    ) -> bool | None: ...

    def read(self) -> str | bytes: ...


class ReleaseOpener(Protocol):
    def __call__(self, url: str, /, *, timeout: float) -> ReleaseResponse: ...


class _ReleaseStatus(TypedDict):
    update: bool
    source: Literal["none", "releases"]


class ReleaseInfo(_ReleaseStatus, total=False):
    current: str
    version: str
    tag: str
    url: str
    download_url: str | None


def enabled(cfg: object) -> bool:
    """默认关闭，避免未经选择就向 GitHub 发请求。"""
    sec = cfg.get("update_check") if isinstance(cfg, dict) else None
    return isinstance(sec, dict) and sec.get("enabled") is True


def _http_url(value: object) -> str | None:
    # 浏览器与 urlsplit 对反斜杠、控制字符的归一规则不同，解析之前先拒绝这些字符。
    if not isinstance(value, str) or any(
        c == "\\" or c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value
    ):
        return None
    try:
        parts = urlsplit(value)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or "%" in parts.hostname
        ):
            return None
        # urlsplit 将端口错误延迟到属性访问时抛出。
        _ = parts.port
    except ValueError:
        return None
    return value


def hint_headline(text: object) -> str:
    """只移除末尾合法的页面地址，保留标签或句子中的分隔符。"""
    if not isinstance(text, str):
        return ""
    head, sep, tail = text.rpartition(" - ")
    return head.strip() if sep and _http_url(tail.strip()) else text.strip()


def extract_url(text: object) -> str | None:
    """取出文案中的第一个合法 HTTP(S) 页面地址。"""
    if not isinstance(text, str):
        return None
    for match in _URL_RE.finditer(text):
        url = _http_url(match.group())
        if url is not None:
            return url
    return None


def open_url(url: object) -> bool:
    """仅把合法 HTTP(S) 地址交给默认浏览器；启动失败由调用方回退。"""
    target = _http_url(url)
    if target is None:
        return False
    try:
        return bool(webbrowser.open(target))
    except Exception as exc:
        get_logger().info("打开更新页面失败（不影响使用）：%s", exc)
        return False


def parse_version(text: object) -> tuple[int, ...] | None:
    """识别一至四段纯数字版本；预发布标签不参与比较。"""
    if not isinstance(text, str):
        return None
    parts = text.strip().lstrip("vV").split(".")
    if not 1 <= len(parts) <= 4 or not all(part.isdecimal() for part in parts):
        return None
    try:
        return tuple(int(part) for part in parts)
    except ValueError:
        # Python 会限制超长十进制字符串，异常标签不应拖垮整个列表。
        return None


def _version_key(version: tuple[int, ...]) -> tuple[int, ...]:
    return version + (0,) * (4 - len(version))


def is_newer(latest: object, current: object = APP_VERSION) -> bool:
    a, b = parse_version(latest), parse_version(current)
    return a is not None and b is not None and _version_key(a) > _version_key(b)


def _read_cache(path: Path) -> dict[str, object]:
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _cached_releases(cached: dict[str, object]) -> list[object] | None:
    releases = cached.get("releases")
    return releases if isinstance(releases, list) else None


def _fetch_releases(opener: ReleaseOpener) -> list[object]:
    with opener(RELEASES_LIST_URL, timeout=HTTP_TIMEOUT_S) as response:
        raw = response.read()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    data: object = json.loads(raw)
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return data
    raise ValueError("发布列表不是数组或对象")


def _write_cache(path: Path, now: float, releases: list[object]) -> None:
    # 两端可并发刷新，独占临时文件并原子替换，避免另一个进程读到半份内容。
    temp = path.with_name("%s.%d.%d.tmp" % (path.name, os.getpid(), threading.get_ident()))
    try:
        with temp.open("w", encoding="utf-8") as stream:
            json.dump({"checked_at": now, "releases": releases}, stream)
        try:
            os.replace(temp, path)
        except PermissionError:
            # Windows 上短暂撞读后重试一次。
            time.sleep(0.05)
            os.replace(temp, path)
    except (OSError, ValueError, RecursionError) as exc:
        get_logger().info("更新检查缓存写入失败（忽略）：%s", exc)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def _release_list(
    opener: ReleaseOpener, path: Path, now: float, *, force: bool = False
) -> list[object]:
    cached = _read_cache(path)
    old = _cached_releases(cached)
    checked_at = cached.get("checked_at")
    if (
        not force
        and old is not None
        and isinstance(checked_at, int | float)
        and not isinstance(checked_at, bool)
    ):
        # 时间回拨会得到负年龄，仍需尝试刷新。用同一份原始列表给两端分别判定。
        try:
            if 0 <= now - checked_at < CACHE_TTL_S:
                return old
        except OverflowError:
            pass
    try:
        releases = _fetch_releases(opener)
    except Exception as exc:
        get_logger().info("更新检查失败（不影响使用）：%s", exc)
        return old if old is not None else []
    _write_cache(path, now, releases)
    return releases


def role_of_asset_name(name: object) -> str | None:
    """角色标记按独立词识别，避免把无关资产错判为某一端的安装包。"""
    if isinstance(name, str):
        for role, pattern in _ROLE_TOKENS.items():
            if pattern.search(name):
                return role
    return None


def _assets(release: dict[str, object]) -> list[dict[str, object]]:
    items = release.get("assets")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _select_release(role: str, releases: list[object], current: str) -> ReleaseInfo:
    candidates: list[tuple[tuple[int, ...], str, dict[str, object], dict[str, object] | None]] = []
    by_role = []
    has_roles = False
    for release in releases:
        if not isinstance(release, dict):
            continue
        tag = release.get("tag_name")
        parsed = parse_version(tag)
        if not isinstance(tag, str) or parsed is None:
            continue
        legacy_asset = role_asset = None
        for asset in _assets(release):
            asset_role = role_of_asset_name(asset.get("name"))
            if asset_role is None:
                if legacy_asset is None:
                    legacy_asset = asset
            else:
                has_roles = True
                if asset_role == role and role_asset is None:
                    role_asset = asset
        key = _version_key(parsed)
        candidates.append((key, tag, release, legacy_asset))
        if role_asset is not None:
            by_role.append((key, tag, release, role_asset))
    if not candidates:
        return {"update": False, "source": "releases"}
    # 只有整页都没有角色标记才能按历史单包处理，避免提示用户装对端的版本。
    if has_roles and not by_role:
        return {"update": False, "current": current, "source": "releases"}
    _, tag, release, chosen_asset = max(by_role or candidates, key=lambda item: item[0])
    version = tag.lstrip("vV")
    if not is_newer(tag, current):
        return {"update": False, "current": current, "source": "releases", "version": version}
    return {
        "update": True,
        "source": "releases",
        "current": current,
        "version": version,
        "tag": tag,
        "url": _http_url(release.get("html_url")) or RELEASES_URL,
        "download_url": _http_url(chosen_asset.get("browser_download_url"))
        if chosen_asset
        else None,
    }


def check_release(
    role: str,
    current: str = APP_VERSION,
    now: float | None = None,
    opener: ReleaseOpener | None = None,
    cache_path: str | os.PathLike[str] | None = None,
    *,
    force: bool = False,
) -> ReleaseInfo:
    """执行一次检查，断网时继续从过期缓存给出该角色的判定。"""
    try:
        if cache_path is None:
            base = data_dir()
            if not base:
                return {"update": False, "source": "none"}
            cache_path = Path(base) / CACHE_NAME
        releases = _release_list(
            urllib.request.urlopen if opener is None else opener,
            Path(cache_path),
            time.time() if now is None else now,
            force=force,
        )
        if releases:
            return _select_release(role, releases, current)
    except Exception as exc:
        get_logger().info("更新检查异常（不影响使用）：%s", exc)
    return {"update": False, "source": "none"}


def check_update(
    cfg: object = None,
    now: float | None = None,
    opener: ReleaseOpener | None = None,
    cache_path: str | os.PathLike[str] | None = None,
    role: str = "host",
) -> str | None:
    """按配置开关返回可显示的新版提示，未开启或无新版时返回 None。"""
    if not enabled(cfg):
        return None
    info = check_release(role, current=APP_VERSION, now=now, opener=opener, cache_path=cache_path)
    if info["update"]:
        return "有新版 %s 可下载（GitHub Releases） - %s" % (info["tag"], info["url"])
    return None


def start_background_check(
    cfg: object, post_msg: Callable[[str], None], role: str = "host"
) -> threading.Thread | None:
    """仅在开启时启动守护线程，回调由调用方转交界面主线程。"""
    if not enabled(cfg):
        return None

    def work() -> None:
        try:
            msg = check_update(cfg, role=role)
        except Exception as exc:
            get_logger().info("更新检查线程异常（不影响使用）：%s", exc)
            return
        if msg:
            try:
                post_msg(msg)
            except Exception:
                pass

    thread = threading.Thread(target=work, name="update-check", daemon=True)
    thread.start()
    return thread
