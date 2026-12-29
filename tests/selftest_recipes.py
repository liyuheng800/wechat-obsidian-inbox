"""本地菜谱、严格约束、库存事务、跨周预留和已购事实的无网络回归。"""
from __future__ import annotations

import asyncio
import copy
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ai_gateway.router import AdaptiveAIRouter
from ai_gateway.types import AIResult
from domains.identity import IdentityService
from domains.kitchen import KitchenService, to_base_amount, try_fast_parse_inventory_text
from domains.recipes import forbidden_term
from storage.db import Database


def item(name, qty, unit="克"):
    return {"name": name, "quantity": qty, "unit": unit}


def balances(k):
    return {(r["std_name"], r["unit"]): r["quantity"] for r in k.list_inventory()}


def check_inventory(k):
    for phrase, name, quantity, unit, zone in (
        ("十个", "鸡蛋", 10, "个", "冷藏"), ("6个", "鸡蛋", 6, "个", "冷藏"), ("两盒", "豆腐", 2, "盒", "冷藏"),
        ("一斤半", "牛肉", 1.5, "斤", "冷冻"), ("250毫升", "牛奶", 250, "毫升", "冷藏"),
        ("一把", "菠菜", 1, "把", "冷藏"), ("二十三枚", "鸡蛋", 23, "枚", "冷藏"),
    ):
        expected = [dict(item(name, quantity, unit), storage_zone=zone)]
        assert try_fast_parse_inventory_text(phrase + name) == expected
        assert try_fast_parse_inventory_text(name + phrase) == expected
    assert to_base_amount("鸡蛋", 10, "个") == (550, "克")
    assert to_base_amount("豆腐", 1, "盒") == (350, "克")
    assert to_base_amount("牛腩", 1, "袋") == (1, "袋")
    k.upsert_inventory_items([item("番茄", 1, "个"), item("菠菜", 300), item("面条", 1, "盒")])
    for _ in range(2):
        k.upsert_inventory_items([item("西红柿", 2, "个"), item("番茄", 360)], snapshot=True)
    assert balances(k) == {("西红柿", "克"): 360, ("菠菜", "克"): 300, ("面条", "盒"): 1}
    try:
        with k.db.tx() as conn:
            k.upsert_inventory_items([item("菠菜", 10)], conn=conn, snapshot=True)
            assert conn.execute("SELECT quantity FROM ingredients_inventory WHERE std_name='菠菜'").fetchone()[0] == 10
            raise RuntimeError("回滚")
    except RuntimeError:
        pass
    assert balances(k)[("菠菜", "克")] == 300
    with k.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM kitchen_stock_events WHERE balance=10").fetchone()[0] == 0
    for batch, reset in [([item("菠菜", 2)], True), ([item("菠菜", 2), item("菠菜", 3)], False)]:
        try:
            k.upsert_inventory_items(batch, snapshot=True, replace_all=reset)
        except ValueError:
            pass
        else:
            raise AssertionError("不允许隐式清空冰箱或猜测冲突的盘点数量")
    assert balances(k)[("菠菜", "克")] == 300


def seed_plan(k, week, status, quantity):
    key = k.week_key_for_monday(week)
    uid = k.make_plan_uid(key, status)
    with k.db.tx() as conn:
        conn.execute("""INSERT INTO meal_plans
            (id, household_id, week_key, week_start, week_end, status, plan_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, '{}', ?)""",
                     (uid, k.hid, key, week.isoformat(), (week + timedelta(days=6)).isoformat(),
                      status, k.db.now_iso()))
        dishes = [{"name": "番茄", "ingredients": [item("番茄", quantity)], "steps": ["炖熟"]}]
        conn.execute("""INSERT INTO meal_plan_items
            (plan_id, meal_date, weekday_key, meal_type, diners_json, spec, dishes_json)
            VALUES (?, ?, 'mon', 'lunch', '[]', '', ?)""", (uid, week.isoformat(), json.dumps(dishes)))
        k._recompute_shopping_list(conn, uid)
    return uid


