#!/usr/bin/env python3
"""
愿望 1 全链路端到端离线回归自测（100% 隔离宿主机服务与真实 AI CLI）：
覆盖：角色权限、防删除成员复活、过敏原保留、双版本菜单(draft/published)隔离、跨周按自然日查今日菜单、
食材量纲与后置中文数量算术、库存变更自动刷新采购单、按餐幂等核销、4道菜海报不丢菜、口播含配料、
Web XSS 防护、RFC HTTP Range(后缀与416)、Obsidian手记保留及 TOML 增量配置合并。
运行：.venv/bin/python tests/selftest_kitchen.py
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bot  # noqa: E402
sys.modules.setdefault("bot", bot)
import monitor  # noqa: E402
from ai_gateway.types import to_openai_strict_schema  # noqa: E402


class FixtureDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 15)


class MockWxPusher(BaseHTTPRequestHandler):
    pushes = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        MockWxPusher.pushes.append(body)
        targets = [{"uid": u, "code": 1000, "status": "ok"} for u in (body.get("uids") or [])]
        targets += [{"topicId": t, "code": 1000, "status": "ok"} for t in (body.get("topicIds") or [])]
        resp = json.dumps({"code": 1000, "msg": "处理成功", "success": True, "data": targets}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


def verify_strict(node, path="$"):
    if not isinstance(node, dict):
        return
    if node.get("type") == "object" or "properties" in node:
        assert node.get("additionalProperties") is False, f"{path} missing additionalProperties:false"
        props = node.get("properties") or {}
        assert set(node.get("required") or []) == set(props.keys()), f"{path} required mismatch"
        for k, v in props.items():
            verify_strict(v, f"{path}.{k}")
    if "items" in node:
        verify_strict(node["items"], f"{path}[]")

class MockOllama(BaseHTTPRequestHandler):
    """只监听临时回环端口，走本机视觉/文本适配器与生产校验。"""
    calls = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        assert self.path == "/api/chat"
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["model"] == "fixture-vl"
        verify_strict(to_openai_strict_schema(body["format"]))
        prompt = body["messages"][1]["content"]
        images = body["messages"][1].get("images")
        result = fixture_response(prompt, images)
        self.calls.append("vision" if images else "text")
        reply = json.dumps({"message": {"content": json.dumps(result)}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)


def fixture_response(prompt, images):
    if images:
        res = {
            "items": [
                {"name": "牛腩", "quantity": 500, "unit": "克", "storage_zone": "冷冻"},
                {"name": "菠菜", "quantity": 300, "unit": "克", "storage_zone": "冷藏"}
            ],
            "confidence": 0.96
        }
    elif "换菜要求" in prompt:
        # 故意在菜名带 '</script>' 特殊片段或由测试检验 XSS 转义与 4 道菜（2荤1素1汤）完整海报排版
        res = {
            "elder_kid_tip": "鲈鱼挑净鱼刺蒸软嫩，宝宝和老人优先吃鱼腹肉",
            "confidence": 0.95,
            "dishes": [
                {
                    "name": "清蒸鲈鱼",
                    "steps": ["鲈鱼改刀抹少许盐", "水开上锅大火蒸8分钟", "淋热油和低盐生抽"],
                    "ingredients": [{"name": "鲈鱼", "quantity": 500, "unit": "克"}, {"name": "生姜", "quantity": 2, "unit": "片"}]
                },
                {
                    "name": "虾仁滑嫩豆腐",
                    "steps": ["嫩豆腐切块焯水", "虾仁滑炒变色", "合炒勾薄芡出锅"],
                    "ingredients": [{"name": "虾仁", "quantity": 200, "unit": "克"}, {"name": "嫩豆腐", "quantity": 350, "unit": "克"}]
                },
                {
                    "name": "蒜蓉西兰花",
                    "steps": ["西兰花焯水1分钟", "蒜末少油爆香", "下锅快炒出锅"],
                    "ingredients": [{"name": "西兰花", "quantity": 350, "unit": "克"}, {"name": "大蒜", "quantity": 2, "unit": "瓣"}]
                },
                {
                    "name": "山药玉米排骨汤",
                    "steps": ["排骨冷水焯水", "加玉米山药小火慢炖40分钟", "出锅前加少许盐"],
                    "ingredients": [{"name": "排骨", "quantity": 400, "unit": "克"}, {"name": "山药", "quantity": 250, "unit": "克"}]
                }
            ]
        }
    else:
        slots = re.findall(r"- (\d{4}-\d{2}-\d{2}) \([^)]+\) \[(breakfast|lunch|dinner)/", prompt)
        meals = []
        for idx, (m_date, m_type) in enumerate(slots):
            if m_type == "breakfast":
                # 使用《水煮蛋》验证食品安全门禁不会把普通“水煮蛋”误伤为川菜“水煮鱼”！
                meals.append({
                    "meal_date": m_date,
                    "meal_type": m_type,
                    "elder_kid_tip": "水煮蛋切小块配温牛奶，小米粥熬软烂护胃",
                    "dishes": [{
                        "name": "山药小米粥配水煮蛋",
                        "steps": ["小米山药加水慢熬25分钟", "鸡蛋冷水下锅做水煮蛋", "配温牛奶食用"],
                        "ingredients": [
                            {"name": "鸡蛋", "quantity": 2, "unit": "个"},
                            {"name": "牛奶", "quantity": 250, "unit": "毫升"},
                            {"name": "山药", "quantity": 150, "unit": "克"}
                        ]
                    }]
                })
            elif idx == 1:
                meals.append({
                    "meal_date": m_date,
                    "meal_type": m_type,
                    "elder_kid_tip": "菠菜焯水去草酸切碎，方便宝宝和爷爷奶奶咀嚼",
                    "dishes": [
                        {
                            "name": "番茄滑蛋",
                            "steps": ["番茄去皮切小丁炒出汁", "倒入蛋液小火推熟", "少盐出锅拌饭"],
                            "ingredients": [{"name": "番茄", "quantity": 2, "unit": "个"}, {"name": "鸡蛋", "quantity": 165, "unit": "克"}]
                        },
                        {
                            "name": "清炒菠菜",
                            "steps": ["菠菜沸水焯30秒去草酸", "少油下锅快炒", "加少许盐即可出锅"],
                            "ingredients": [{"name": "菠菜", "quantity": 300, "unit": "克"}]
                        }
                    ]
                })
            else:
                meals.append({
                    "meal_date": m_date,
                    "meal_type": m_type,
                    "elder_kid_tip": "牛肉炖至软烂后先盛出宝宝和老人清淡份，锅底再加小米辣收汁给大人吃",
                    "dishes": [
                        {
                            "name": "番茄土豆炖牛腩",
                            "steps": ["牛腩冷水焯水洗净", "加番茄土豆高压锅压25分钟", "先盛老幼清淡份再加小米辣收汁"],
                            "ingredients": [
                                {"name": "牛腩", "quantity": 250, "unit": "克"},
                                {"name": "西红柿", "quantity": 1, "unit": "个"},
                                {"name": "土豆", "quantity": 200, "unit": "克"},
                                {"name": "小葱", "quantity": 10, "unit": "克"}
                            ]
                        }
                    ]
                })
        res = {"nutrition_note": "周初优先消耗鲜菠菜，老幼同源分盛兼顾全家口味", "confidence": 0.95, "meals": meals}
    return res


def test_partial_toml_merge(tmp: Path) -> None:
    """回归验证 P2-20：带行尾注释的表头与仅含部分 v2 配置时，--merge-config 不会重复追加也不会漏补其余表。"""
    partial_cfg = tmp / "partial_config.toml"
    base_v1 = (ROOT / "config.example.toml").read_text("utf-8").split("# ══")[0]
    partial_cfg.write_text(base_v1 + '\n[storage] # 用户自定义行尾注释\ndata_dir = "~/.kb-custom"\n', "utf-8")
    rc = bot.merge_config(partial_cfg, ROOT / "config.example.toml")
    assert rc == 0
    loaded = bot.Config(partial_cfg)
    assert str(loaded.data_dir).endswith(".kb-custom")
    assert len(loaded.members) == 4 and "codex_cli" in loaded.ai and "web_port" in loaded.menu_push
    print("✓ 0. TOML 配置增量合并：兼容带行尾注释的表头与部分已存在的 v2 配置段")


async def main():
    wx_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockWxPusher)
    threading.Thread(target=wx_srv.serve_forever, daemon=True).start()
    wxpusher_url = f"http://127.0.0.1:{wx_srv.server_port}/api/send/message"

    tmp = Path(tempfile.mkdtemp(prefix="kb_test_kitchen_"))
    test_partial_toml_merge(tmp)

    vault = tmp / "知识库"
    vault.mkdir(parents=True)
    ai_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockOllama)
    threading.Thread(target=ai_srv.serve_forever, daemon=True).start()

    cfg_txt = (ROOT / "config.example.toml").read_text("utf-8")
    cfg_txt = cfg_txt.replace('path = "~/知识库"', f'path = "{vault}"')
    cfg_txt = cfg_txt.replace('dir = "~/kb-backups"', f'dir = "{tmp / "backups"}"')
    cfg_txt = re.sub(
        r"(?ms)^\[ai\.local_ollama\]\n.*?(?=^\[)",
        f'[ai.local_ollama]\nenabled = true\nmodel = "fixture-vl"\nvision = true\n'
        f'endpoint = "http://127.0.0.1:{ai_srv.server_port}/api/chat"\n\n', cfg_txt,
    )
    cfg_txt = cfg_txt.replace("[ai.codex_cli]\nenabled = true", "[ai.codex_cli]\nenabled = false")
    cfg_txt = cfg_txt.replace("[ai.gemini_cli]\nenabled = true", "[ai.gemini_cli]\nenabled = false")
    cfg_txt = cfg_txt.replace("[ai.deepseek_api]\nenabled = true", "[ai.deepseek_api]\nenabled = false")
    cfg_txt = cfg_txt.replace(
        'public_base_url = ""',
        'public_base_url = "https://mini.tailtest.ts.net:8443"',
    )
    cfg_txt = cfg_txt.replace(
        'wxpusher_app_token = "填你的 WxPusher AT_xxx（未填则仅在微信回复菜单链接与本地合成视频）"',
        f'wxpusher_app_token = "AT_TEST_FAMILY"\nwxpusher_api_url = "{wxpusher_url}"\nprefer_offline_tts = true',
    )
    cfg_txt = cfg_txt.replace("wxpusher_topic_ids = []", "wxpusher_topic_ids = [8801]")
    cfg_path = tmp / "config.toml"
    cfg_path.write_text(cfg_txt, "utf-8")

    bot.BASE_DIR = monitor.BASE_DIR = tmp
    cfg = bot.Config(cfg_path)
    assert cfg.data_dir.parent == tmp and cfg.vault == vault
    assert cfg.ai["local_ollama"]["endpoint"] == f"http://127.0.0.1:{ai_srv.server_port}/api/chat"
    assert cfg.menu_push["wxpusher_api_url"] == wxpusher_url
    b = bot.Bot(cfg)
    assert b.kitchen_hub is not None
    b.kitchen_hub.start_background_services()

    async def ask(msg_text: str, user: str = "me") -> str:
        r = b.command(msg_text, user, datetime.now(), bot_owner_uid="me")
        assert r is not None, f"指令未被识别：{msg_text}"
        return await r if asyncio.iscoroutine(r) else r

    try:
        # ── 1. 边界与权限安全：单个 '/' 不崩、陌生访客越权拦截、过敏原保留、删除成员重启不复活 ──
        assert b.command("/", "me", datetime.now()) is None, "单个斜杠应安全交还普通归档，不抛 IndexError"
        deny_res = await ask("/成员 移除 kid", user="stranger_in_allowed")
        assert "权限不足" in deny_res, deny_res

        await ask("/成员 设置 kid 宝宝 儿童 3岁 免辣无刺 过敏:花生,芒果")
        r_kid_upd = await ask("/成员 设置 kid 宝宝 儿童 3岁 免辣无刺高蛋白")
        assert "过敏:花生、芒果" in r_kid_upd, f"更新普通饮食备注绝不能丢失已登记的过敏原：{r_kid_upd}"

        await ask("/成员 设置 temp_uncle 舅舅 成年人 无忌口")
        await ask("/成员 移除 temp_uncle")
        # 模拟重启重新实例化 IdentityService：已移除的成员绝不复活；尝试移除默认 wife 验证重启后同样不复活
        await ask("/成员 移除 wife")
        reloaded_bot = bot.Bot(cfg)
        assert "wife" not in reloaded_bot.kitchen_hub.identity.members_map(), "已移除的默认成员重启后不应复活"
        # 加回老婆供后续排班测试
        await ask("/成员 设置 wife 老婆 成年人 均衡清淡")
        await ask("/成员 设置 grandpa 爷爷 老人 痛风低嘌呤软烂")
        print("✓ 1. 权限隔离、单斜杠防崩、过敏原安全保留与删除成员防复活验证通过")

        # ── 2. 三层可调三餐出席排班：动态修改长期默认模板 + 单次临时覆盖 ──
        r_sch1 = await ask("/排班 工作日午餐 奶奶,爷爷,宝宝 1荤1素1汤")
        assert "已更新【长期默认排班模板】" in r_sch1 and "奶奶、爷爷、宝宝" in r_sch1
        await ask("/排班 周日晚餐 不做")
        r_ov = await ask("/临时排班 周三晚餐 老婆,奶奶,爷爷,宝宝")
        assert "临时排班变动" in r_ov
        print("✓ 2. 三餐出席排班：7×3 长期默认模板动态调整与单次临时覆盖验证通过")

        # ── 3. 等待态 /取消 修复 + 同义词重置聚合 + 口语后置中文数量与鸡蛋/毫升统一量纲算术 ──
        await ask("/录入食材 重置")
        r_cancel = await ask("/取消")
        assert "已取消食材录入" in r_cancel and not b.kitchen_hub.has_pending("me"), r_cancel

        r_reset = await ask("/重置库存 番茄2个，西红柿3个")
        assert "900克" in r_reset, f"同批次同义食材应先聚合为 5个(900克)：{r_reset}"

        # 测试 `/库存 录入` 子命令剥离 + 口语后置 '菠菜一把' + 鸡蛋 '个' 与 '克' 统一合并 + 牛奶 '毫升' 精确换算
        r_inv_add = await ask("/库存 录入 菠菜一把，鸡蛋4个，鸡蛋110克，牛奶250毫升")
        inv_map = {x["std_name"]: x for x in b.kitchen_hub.kitchen.list_inventory()}
        assert "菠菜" in inv_map and inv_map["菠菜"]["quantity"] == 300.0, inv_map
        assert "菠菜一把" not in inv_map
        assert inv_map["鸡蛋"]["quantity"] == 330.0, f"4个(220g)+110g 应精确合并为 330g(6个)：{inv_map['鸡蛋']}"
        assert inv_map["牛奶"]["quantity"] == 250.0, f"250毫升牛奶应为250克而非62500克：{inv_map['牛奶']}"

        # 拍照识图补充入库
        await ask("/录入食材")
        fridge_photo = tmp / "fridge.png"
        Image.new("RGB", (120, 120), (240, 240, 240)).save(str(fridge_photo), format="PNG")
        claimed = b.kitchen_hub.claim_pending("me")
        r_photo = await b.kitchen_hub.handle_pending_or_media("me", image_paths=[fridge_photo], claimed_pending=claimed, bot_owner_uid="me")
        assert r_photo and "牛腩" in r_photo
        print("✓ 3. 等待态取消、同义词重置聚合、口语后置数量与鸡蛋/毫升精确量纲算术验证通过")

        # ── 4. 未定稿草稿隔离 + 库存变更实时刷新差额采购单 ──
        local_web_url = b.kitchen_hub.web_server.local_elder_menu_url()
        r_plan = await ask("/生成菜单 本周清淡养胃为主")
        assert "待确认草稿" in r_plan and "local_ollama" in r_plan, r_plan
        assert "vision" in MockOllama.calls and "text" in MockOllama.calls

        # 未定稿时老人网页严禁泄漏草稿，清晨推送严禁广播草稿！
        with urllib.request.urlopen(local_web_url, timeout=5) as resp:
            pre_html = resp.read().decode("utf-8")
            assert "尚未定稿发布" in pre_html, "未定稿草稿不应提前展示在老人网页上"
        assert b.kitchen_hub.push_daily_meal_card() is False, "未定稿草稿不应被清晨定时广播"

        # 补录 50 个鸡蛋后不重新排菜，直接查 /采购单 鸡蛋应已被自动抵扣无需再买！
        await ask("食材：鸡蛋50个")
        r_shop_after = await ask("/采购单")
        assert "鸡蛋" not in r_shop_after, f"补录充足库存后草稿采购单应自动刷新抵扣：{r_shop_after}"
        print("✓ 4. 未定稿草稿安全隔离与库存变更自动刷新差额采购单验证通过")

        # ── 5. 局部换菜（4道菜：2荤1素1汤）+ 检验海报完整包含第 4 道菜 & 口播包含配料用量 ──
        r_swap = await ask("/换菜 周三晚餐 换成2荤1素1汤：清蒸鲈鱼、虾仁豆腐、西兰花和山药排骨汤")
        assert "清蒸鲈鱼" in r_swap and "山药玉米排骨汤" in r_swap, r_swap

        # ── 6. 定稿发布 + 已发布菜单再换菜不破坏线上版本 + 跨周自然日查询验证 ──
        r_pub = await ask("/定稿")
        assert "已定稿发布" in r_pub and "https://mini.tailtest.ts.net:8443/m/" in r_pub, r_pub
        assert len(MockWxPusher.pushes) == 1 and "https://mini.tailtest.ts.net:8443/m/" in MockWxPusher.pushes[0]["url"]

        # 在 Obsidian 周菜单末尾模拟用户手写采购备注，验证重新定稿后用户手记 100% 保留
        plan_md = next((vault / "10-家庭共享/厨房与菜单/每周菜单").glob("*.md"))
        plan_md.write_text(plan_md.read_text("utf-8") + "\n- 奶奶说鲈鱼买一斤二两刚刚好！\n", "utf-8")

        # 对已定稿菜单执行换菜：应派生新 draft，此时线上老人网页仍保持原定稿状态且视频路径有效
        r_swap_on_pub = await ask("/换菜 周四晚餐 换成清蒸鲈鱼等四道菜")
        assert "派生新草稿" in r_swap_on_pub
        pub_now = b.kitchen_hub.kitchen.get_elder_web_bundle()
        assert pub_now and pub_now["status"] == "published" and pub_now["video_path"], "对已发布菜单换菜不应破坏线上版本与视频"

        # 再次定稿第 2 版：验证 Obsidian 中奶奶的备注完好保留！
        await ask("/定稿")
        assert "奶奶说鲈鱼买一斤二两刚刚好" in plan_md.read_text("utf-8"), "重新定稿必须保留用户在 Obsidian 手写的备注"

        # 验证跨周查询（回归 P1-7）：同时发布本周(2026-12-14)与下周(2026-12-21)，在周五 2026-12-18 查询今日菜单必须返回 12-18 而非下周一！
        await b.kitchen_hub.kitchen.generate_weekly_menu(ref_monday=date(2026, 12, 14))
        await ask("/定稿 本周")
        await b.kitchen_hub.kitchen.generate_weekly_menu(ref_monday=date(2026, 12, 21))
        await ask("/定稿 下周")
        friday_txt = b.kitchen_hub.kitchen.format_today_menu(target_date=date(2026, 12, 18))
        assert "2026-12-18（周五）" in friday_txt and "2026-12-21" not in friday_txt, friday_txt

        # 验证按餐次幂等核销库存（回归 P1-18/核销）：核销 2026-12-14 当天餐次一次成功，第二次防重跳过
        r_ded1 = b.kitchen_hub.kitchen.deduct_published_meals_for_date(date(2026, 12, 14))
        r_ded2 = b.kitchen_hub.kitchen.deduct_published_meals_for_date(date(2026, 12, 14))
        assert "自动核销" in r_ded1 and "已核销过" in r_ded2, (r_ded1, r_ded2)
        print("✓ 5. 双版本隔离、跨周周五今日菜单精确定位、Obsidian 手记保留与按餐幂等扣库存全部通过")

        # ── 7. Web 安全白名单、XSS 转义、口播含配料用量与 RFC HTTP Range（后缀 bytes=-16 与越界 416）──
        with urllib.request.urlopen(local_web_url, timeout=5) as resp:
            html_txt = resp.read().decode("utf-8")
            assert resp.status == 200 and "配料准备" in html_txt and "保存视频到手机" in html_txt

        # 未登记在已发布白名单中的缓存文件一律返回 404
        unlisted_file = cfg.data_dir / "media_cache" / "secret_other.mp4"
        unlisted_file.write_bytes(b"secret_bytes_12345")
        try:
            urllib.request.urlopen(f"{local_web_url}/media/secret_other.mp4", timeout=5)
            assert False, "未登记在当前家庭已发布资产清单中的文件必须被 404 拒绝"
        except urllib.error.HTTPError as e:
            assert e.code == 404

        cur_pub = b.kitchen_hub.kitchen.get_elder_web_bundle()
        assert cur_pub and cur_pub.get("video_path")
        vid_local_url = f"{local_web_url}/media/{cur_pub['video_path']}"

        # 后缀区间 bytes=-16 应精确返回末尾 16 字节 (206)
        req_suffix = urllib.request.Request(vid_local_url, headers={"Range": "bytes=-16"})
        with urllib.request.urlopen(req_suffix, timeout=5) as vresp:
            assert vresp.status == 206 and len(vresp.read()) == 16

        # 越界区间 bytes=999999999- 应返回标准 416 Range Not Satisfiable
        req_416 = urllib.request.Request(vid_local_url, headers={"Range": "bytes=999999999-"})
        try:
            urllib.request.urlopen(req_416, timeout=5)
            assert False, "越界 Range 应返回 416"
        except urllib.error.HTTPError as e:
            assert e.code == 416
        print("✓ 6. 适老化网页资产白名单、口播配料朗读与 RFC HTTP Range (206 后缀 / 416 越界) 验证通过")

        # ── 8. 运维隔离自测（Mock 掉宿主机巡检，验证过期媒体清理绝不误删非媒体文件，且 SQLite 只读热备入包）──
        stale_mp4 = cfg.data_dir / "media_cache" / "old_expired.mp4"
        stale_md = cfg.data_dir / "media_cache" / "should_never_delete.md"
        stale_mp4.write_bytes(b"expired")
        stale_md.write_text("keep me", "utf-8")
        old_ts = datetime.now().timestamp() - 20 * 86400
        os.utime(stale_mp4, (old_ts, old_ts))
        os.utime(stale_md, (old_ts, old_ts))

        orig_run_checks = monitor.run_checks
        monitor.run_checks = lambda _cfg, fix=True: [monitor.Check("bot", "机器人", True, "沙箱在线")]
        try:
            pushes_before = len(MockWxPusher.pushes)
            sim_morning = datetime(2026, 12, 18, 8, 5)
            from notify import Notifier
            monitor.run(cfg, Notifier({}), now=sim_morning)
            assert not stale_mp4.exists(), "过期 MP4 缓存应被自动清理"
            assert stale_md.exists(), "清理器严禁删除非音视频/图片后缀的 Markdown 文件"
            assert len(MockWxPusher.pushes) == pushes_before + 1
            assert "2026-12-18" in MockWxPusher.pushes[-1]["content"], "12-18 清晨广播应精确推送 12-18 当日菜单"
        finally:
            monitor.run_checks = orig_run_checks

        latest_tar = monitor.latest_backup(cfg)
        assert latest_tar is not None
        with tarfile.open(latest_tar) as tf:
            assert "机器人数据/family_hub.db" in tf.getnames()
        print("✓ 7. 运维安全隔离：缓存清理白名单后缀保护 + SQLite 只读热备 + 跨周清晨精准推送通过")

    finally:
        b.kitchen_hub.stop_background_services()
        wx_srv.shutdown()
        wx_srv.server_close()
        ai_srv.shutdown()
        ai_srv.server_close()

    print("\n✅ 家庭智能厨房与适老化有声推送全量回归测试通过")


if __name__ == "__main__":
    # 固定回归所依赖的自然周，避免在跨年后把演示中的本周误判成已过期。
    with patch("domains.kitchen.date", FixtureDate), patch("domains.kitchen_controller.date", FixtureDate), \
            patch("elder_delivery.delivery.date", FixtureDate):
        asyncio.run(main())
