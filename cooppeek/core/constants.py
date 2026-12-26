# -*- coding: utf-8 -*-
"""集中维护品牌、线协议和默认值，避免两端各自演化。"""

from typing import Any

APP_NAME = "联机一眼"
APP_NAME_EN = "CoopPeek"
APP_ID = "CoopPeek"
APP_VERSION = "3.0.0"
APP_AUTHOR = "by 西琳"

MAGIC_CLIENT = b"CP03"
MAGIC_SERVER = b"OK03"
PROTOCOL_VERSION: tuple[int, int] = (3, 1)
MSG_FRAME = 0x01
MSG_CTRL = 0x02
MSG_VIDEO = 0x03
MSG_AUDIO = 0x04
CODEC_H264 = 0x01
CODEC_HEVC = 0x02
CODEC_OPUS = 0x01
VIDEO_FLAG_KEY = 0x01
AUDIO_SAMPLE_RATE = 48_000
AUDIO_CHANNELS = 2
AUDIO_FRAME_MS = 20
AUDIO_FRAME_SAMPLES = AUDIO_SAMPLE_RATE * AUDIO_FRAME_MS // 1000
AUDIO_BITRATE_BPS = 64_000
MAX_PAYLOAD = 32 * 1024 * 1024
MAX_CTRL_PAYLOAD = 64 * 1024
MAX_AUDIO_PAYLOAD = 64 * 1024

PBKDF2_ITERATIONS = 100_000
KDF_ITER_MIN = 10_000
KDF_ITER_MAX = 1_000_000
KDF_SALT_HEX_LEN = 32
AUTH_TIMEOUT_DEFAULT_S = 30
AUTH_TIMEOUT_MIN_S = 15
MAX_PENDING_AUTH_PER_IP = 2
MAX_USERNAME_LEN = 32
MAX_ACCOUNTS = 256
REGISTER_POLICIES = ("open", "bootstrap", "closed")
CONNECTION_MODES = ("local", "lan", "frp")

ROOM_MEMBER_NAME_MAX = 64
ROOM_MAX_MEMBERS = 1024
FB_MAX_AGE_S = 10.0
FB_STUCK_BACKLOG_MS = 800.0
FB_STUCK_DROP_PCT = 5.0
# 解码耗时达到源帧预算的八成即视为受限；不是固定毫秒数。
FB_DECODE_BOUND_RATIO = 0.8
FEEDBACK_FIELDS = {
    "fps": (0.0, 240.0),
    "src_fps": (0.0, 240.0),
    "lat_ms": (0.0, 60_000.0),
    "rtt_ms": (0.0, 60_000.0),
    "backlog_ms": (0.0, 60_000.0),
    "drop_pct": (0.0, 100.0),
    "decode_ms": (0.0, 1_000.0),
}

CONFIG_VERSION = 3
# 默认仅监听回环，并要求准入；联网检查和静止停发均须显式选择。
DEFAULT_CONFIG: dict[str, Any] = {
    "config_version": CONFIG_VERSION,
    "logs": {"level": "info"},
    "update_check": {"enabled": False},
    "host": {
        "connection_mode": "local",
        "listen_host": "127.0.0.1",
        "port": 5700,
        "room_name": "",
        "fps": 30,
        "jpeg_quality": 80,
        "scale": 1.0,
        "capture": {
            "mode": "monitor",
            "monitor": 1,
            "region": None,
            "backend": "dxgi",
            "window_hwnd": 0,
            "window_title": "",
        },
        "net": {
            "sndbuf_kb": 1024,
            "rcvbuf_kb": 2048,
            "keepalive": True,
            "keepalive_idle_s": 60,
            "max_clients": 32,
            "msg_timeout_s": 15.0,
            "upstream_max_kbps": 0,
            "upstream_max_fps": 0,
        },
        "perf": {
            "adaptive": True,
            "quality_min": 40,
            "scale_min": 0.25,
            "fps_min": 10,
            "still": {
                "enabled": False,
                "probe_fps": 5,
                "still_frames": 3,
                "point_thr": 10,
                "ratio_thr": 0.005,
            },
        },
        "codec": {
            "encoder": "auto",
            "bitrate_kbps": 2500,
            "keyint": 60,
            "min_bitrate_kbps": 400,
            "max_bitrate_kbps": 6000,
            "target_width": 1280,
            "preset": "",
        },
        "audio": {
            "enabled": False,
            "bitrate_kbps": 64,
        },
        "frp": {
            "auto_start": False,
            "frpc_path": "frpc.exe",
            "token": "",
            "token_enc": "",
            "tunnel_ids": "",
            "public_addr": "",
        },
        "auth": {
            "enabled": True,
            "allow_register": "bootstrap",
            "auth_timeout": AUTH_TIMEOUT_DEFAULT_S,
        },
    },
    "viewer": {
        "server_addr": "",
        "display_width": 480,
        "alpha": 0.9,
        "click_through": True,
        "overlay_pos": None,
        "overlay_visible": True,
        "audio_muted": False,
        "audio_volume": 1.0,
        "stage_geometry": None,
        "channels": [],
        "wizard_done": False,
        "panel_topmost": True,
        "hotkeys": {"direct": True, "bindings": {}},
        "net": {"rcvbuf_kb": 4096, "read_idle_s": 5.0},
        "ping_interval_s": 2.0,
        "feedback_interval_s": 3.0,
        "reconnect": {"base_s": 1.0, "max_s": 30.0, "factor": 2.0},
        "share": {
            "source_type": "monitor",
            "monitor": 1,
            "window_hwnd": 0,
            "window_title": "",
            "backend": "mss",
            "fps": 30,
            "target_width": 1280,
            "bitrate_kbps": 2500,
            "audio_enabled": False,
        },
    },
}