def check_reservations(k, monday):
    next_week = monday + timedelta(days=7)
    # 先排远期，再发布前一周，后续周净缺口随实际占用立即更新。
    later = seed_plan(k, next_week, "published", 300)
    later_draft = seed_plan(k, next_week, "draft", 400)
    earlier_draft = seed_plan(k, monday, "draft", 600)
    assert not k.get_plan_bundle(later)["shopping"]
    assert k.get_plan_bundle(earlier_draft)["shopping"][0]["to_buy_qty"] == 240
    earlier = seed_plan(k, monday, "published", 240)
    def row(uid):
        return k.get_plan_bundle(uid)["shopping"][0]
    assert row(later)["in_stock_qty"] == 120 and row(later)["to_buy_qty"] == 180
    assert row(later_draft)["to_buy_qty"] == 280
    assert "周一午餐" in row(later)["buy_timing"]
    assert row(later)["first_shortage_date"] == next_week.isoformat()
    assert balances(k)[("西红柿", "克")] == 360
    with k.db.tx() as conn:
        conn.execute("UPDATE shopping_list_items SET is_bought=1 WHERE plan_id=?", (later,))
    k.upsert_inventory_items([item("西红柿", 30)])
    assert row(later)["to_buy_qty"] == 150 and row(later)["is_bought"] == 1
    assert row(later_draft)["to_buy_qty"] == 250
    assert "自动核销" in k.deduct_published_meals_for_date(monday)
    assert "已核销过" in k.deduct_published_meals_for_date(monday)
    assert not k.get_plan_bundle(earlier)["shopping"]
    assert not k.get_plan_bundle(earlier_draft)["shopping"]
    assert row(later)["to_buy_qty"] == 150, "核销后不能再次预留"
    k.upsert_inventory_items([item("番茄", 300)], snapshot=True)
    assert not k.get_plan_bundle(later)["shopping"]
    k.upsert_inventory_items([item("番茄", 90)], snapshot=True)
    assert row(later)["to_buy_qty"] == 210 and row(later)["is_bought"] == 1
    with k.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM kitchen_stock_events WHERE action='add' AND quantity=30").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM kitchen_purchase_marks").fetchone()[0] == 1


async def check_templates(k, monday):
    assert "待确认草稿" in await k.generate_weekly_menu(ref_monday=monday)
    bundle = k.get_plan_bundle()
    assert len(bundle["items"]) == 21 and bundle["shopping"]
    assert k.validate_bundle(bundle) is None
    assert k.ai.plan_candidates.await_count == 0
    check = k._build_menu_domain_validator(k.identity.resolve_week_schedule(monday))
    for change in ("重复", "漏排", "额外", "负数", "无穷", "空单位", "空步骤"):
        meals = copy.deepcopy(bundle["items"])
        first = meals[0]["dishes"][0]
        if change == "重复":
            meals.append(meals[0])
        elif change == "漏排":
            meals.pop()
        elif change == "额外":
            meals[0]["meal_type"] = "夜宵"
        elif change in ("负数", "无穷"):
            first["ingredients"][0]["quantity"] = -1 if change == "负数" else float("inf")
        elif change == "空单位":
            first["ingredients"][0]["unit"] = "  "
        else:
            first["steps"] = [" "]
        assert check({"meals": meals}), change
    before = bundle["items"]
    unsupported = await k.swap_single_meal("周三晚餐", "换成火星特供菜")
    assert "保留" in unsupported and k.get_plan_bundle()["items"] == before
    swapped = await k.swap_single_meal("周三晚餐", "换成番茄炒蛋")
    assert "新菜品" in swapped and "番茄炒蛋" in swapped, swapped
    assert k.validate_bundle(k.get_plan_bundle()) is None
    k.identity.upsert_member("kid", "孩子", "child", allergies=["鸡蛋", "花生", "海鲜", "土豆"])
    assert "禁用" in k.validate_bundle(k.get_plan_bundle())
    kid = k.identity.members_map()["kid"]
    for example in ("花生油", "虾仁豆腐", "鲈鱼", "蒸蛋", "马铃薯"):
        assert forbidden_term(kid, example), example
    assert "保留" in await k.swap_single_meal("周三晚餐", "换成番茄炒蛋")
    assert k.identity.set_date_override(monday, "dinner", "不做")[0]
    k.upsert_inventory_items([item("菠菜", 500), item("鸡胸肉", 500), item("面条", 400),
                              item("私密原文不允许进入建议", 8)])
    k.ai.policy.update(meal_candidates=True)
    k.ai.plan_candidates.return_value = AIResult({"suggestions": ["未知食材组合", "菠菜鸡丝面"]}, "test", 0)
    report = await k.generate_weekly_menu(ref_monday=monday)
    assert "本地家常模板" in report and "未知食材组合" not in report, report
    k.ai.plan_candidates.assert_awaited_once_with(kind="meals", ingredients=["菠菜", "面条", "鸡胸肉"], servings=3)
    updated = k.get_plan_bundle()
    assert len(updated["items"]) == 20 and k.validate_bundle(updated) is None
    assert updated["items"][0]["dishes"][0]["name"] == "菠菜鸡丝面"
    k.identity.upsert_member("kid", "孩子", "child", allergies=["蛋", "奶", "米", "面条", "燕麦"])
    missing = await k.generate_weekly_menu(ref_monday=monday)
    assert "早餐" in missing and "原计划保留" in missing, missing
    assert k.get_plan_bundle()["items"] == updated["items"], "无解时不可覆盖原菜单"


