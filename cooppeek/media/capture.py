# -*- coding: utf-8 -*-
"""屏幕采集、显示器几何漂移检测与静止判定（host 与成员上传共用）。"""

from __future__ import annotations

import os
import sys
import time
from typing import Any

import cv2
import mss
import numpy as np
from numpy.typing import NDArray

from cooppeek.core.logging import get_logger
from cooppeek.core.paths import exe_dir

FrameBGR = NDArray[np.uint8]
MonitorRect = dict[str, int]

#: 几何漂移探测节流间隔（秒）：避免每帧调 Win32，同时 1 秒内检出分辨率/拔屏变化。
GEOMETRY_PROBE_INTERVAL_S = 1.0
#: 静止检测抽稀步长（2K 下约 183×103 采样点，耗时 <1ms）。
STILL_STEP = 14

_PICK_WARNED: set[str] = set()
_PICK_WARNED_MAX = 32
_VENDOR_ON_PATH = False
_PROBE_CACHE: tuple[float, list[MonitorRect]] | None = None


def _warn_pick_once(key: str, msg: str, *args: Any) -> None:
    """同一原因跨实例只打一条 WARNING，防止采集重建或静止空帧刷满滚动日志。"""
    log = get_logger()
    if key in _PICK_WARNED:
        log.debug(msg, *args)
        return
    if len(_PICK_WARNED) >= _PICK_WARNED_MAX:
        _PICK_WARNED.clear()
    _PICK_WARNED.add(key)
    log.warning(msg, *args)


def ensure_vendor_on_path() -> None:
    """在首次延迟 import dxcam 前将项目 vendor/ 加入 sys.path。"""
    global _VENDOR_ON_PATH
    if _VENDOR_ON_PATH:
        return
    _VENDOR_ON_PATH = True
    candidate = os.path.join(exe_dir(), "vendor")
    try:
        if os.path.isdir(candidate) and candidate not in sys.path:
            sys.path.insert(0, candidate)
            get_logger().info("已将 vendor 目录加入模块搜索路径: %s", candidate)
    except Exception:
        pass


def downsample_frame(bgr: FrameBGR | None, step: int = STILL_STEP) -> FrameBGR | None:
    """将 BGR 帧抽稀为独立小图拷贝，避免静止检测长期持有整帧大数组。"""
    if bgr is None:
        return None
    return np.ascontiguousarray(bgr[::step, ::step]).copy()


def motion_changed(
    ref: FrameBGR | None,
    cur: FrameBGR | None,
    point_thr: int = 10,
    ratio_thr: float = 0.005,
) -> tuple[bool, FrameBGR | None]:
    """按逐通道元素绝对差比例判定有效画面变化，返回 (changed, 最新参考小图)。"""
    if ref is None or cur is None or ref.shape != cur.shape:
        return True, cur
    diff = cv2.absdiff(cur, ref)
    changed_elements = int(np.count_nonzero(diff > point_thr))
    total = max(1, int(diff.size))
    if changed_elements / total > ratio_thr:
        return True, cur
    return False, ref


def still_gate_update(
    in_still: bool,
    quiet_since: float | None,
    changed: bool,
    now: float,
    quiet_s: float,
) -> tuple[bool, float | None]:
    """静止闸门状态机：连续 quiet_s 秒无变化才进入静止，任一变化立即复位。"""
    if changed:
        return False, None
    if quiet_since is None:
        quiet_since = now
    elif not in_still and (now - quiet_since) >= quiet_s:
        in_still = True
    return in_still, quiet_since


def calc_output_size(
    src_w: int,
    src_h: int,
    scale: float,
    target_width: int = 0,
) -> tuple[int, int]:
    """计算编码输出偶数宽高（>=2），先按 scale 缩放再受 target_width 上限压制。"""
    w = max(2, int(round(src_w * scale)))
    h = max(2, int(round(src_h * scale)))
    if target_width > 0 and w > target_width:
        w = max(2, int(target_width))
        h = max(2, int(round(src_h * w / max(1, src_w))))
    w -= w % 2
    h -= h % 2
    return max(2, w), max(2, h)


