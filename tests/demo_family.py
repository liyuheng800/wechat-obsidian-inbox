"""临时家庭演练。输入已转成文字的微信语音，控制台代替微信发送。"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import bot
import weixin_channel as wx


class Afternoon(datetime):
    """将模拟手机的收件时间固定在晚间计划开始前。"""
    @classmethod
    def now(cls, tz=None):
        return super().now(tz).replace(hour=15, minute=30, second=0, microsecond=0)


class OfflineBot(wx.WeixinBot):
    async def call(self, *args, **kwargs):
        raise AssertionError("演练不访问微信服务器")

    async def reply_to(self, to_user, context_token, text):
        print("助手  " + text)
        return True


async def demo(root):
    cfg = bot.Config(ROOT / "config.example.toml")
    cfg.vault, cfg.data_dir = root / "vault", root / "db"
    cfg.vault.mkdir()
    cfg.family_assistant = {"enabled": True}
    cfg.alert, cfg.menu_push = {}, {"web_enabled": False}
    cfg.ai = {name: {"enabled": False} for name in
              ("local_ollama", "codex_cli", "gemini_cli", "deepseek_api")}
    cfg.weixin_token_file.write_text(json.dumps(
        dict(bot_token="fixture", ilink_user_id="owner", ilink_bot_id="offline")))
    app = OfflineBot(cfg)
    for index, text in enumerate((
            "打车花了28元", "孩子今天口算十分钟", "确认", "我买了十个鸡蛋花了十八，今晚我不吃，孩子口算挪到八点",
            "十八块五，蛋送人了，其他照办", "今天花了多少钱", "冰箱有六个鸡蛋和两盒豆腐", "确认",
            "帮我排下周菜单", "最近七天我用了几次", "今天用了多少Token"), 1):
        print("\n家长  " + text)
        await app.on_weixin_message(dict(message_type=wx.MSG_FROM_USER, from_user_id="owner",
            message_id=index, context_token="demo", item_list=[dict(type=wx.VOICE, voice_item=dict(text=text))]))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="family-demo-") as tmp, patch.object(bot, "BASE_DIR", Path(tmp)):
        with patch.object(wx, "datetime", Afternoon):
            asyncio.run(demo(Path(tmp)))
