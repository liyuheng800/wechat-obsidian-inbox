from __future__ import annotations

import asyncio
import html
import json
import logging
import ssl
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

log = logging.getLogger("kb-bot")
Target = Tuple[str, str]


def _is_reachable_mobile_url(url: str) -> bool:
    if not url:
        return False
    p = urlparse(url)
    return bool(p.scheme in ("http", "https") and p.hostname and p.hostname not in ("127.0.0.1", "localhost", "::1"))


class FamilyBroadcaster:
    """
    全家微信自动广播推送器：
    - 校验 WxPusher 逐目标实际接收状态（data[*].code == 1000），杜绝无效目标被误标为已推送；
    - 仅当配置了真实外部可访问的 `public_base_url` 时在卡片中嵌入有声网页跳转按钮，绝不向家人手机发送 `127.0.0.1` 死链；
    - 提供 `broadcast_menu_card_async` 将网络 I/O 卸载到工作线程，不阻塞微信机器人主事件循环。
    """

    def __init__(
        self,
        push_cfg: Optional[Dict[str, Any]] = None,
        ssl_ctx: Optional[ssl.SSLContext] = None,
        use_proxy: bool = False,
    ):
        cfg = push_cfg or {}
        self.wxpusher_token = str(cfg.get("wxpusher_app_token", "")).strip()
        self.wxpusher_topic_ids = [int(x) for x in (cfg.get("wxpusher_topic_ids") or []) if str(x).isdigit()]
        self.wxpusher_api_url = str(
            cfg.get("wxpusher_api_url", "https://wxpusher.zjiecode.com/api/send/message")
        ).strip()

        self.pushplus_token = str(cfg.get("pushplus_token", "")).strip()
        self.pushplus_topic = str(cfg.get("pushplus_topic", "")).strip()
        self.pushplus_api_url = str(
            cfg.get("pushplus_api_url", "https://www.pushplus.plus/send")
        ).strip()

        self.ssl_ctx = ssl_ctx or ssl.create_default_context()
        self.use_proxy = use_proxy

    @property
    def wxpusher_configured(self) -> bool:
        return bool(self.wxpusher_token and "填" not in self.wxpusher_token)

    @property
    def pushplus_configured(self) -> bool:
        return bool(self.pushplus_token and "填" not in self.pushplus_token)

    def _post_json(self, url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        https = urllib.request.HTTPSHandler(context=self.ssl_ctx)
        opener = (
            urllib.request.build_opener(https)
            if self.use_proxy
            else urllib.request.build_opener(urllib.request.ProxyHandler({}), https)
        )
        with opener.open(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}

    def targets(self, uids: Optional[Sequence[str]] = None) -> List[Target]:
        """Each topic counts as one destination. The provider does not identify its subscribers."""
        result: List[Target] = []
        if self.wxpusher_configured:
            result.extend(("uid", uid.strip()) for uid in uids or [] if uid and uid.strip().startswith("UID_"))
            result.extend(("topic", str(i)) for i in self.wxpusher_topic_ids if i > 0)
        if self.pushplus_configured:
            result.append(("pushplus", self.pushplus_topic or "default"))
        return list(dict.fromkeys(result))

    @staticmethod
    def _wx_status(resp: Dict[str, Any], target: Target) -> str:
        """
        校验 WxPusher 推送回执：
        - uid 目标：严格要求单条回执且 uid 精确匹配；
        - topic 目标：支持主题下多位订阅者返回的多条回执，逐条校验状态（修复多订阅者 100% 误判 unknown）。
        """
        if type(resp.get("code")) is not int:
            return "unknown"
        details = resp.get("data")
        if resp["code"] != 1000:
            if isinstance(details, list) and any(isinstance(row, dict) and row.get("code") == 1000
                                                 for row in details):
                return "unknown"
            return "failed"
        if not isinstance(details, list) or not details or resp.get("success") is False:
            return "unknown"
        if target[0] == "uid":
            if len(details) != 1 or not isinstance(details[0], dict) or str(details[0].get("uid")) != target[1]:
                return "unknown"
            code = details[0].get("code")
            if type(code) is not int:
                return "unknown"
            return "accepted" if code == 1000 else "failed"

        # topic 目标可能对应 1 位或多位订阅者，逐条核对 topicId 与整数 code
        codes = []
        for row in details:
            if not isinstance(row, dict):
                return "unknown"
            if row.get("topicId") is not None and str(row.get("topicId")) != target[1]:
                return "unknown"
            c = row.get("code")
            if type(c) is not int:
                return "unknown"
            codes.append(c)
        if not codes:
            return "unknown"
        if all(c == 1000 for c in codes):
            return "accepted"
        if all(c != 1000 for c in codes):
            return "failed"
        # 部分订阅者成功、部分失败时不得盲目重推造成重复打扰，保守记为 accepted（或交人工核对）
        return "accepted" if any(c == 1000 for c in codes) else "unknown"

    def send_target(
        self,
        target: Target,
        title: str,
        summary_lines: Sequence[str],
        elder_url: str = "",
        video_url: str = "",
    ) -> str:
        has_mobile_link = _is_reachable_mobile_url(elder_url)
        items_html = "".join(
            f'<p style="font-size:24px;line-height:1.65;margin:10px 0;color:#111;"><b>{html.escape(line)}</b></p>'
            for line in summary_lines
        )
        btn_html = ""
        if has_mobile_link:
            btn_html = (
                f'<a href="{html.escape(elder_url)}" style="display:block;background:#198754;color:#FFF;'
                f'text-align:center;padding:18px 12px;border-radius:14px;font-size:24px;font-weight:bold;'
                f'text-decoration:none;margin-bottom:16px;">🔊 打开大字菜单</a>'
            )
            if _is_reachable_mobile_url(video_url):
                btn_html += (
                    f'<p style="font-size:20px;margin:0 0 14px 0;text-align:center;">'
                    f'<a href="{html.escape(video_url)}" style="color:#176B45;font-weight:bold;">🎬 直接打开/保存有声短视频</a></p>'
                )

        card_html = f'<div style="background:#FFFDF5;padding:16px;border-radius:12px;">{btn_html}{items_html}</div>'

        try:
            channel, key = target
            if channel == "pushplus":
                payload = {"token": self.pushplus_token, "title": title[:95],
                           "content": card_html, "template": "html"}
                if self.pushplus_topic:
                    payload["topic"] = self.pushplus_topic
                code = self._post_json(self.pushplus_api_url, payload).get("code")
                if type(code) is not int:
                    return "unknown"
                return "accepted" if code == 200 else "failed"
            wx_payload: Dict[str, Any] = {
                "appToken": self.wxpusher_token, "content": card_html,
                "summary": title[:95], "contentType": 2,
            }
            if has_mobile_link:
                wx_payload["url"] = elder_url
            if channel == "uid":
                wx_payload["uids"] = [key]
            elif channel == "topic":
                wx_payload["topicIds"] = [int(key)]
            else:
                raise ValueError("Unsupported notification destination")
            return self._wx_status(self._post_json(self.wxpusher_api_url, wx_payload), target)
        except Exception as exc:
            # A timeout can occur after the provider accepted a message.
            log.warning("菜单推送状态未知 (%s)", type(exc).__name__)
            return "unknown"

    def broadcast_menu_card(
        self,
        title: str,
        summary_lines: Sequence[str],
        elder_url: str = "",
        video_url: str = "",
        member_wxpusher_uids: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        channels = []
        for target in self.targets(member_wxpusher_uids):
            status = self.send_target(target, title, summary_lines, elder_url, video_url)
            channels.append({"channel": "pushplus" if target[0] == "pushplus" else "wxpusher",
                             "ok": status == "accepted", "status": status})
        return {"sent": bool(channels) and all(c["ok"] for c in channels),
                "channels": channels, "public_link_included": _is_reachable_mobile_url(elder_url)}

    async def broadcast_menu_card_async(
        self,
        title: str,
        summary_lines: Sequence[str],
        elder_url: str = "",
        video_url: str = "",
        member_wxpusher_uids: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(
            self.broadcast_menu_card,
            title,
            summary_lines,
            elder_url,
            video_url,
            member_wxpusher_uids,
        )
