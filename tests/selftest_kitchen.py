#!/usr/bin/env python3
"""
愿望 1（家庭一周智能菜单、三层可调排班、双级备货提醒、适老化超大字有声轮播 H5/短视频与全家广播推送）端到端离线自测。
运行：.venv/bin/python tests/selftest_kitchen.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bot  # noqa: E402
sys.modules.setdefault("bot", bot)
import monitor  # noqa: E402


class MockWxPusher(BaseHTTPRequestHandler):
    pushes = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        MockWxPusher.pushes.append(body)
        resp = json.dumps({"code": 1000, "msg": "处理成功", "success": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


def _build_fake_codex_planner(script_path: Path) -> Path:
    """模拟本地 Codex CLI：解析传入的排班餐位清单，按 Schema 返回完整一周菜单、局部换菜或冰箱识图 JSON。"""
    code = """#!/usr/bin/env python3
import json, re, sys, pathlib

args = sys.argv[1:]
prompt = sys.stdin.read()
out_file = args[args.index("-o") + 1] if "-o" in args else None

if "-i" in args:
    res = {
        "items": [
            {"name": "牛腩", "quantity": 500, "unit": "克", "storage_zone": "冷冻"},
            {"name": "菠菜", "quantity": 300, "unit": "克", "storage_zone": "冷藏"}
        ],
        "confidence": 0.96
    }
elif "换菜要求" in prompt:
    res = {
        "elder_kid_tip": "鲈鱼挑净鱼刺蒸软嫩，宝宝和老人优先吃鱼腹肉",
        "dishes": [
            {
                "name": "清蒸鲈鱼",
                "steps": ["鲈鱼改刀抹少许盐", "水开上锅大火蒸8分钟", "淋热油和少许低盐生抽"],
                "ingredients": [{"name": "鲈鱼", "quantity": 500, "unit": "克"}, {"name": "生姜", "quantity": 15, "unit": "克"}]
            },
            {
                "name": "蒜蓉西兰花",
                "steps": ["西兰花焯水1分钟", "蒜末少油爆香", "下锅快炒勾薄芡出锅"],
                "ingredients": [{"name": "西兰花", "quantity": 350, "unit": "克"}, {"name": "大蒜", "quantity": 15, "unit": "克"}]
            }
        ]
    }
else:
    # 解析所有排班行: - YYYY-MM-DD (周X) [meal_type/餐名]
    slots = re.findall(r"- (\\d{4}-\\d{2}-\\d{2}) \\([^)]+\\) \\[(breakfast|lunch|dinner)/", prompt)
    meals = []
    for idx, (m_date, m_type) in enumerate(slots):
        if m_type == "breakfast":
            meals.append({
                "meal_date": m_date,
                "meal_type": m_type,
                "elder_kid_tip": "鸡蛋煮熟切小块，小米粥熬软烂护胃",
                "dishes": [{
                    "name": "山药小米粥配水煮蛋",
                    "steps": ["小米山药加水慢熬25分钟", "鸡蛋冷水下锅煮8分钟", "温热盛出即可食用"],
                    "ingredients": [{"name": "鸡蛋", "quantity": 2, "unit": "个"}, {"name": "山药", "quantity": 150, "unit": "克"}]
                }]
            })
        elif idx == 1:
            # 周初优先消耗 Tier1 菠菜
            meals.append({
                "meal_date": m_date,
                "meal_type": m_type,
                "elder_kid_tip": "菠菜焯水去草酸切碎，方便宝宝和爷爷奶奶咀嚼",
                "dishes": [
                    {
                        "name": "番茄滑蛋",
                        "steps": ["番茄去皮切小丁炒出汁", "倒入蛋液小火推熟", "少盐出锅拌饭"],
                        "ingredients": [{"name": "番茄", "quantity": 2, "unit": "个"}, {"name": "鸡蛋", "quantity": 3, "unit": "个"}]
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
                        "steps": ["牛腩冷水焯水洗净", "加番茄土豆高压锅压25分钟", "先盛老幼清淡份再收汁"],
                        "ingredients": [
                            {"name": "牛腩", "quantity": 250, "unit": "克"},
                            {"name": "西红柿", "quantity": 1, "unit": "个"},
                            {"name": "土豆", "quantity": 200, "unit": "克"},
                            {"name": "小葱", "quantity": 10, "unit": "克"}
                        ]
                    }
                ]
            })
    res = {"nutrition_note": "周初优先消耗鲜菠菜，老幼同源分盛兼顾全家口味", "meals": meals}

