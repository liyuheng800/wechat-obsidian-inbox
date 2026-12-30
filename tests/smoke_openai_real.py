#!/usr/bin/env python3
"""按需触发的真实 OpenAI API 端到端集成烟雾测试（仅消耗几美分，绝不纳入常规离线套件）。

运行方式：
    arch -arm64 .venv/bin/python tests/smoke_openai_real.py

安全纪律：
- 仅在运行时从 ~/.kb-data/.openai_test_key 动态读取测试 Key；
- 严禁打印、落盘、写日志或提交真实 Key；
- 全局保持直连，仅给 openai_api 单独开启 use_system_proxy=True。
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ai_gateway.router import AdaptiveAIRouter  # noqa: E402
from ai_gateway.types import TaskProfile  # noqa: E402
from bot import SSL_CTX  # noqa: E402
from domains.family_assistant import FamilyAssistant  # noqa: E402
from domains.family_identity import Actor  # noqa: E402
from domains.family_intent import FamilyIntent  # noqa: E402
from domains.identity import IdentityService  # noqa: E402
from domains.kitchen import KitchenService  # noqa: E402
from domains.ledger import LedgerService  # noqa: E402
from domains.recipe_visuals import RecipeVisualLibrary  # noqa: E402
from domains.study_tasks import StudyTasksService, extract_clean_homework_items  # noqa: E402
from elder_delivery.media_pipeline import load_cjk_font  # noqa: E402
from storage.db import Database  # noqa: E402

KEY_FILE = Path("~/.kb-data/.openai_test_key").expanduser()


def _make_homework_image(path: Path) -> Path:
    """用 Pillow 现场绘制一张清晰中文老师作业通知图供 OpenAI Vision 真实识别。"""
    img = Image.new("RGB", (900, 520), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    f_title = load_cjk_font(40)
    f_body = load_cjk_font(34)
    draw.rectangle([(0, 0), (900, 90)], fill=(23, 107, 69))
    draw.text((36, 22), "今日家庭作业通知（三年级一班）", fill=(255, 255, 255), font=f_title)
    lines = [
        "1. 数学练习册第12页",
        "2. 语文背诵古诗静夜思",
        "3. 英语今天没有作业",
        "4. 完成后请家长在群里打卡，谢谢配合！",
    ]
    y = 135
    for line in lines:
        draw.text((48, y), line, fill=(20, 20, 20), font=f_body)
        y += 82
    img.save(str(path), format="PNG")
    return path


async def main() -> None:
    if not KEY_FILE.exists():
        raise SystemExit(f"未找到临时测试 Key 文件：{KEY_FILE}")
    api_key = KEY_FILE.read_text("utf-8").strip()
    if not api_key:
        raise SystemExit("测试 Key 文件为空")

    with tempfile.TemporaryDirectory(prefix="v31_openai_smoke_") as td:
        root = Path(td)
        vault = root / "vault"
        vault.mkdir()
        db = Database(root / "data", vault_dir=vault)
        ident = IdentityService(
            db,
            {"id": "home_smoke", "name": "联调小家"},
            [
                {"id": "me", "name": "我", "age_group": "adult", "role": "admin"},
                {"id": "wife", "name": "老婆", "age_group": "adult", "role": "co_admin"},
                {"id": "grandma", "name": "奶奶", "age_group": "elder", "role": "member"},
                {"id": "kid", "name": "宝宝", "age_group": "child", "child_age_years": 3, "role": "member"},
            ],
        )

        ai_cfg = {
            "policy": {
                "allow_api": True,
                "allow_remote_intent": True,
                "monthly_budget_usd": 10.0,
                "warn_budget_usd": 8.0,
                "per_call_budget_usd": 0.50,
            },
            "openai_api": {
                "enabled": True,
                "base_url": "https://api.openai.com/v1",
                "api_key": api_key,
                "use_system_proxy": True,
                "text_model": "gpt-5.4-mini",
                "vision_model": "gpt-4.1",
                "audio_model": "gpt-4o-mini-transcribe",
                "image_model": "gpt-image-2",
                "input_usd_per_million": 0.40,
                "output_usd_per_million": 1.60,
                "image_usd_per_call": 0.02,
                "price_version": "smoke-2026",
            },
            "local_ollama": {"enabled": False},
            "deepseek_api": {"enabled": False},
            "gemini_cli": {"enabled": False},
            "codex_cli": {"enabled": False},
        }
        router = AdaptiveAIRouter(db, ai_cfg=ai_cfg, ssl_ctx=SSL_CTX, use_proxy=False)
        kitchen = KitchenService(db, ident, router, vault)
        ledger = LedgerService(db, ident.household_id)
        study = StudyTasksService(db, ident.household_id)

        class _FakeHub:
            def __init__(self):
                self.db = db
                self.kitchen = kitchen
                self.identity = ident
                self.shopping = None

        intent = FamilyIntent(_FakeHub(), router, ledger, study, {"enabled": True})
        actor = Actor(
            household=ident.household_id,
            member="me",
            channel="weixin",
            account="u_me",
            owner=True,
            role="admin",
        )
        now = datetime(2026, 12, 15, 18, 0)

        # ── 1. Parallel Tool Calling 多意图 + 通用草稿修订（含“黄瓜送人”）──
        print("▶ [1/4] 真实 OpenAI Parallel Tool Calling 多意图解析 + 草稿修订...")
        res_multi = await intent.parse_with_tools(
            actor,
            "买了黄瓜2根和豆腐2盒花了18元，明晚我不吃",
            now,
        )
        assert res_multi and res_multi[0] == "actions", f"远程多意图解析失败：{res_multi}"
        actions = res_multi[1]
        kinds = {a["kind"] for a in actions}
        print(f"   识别到动作类型：{sorted(kinds)}（共 {len(actions)} 项）")
        assert "inventory" in kinds and "expense" in kinds and "attendance" in kinds, f"多意图不完整：{actions}"
        inv_act = next(a for a in actions if a["kind"] == "inventory")
        inv_names = {i["name"] for i in inv_act["items"]}
        assert "黄瓜" in inv_names and "豆腐" in inv_names, inv_act

        # 真实调用远程 Draft Patch 工具解析修订：“18块5，黄瓜送人了，其他照办”
        active_draft = {"request_id": "smoke123456", "actions": json.dumps(actions, ensure_ascii=False)}
        res_patch = await intent.parse_with_tools(
            actor,
            "18块5，黄瓜送人了，其他照办",
            now,
            active_draft=active_draft,
        )
        assert res_patch and res_patch[0] == "draft_patch", f"远程草稿修订解析失败：{res_patch}"
        patch_payload = res_patch[1]
        print(f"   远程修订补丁：{json.dumps(patch_payload, ensure_ascii=False)}")
        from types import SimpleNamespace
        patched, omitted = FamilyAssistant.apply_draft_patch_ops(SimpleNamespace(intent=intent), actions, patch_payload["ops"])
        assert patched is not None, f"补丁应用失败：{patch_payload}"
        p_inv = next(a for a in patched if a["kind"] == "inventory")
        p_exp = next(a for a in patched if a["kind"] == "expense")
        assert all(i["name"] != "黄瓜" for i in p_inv["items"]), f"黄瓜应已被剔除：{p_inv}"
        assert any(i["name"] == "豆腐" for i in p_inv["items"]), f"豆腐应被保留：{p_inv}"
        assert p_exp["amount_cents"] == 1850, f"金额应已改为 1850 分：{p_exp}"
        assert any(a["kind"] == "attendance" for a in patched), "明晚不吃排班应保留"
        print(f"   ✅ Parallel Tool Calling 多意图 + 通用草稿修订（移除：{omitted}，改价：18.50元）全部通过！")

        # ── 2. Vision 多模态作业图提取（gpt-4.1）──
        print("▶ [2/4] 真实 OpenAI Vision (gpt-4.1) 作业截图提取与废话过滤...")
        hw_img = _make_homework_image(root / "homework.png")
        vision_schema = {
            "type": "object",
            "required": ["lines"],
            "properties": {
                "lines": {"type": "array", "items": {"type": "string"}},
            },
        }
        v_task = TaskProfile(
            task_name="homework_ocr_smoke",
            privacy="standard",
            modality="vision",
            complexity="medium",
            latency_sla="interactive",
            json_schema=vision_schema,
        )
        v_res = await router.execute(
            v_task,
            "请准确提取图片中的所有中文作业通知文本行，按原样放进 JSON 的 lines 数组。",
            "请识别这张老师发的作业通知图片。",
            image_paths=[hw_img],
            allow_remote=True,
        )
        raw_lines = "\n".join(v_res.data.get("lines") or [])
        cleaned = extract_clean_homework_items(raw_lines)
        print(f"   提取并清洗后的作业任务：{json.dumps(cleaned, ensure_ascii=False)}")
        titles = " ".join(c["title"] for c in cleaned)
        assert "数学" in titles and "12" in titles, cleaned
        assert "静夜思" in titles or "古诗" in titles, cleaned
        assert "英语" not in titles and "打卡" not in titles, f"无效废话未过滤：{cleaned}"
        print("   ✅ OpenAI Vision 作业识别 + 废话过滤全部通过！")

        # ── 3. 1 张菜谱步骤图生成（gpt-image-2）与永久 WebP 本地缓存复用 ──
        print("▶ [3/4] 真实 OpenAI Image (gpt-image-2) 生成 1 张菜谱步骤图并验证永久缓存...")
        rvis = RecipeVisualLibrary(db, ai_router=router)
        step_res = await rvis.generate_step_image_with_ai(
            dish_name="清蒸鲈鱼",
            step_index=1,
            step_title="鲈鱼改刀抹薄盐，鱼肚塞姜片葱段",
            ingredients=["鲈鱼", "生姜", "小葱"],
            quality="low",
            size="1024x1024",
        )
        assert step_res["source"] == "ai_generated" and not step_res["cache_hit"], step_res
        webp_file = rvis.resolve_media_file(step_res["image_path"])
        assert webp_file and webp_file.exists() and webp_file.stat().st_size > 2000, webp_file
        # 验证为有效图像文件
        with Image.open(webp_file) as im:
            w, h = im.size
            assert w >= 256 and h >= 256, (w, h)
        # 第二次调用必须命中缓存且不再扣费
        step_res2 = await rvis.generate_step_image_with_ai(
            dish_name="清蒸鲈鱼",
            step_index=1,
            step_title="鲈鱼改刀抹薄盐，鱼肚塞姜片葱段",
            ingredients=["鲈鱼", "生姜", "小葱"],
        )
        assert step_res2["cache_hit"] is True
        print(f"   ✅ gpt-image-2 生成成功并转存 WebP ({webp_file.stat().st_size // 1024} KB, {w}x{h})，二次读取命中 $0 缓存！")

        # ── 4. 精确美元额度扣减与 0 密钥泄露校验 ──
        print("▶ [4/4] 校验 SQLite ai_attempts 美元额度账本与脱敏安全...")
        with db.read() as conn:
            rows = [dict(r) for r in conn.execute(
                """SELECT provider, requested_model, actual_model, task_name, status,
                          input_tokens, output_tokens, currency, estimate_micro, reserved_micro
                   FROM ai_attempts ORDER BY started_utc, seq"""
            ).fetchall()]
        total_usd = router.usage.monthly_spend(currency="USD")
        print(f"   本次共记录 {len(rows)} 条远程调用账单，精确累计花费：${total_usd:.6f} USD")
        for r in rows:
            cost_usd = float(r["estimate_micro"] if r["estimate_micro"] is not None else r["reserved_micro"]) / 1_000_000.0
            mdl = r["actual_model"] or r["requested_model"]
            print(f"     - {r['task_name']} | {mdl} | {r['status']} | in={r['input_tokens']} out={r['output_tokens']} | ${cost_usd:.6f} {r['currency']}")
        assert len(rows) >= 4, rows
        assert 0.001 < total_usd < 0.50, f"美元扣减异常：${total_usd}"
        # 严查数据库中绝无测试 Key 残留
        dump_str = json.dumps(rows, ensure_ascii=False)
        assert api_key not in dump_str and api_key[:12] not in dump_str, "严重安全错误：API Key 泄漏进账单表"
        print("   ✅ 美元额度桶精准扣减且 0 密钥泄露！")
        print(f"\n🎉 真实 OpenAI API 端到端集成烟雾测试 100% 通过！总计花费：${total_usd:.6f} USD")


if __name__ == "__main__":
    asyncio.run(main())
