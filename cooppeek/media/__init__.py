# -*- coding: utf-8 -*-
"""媒体层：采集、视频编解码、共享流水线与成员端上传会话。"""

from cooppeek.media.capture import (
    CaptureManager,
    calc_output_size,
    downsample_frame,
    encode_bgr,
    ensure_vendor_on_path,
    geometry_changed,
    list_monitor_rects,
    motion_changed,
    probe_geometry,
    reset_geometry_probe,
    still_gate_update,
)
from cooppeek.media.codec import VideoDecoder, VideoEncoder
from cooppeek.media.pipeline import (
    CaptureSource,
    EncodedFrame,
    FrameEncoder,
    PipelineParams,
    StillGate,
)
from cooppeek.media.share import ScreenShareSession

__all__ = [
    "CaptureManager",
    "CaptureSource",
    "EncodedFrame",
    "FrameEncoder",
    "PipelineParams",
    "ScreenShareSession",
    "StillGate",
    "VideoDecoder",
    "VideoEncoder",
    "calc_output_size",
    "downsample_frame",
    "encode_bgr",
    "ensure_vendor_on_path",
    "geometry_changed",
    "list_monitor_rects",
    "motion_changed",
    "probe_geometry",
    "reset_geometry_probe",
    "still_gate_update",
]
