# -*- coding: utf-8 -*-
"""观看端无头业务控制器：频道管理、布局预设、防重叠定位与去抖配置持久化。"""

from __future__ import annotations

import queue
import threading
from collections.abc import Callable
from typing import Any

from cooppeek.core.config import (
    DebouncedConfigSaver,
    cfg_section,
    safe_float,
    safe_int,
    save_config,
)
from cooppeek.core.logging import get_logger
from cooppeek.core.update import enabled as update_check_is_enabled
from cooppeek.core.win32 import canonical_addr
from cooppeek.viewer.channel import Channel, ChannelSnapshot
from cooppeek.viewer.hotkeys import (
    DEFAULT_HOTKEY_BINDINGS,
    HOTKEY_SPECS,
    parse_hotkey_string,
    resolve_hotkey_specs,
)

WIDTH_MIN = 160
WIDTH_MAX = 960
ALPHA_MIN = 0.30
ALPHA_MAX = 1.00

#: 悬浮窗布局预设：key -> (显示名, 目标宽度px, 不透明度)
LAYOUT_PRESETS: dict[str, tuple[str, int, float]] = {
    "wide": ("大宽屏", 720, 0.92),
    "standard": ("标准", 480, 0.90),
    "minimap": ("小地图", 300, 0.85),
}


def fit_display_width(screen_w: int | None, width: int, margin: int = 24) -> int:
    """将目标悬浮窗宽度夹紧到 [WIDTH_MIN, min(WIDTH_MAX, screen_w - margin)]。"""
    upper = WIDTH_MAX
    if screen_w is not None and screen_w > 0:
        upper = min(WIDTH_MAX, max(WIDTH_MIN, int(screen_w) - margin))
    return max(WIDTH_MIN, min(upper, int(width)))


