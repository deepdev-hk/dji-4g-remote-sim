"""PCM <-> WebRTC 媒体桥接口（Phase 2）。

契约（对应技术方案 §10）：
- 仅在蜂窝侧确认 ACTIVE 后启动；若固件 quirk 要求，先重建 QDC507 voice-route
- 启动顺序：先打开 capture 并观测到连续非零样本，再打开 playback
- 音频：模块侧 PCM（常见 8kHz/mono/S16_LE）<-> 重采样/Opus <-> WebRTC
- 媒体线程永不等待 AT、磁盘或云端；每 5 秒输出聚合指标，不记录原始语音
- 结束顺序：先停发送 -> drain/close PCM -> 最后释放路由

本文件只定义接口，全部方法抛 NotImplementedError。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class MediaStats:
    """聚合指标（不含原始语音）。"""
    pcm_peak: float = 0.0
    pcm_rms: float = 0.0
    nonzero_ratio: float = 0.0   # 非零采样比例：0 表示单向/静音故障
    rtp_loss: float = 0.0
    jitter_ms: float = 0.0
    rtt_ms: float = 0.0
    underruns: int = 0
    overruns: int = 0


@dataclass
class MediaOffer:
    """App 发起媒体协商时的 SDP/ICE 载荷（信令面透传）。"""
    sdp: str = ""
    ice_candidates: list = field(default_factory=list)


class MediaBridge:
    """PCM <-> WebRTC 桥。Phase 2 用 aiortc/Pion 实现。"""

    def __init__(self, pcm_device: str = "", sample_rate: int = 8000):
        self.pcm_device = pcm_device
        self.sample_rate = sample_rate
        self._running = False

    def start(self, call_id: str, offer: MediaOffer | None = None) -> dict:
        """启动桥。返回 answer SDP。"""
        raise NotImplementedError("Phase 2 未实现：WebRTC 媒体桥（需 aiortc + ALSA PCM）")

    def stop(self, call_id: str) -> None:
        raise NotImplementedError("Phase 2 未实现")

    def stats(self, call_id: str) -> MediaStats:
        raise NotImplementedError("Phase 2 未实现")

    def is_flowing(self, call_id: str) -> bool:
        """双向是否有非零音频（验收门槛用）。"""
        raise NotImplementedError("Phase 2 未实现")