async def check_trial_week(db, root, monday):
    # 手机复测的两人排班。工作日午餐只有孩子，其余餐次两人。
    identity = IdentityService(db, {"id": "trial"}, [
        dict(id="me", name="甲", role="admin", age_group="adult"),
        dict(id="kid", name="乙", role="profile_only", age_group="child"),
    ])
    ai = AdaptiveAIRouter(db, providers=[])
    ai.policy.update(template_weekly_menu=True)
    k = KitchenService(db, identity, ai, root / "trial")
    k.upsert_inventory_items([item("鸡蛋", 6, "个"), item("豆腐", 2, "盒")], snapshot=True)
    preview = await k.generate_weekly_menu(ref_monday=monday)
    plan = k.get_plan_bundle()
    assert k.validate_bundle(plan) is None and len(plan["items"]) == 21
    previous = set()
    for meal in plan["items"]:
        names = [i["name"] for dish in meal["dishes"] for i in dish["ingredients"]]
        assert len(set(names)) == len(names), (meal["meal_date"], names)
        assert not previous.intersection(names), (meal["meal_date"], previous, names)
        previous = set(names)
    rows = plan["shopping"]
    assert len(rows) >= 15 and "待买" in preview, preview
    pages = [k.format_shopping_list(rows, 1, week_start=plan["week_start"])]
    while "下一页" in pages[-1]:
        pages.append(k.format_shopping_list(rows, len(pages) + 1, week_start=plan["week_start"]))
    assert len(pages) >= 2 and "/采购单 下周 2" in pages[0] and "下一页" not in pages[-1]
    assert any("已抵6个" in p for p in pages)
    assert all(
        sum(p.count("\n· " + r["std_name"] + ("" if r.get("is_staple_check") else " ")) for p in pages) == 1
        for r in rows
    )
    # V3.1 单一真源：鸡蛋 6个=330克，豆腐 2盒=700克
    assert balances(k) == {("鸡蛋", "克"): 330, ("豆腐", "克"): 700}


async def main():
    with TemporaryDirectory(prefix="kitchen_recipes_") as raw:
        root = Path(raw)
        db = Database(root / "data")
        router = AdaptiveAIRouter(db, providers=[])
        router.plan_candidates = AsyncMock()
        k = KitchenService(db, IdentityService(db), router, root / "vault")
        monday = k.target_monday(week_hint="下周")
        check_inventory(k)
        check_reservations(k, monday)
        await check_trial_week(db, root, monday)
        second = KitchenService(db, IdentityService(db, {"id": "second"}), router, root / "other")
        assert not second.list_inventory()
        assert k.validate_bundle({"household_id": "second"})
        await check_templates(second, monday)
        assert balances(k)[("西红柿", "克")] == 90
    print("✓ 本地 21 餐及禁用项、换菜回退、外发字段隔离、局部盘点、跨周预留与实购记录通过")


if __name__ == "__main__":
    asyncio.run(main())
