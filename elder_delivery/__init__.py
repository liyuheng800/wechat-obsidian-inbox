"""适老化多模态交付包：超大字有声轮播 H5/PWA、双模 TTS 与 FFmpeg 短视频合成、WxPusher 全家自动广播。"""
from .media_pipeline import ElderMediaPipeline
from .web_server import ElderMenuWebServer
from .wx_broadcaster import FamilyBroadcaster

__all__ = ["ElderMediaPipeline", "ElderMenuWebServer", "FamilyBroadcaster"]