def encode_bgr(
    bgr: FrameBGR,
    scale: float,
    quality: int,
    target_width: int = 0,
) -> tuple[bytes, float]:
    """将 BGR 帧缩放并编码为 JPEG 字节，返回 (jpeg_bytes, encode_ms)。"""
    start = time.perf_counter()
    width, height = calc_output_size(bgr.shape[1], bgr.shape[0], scale, target_width)
    if (width, height) != (bgr.shape[1], bgr.shape[0]):
        bgr = cv2.resize(bgr, (width, height), interpolation=cv2.INTER_AREA)  # type: ignore[assignment]
    ok, buf = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    if not ok:
        raise RuntimeError("JPEG 编码失败")
    encode_ms = (time.perf_counter() - start) * 1000.0
    return buf.tobytes(), encode_ms


def _probe_geometry_uncached() -> list[MonitorRect] | None:
    """调用 Win32 枚举显示器，输出与 mss.monitors 等价的 [虚拟桌面, 屏1, ...] 列表。"""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetSystemMetrics.restype = ctypes.c_int
        gsm = user32.GetSystemMetrics
        virtual: MonitorRect = {
            "left": int(gsm(76)),
            "top": int(gsm(77)),
            "width": int(gsm(78)),
            "height": int(gsm(79)),
        }
        found: list[MonitorRect] = []
        proc_type = ctypes.WINFUNCTYPE(
            ctypes.c_bool,
            wt.HMONITOR,
            wt.HDC,
            ctypes.POINTER(wt.RECT),
            ctypes.c_void_p,
        )

        @proc_type
        def _cb(_hmon: Any, _hdc: Any, rect: Any, _data: Any) -> bool:
            r = rect.contents
            found.append(
                {
                    "left": int(r.left),
                    "top": int(r.top),
                    "width": int(r.right) - int(r.left),
                    "height": int(r.bottom) - int(r.top),
                }
            )
            return True

        if not user32.EnumDisplayMonitors(0, None, _cb, 0) or not found:
            return None
        return [virtual, *found]
    except Exception as exc:
        get_logger().debug("几何探针不可用（%s），沿用 mss 几何", exc)
        return None


def probe_geometry(
    force: bool = False,
    interval_s: float = GEOMETRY_PROBE_INTERVAL_S,
) -> list[MonitorRect] | None:
    """按节流间隔枚举当前显示器几何；探测失败不缓存，便于下次立即重试。"""
    global _PROBE_CACHE
    now = time.monotonic()
    if not force and _PROBE_CACHE is not None and (now - _PROBE_CACHE[0]) < interval_s:
        return _PROBE_CACHE[1]
    mons = _probe_geometry_uncached()
    if mons is None:
        return None
    _PROBE_CACHE = (now, mons)
    return mons


def reset_geometry_probe() -> None:
    """清空几何探针缓存（测试与显式刷新用）。"""
    global _PROBE_CACHE
    _PROBE_CACHE = None


def geometry_changed(
    cached: list[MonitorRect] | None,
    current: list[MonitorRect] | None,
) -> bool:
    """比对两份显示器几何列表是否发生变化（仅比较 left/top/width/height）。"""
    if not cached or not current:
        return False
    if len(cached) != len(current):
        return True
    keys = ("left", "top", "width", "height")
    for a, b in zip(cached, current, strict=True):
        try:
            if any(int(a[k]) != int(b[k]) for k in keys):
                return True
        except Exception:
            return False
    return False


def list_monitor_rects() -> list[MonitorRect]:
    """返回当前可用显示器矩形列表（索引 0 = 全部虚拟桌面，1..N = 单屏）。"""
    probed = probe_geometry(force=True)
    if probed:
        return [dict(m) for m in probed]
    try:
        with mss.mss() as sct:
            return [
                {
                    "left": int(m["left"]),
                    "top": int(m["top"]),
                    "width": int(m["width"]),
                    "height": int(m["height"]),
                }
                for m in sct.monitors
            ]
    except Exception:
        return []


