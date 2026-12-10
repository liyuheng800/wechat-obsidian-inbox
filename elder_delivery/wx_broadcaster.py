from __future__ import annotations

import html
import json
import logging
import ssl
import urllib.request
from typing import Any, Dict, List, Optional, Sequence

log = logging.getLogger("kb-bot")


class FamilyBroadcaster:
    """
    全家微信自动广播推送器：
    - 主力轨道（100% 全自动免转发）：通过 WxPusher 的 Topic（主题频道群发）或成员 UID 列表，
      在菜单定稿及每日早晚饭点前，同时向奶奶、管理员及配偶的个人微信弹出图文大卡片（点击直达有声大字轮播与内嵌视频页）。
    - 备选轨道：兼容 PushPlus 群组编码推送。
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

    def broadcast_menu_card(
        self,
        title: str,
        summary_lines: Sequence[str],
        elder_url: str,
        member_wxpusher_uids: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """向订阅了家庭厨房频道（Topic）或绑定了 UID 的全部家庭成员微信主动发送大字菜单卡片。"""
        uids = [u.strip() for u in (member_wxpusher_uids or []) if u and u.strip() and "UID_" in u]
        results: Dict[str, Any] = {"sent": False, "channels": []}

        # 构造适合微信内置卡片阅读的超大字 HTML 摘要 + 置顶一键听语音跳转大按钮
        items_html = "".join(
            f'<p style="font-size:22px;line-height:1.6;margin:8px 0;color:#111;"><b>{html.escape(line)}</b></p>'
            for line in summary_lines
        )
        card_html = (
            f'<div style="background:#FFFDF5;padding:16px;border-radius:12px;">'
            f'<a href="{html.escape(elder_url)}" style="display:block;background:#198754;color:#FFF;'
            f'text-align:center;padding:18px 12px;border-radius:14px;font-size:24px;font-weight:bold;'
            f'text-decoration:none;margin-bottom:16px;">🔊 点此打开超大字语音播报与菜谱视频</a>'
            f'{items_html}'
            f'</div>'
        )

        if self.wxpusher_configured and (self.wxpusher_topic_ids or uids):
            payload: Dict[str, Any] = {
                "appToken": self.wxpusher_token,
                "content": card_html,
                "summary": title[:95],
                "contentType": 2,  # HTML 富文本卡片
                "url": elder_url,
            }
            if self.wxpusher_topic_ids:
                payload["topicIds"] = self.wxpusher_topic_ids
            if uids:
                payload["uids"] = uids
            try:
                resp = self._post_json(self.wxpusher_api_url, payload)
                ok = resp.get("code") == 1000 or resp.get("success") is True
                results["channels"].append({"channel": "wxpusher", "ok": ok, "resp": resp})
                if ok:
                    results["sent"] = True
                    log.info("已通过 WxPusher 自动广播菜单卡片：%s", title)
            except Exception as e:
                log.warning("WxPusher 菜单推送失败：%s", e)
                results["channels"].append({"channel": "wxpusher", "ok": False, "error": str(e)})

        if self.pushplus_configured:
            pp_payload: Dict[str, Any] = {
                "token": self.pushplus_token,
                "title": title[:95],
                "content": card_html,
                "template": "html",
            }
            if self.pushplus_topic:
                pp_payload["topic"] = self.pushplus_topic
            try:
                resp = self._post_json(self.pushplus_api_url, pp_payload)
                ok = resp.get("code") == 200
                results["channels"].append({"channel": "pushplus", "ok": ok, "resp": resp})
                if ok:
                    results["sent"] = True
                    log.info("已通过 PushPlus 自动广播菜单卡片：%s", title)
            except Exception as e:
                log.warning("PushPlus 菜单推送失败：%s", e)
                results["channels"].append({"channel": "pushplus", "ok": False, "error": str(e)})

        return results
