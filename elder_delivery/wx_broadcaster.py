from __future__ import annotations

import asyncio
import html
import json
import logging
import ssl
import urllib.request
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlparse

log = logging.getLogger("kb-bot")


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

    @staticmethod
    def _evaluate_wxpusher_response(resp: Dict[str, Any]) -> Tuple[bool, List[str]]:
        """校验 WxPusher 顶层响应码与逐接收目标（Topic / UID）实际投递状态。"""
        if resp.get("code") != 1000:
            return False, [str(resp.get("msg") or resp)]
        target_list = resp.get("data")
        if not isinstance(target_list, list) or not target_list:
            # 兼容未携带逐项明细的简化成功响应
            return bool(resp.get("success", True)), []
        ok_cnt = 0
        failed_targets: List[str] = []
        for item in target_list:
            if isinstance(item, dict) and item.get("code") == 1000:
                ok_cnt += 1
            elif isinstance(item, dict):
                who = str(item.get("uid") or item.get("topicId") or "unknown")
                failed_targets.append(f"{who}:{item.get('status') or item.get('code')}")
        return (ok_cnt > 0), failed_targets

    def broadcast_menu_card(
        self,
        title: str,
        summary_lines: Sequence[str],
        elder_url: str = "",
        video_url: str = "",
        member_wxpusher_uids: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        uids = [u.strip() for u in (member_wxpusher_uids or []) if u and u.strip() and "UID_" in u]
        results: Dict[str, Any] = {"sent": False, "channels": [], "public_link_included": False}

        has_mobile_link = _is_reachable_mobile_url(elder_url)
        results["public_link_included"] = has_mobile_link

        items_html = "".join(
            f'<p style="font-size:24px;line-height:1.65;margin:10px 0;color:#111;"><b>{html.escape(line)}</b></p>'
            for line in summary_lines
        )
        btn_html = ""
        if has_mobile_link:
            btn_html = (
                f'<a href="{html.escape(elder_url)}" style="display:block;background:#198754;color:#FFF;'
                f'text-align:center;padding:18px 12px;border-radius:14px;font-size:24px;font-weight:bold;'
                f'text-decoration:none;margin-bottom:16px;">🔊 点此打开超大字语音播报与菜谱视频</a>'
            )
            if _is_reachable_mobile_url(video_url):
                btn_html += (
                    f'<p style="font-size:20px;margin:0 0 14px 0;text-align:center;">'
                    f'<a href="{html.escape(video_url)}" style="color:#176B45;font-weight:bold;">🎬 直接打开/保存有声短视频</a></p>'
                )

        card_html = f'<div style="background:#FFFDF5;padding:16px;border-radius:12px;">{btn_html}{items_html}</div>'

        if self.wxpusher_configured and (self.wxpusher_topic_ids or uids):
            payload: Dict[str, Any] = {
                "appToken": self.wxpusher_token,
                "content": card_html,
                "summary": title[:95],
                "contentType": 2,
            }
            if has_mobile_link:
                payload["url"] = elder_url
            if self.wxpusher_topic_ids:
                payload["topicIds"] = self.wxpusher_topic_ids
            if uids:
                payload["uids"] = uids
            try:
                resp = self._post_json(self.wxpusher_api_url, payload)
                ok, failed_targets = self._evaluate_wxpusher_response(resp)
                if failed_targets:
                    log.warning("WxPusher 部分接收目标投递失败：%s", ", ".join(failed_targets))
                results["channels"].append({
                    "channel": "wxpusher",
                    "ok": ok,
                    "failed_targets": failed_targets,
                    "resp": resp,
                })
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