def _geometry_summary(monitors: list[MonitorRect]) -> str:
    try:
        parts = [
            "全部屏幕 %dx%d@(%d,%d)" % (m["width"], m["height"], m["left"], m["top"])
            for m in monitors[:1]
        ]
        parts += [
            "#%d %dx%d@(%d,%d)" % (i, m["width"], m["height"], m["left"], m["top"])
            for i, m in enumerate(monitors[1:], 1)
        ]
        return "，".join(parts)
    except Exception:
        return "几何不可用"


class CaptureManager:
    """DXGI(dxcam) 优先、mss(GDI) 自动回退的屏幕采集管理器。"""

    def __init__(
        self,
        backend: str,
        monitor: int,
        region: MonitorRect | None,
    ) -> None:
        self.backend = backend
        self.monitor = int(monitor)
        self.region = region
        self._mss: Any = None
        self._camera: Any = None
        self._effective = backend
        self._errors = 0
        self._geometry: list[MonitorRect] | None = None
        self._open()

    def _open(self) -> None:
        log = get_logger()
        # 必须早于 _pick_output_idx 内任何 dxcam 导入，否则源码模式首启会找不到 vendor。
        ensure_vendor_on_path()
        self._mss = None
        try:
            self._mss = mss.MSS()
        except Exception as exc:
            log.error("mss 采集初始化失败: %s", exc)
            self._mss = None
        if self.backend == "dxgi":
            picked = self._pick_output_idx()
            if picked is None:
                self._effective = "mss"
                log.warning(
                    "dxgi 无法映射显示器 #%d（全部屏幕或几何不匹配），改用 mss 采集", self.monitor
                )
                return
            device_idx, output_idx = picked
            try:
                import dxcam

                extra: dict[str, Any] = {"device_idx": device_idx} if device_idx else {}
                used_bgr = True
                try:
                    self._camera = dxcam.create(output_idx=output_idx, output_color="BGR", **extra)
                except TypeError as exc:
                    if "output_color" not in str(exc):
                        raise
                    log.warning("dxcam 不支持 output_color 参数（%s），回退默认色彩格式", exc)
                    self._camera = dxcam.create(output_idx=output_idx, **extra)
                    used_bgr = False
                self._effective = "dxgi"
                if used_bgr:
                    log.info("采集后端: dxgi（显示器 #%d，BGR）", self.monitor)
                else:
                    log.info("采集后端: dxgi（显示器 #%d，未指定 BGR）", self.monitor)
                return
            except Exception as exc:
                log.warning("dxgi 后端不可用，回退 mss：%s", exc)
                self._camera = None
        self._effective = "mss" if self._mss is not None else self._effective
        if self.backend == "dxgi" and self._mss is not None:
            log.info("已回退到 mss 采集后端")

    def set_params(
        self,
        backend: str,
        monitor: int,
        region: MonitorRect | None,
    ) -> None:
        """采集参数变化时重建后端；未变时保持现有实例。"""
        monitor = int(monitor)
        if backend == self.backend and monitor == self.monitor and region == self.region:
            return
        self.backend, self.monitor, self.region = backend, monitor, region
        self.close()
        self._open()

    @property
    def working(self) -> bool:
        """至少存在一个可用后端时返回 True。"""
        return self._camera is not None or self._mss is not None

    @property
    def effective_backend(self) -> str:
        """当前实际生效的后端名称（dxgi / mss）。"""
        return self._effective

    @property
    def consecutive_errors(self) -> int:
        """连续采集异常次数，成功抓到一帧即清零。"""
        return self._errors

    def _dxgi_region(self) -> tuple[tuple[int, int, int, int] | None, bool]:
        """将虚拟桌面绝对坐标换算为 dxcam 输出内相对坐标；越界或几何不可用时回退 mss。"""
        assert self.region is not None
        mon = self._monitor_rect(self.monitor)
        left = int(self.region["left"])
        top = int(self.region["top"])
        w = int(self.region["width"])
        h = int(self.region["height"])
        if mon is None:
            _warn_pick_once(
                "region-rect-missing-%d" % self.monitor,
                "显示器 #%d 矩形不可用，区域采集改用 mss",
                self.monitor,
            )
            return None, True
        ml, mt, mw, mh = mon
        if left < ml or top < mt or left + w > ml + mw or top + h > mt + mh:
            return None, True
        x0 = left - ml
        y0 = top - mt
        return (x0, y0, x0 + w, y0 + h), False

    def _refresh_geometry(self, force: bool = False) -> bool:
        """探测显示几何漂移并在变更时作废 mss 内部缓存。"""
        current = probe_geometry(force=force)
        if current is None:
            return False
        prev = self._geometry
        if not geometry_changed(prev, current):
            self._geometry = current
            return False
        self._geometry = current
        _warn_pick_once(
            "geometry-drift-%d-%s" % (self.monitor, len(prev) if prev else 0),
            "显示器 #%d 几何已变化（%s），采集区域自动跟进",
            self.monitor,
            _geometry_summary(current),
        )
        if self._mss is not None:
            try:
                self._mss._monitors = None
            except Exception as exc:
                get_logger().debug("作废 mss 显示器缓存失败（%s），改由探针提供几何", exc)
        return True

    def _fit_region_to_desktop(self, region: MonitorRect) -> MonitorRect:
        """将区域夹回当前虚拟桌面，防止 BitBlt 对离屏源静默返回陈旧画面。"""
        probed = probe_geometry()
        if not probed:
            return region
        try:
            virtual = probed[0]
            vl, vt = int(virtual["left"]), int(virtual["top"])
            vr, vb = vl + int(virtual["width"]), vt + int(virtual["height"])
            rl, rt = int(region["left"]), int(region["top"])
            rr, rb = rl + int(region["width"]), rt + int(region["height"])
        except Exception as exc:
            get_logger().debug("采集区域与桌面对齐失败（%s），沿用配置矩形", exc)
            return region
        nl, nt = max(rl, vl), max(rt, vt)
        nr, nb = min(rr, vr), min(rb, vb)
        if (nl, nt, nr, nb) == (rl, rt, rr, rb):
            return region
        if nr > nl and nb > nt:
            _warn_pick_once(
                "region-clamped-%d" % self.monitor,
                "采集区域 (%d,%d %dx%d) 超出桌面 %dx%d，已夹到 %dx%d",
                rl,
                rt,
                rr - rl,
                rb - rt,
                vr - vl,
                vb - vt,
                nr - nl,
                nb - nt,
            )
            return {"left": nl, "top": nt, "width": nr - nl, "height": nb - nt}
        _warn_pick_once(
            "region-offscreen-%d" % self.monitor,
            "采集区域 (%d,%d %dx%d) 完全位于桌面外，已退回整屏采集",
            rl,
            rt,
            rr - rl,
            rb - rt,
        )
        return {
            "left": vl,
            "top": vt,
            "width": int(virtual["width"]),
            "height": int(virtual["height"]),
        }

    def _monitor_rect(
        self,
        idx: int,
        force: bool = False,
        stale_ok: bool = False,
    ) -> tuple[int, int, int, int] | None:
        self._refresh_geometry(force=force)
        mons: list[MonitorRect] | None = probe_geometry()
        if not mons and not stale_ok and self._mss is not None:
            try:
                mons = list(self._mss.monitors)
            except Exception:
                mons = None
        if not mons or idx < 0 or idx >= len(mons):
            return None
        try:
            m = mons[idx]
            return int(m["left"]), int(m["top"]), int(m["width"]), int(m["height"])
        except Exception:
            return None

    def _pick_output_idx(self) -> tuple[int, int] | None:
        """按显示器几何矩形匹配 DXGI (device_idx, output_idx)，避免多屏/混合显卡采错屏。"""
        if self.monitor <= 0:
            return None
        if self._mss is None:
            _warn_pick_once(
                "mss-handle-missing-%d" % self.monitor,
                "显示器 #%d 缺少 mss 几何基准，按序号回退 dxgi",
                self.monitor,
            )
            return (0, self.monitor - 1)
        rect = self._monitor_rect(self.monitor)
        if rect is None:
            _warn_pick_once(
                "rect-missing-%d" % self.monitor,
                "显示器 #%d 矩形不可用，按序号回退 dxgi",
                self.monitor,
            )
            return (0, self.monitor - 1)
        try:
            import dxcam

            factory = getattr(dxcam, "_DXFactory__factory", None) or getattr(
                dxcam, "__factory", None
            )
            outputs = getattr(factory, "outputs", None) if factory else None
            if not outputs:
                _warn_pick_once("no-outputs", "dxcam 未暴露输出列表，按序号回退")
                return (0, self.monitor - 1)
            targets: list[tuple[int, int]] = []
            for didx, outs in enumerate(outputs):
                for oidx, output in enumerate(outs):
                    desc = getattr(output, "desc", None)
                    coords = getattr(desc, "DesktopCoordinates", None)
                    if coords is None:
                        continue
                    out_rect = (
                        int(coords.left),
                        int(coords.top),
                        int(coords.right - coords.left),
                        int(coords.bottom - coords.top),
                    )
                    if out_rect == rect:
                        targets.append((didx, oidx))
            if targets:
                if len(targets) > 1:
                    get_logger().warning(
                        "多个 DXGI 输出与显示器 #%d 几何一致，取第一个", self.monitor
                    )
                return targets[0]
            _warn_pick_once(
                "no-match-%d" % self.monitor,
                "DXGI 输出中无与显示器 #%d 几何一致项，改用 mss 后端",
                self.monitor,
            )
            return None
        except Exception as exc:
            _warn_pick_once("enum-failed", "dxcam 输出枚举失败，按序号回退: %s", exc)
            return (0, self.monitor - 1)

    def grab(self) -> FrameBGR | None:
        """采集一帧 BGR 图像；异常上抛以便 CaptureSource 触发自愈计数。"""
        try:
            frame = self._grab_once()
        except Exception:
            self._errors += 1
            raise
        self._errors = 0
        return frame

    def _grab_once(self) -> FrameBGR | None:
        if self._effective == "dxgi" and self._camera is not None:
            if self.region:
                reg, out_of_range = self._dxgi_region()
                if out_of_range:
                    return self._grab_mss()
                return self._camera.grab(region=reg)
            return self._camera.grab()
        return self._grab_mss()

    def _grab_mss(self) -> FrameBGR | None:
        if self._mss is None:
            return None
        if self.region:
            mon: MonitorRect = {
                "left": int(self.region["left"]),
                "top": int(self.region["top"]),
                "width": int(self.region["width"]),
                "height": int(self.region["height"]),
            }
            mon = self._fit_region_to_desktop(mon)
        else:
            probed = probe_geometry()
            if probed:
                idx = self.monitor if self.monitor > 0 else 0
                prev = self._geometry
                rect = self._monitor_rect(idx, stale_ok=True)
                if rect is None:
                    was_valid = prev is not None and idx < len(prev)
                    if was_valid:
                        _warn_pick_once(
                            "monitor-gone-%d" % self.monitor,
                            "显示器 #%d 已不存在（被拔除或几何变更），本帧不出图",
                            self.monitor,
                        )
                        return None
                    n_monitors = max(len(probed) - 1, 1)
                    _warn_pick_once(
                        "monitor-out-of-range-%d" % self.monitor,
                        "配置的显示器序号 #%d 超出当前范围（共 %d 块），已回退第 1 块",
                        self.monitor,
                        n_monitors,
                    )
                    mon = dict(probed[1] if len(probed) > 1 else probed[0])
                else:
                    mon = {"left": rect[0], "top": rect[1], "width": rect[2], "height": rect[3]}
            else:
                monitors = self._mss.monitors
                idx = self.monitor if 0 <= self.monitor < len(monitors) else 1
                mon = monitors[idx]
        raw = np.asarray(self._mss.grab(mon))
        return cv2.cvtColor(raw, cv2.COLOR_BGRA2BGR)  # type: ignore[return-value]

    def close(self) -> None:
        """幂等释放采集后端句柄。"""
        if self._mss is not None:
            try:
                self._mss.close()
            except Exception:
                pass
            self._mss = None
        if self._camera is not None:
            try:
                if hasattr(self._camera, "release"):
                    self._camera.release()
                else:
                    self._camera.stop()
            except Exception:
                pass
            self._camera = None