txt = json.dumps(res, ensure_ascii=False)
if out_file:
    pathlib.Path(out_file).write_text(txt, "utf-8")
else:
    print(txt)
"""
    script_path.write_text(code, "utf-8")
    os.chmod(script_path, 0o755)
    return script_path


async def main():
    wx_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockWxPusher)
    threading.Thread(target=wx_srv.serve_forever, daemon=True).start()
    wxpusher_url = f"http://127.0.0.1:{wx_srv.server_port}/api/send/message"

    tmp = Path(tempfile.mkdtemp(prefix="kb_test_kitchen_"))
    vault = tmp / "知识库"
    vault.mkdir(parents=True)
    fake_codex = _build_fake_codex_planner(tmp / "fake-codex")

    cfg_txt = (ROOT / "config.example.toml").read_text("utf-8")
    cfg_txt = cfg_txt.replace('path = "~/知识库"', f'path = "{vault}"')
    cfg_txt = cfg_txt.replace('dir = "~/kb-backups"', f'dir = "{tmp / "backups"}"')
    cfg_txt = cfg_txt.replace('command = "codex"', f'command = "{fake_codex}"')
    # 关闭本地未运行的 ollama，强制离线 TTS 快速合成音频与短视频
    cfg_txt = cfg_txt.replace("[ai.local_ollama]\nenabled = true", "[ai.local_ollama]\nenabled = false")
    cfg_txt = cfg_txt.replace(
        'wxpusher_app_token = "填你的 WxPusher AT_xxx（未填则仅在微信回复菜单链接与本地合成视频）"',
        f'wxpusher_app_token = "AT_TEST_FAMILY"\nwxpusher_api_url = "{wxpusher_url}"\nprefer_offline_tts = true',
    )
    cfg_txt = cfg_txt.replace("wxpusher_topic_ids = []", "wxpusher_topic_ids = [8801]")
    cfg_path = tmp / "config.toml"
    cfg_path.write_text(cfg_txt, "utf-8")

    bot.BASE_DIR = monitor.BASE_DIR = tmp
    cfg = bot.Config(cfg_path)
    b = bot.Bot(cfg)
    b.kitchen_hub.start_background_services()

    async def ask(msg_text: str) -> str:
        r = b.command(msg_text, "me", datetime.now())
        assert r is not None, f"指令未被识别：{msg_text}"
        return await r if asyncio.iscoroutine(r) else r

    try:
        # ── 1. 家庭成员配置（新增爷爷 + 查看成年人/老人/儿童列表）──
        r_mem = await ask("/成员 设置 grandpa 爷爷 老人 痛风低嘌呤软烂")
        assert "爷爷（ID: grandpa）：👵 老人" in r_mem and "宝宝（ID: kid）：👶 儿童（3岁）" in r_mem, r_mem
        print("✓ 1. 家庭固定成员配置（支持成年人 / 老人 / 儿童与忌口扩展）")

        # ── 2. 三层可调三餐出席排班：动态修改长期默认模板 + 单次临时覆盖 ──
        r_sch1 = await ask("/排班 工作日午餐 奶奶,爷爷,宝宝 1荤1素1汤")
        assert "已更新【长期默认排班模板】" in r_sch1 and "奶奶、爷爷、宝宝" in r_sch1, r_sch1
        r_sch2 = await ask("/排班 周日晚餐 不做")
        assert "周日 · 晚餐" in r_sch2 and "跳过排菜" in r_sch2, r_sch2
        r_sch_view = await ask("/排班")
        assert "奶奶、爷爷、宝宝（3人）｜1荤1素1汤" in r_sch_view and "晚餐：不做/外出" in r_sch_view, r_sch_view

        # 单次临时覆盖：周三晚餐我加班不吃，不污染长期默认模板
        r_ov = await ask("/临时排班 周三晚餐 老婆,奶奶,爷爷,宝宝")
        assert "临时排班变动" in r_ov, r_ov
        print("✓ 2. 三餐出席排班：支持随时调整 7×3 长期默认模板各餐人员组成，并与单次临时覆盖解耦")

        # ── 3. 材料过少提醒 + 语音/拍照多模态食材录入 ──
        r_inv1 = await ask("食材：西红柿2个，鸡蛋4个")
        assert "现有食材偏少" in r_inv1, f"仅 2 种食材时应触发材料过少提醒：{r_inv1}"

        r_wait = await ask("/录入食材")
        assert "请直接发送" in r_wait
        fridge_photo = tmp / "fridge.png"
        Image.new("RGB", (120, 120), (240, 240, 240)).save(str(fridge_photo), format="PNG")
        r_photo = await b.kitchen_hub.handle_pending_or_media("me", image_paths=[fridge_photo])
        assert r_photo and "牛腩" in r_photo and "菠菜" in r_photo, r_photo
        assert (vault / "10-家庭共享/厨房与菜单/当前冰箱库存快照.md").exists()
        print("✓ 3. 食材库存录入：快速文本解析 + 拍冰箱多模态识图 + 材料过少主动备货预警")

        # ── 4. 生成一周菜单 + 保鲜期排期 + 精确差额备货清单 ──
        r_plan = await ask("/生成菜单 本周清淡养胃为主")
        assert "一周家庭菜单" in r_plan and "备货提醒" in r_plan and "差额备货清单" in r_plan, r_plan
        bundle = b.kitchen_hub.kitchen.get_plan_bundle()
        assert bundle is not None
        # 7天×3餐=21餐，因周日晚餐默认模板被我们改成了“不做”，应恰好生成 20 餐！
        assert len(bundle["items"]) == 20, f"周日晚餐设为不做后应排 20 餐，实际 {len(bundle['items'])}"
        wed_lunch = next(x for x in bundle["items"] if x["weekday_key"] == "wed" and x["meal_type"] == "lunch")
        assert wed_lunch["diners"] == ["奶奶", "爷爷", "宝宝"], wed_lunch["diners"]
        wed_dinner = next(x for x in bundle["items"] if x["weekday_key"] == "wed" and x["meal_type"] == "dinner")
        assert "我" not in wed_dinner["diners"], "周三晚餐临时覆盖应生效"
        # 验证同义词归一化差额计算：菜单里用了“番茄”和“西红柿”，库存已有 2 个西红柿，应合并抵扣
        tomato_buy = next((s for s in bundle["shopping"] if s["std_name"] == "西红柿"), None)
        assert tomato_buy is not None and tomato_buy["in_stock_qty"] > 0, bundle["shopping"]
        print("✓ 4. 两阶段混合排菜：准确遵循调整后的排班人员组成，同义词归一化精确计算差额备货单")

        # ── 5. 对话式局部换菜 -> 自动同步更新差额采购单 ──
        r_swap = await ask("/换菜 周三晚餐 换成清蒸鲈鱼和蒜蓉西兰花")
        assert "清蒸鲈鱼" in r_swap and "蒜蓉西兰花" in r_swap, r_swap
        r_shop = await ask("/采购单")
        assert "鲈鱼" in r_shop and "西兰花" in r_shop, f"换菜后差额采购单应自动加入鲈鱼与西兰花：{r_shop}"
        print("✓ 5. 对话式局部换菜并实时重算差额备货清单")

        # ── 6. 定稿发布 -> Obsidian 归档 + 适老化超大字有声轮播 H5 (含 206 Range & 404 防护) + MP4 视频合成 + WxPusher 全家自动广播 ──
        r_pub = await ask("/定稿")
        assert "已定稿发布" in r_pub and "/m/" in r_pub, r_pub
        assert len(MockWxPusher.pushes) == 1 and MockWxPusher.pushes[0]["topicIds"] == [8801], MockWxPusher.pushes

        # 校验 Obsidian Markdown 周菜单文件已生成且不把音视频塞进知识库
        plan_md_files = list((vault / "10-家庭共享/厨房与菜单/每周菜单").glob("*.md"))
        assert len(plan_md_files) == 1
        assert not list(vault.rglob("*.mp4")) and not list(vault.rglob("*.mp3")), "音视频严禁写入 Obsidian 同步目录"

        # 校验适老化 Web 服务安全性（错误 Token 必须 404）与正常渲染 + HTTP 206 Range 媒体流
        elder_url = b.kitchen_hub.elder_url()
        bad_url = elder_url.rsplit("/", 1)[0] + "/wrong-token"
        try:
            urllib.request.urlopen(bad_url, timeout=5)
            assert False, "错误 Token 必须被 404 拦截"
        except urllib.error.HTTPError as e:
            assert e.code == 404

        with urllib.request.urlopen(elder_url, timeout=5) as resp:
            html_txt = resp.read().decode("utf-8")
            assert resp.status == 200 and "点我听这顿做什么菜" in html_txt and "清蒸鲈鱼" in html_txt

        pub_bundle = b.kitchen_hub.kitchen.get_plan_bundle(prefer_published=True)
        assert pub_bundle and pub_bundle["items"][0]["audio_path"] and pub_bundle["items"][0]["image_path"]
        if pub_bundle.get("video_path"):
            vid_url = f"{elder_url}/media/{pub_bundle['video_path']}"
            req_range = urllib.request.Request(vid_url, headers={"Range": "bytes=0-127"})
            with urllib.request.urlopen(req_range, timeout=5) as vresp:
                chunk = vresp.read()
                assert vresp.status == 206 and len(chunk) == 128, (vresp.status, len(chunk))
            print("✓ 6. 适老化交付：超大字有声轮播 H5 + Capability Token 安全防护 + MP4 短视频 206 流式播放 + WxPusher Topic 全家自动广播")
        else:
            print("✓ 6. 适老化交付：超大字有声轮播 H5 + 语音与海报合成 + WxPusher Topic 全家自动广播")

        # ── 7. 运维巡检集成：SQLite 在线热备入包 + 14 天过期音视频自动清理 + 每日清晨自动广播今日菜单 ──
        stale_mp4 = cfg.data_dir / "media_cache" / "old_expired.mp4"
        stale_mp4.write_bytes(b"expired")
        old_ts = datetime.now().timestamp() - 20 * 86400
        os.utime(stale_mp4, (old_ts, old_ts))

        first_meal_date = date.fromisoformat(pub_bundle["items"][0]["meal_date"])
        sim_morning = datetime.combine(first_meal_date, datetime.min.time()).replace(hour=8, minute=5)
        from notify import Notifier
        monitor.run(cfg, Notifier({}), now=sim_morning)

        assert not stale_mp4.exists(), "超过 14 天的音视频缓存应被自动清理以保护 256GB 硬盘"
        assert len(MockWxPusher.pushes) == 2, "清晨巡检应自动向全家人微信推送今日三餐有声菜单卡片"
        latest_tar = monitor.latest_backup(cfg)
        assert latest_tar is not None
        with tarfile.open(latest_tar) as tf:
            assert "机器人数据/family_hub.db" in tf.getnames(), tf.getnames()
        print("✓ 7. 运维保障：SQLite 在线一致性热备入包 + 14天媒体缓存自动回收 + 清晨自动推送今日有声菜单")

    finally:
        b.kitchen_hub.stop_background_services()
        wx_srv.shutdown()

    print("\n✅ 家庭智能厨房与适老化有声推送全链路测试通过")


if __name__ == "__main__":
    asyncio.run(main())