def compute_panel_geometry(
    screen_rect: tuple[int, int, int, int],
    overlay_rect: tuple[int, int, int, int] | None,
    panel_size: tuple[int, int],
    *,
    margin: int = 12,
    gap: int = 12,
    min_panel_w: int = 320,
    min_panel_h: int = 200,
) -> tuple[int, int, int, int]:
    """计算不与悬浮窗重叠的控制台面板几何 (x, y, w, h)。

    策略：
    1. 优先放在悬浮窗左侧（留 gap）；
    2. 左侧放不下完整宽度时，若剩余宽度 >= min_panel_w 则收窄面板宽度；
    3. 仍放不下则纵向避让到悬浮窗下方（或上方），确保绝不盖住悬浮窗导致无法拖动；
    4. 始终将 y 钳制在屏幕可见范围内。
    """
    sx, sy, sw, sh = screen_rect
    pw, ph = max(min_panel_w, int(panel_size[0])), max(min_panel_h, int(panel_size[1]))
    pw = min(pw, max(min_panel_w, sw - 2 * margin))
    ph = min(ph, max(min_panel_h, sh - 2 * margin))

    if overlay_rect is None:
        x = sx + max(margin, (sw - pw) // 2)
        y = sy + max(margin, (sh - ph) // 2)
        return x, y, pw, ph

    ox, oy, ow, oh = overlay_rect
    avail_left = (ox - gap) - (sx + margin)
    if avail_left >= pw:
        x = ox - gap - pw
        y = max(sy + margin, min(oy, sy + sh - ph - margin))
        return x, y, pw, ph

    if avail_left >= min_panel_w:
        w = avail_left
        x = sx + margin
        y = max(sy + margin, min(oy, sy + sh - ph - margin))
        return x, y, w, ph

    # 窄屏纵向躲避到悬浮窗下方（或上方）
    below_y = oy + oh + gap
    if below_y + ph <= sy + sh - margin:
        x = sx + max(margin, (sw - pw) // 2)
        return x, below_y, pw, ph

    above_y = oy - gap - ph
    if above_y >= sy + margin:
        x = sx + max(margin, (sw - pw) // 2)
        return x, above_y, pw, ph

    # 极端小屏：放下方并压缩高度贴底
    x = sx + margin
    avail_h = max(min_panel_h, (sy + sh - margin) - below_y)
    return x, min(below_y, sy + sh - avail_h - margin), pw, min(ph, avail_h)


class ViewerController:
    """观看端业务控制器（实现 ViewerPort），不直接依赖 Qt 控件。"""

    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        addr_override: str | None = None,
        auto_start_channels: bool = True,
        config_path: str | None = None,
    ) -> None:
        self.cfg = cfg
        self._config_path = config_path
        viewer_cfg = cfg_section(cfg, "viewer")
        if cfg.get("viewer") is not viewer_cfg:
            cfg["viewer"] = viewer_cfg

        self.display_width = safe_int(
            viewer_cfg.get("display_width", 480),
            480,
            WIDTH_MIN,
            WIDTH_MAX,
        )
        self.alpha = safe_float(viewer_cfg.get("alpha", 0.9), 0.9, ALPHA_MIN, ALPHA_MAX)
        self.click_through = bool(viewer_cfg.get("click_through", True))
        self.panel_topmost = bool(viewer_cfg.get("panel_topmost", True))
        self.overlay_pos: tuple[int, int] | None = self._parse_overlay_pos(
            viewer_cfg.get("overlay_pos")
        )
        self.overlay_visible = bool(viewer_cfg.get("overlay_visible", True))
        self.audio_muted = bool(viewer_cfg.get("audio_muted", False))
        self.audio_volume = safe_float(viewer_cfg.get("audio_volume", 1.0), 1.0, 0.0, 1.0)
        self.stage_geometry: tuple[int, int, int, int] | None = self._parse_stage_geometry(
            viewer_cfg.get("stage_geometry")
        )
        hotkeys_cfg = cfg_section(viewer_cfg, "hotkeys")
        if viewer_cfg.get("hotkeys") is not hotkeys_cfg:
            viewer_cfg["hotkeys"] = hotkeys_cfg
        self.hotkey_bindings: dict[str, str] = self._normalize_hotkey_bindings(
            hotkeys_cfg.get("bindings")
        )
        hotkeys_cfg["bindings"] = dict(self.hotkey_bindings)
        share_cfg = cfg_section(viewer_cfg, "share")
        if viewer_cfg.get("share") is not share_cfg:
            viewer_cfg["share"] = share_cfg
        self.share_settings: dict[str, Any] = self._normalize_share_settings(share_cfg)
        viewer_cfg["share"] = dict(self.share_settings)

        self.running = True
        self.mainloop_ready = threading.Event()
        self.cred_requests: queue.Queue[tuple[Channel, threading.Event, dict[str, Any]]] = (
            queue.Queue()
        )
        self.cert_confirm_requests: queue.Queue[
            tuple[Channel, str, threading.Event, dict[str, Any]]
        ] = queue.Queue()
        self.has_cert_confirm_ui = False
        self.ui_queue: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._channels_lock = threading.RLock()
        self._saver = DebouncedConfigSaver(delay=0.5, path=config_path)

        # 事件驱动回调钩子（由 Qt 壳层注册，收到帧/状态/房间更新即时唤醒主线程）
        self.on_ui_wake: Callable[[], None] | None = None
        self.on_frame_hook: Callable[[Channel], None] | None = None
        self.on_status_hook: Callable[[Channel], None] | None = None
        self.on_room_hook: Callable[[Channel], None] | None = None
        self.on_panel_status_hook: Callable[[str, bool], None] | None = None
        self.on_share_invite_hook: Callable[[Channel, str], None] | None = None

        self.channels: list[Channel] = []
        self.active_idx = 0

        items = self._normalize_channel_items(viewer_cfg)
        for i, item in enumerate(items):
            ch = Channel(
                str(item.get("name") or ("频道%d" % (i + 1))),
                str(item.get("addr") or ""),
                auth=item.get("auth") if isinstance(item.get("auth"), dict) else None,
                cert_fp=str(item.get("cert_fp") or ""),
                owner=self,
                auto_start=auto_start_channels,
                active=(not addr_override and i == 0),
            )
            self.channels.append(ch)
        if addr_override:
            self.channels.insert(
                0,
                Channel(
                    "命令行地址",
                    addr_override.strip(),
                    owner=self,
                    ephemeral=True,
                    auto_start=auto_start_channels,
                    active=True,
                ),
            )
        self._sync_active_channels()

    @staticmethod
    def _parse_overlay_pos(raw: object) -> tuple[int, int] | None:
        if (
            isinstance(raw, (list, tuple))
            and len(raw) == 2
            and isinstance(raw[0], int)
            and not isinstance(raw[0], bool)
            and isinstance(raw[1], int)
            and not isinstance(raw[1], bool)
        ):
            return int(raw[0]), int(raw[1])
        return None

    @staticmethod
    def _parse_stage_geometry(raw: object) -> tuple[int, int, int, int] | None:
        if (
            isinstance(raw, (list, tuple))
            and len(raw) == 4
            and all(isinstance(v, int) and not isinstance(v, bool) for v in raw)
        ):
            x, y, w, h = int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3])
            if w > 0 and h > 0:
                return x, y, w, h
        return None

    @staticmethod
    def _normalize_hotkey_bindings(raw: object) -> dict[str, str]:
        if not isinstance(raw, dict):
            return {}
        valid_actions = set(DEFAULT_HOTKEY_BINDINGS)
        cleaned: dict[str, str] = {}
        used_combos: set[tuple[int, int]] = set()
        for action, key_str in raw.items():
            if action not in valid_actions or not isinstance(key_str, str):
                continue
            if not key_str.strip():
                # 保留用户显式清除的热键绑定，避免重载配置后恢复默认
                cleaned[action] = ""
                continue
            try:
                mods, vk, canonical = parse_hotkey_string(key_str)
            except ValueError:
                continue
            if (mods, vk) in used_combos:
                continue
            used_combos.add((mods, vk))
            if canonical != DEFAULT_HOTKEY_BINDINGS[action]:
                cleaned[action] = canonical
        return cleaned

    @staticmethod
    def _normalize_channel_items(viewer_cfg: dict[str, Any]) -> list[dict[str, Any]]:
        raw = viewer_cfg.get("channels")
        items: list[dict[str, Any]] = []
        if isinstance(raw, list):
            for entry in raw:
                if (
                    isinstance(entry, dict)
                    and isinstance(entry.get("addr"), str)
                    and entry["addr"].strip()
                ):
                    items.append(entry)
        if not items and viewer_cfg.get("wizard_done") is not True:
            default_addr = str(viewer_cfg.get("server_addr", "") or "").strip()
            if default_addr:
                items.append({"name": "默认频道", "addr": default_addr})
        return items

    # ---------- ViewerPort 实现 ----------

    def post_ui(self, fn: Callable[[], None]) -> None:
        if not self.running:
            return
        self.ui_queue.put(fn)
        hook = self.on_ui_wake
        if hook is not None:
            try:
                hook()
            except Exception:
                pass

    def drain_ui_queue(self, limit: int = 64) -> int:
        executed = 0
        for _ in range(limit):
            try:
                fn = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            executed += 1
            try:
                fn()
            except Exception:
                get_logger().warning("UI 回调执行异常", exc_info=True)
        return executed

    def enqueue_cred_request(
        self,
        channel: Channel,
        done: threading.Event,
        box: dict[str, Any],
    ) -> None:
        try:
            while self.cred_requests.qsize() >= 4:
                _old_ch, old_done, old_box = self.cred_requests.get_nowait()
                old_box["result"] = {"error": RuntimeError("登录请求被新请求替换")}
                old_done.set()
        except queue.Empty:
            pass
        self.cred_requests.put((channel, done, box))
        hook = self.on_ui_wake
        if hook is not None:
            try:
                hook()
            except Exception:
                pass

    def enqueue_cert_confirm(
        self,
        channel: Channel,
        peer_fp: str,
        done: threading.Event,
        box: dict[str, Any],
    ) -> None:
        """将首次连接的主机证书指纹确认请求投递给 UI 主线程。"""
        try:
            while self.cert_confirm_requests.qsize() >= 4:
                _old_ch, _old_fp, old_done, old_box = self.cert_confirm_requests.get_nowait()
                old_box["trusted"] = False
                old_done.set()
        except queue.Empty:
            pass
        self.cert_confirm_requests.put((channel, peer_fp, done, box))
        hook = self.on_ui_wake
        if hook is not None:
            try:
                hook()
            except Exception:
                pass

    def notify_frame(self, channel: Channel) -> None:
        hook = self.on_frame_hook
        if hook is not None and self.running:
            try:
                hook(channel)
            except Exception:
                pass

    def notify_status(self, channel: Channel) -> None:
        hook = self.on_status_hook
        if hook is not None and self.running:
            try:
                hook(channel)
            except Exception:
                pass

    def notify_room_changed(self, channel: Channel) -> None:
        hook = self.on_room_hook
        if hook is not None and self.running:
            try:
                hook(channel)
            except Exception:
                pass

    def show_panel_status(self, msg: str, error: bool = False) -> None:
        hook = self.on_panel_status_hook
        if hook is not None:
            hook(msg, error)

    def ask_share_invite(self, channel: Channel, requester: str) -> None:
        hook = self.on_share_invite_hook
        if hook is not None:
            hook(channel, requester)

    def save_channels(self) -> None:
        with self._channels_lock:
            self.cfg["viewer"]["channels"] = [
                {
                    "name": ch.name,
                    "addr": ch.addr,
                    **({"auth": ch.auth} if ch.auth else {}),
                    **({"cert_fp": ch.cert_fp} if ch.cert_fp else {}),
                }
                for ch in self.channels
                if not ch.ephemeral
            ]
            # 频道列表落盘后清空旧版单地址回退，避免清空频道后重新复活历史地址。
            self.cfg["viewer"]["server_addr"] = ""
        save_config(self.cfg, "viewer", self._config_path)

    # ---------- 频道与外观业务 ----------

    def _sync_active_channels(self) -> None:
        """在锁外同步各频道激活态，仅让当前 active_channel 解码。"""
        with self._channels_lock:
            chans = list(self.channels)
            active = (
                self.channels[self.active_idx]
                if self.channels and 0 <= self.active_idx < len(self.channels)
                else None
            )
        # 先停用非激活频道再激活目标频道，避免切换瞬间双路并发解码。
        for ch in chans:
            if ch is not active:
                ch.set_active(False)
        if active is not None:
            active.set_active(True)

    @property
    def active_channel(self) -> Channel | None:
        with self._channels_lock:
            if not self.channels:
                return None
            idx = max(0, min(self.active_idx, len(self.channels) - 1))
            return self.channels[idx]

    def switch_channel(self, index: int) -> Channel | None:
        with self._channels_lock:
            if not self.channels:
                return None
            self.active_idx = max(0, min(int(index), len(self.channels) - 1))
            ch = self.channels[self.active_idx]
        self._sync_active_channels()
        get_logger().info("切换到频道[%s] %s", ch.name, ch.addr)
        return ch

    def step_channel(self, delta: int) -> Channel | None:
        with self._channels_lock:
            if not self.channels:
                return None
            new_idx = (self.active_idx + delta) % len(self.channels)
        return self.switch_channel(new_idx)

    def step_source(self, delta: int) -> str | None:
        ch = self.active_channel
        if ch is None:
            return None
        sources = ["local", *[m.id for m in ch.sharer_members if m.id != "local" and not m.is_self]]
        if len(sources) <= 1:
            return ch.watch_source
        cur = ch.watch_source if ch.watch_source in sources else "local"
        idx = (sources.index(cur) + delta) % len(sources)
        target = sources[idx]
        ch.switch_source(target)
        return target

    def add_channel(
        self,
        name: str,
        addr: str,
        *,
        cert_fp: str = "",
        auto_start: bool = True,
        persist: bool = True,
    ) -> int:
        cleaned_addr = (addr or "").strip()
        if not cleaned_addr:
            raise ValueError("频道地址不能为空")
        new_canon = canonical_addr(cleaned_addr)
        with self._channels_lock:
            for ch in self.channels:
                try:
                    if canonical_addr(ch.addr) == new_canon:
                        raise ValueError("频道地址已存在: %s" % cleaned_addr)
                except ValueError as exc:
                    if "已存在" in str(exc):
                        raise
                    continue
            label = (name or "").strip() or ("频道%d" % (len(self.channels) + 1))
            ch = Channel(
                label,
                cleaned_addr,
                cert_fp=cert_fp,
                owner=self,
                auto_start=auto_start,
                active=True,
            )
            self.channels.append(ch)
            idx = len(self.channels) - 1
            self.active_idx = idx
            self.cfg["viewer"]["wizard_done"] = True
        self._sync_active_channels()
        if persist:
            self.save_channels()
        get_logger().info("新增频道[%s] %s", label, cleaned_addr)
        return idx

    def detach_channel(self, index: int) -> Channel | None:
        """立即从频道列表摘除目标频道并请求停机，不做阻塞 join 或写盘。"""
        with self._channels_lock:
            if not self.channels:
                return None
            idx = max(0, min(int(index), len(self.channels) - 1))
            removed = self.channels.pop(idx)
            if not self.channels:
                self.active_idx = 0
            elif self.active_idx >= len(self.channels):
                self.active_idx = len(self.channels) - 1
            elif self.active_idx > idx:
                self.active_idx -= 1
        # 仅做非阻塞停用与停机信号，避免卡住 UI 主线程。
        removed.set_active(False)
        removed.request_stop()
        return removed

    def finalize_removed_channel(self, removed: Channel) -> None:
        """完成被摘除频道的激活态同步、线程回收与配置落盘（可在工作线程执行）。"""
        self._sync_active_channels()
        removed.stop()
        self.save_channels()
        get_logger().info("删除频道[%s] %s", removed.name, removed.addr)

    def remove_channel(self, index: int) -> Channel | None:
        removed = self.detach_channel(index)
        if removed is None:
            return None
        # 激活态同步、stop() 与写盘在锁外执行，避免阻塞接收线程写凭据。
        self.finalize_removed_channel(removed)
        return removed

    def get_snapshots(self) -> list[ChannelSnapshot]:
        with self._channels_lock:
            chans = list(self.channels)
        return [ch.snapshot() for ch in chans]

    def set_display_width(self, width: int, *, screen_w: int | None = None) -> int:
        val = fit_display_width(screen_w, width)
        self.display_width = val
        self.cfg["viewer"]["display_width"] = val
        self._saver.schedule(self.cfg, "viewer")
        return val

    def set_alpha(self, alpha: float) -> float:
        val = round(max(ALPHA_MIN, min(ALPHA_MAX, float(alpha))), 3)
        self.alpha = val
        self.cfg["viewer"]["alpha"] = val
        self._saver.schedule(self.cfg, "viewer")
        return val

    def apply_layout_preset(
        self, key: str, *, screen_w: int | None = None
    ) -> tuple[int, float] | None:
        preset = LAYOUT_PRESETS.get(key)
        if preset is None:
            return None
        _label, width, alpha = preset
        w = self.set_display_width(width, screen_w=screen_w)
        a = self.set_alpha(alpha)
        return w, a

    def set_click_through(self, enabled: bool) -> bool:
        val = bool(enabled)
        self.click_through = val
        self.cfg["viewer"]["click_through"] = val
        self._saver.schedule(self.cfg, "viewer")
        return val

    def set_panel_topmost(self, enabled: bool) -> bool:
        val = bool(enabled)
        self.panel_topmost = val
        self.cfg["viewer"]["panel_topmost"] = val
        self._saver.schedule(self.cfg, "viewer")
        return val

    def set_overlay_pos(self, pos: tuple[int, int] | None) -> tuple[int, int] | None:
        if pos is None:
            self.overlay_pos = None
            self.cfg["viewer"]["overlay_pos"] = None
        else:
            x, y = int(pos[0]), int(pos[1])
            self.overlay_pos = (x, y)
            self.cfg["viewer"]["overlay_pos"] = [x, y]
        self._saver.schedule(self.cfg, "viewer")
        return self.overlay_pos

    def set_overlay_visible(self, visible: bool) -> bool:
        val = bool(visible)
        self.overlay_visible = val
        self.cfg["viewer"]["overlay_visible"] = val
        self._saver.schedule(self.cfg, "viewer")
        return val

    def set_audio_muted(self, muted: bool) -> bool:
        val = bool(muted)
        self.audio_muted = val
        self.cfg["viewer"]["audio_muted"] = val
        with self._channels_lock:
            chans = list(self.channels)
        for ch in chans:
            ch.set_audio_muted(val)
        self._saver.schedule(self.cfg, "viewer")
        return val

    def set_audio_volume(self, volume: float) -> float:
        val = round(max(0.0, min(1.0, float(volume))), 3)
        self.audio_volume = val
        self.cfg["viewer"]["audio_volume"] = val
        with self._channels_lock:
            chans = list(self.channels)
        for ch in chans:
            ch.set_audio_volume(val)
        self._saver.schedule(self.cfg, "viewer")
        return val

    def set_stage_geometry(
        self, geom: tuple[int, int, int, int] | None
    ) -> tuple[int, int, int, int] | None:
        """持久化独立舞台窗口最近一次非全屏几何 (x, y, w, h)。"""
        if geom is None:
            self.stage_geometry = None
            self.cfg["viewer"]["stage_geometry"] = None
        else:
            x, y, w, h = int(geom[0]), int(geom[1]), int(geom[2]), int(geom[3])
            if w <= 0 or h <= 0:
                return self.stage_geometry
            self.stage_geometry = (x, y, w, h)
            self.cfg["viewer"]["stage_geometry"] = [x, y, w, h]
        self._saver.schedule(self.cfg, "viewer")
        return self.stage_geometry

    def effective_hotkey_bindings(self) -> dict[str, str]:
        effective = {action: "" for action in DEFAULT_HOTKEY_BINDINGS}
        for _hk_id, _mods, _vk, label, action in resolve_hotkey_specs(self.hotkey_bindings):
            effective[action] = label
        return effective

    def set_hotkey_binding(self, action: str, key_str: str) -> str:
        """校验并更新单个全局热键绑定；传空字符串表示显式清除，无效或重复时抛出 ValueError 并保留旧绑定。"""
        if action not in DEFAULT_HOTKEY_BINDINGS:
            raise ValueError("未知热键动作：%s" % action)
        raw = (key_str or "").strip()
        if not raw:
            self.hotkey_bindings[action] = ""
            canonical = ""
        else:
            mods, vk, canonical = parse_hotkey_string(raw)

            current_specs = resolve_hotkey_specs(self.hotkey_bindings)
            for _hk_id, other_mods, other_vk, other_label, other_action in current_specs:
                if other_action != action and (other_mods, other_vk) == (mods, vk):
                    raise ValueError("快捷键 %s 已被其他动作占用" % other_label)

            if canonical == DEFAULT_HOTKEY_BINDINGS[action]:
                self.hotkey_bindings.pop(action, None)
            else:
                self.hotkey_bindings[action] = canonical

        hotkeys_cfg = cfg_section(self.cfg["viewer"], "hotkeys")
        if self.cfg["viewer"].get("hotkeys") is not hotkeys_cfg:
            self.cfg["viewer"]["hotkeys"] = hotkeys_cfg
        hotkeys_cfg["bindings"] = dict(self.hotkey_bindings)
        self._saver.schedule(self.cfg, "viewer")
        return canonical

    def reset_hotkey_bindings(self) -> dict[str, str]:
        """重置全部自定义热键为默认组合并计划落盘。"""
        self.hotkey_bindings.clear()
        hotkeys_cfg = cfg_section(self.cfg["viewer"], "hotkeys")
        if self.cfg["viewer"].get("hotkeys") is not hotkeys_cfg:
            self.cfg["viewer"]["hotkeys"] = hotkeys_cfg
        hotkeys_cfg["bindings"] = {}
        self._saver.schedule(self.cfg, "viewer")
        return {action: label for _hk_id, _mods, _vk, label, action in HOTKEY_SPECS}

    @staticmethod
    def _normalize_share_settings(raw: object) -> dict[str, Any]:
        src = raw if isinstance(raw, dict) else {}
        source_type = str(src.get("source_type", "monitor") or "monitor").strip().lower()
        if source_type not in ("monitor", "window"):
            source_type = "monitor"
        backend = "dxgi" if str(src.get("backend", "mss") or "mss") == "dxgi" else "mss"
        return {
            "source_type": source_type,
            "monitor": safe_int(src.get("monitor", 1), 1, 0, warn=False),
            "window_hwnd": safe_int(src.get("window_hwnd", 0), 0, 0, warn=False),
            "window_title": str(src.get("window_title", "") or ""),
            "process_name": str(src.get("process_name", "") or "").strip(),
            "backend": backend,
            "fps": safe_int(src.get("fps", 30), 30, 1, 240, warn=False),
            "target_width": safe_int(src.get("target_width", 1280) or 0, 1280, 0, warn=False),
            "bitrate_kbps": safe_int(src.get("bitrate_kbps", 2500), 2500, 64, warn=False),
            "audio_enabled": bool(src.get("audio_enabled", False)),
        }

    def set_share_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        """更新并持久化观看端独立共享配置（仅写 viewer 节，不覆盖 host 默认采集设置）。"""
        merged = dict(self.share_settings)
        merged.update(settings)
        norm = self._normalize_share_settings(merged)
        self.share_settings = norm
        self.cfg["viewer"]["share"] = dict(norm)
        self._saver.schedule(self.cfg, "viewer")
        return dict(norm)

    @property
    def update_check_enabled(self) -> bool:
        return update_check_is_enabled(self.cfg)

    def set_update_check_enabled(self, enabled: bool) -> bool:
        """切换启动自动检查更新开关并仅落盘 update_check 节。"""
        val = bool(enabled)
        sec = cfg_section(self.cfg, "update_check")
        if self.cfg.get("update_check") is not sec:
            self.cfg["update_check"] = sec
        sec["enabled"] = val
        self._saver.schedule(self.cfg, "update_check")
        return val

    def build_diag_summary(self) -> str:
        lines = ["频道状态:"]
        for i, snap in enumerate(self.get_snapshots()):
            mark = "*" if i == self.active_idx else " "
            lines.append(
                " %s[%d] %s (%s) 状态=%s %.0ffps 延迟=%.0fms(P50=%.0f/P95=%.0f) 编码=%s 源=%s"
                % (
                    mark,
                    i,
                    snap.name,
                    snap.addr,
                    snap.status,
                    snap.fps,
                    snap.latency_ms,
                    snap.latency_p50,
                    snap.latency_p95,
                    snap.codec_name,
                    snap.watch_source,
                )
            )
        return "\n".join(lines)

    def shutdown(self) -> None:
        """两阶段并发停机 + 去抖落盘兜底。"""
        self.running = False
        self._saver.flush()
        with self._channels_lock:
            chans = list(self.channels)
        for ch in chans:
            ch.request_stop()
        for ch in chans:
            ch.stop()
