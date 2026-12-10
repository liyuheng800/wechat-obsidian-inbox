from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ai_gateway.router import AdaptiveAIRouter
from ai_gateway.types import TaskProfile
from domains.identity import (
    CN_TO_MEAL,
    CN_TO_WEEKDAY,
    MEAL_CN,
    MEAL_TYPES,
    WEEKDAY_CN,
    WEEKDAYS,
    IdentityService,
    ResolvedMealSlot,
)
from storage.db import Database

# 同义词标准归一化字典，确保库存扣减与菜谱需求算术 100% 对齐
INGREDIENT_SYNONYMS: Dict[str, str] = {
    "番茄": "西红柿",
    "洋柿子": "西红柿",
    "马铃薯": "土豆",
    "洋芋": "土豆",
    "花菜": "菜花",
    "有机花菜": "菜花",
    "鸡翅中": "鸡中翅",
    "翅中": "鸡中翅",
    "青虾": "鲜虾",
    "大虾": "鲜虾",
    "基围虾": "鲜虾",
    "冻虾仁": "虾仁",
    "青菜": "上海青",
    "小油菜": "上海青",
    "鸡子": "鸡蛋",
    "土鸡蛋": "鸡蛋",
    "蒜头": "大蒜",
    "老姜": "生姜",
    "姜": "生姜",
    "葱": "小葱",
    "香葱": "小葱",
}

# 常备辅料与基础调味品（不计入主菜缺口刷屏，单独列在采购单底部「常备辅料核对区」）
STAPLE_SEASONINGS = {
    "小葱", "大葱", "生姜", "大蒜", "香菜", "小米辣", "干辣椒",
    "盐", "食盐", "生抽", "老抽", "酱油", "蚝油", "料酒", "醋", "香醋", "陈醋",
    "白糖", "冰糖", "淀粉", "玉米淀粉", "食用油", "香油", "芝麻油", "番茄酱", "黑胡椒",
}

# 保鲜期与超市分区知识库：(category, aisle_category, freshness_tier, default_storage, approx_grams_per_unit)
INGREDIENT_CATALOG: Dict[str, Tuple[str, str, int, str, float]] = {
    # Tier 1: 1~2 天优先消耗的鲜叶菜与鲜活水产、嫩豆制品
    "菠菜": ("绿叶蔬菜", "🥬 鲜蔬菌菇区", 1, "冷藏", 300.0),
    "生菜": ("绿叶蔬菜", "🥬 鲜蔬菌菇区", 1, "冷藏", 300.0),
    "油麦菜": ("绿叶蔬菜", "🥬 鲜蔬菌菇区", 1, "冷藏", 300.0),
    "上海青": ("绿叶蔬菜", "🥬 鲜蔬菌菇区", 1, "冷藏", 300.0),
    "小白菜": ("绿叶蔬菜", "🥬 鲜蔬菌菇区", 1, "冷藏", 300.0),
    "空心菜": ("绿叶蔬菜", "🥬 鲜蔬菌菇区", 1, "冷藏", 300.0),
    "茼蒿": ("绿叶蔬菜", "🥬 鲜蔬菌菇区", 1, "冷藏", 300.0),
    "韭菜": ("绿叶蔬菜", "🥬 鲜蔬菌菇区", 1, "冷藏", 250.0),
    "鲈鱼": ("肉禽水产", "🥩 肉禽水产区", 1, "冷藏", 500.0),
    "鳕鱼": ("肉禽水产", "🥩 肉禽水产区", 1, "冷冻", 300.0),
    "鲜虾": ("肉禽水产", "🥩 肉禽水产区", 1, "冷藏", 400.0),
    "鲫鱼": ("肉禽水产", "🥩 肉禽水产区", 1, "冷藏", 450.0),
    "豆腐": ("蛋奶豆制", "🥚 蛋奶豆制品区", 1, "冷藏", 350.0),
    "嫩豆腐": ("蛋奶豆制", "🥚 蛋奶豆制品区", 1, "冷藏", 350.0),
    # Tier 2: 3~4 天瓜茄菌菇与冷鲜肉
    "西红柿": ("瓜茄菌菇", "🥬 鲜蔬菌菇区", 2, "冷藏", 180.0),
    "黄瓜": ("瓜茄菌菇", "🥬 鲜蔬菌菇区", 2, "冷藏", 200.0),
    "西兰花": ("瓜茄菌菇", "🥬 鲜蔬菌菇区", 2, "冷藏", 350.0),
    "菜花": ("瓜茄菌菇", "🥬 鲜蔬菌菇区", 2, "冷藏", 400.0),
    "茄子": ("瓜茄菌菇", "🥬 鲜蔬菌菇区", 2, "冷藏", 250.0),
    "青椒": ("瓜茄菌菇", "🥬 鲜蔬菌菇区", 2, "冷藏", 100.0),
    "香菇": ("瓜茄菌菇", "🥬 鲜蔬菌菇区", 2, "冷藏", 200.0),
    "金针菇": ("瓜茄菌菇", "🥬 鲜蔬菌菇区", 2, "冷藏", 200.0),
    "四季豆": ("瓜茄菌菇", "🥬 鲜蔬菌菇区", 2, "冷藏", 300.0),
    "冬瓜": ("瓜茄菌菇", "🥬 鲜蔬菌菇区", 2, "冷藏", 500.0),
    "猪肉": ("肉禽水产", "🥩 肉禽水产区", 2, "冷藏", 500.0),
    "里脊肉": ("肉禽水产", "🥩 肉禽水产区", 2, "冷藏", 350.0),
    "肉末": ("肉禽水产", "🥩 肉禽水产区", 2, "冷藏", 300.0),
    "排骨": ("肉禽水产", "🥩 肉禽水产区", 2, "冷藏", 500.0),
    "鸡胸肉": ("肉禽水产", "🥩 肉禽水产区", 2, "冷藏", 300.0),
    "鸡腿": ("肉禽水产", "🥩 肉禽水产区", 2, "冷藏", 220.0),
    # Tier 3: 5~7 天耐放根茎菜、冷冻肉禽水产与蛋奶主食
    "土豆": ("根茎耐储", "🥬 鲜蔬菌菇区", 3, "常温/冷藏", 200.0),
    "胡萝卜": ("根茎耐储", "🥬 鲜蔬菌菇区", 3, "冷藏", 150.0),
    "山药": ("根茎耐储", "🥬 鲜蔬菌菇区", 3, "常温/冷藏", 350.0),
    "大白菜": ("根茎耐储", "🥬 鲜蔬菌菇区", 3, "冷藏", 800.0),
    "娃娃菜": ("根茎耐储", "🥬 鲜蔬菌菇区", 3, "冷藏", 400.0),
    "洋葱": ("根茎耐储", "🥬 鲜蔬菌菇区", 3, "常温", 200.0),
    "南瓜": ("根茎耐储", "🥬 鲜蔬菌菇区", 3, "常温", 500.0),
    "白萝卜": ("根茎耐储", "🥬 鲜蔬菌菇区", 3, "冷藏", 500.0),
    "玉米": ("根茎耐储", "🥬 鲜蔬菌菇区", 3, "冷藏", 250.0),
    "牛腩": ("肉禽水产", "🥩 肉禽水产区", 3, "冷冻", 500.0),
    "牛肉": ("肉禽水产", "🥩 肉禽水产区", 3, "冷冻", 400.0),
    "肥牛": ("肉禽水产", "🥩 肉禽水产区", 3, "冷冻", 350.0),
    "鸡中翅": ("肉禽水产", "🥩 肉禽水产区", 3, "冷冻", 400.0),
    "虾仁": ("肉禽水产", "🥩 肉禽水产区", 3, "冷冻", 250.0),
    "巴沙鱼": ("肉禽水产", "🥩 肉禽水产区", 3, "冷冻", 350.0),
    "鸡蛋": ("蛋奶豆制", "🥚 蛋奶豆制品区", 3, "冷藏", 55.0),
    "牛奶": ("蛋奶豆制", "🥚 蛋奶豆制品区", 3, "冷藏", 250.0),
}

SPICY_KEYWORDS = ("麻辣", "水煮", "剁椒", "辣子", "香辣", "酸辣", "小米辣", "尖椒", "虎皮青椒")
SAFE_SPLIT_KEYWORDS = ("先盛", "分盛", "不放辣", "免辣", "盛出", "单独", "清淡份", "宝宝份")

INVENTORY_EXTRACT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "required": ["items", "confidence"],
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "quantity", "unit"],
                "properties": {
                    "name": {"type": "string"},
                    "quantity": {"type": "number"},
                    "unit": {"type": "string"},
                    "storage_zone": {"type": "string"},
                },
            },
        },
        "confidence": {"type": "number"},
    },
}

MENU_PLAN_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "required": ["meals", "nutrition_note"],
    "properties": {
        "nutrition_note": {"type": "string"},
        "meals": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["meal_date", "meal_type", "dishes"],
                "properties": {
                    "meal_date": {"type": "string"},
                    "meal_type": {"type": "string"},
                    "elder_kid_tip": {"type": "string"},
                    "dishes": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["name", "steps", "ingredients"],
                            "properties": {
                                "name": {"type": "string"},
                                "steps": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "ingredients": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "required": ["name", "quantity", "unit"],
                                        "properties": {
                                            "name": {"type": "string"},
                                            "quantity": {"type": "number"},
                                            "unit": {"type": "string"},
                                        },
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
    },
}

SINGLE_MEAL_SWAP_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "required": ["dishes", "elder_kid_tip"],
    "properties": {
        "elder_kid_tip": {"type": "string"},
        "dishes": MENU_PLAN_SCHEMA["properties"]["meals"]["items"]["properties"]["dishes"],
    },
}


def normalize_ingredient_name(raw: str) -> str:
    s = re.sub(r"[（）()\[\]【】\s]+", "", (raw or "").strip())
    for prefix in ("新鲜", "冷冻", "冰鲜", "有机", "精选", "鲜活"):
        if s.startswith(prefix) and len(s) > len(prefix):
            s = s[len(prefix):]
    return INGREDIENT_SYNONYMS.get(s, s)


def classify_ingredient(std_name: str) -> Tuple[str, str, int, str, float]:
    if std_name in INGREDIENT_CATALOG:
        return INGREDIENT_CATALOG[std_name]
    if std_name in STAPLE_SEASONINGS:
        return ("常备调料", "🧂 常备辅料核对区", 3, "常温", 20.0)
    # 启发式兜底分类
    if any(k in std_name for k in ("菜", "苗", "叶", "笋", "芹")):
        return ("绿叶蔬菜", "🥬 鲜蔬菌菇区", 1, "冷藏", 300.0)
    if any(k in std_name for k in ("鱼", "虾", "蟹", "贝", "蛤")):
        return ("肉禽水产", "🥩 肉禽水产区", 1, "冷藏", 400.0)
    if any(k in std_name for k in ("肉", "牛", "羊", "猪", "鸡", "鸭", "排", "翅", "腿")):
        return ("肉禽水产", "🥩 肉禽水产区", 2, "冷藏/冷冻", 400.0)
    if any(k in std_name for k in ("蛋", "奶", "豆", "腐")):
        return ("蛋奶豆制", "🥚 蛋奶豆制品区", 2, "冷藏", 250.0)
    if any(k in std_name for k in ("米", "面", "粉", "馒头", "包", "饺", "粥", "燕麦")):
        return ("主食粮油", "🍚 主食干货区", 3, "常温/冷冻", 200.0)
    return ("瓜茄菌菇", "🥬 鲜蔬菌菇区", 2, "冷藏", 250.0)


def to_grams(std_name: str, qty: float, unit: str) -> Tuple[float, str]:
    """将常见厨房单位统一折算为可做加减法的基准量，返回 (基准数值, 基准单位 '克' 或 '个')。"""
    u = (unit or "份").strip().lower()
    _, _, _, _, approx_g = classify_ingredient(std_name)
    if u in ("g", "克"):
        return float(qty), "克"
    if u in ("kg", "千克", "公斤"):
        return float(qty) * 1000.0, "克"
    if u in ("斤",):
        return float(qty) * 500.0, "克"
    if u in ("两",):
        return float(qty) * 50.0, "克"
    if std_name == "鸡蛋" and u in ("个", "颗", "只", "枚"):
        return float(qty), "个"
    if u in ("个", "颗", "根", "把", "盒", "块", "条", "袋", "包", "份", "碗", "只", "片"):
        return float(qty) * approx_g, "克"
    return float(qty) * approx_g, "克"


def format_human_qty(std_name: str, base_val: float, base_unit: str) -> Tuple[float, str]:
    """将差额克数友好展示为买菜直观单位（例如 鸡蛋 6 个，鲈鱼 1 条/500克）。"""
    if base_unit == "个":
        import math
        return float(max(1, math.ceil(base_val - 1e-6))), "个"
    # 四舍五入到 50 克精度，至少 100 克
    rounded = max(100.0, round(base_val / 50.0) * 50.0)
    return rounded, "克"


CN_NUM_MAP = {
    "半": 0.5, "一": 1.0, "二": 2.0, "两": 2.0, "三": 3.0, "四": 4.0,
    "五": 5.0, "六": 6.0, "七": 7.0, "八": 8.0, "九": 9.0, "十": 10.0,
}


def try_fast_parse_inventory_text(text: str) -> Optional[List[Dict[str, Any]]]:
    """
    Tier 0 零模型快速食材文本解析器：
    支持如 '牛腩500克，西红柿4个，一把菠菜，两块鸡胸肉，冷冻虾仁1盒'。
    若句子结构过于口语复杂无法把握，返回 None 交由自适应 AI 网关解析。
    """
    cleaned = re.sub(r"^(食材|库存|加菜|买菜|冰箱里还有|冰箱还有|家里还有)[：:\s]*", "", text.strip())
    if not cleaned:
        return None
    parts = [p.strip() for p in re.split(r"[,，、;；\n]+", cleaned) if p.strip()]
    if not parts:
        return None

    parsed: List[Dict[str, Any]] = []
    unit_pat = r"(千克|公斤|kg|克|g|斤|两|个|颗|根|把|盒|块|条|袋|包|份|只|枚)"
    for seg in parts:
        zone = "冷冻" if ("冷冻" in seg or "冻" in seg) else "冷藏"
        s = re.sub(r"^(冷冻室有|冷藏室有|还有|有)", "", seg).strip()

        # 模式 A: 食材名 + 数字 + 单位（如 牛腩500克 / 西红柿 4个）
        m1 = re.fullmatch(rf"([\u4e00-\u9fa5A-Za-z]+?)\s*(\d+(?:\.\d+)?)\s*{unit_pat}", s, re.I)
        if m1:
            parsed.append({"name": m1.group(1), "quantity": float(m1.group(2)), "unit": m1.group(3), "storage_zone": zone})
            continue

        # 模式 B: 数字/中文数字 + 单位 + 食材名（如 4个西红柿 / 两块牛腩 / 半颗大白菜 / 一把菠菜）
        m2 = re.fullmatch(rf"(\d+(?:\.\d+)?|[半一二两三四五六七八九十])\s*{unit_pat}(?:的)?\s*([\u4e00-\u9fa5A-Za-z]+)", s, re.I)
        if m2:
            raw_n = m2.group(1)
            qty = CN_NUM_MAP[raw_n] if raw_n in CN_NUM_MAP else float(raw_n)
            parsed.append({"name": m2.group(3), "quantity": qty, "unit": m2.group(2), "storage_zone": zone})
            continue

        # 模式 C: 纯短食材词（2~4个汉字，不含动词句式，默认 1 份）
        if re.fullmatch(r"[\u4e00-\u9fa5]{2,5}", s) and not any(v in s for v in ("今天", "明天", "买了", "吃了", "怎么")):
            parsed.append({"name": s, "quantity": 1.0, "unit": "份", "storage_zone": zone})
            continue

        # 只要有一个分句超出确定性模式，交由 AI 语义解析保证准确率
        return None

    return parsed if parsed else None


class KitchenService:
    """智能厨房核心服务：食材库存管理、两阶段混合一周排菜、双级备货提醒、对话换菜与定稿编排。"""

    def __init__(
        self,
        db: Database,
        identity: IdentityService,
        ai_router: AdaptiveAIRouter,
        vault_root: Path,
    ):
        self.db = db
        self.identity = identity
        self.ai = ai_router
        self.vault_root = Path(vault_root).expanduser()

    @property
    def hid(self) -> str:
        return self.identity.household_id

    # ───────────────────────── 1. 冰箱食材库存管理 ─────────────────────────

    def upsert_inventory_items(self, items: Sequence[Dict[str, Any]], replace_all: bool = False) -> List[Dict[str, Any]]:
        now = self.db.now_iso()
        saved: List[Dict[str, Any]] = []
        with self.db.tx() as conn:
            if replace_all:
                conn.execute(
                    "DELETE FROM ingredients_inventory WHERE household_id = ? AND status = 'in_stock'",
                    (self.hid,),
                )
            for it in items:
                raw_name = str(it.get("name") or "").strip()
                if not raw_name:
                    continue
                std_name = normalize_ingredient_name(raw_name)
                cat, _, tier, def_zone, _ = classify_ingredient(std_name)
                qty = float(it.get("quantity") or 1.0)
                unit = str(it.get("unit") or "份").strip() or "份"
                zone = str(it.get("storage_zone") or def_zone).strip() or def_zone

                existing = conn.execute(
                    """SELECT id, quantity, unit FROM ingredients_inventory
                       WHERE household_id = ? AND std_name = ? AND status = 'in_stock'""",
                    (self.hid, std_name),
                ).fetchone()
                if existing and not replace_all:
                    if existing["unit"] == unit:
                        new_qty = round(float(existing["quantity"]) + qty, 2)
                        new_unit = unit
                    else:
                        g1, u1 = to_grams(std_name, float(existing["quantity"]), existing["unit"])
                        g2, u2 = to_grams(std_name, qty, unit)
                        if u1 == u2:
                            new_qty, new_unit = round(g1 + g2, 1), u1
                        else:
                            new_qty, new_unit = qty, unit
                    conn.execute(
                        """UPDATE ingredients_inventory
                           SET raw_name = ?, quantity = ?, unit = ?, category = ?, freshness_tier = ?,
                               storage_zone = ?, updated_at = ?
                           WHERE id = ?""",
                        (raw_name, new_qty, new_unit, cat, tier, zone, now, existing["id"]),
                    )
                    saved.append({"std_name": std_name, "quantity": new_qty, "unit": new_unit, "tier": tier})
                else:
                    conn.execute(
                        """INSERT OR REPLACE INTO ingredients_inventory(
                           household_id, std_name, raw_name, category, quantity, unit,
                           freshness_tier, storage_zone, status, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'in_stock', ?)""",
                        (self.hid, std_name, raw_name, cat, qty, unit, tier, zone, now),
                    )
                    saved.append({"std_name": std_name, "quantity": qty, "unit": unit, "tier": tier})
        return saved

    async def ingest_inventory(
        self,
        text: str = "",
        image_paths: Optional[List[Path]] = None,
        replace_all: bool = False,
    ) -> str:
        """多模态录入库存食材：优先走 Tier 0 快速解析，复杂自然语言或冰箱/小票照片自动走自适应 AI 路由。"""
        items: Optional[List[Dict[str, Any]]] = None
        used_provider = "fast_rule"

        if text and not image_paths:
            items = try_fast_parse_inventory_text(text)

        if items is None:
            is_vision = bool(image_paths)
            task = TaskProfile(
                task_name="inventory_extract",
                modality="vision" if is_vision else "text",
                complexity="medium" if is_vision else "low",
                latency_sla="interactive",
                json_schema=INVENTORY_EXTRACT_SCHEMA,
            )
            sys_prompt = (
                "你是家庭厨房食材盘点助手。请从用户的语音转写文本、冰箱照片或买菜订单截图中提取所有食材，"
                "标准化名称（如西红柿、土豆、牛腩、菠菜），给出合理估算数量与常用中文单位（克、个、把、盒、条），"
                "判断存放位置（冷藏/冷冻/常温），并输出 0~1 的 confidence。"
            )
            u_prompt = text.strip() or "请识别图片中的所有食材及估算分量。"
            res = await self.ai.execute(task, sys_prompt, u_prompt, image_paths=image_paths)
            items = res.data.get("items") or []
            used_provider = res.provider_id

        if not items:
            return "未识别到具体食材，请重试（例如：`食材：牛腩500克，西红柿4个，菠菜1把` 或拍冰箱照片）。"

        saved = self.upsert_inventory_items(items, replace_all=replace_all)
        mode_str = "已重置并录入" if replace_all else "已补充入库"
        via = "" if used_provider == "fast_rule" else f"（由 {used_provider} 识别）"
        return f"✓ {mode_str} {len(saved)} 种食材{via}！\n\n" + self.format_inventory_summary()

    def clear_inventory(self, target_name: str = "") -> str:
        with self.db.tx() as conn:
            if target_name.strip():
                std = normalize_ingredient_name(target_name)
                cur = conn.execute(
                    "DELETE FROM ingredients_inventory WHERE household_id = ? AND std_name = ?",
                    (self.hid, std),
                )
                if cur.rowcount:
                    return f"✓ 已从库存移除：{std}"
                return f"库存中没有找到：{std}"
            conn.execute("DELETE FROM ingredients_inventory WHERE household_id = ?", (self.hid,))
        return "✓ 已清空当前冰箱食材库存。"

    def list_inventory(self) -> List[Dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                """SELECT * FROM ingredients_inventory
                   WHERE household_id = ? AND status = 'in_stock'
                   ORDER BY freshness_tier ASC, category ASC, std_name ASC""",
                (self.hid,),
            ).fetchall()
        return [dict(r) for r in rows]

    def evaluate_stock_sufficiency(self, inv: Sequence[Dict[str, Any]]) -> Tuple[bool, str]:
        """
        确定性库存充足度评估（回应愿望 1 的“材料过少提醒备货”）：
        返回 (low_stock_alert, reason_text)。
        """
        main_items = [x for x in inv if x["std_name"] not in STAPLE_SEASONINGS]
        if not main_items:
            return (
                True,
                "当前冰箱库存为空（0 种主食材），已为您按家庭营养标准生成整周菜单，请对照备货单全量采购。",
            )
        proteins = [x for x in main_items if x["category"] in ("肉禽水产", "蛋奶豆制")]
        veggies = [x for x in main_items if x["category"] in ("绿叶蔬菜", "瓜茄菌菇", "根茎耐储")]
        missing_parts = []
        if not proteins:
            missing_parts.append("缺少肉禽鱼蛋奶优质蛋白")
        if not veggies:
            missing_parts.append("缺少蔬菜菌菇")
        if len(main_items) < 5 or missing_parts:
            est_days = max(1, len(main_items) // 2)
            why = f"（{'、'.join(missing_parts)}）" if missing_parts else ""
            return (
                True,
                f"现有食材偏少（仅 {len(main_items)} 种主料，预计仅够排约 {est_days} 天正餐{why}），"
                "已优先将现有食材排在周初，并自动补齐整周菜单与缺口备货清单！",
            )
        return False, ""

    def format_inventory_summary(self) -> str:
        inv = self.list_inventory()
        if not inv:
            return (
                "🧊 当前冰箱库存为空。\n"
                "录入方式：\n"
                "1. 直接发：`食材：牛腩500克，西红柿4个，菠菜1把，冷冻虾仁1盒`\n"
                "2. 发 `/录入食材` 后直接发一段语音或拍冰箱/买菜截图"
            )
        tier_labels = {
            1: "🔴 优先吃（1~2天鲜叶菜/鲜鱼豆制品）",
            2: "🟡 中期吃（3~4天瓜茄菌菇/冷鲜肉）",
            3: "🟢 耐放/冻品（5~7天根茎/冷冻肉蛋奶）",
        }
        grouped: Dict[int, List[str]] = {1: [], 2: [], 3: []}
        for r in inv:
            q = int(r["quantity"]) if float(r["quantity"]).is_integer() else r["quantity"]
            grouped.setdefault(int(r["freshness_tier"]), []).append(
                f"{r['std_name']} {q}{r['unit']}({r['storage_zone']})"
            )
        lines = [f"🧊 当前在库食材（共 {len(inv)} 种）："]
        for t in (1, 2, 3):
            if grouped.get(t):
                lines.append(f"{tier_labels[t]}：\n  " + "、".join(grouped[t]))
        low_alert, reason = self.evaluate_stock_sufficiency(inv)
        if low_alert:
            lines.append(f"\n⚠️ 备货提示：{reason}")
        return "\n".join(lines)

    # ───────────────────────── 2. 两阶段混合一周菜单引擎 ─────────────────────────

    @staticmethod
    def target_monday(ref_date: Optional[date] = None) -> date:
        """若在周五~周日触发生成，默认排下周一开启的一周；周一~周四触发则排当周（从当周周一开始）。"""
        d = ref_date or date.today()
        if d.weekday() >= 4:  # 周五/周六/周日默认规划下周
            return d + timedelta(days=(7 - d.weekday()))
        return d - timedelta(days=d.weekday())

    @staticmethod
    def plan_id_for_monday(monday: date) -> str:
        iso_year, iso_week, _ = monday.isocalendar()
        return f"{iso_year}-W{iso_week:02d}"

    def _read_favorite_recipes_hint(self) -> str:
        fav_file = self.vault_root / "10-家庭共享/厨房与菜单/家常菜谱偏好库.md"
        if not fav_file.exists():
            return "家常中餐为主：番茄炖牛腩、清蒸鲈鱼、虾仁滑蛋、土豆烧排骨、蒜蓉西兰花、肉末蒸蛋、山药排骨汤等。"
        try:
            txt = fav_file.read_text("utf-8")
            txt = re.sub(r"^---\n.*?\n---\n", "", txt, flags=re.S).strip()
            return txt[:1200]
        except Exception:
            return ""

    @staticmethod
    def _build_menu_domain_validator(active_slots: Sequence[ResolvedMealSlot]):
        """构建领域业务不变量门禁：检查餐次完整性、儿童免辣/分盛保护与成员过敏源红线。"""
        slot_lookup = {(s.meal_date, s.meal_type): s for s in active_slots}

        def _validate(data: Dict[str, Any]) -> Optional[str]:
            meals = data.get("meals") or []
            got_keys = set()
            for m in meals:
                md = str(m.get("meal_date") or "").strip()
                mt = str(m.get("meal_type") or "").strip()
                key = (md, mt)
                if key not in slot_lookup:
                    continue
                dishes = m.get("dishes") or []
                if not dishes:
                    return f"{md} {mt} 菜品列表为空"
                got_keys.add(key)

                slot = slot_lookup[key]
                tip = str(m.get("elder_kid_tip") or "")
                dish_blob = " ".join(
                    str(d.get("name") or "") + " " + " ".join(str(s) for s in (d.get("steps") or []))
                    for d in dishes
                )
                # 1. 过敏源绝对红线
                for diner in slot.diners:
                    for allergy in diner.allergies:
                        if allergy and allergy in dish_blob:
                            return f"{md} {slot.meal_cn} 包含成员 {diner.display_name} 的过敏食材：{allergy}"

                # 2. 幼儿免辣与同源分盛硬约束
                if slot.has_child:
                    if any(sp in dish_blob for sp in SPICY_KEYWORDS):
                        if not any(sk in tip or sk in dish_blob for sk in SAFE_SPLIT_KEYWORDS):
                            return (
                                f"{md} {slot.meal_cn} 有儿童用餐但出现了辛辣菜式，且未在 elder_kid_tip 中提供"
                                "『先盛出儿童清淡份再加辣』的同源分盛措施"
                            )

            missing = set(slot_lookup.keys()) - got_keys
            if missing:
                sample = sorted(missing)[:3]
                return f"遗漏了应排餐次：{sample}（共漏排 {len(missing)} 顿）"
            return None

        return _validate

    def _recompute_shopping_list(self, conn: Any, plan_id: str) -> List[Dict[str, Any]]:
        """
        阶段 3（Python 确定性算术）：
        汇总整周菜单所需全部标准化食材总量，精确减去当前 SQLite 库存，按超市分区与保鲜时机输出差额采购单。
        """
        item_rows = conn.execute(
            "SELECT meal_date, weekday_key, dishes_json FROM meal_plan_items WHERE plan_id = ? ORDER BY meal_date ASC",
            (plan_id,),
        ).fetchall()
        inv_rows = conn.execute(
            "SELECT * FROM ingredients_inventory WHERE household_id = ? AND status = 'in_stock'",
            (self.hid,),
        ).fetchall()
        stock_map: Dict[str, Tuple[float, str]] = {}
        for r in inv_rows:
            val, bu = to_grams(r["std_name"], float(r["quantity"]), r["unit"])
            old_v, _ = stock_map.get(r["std_name"], (0.0, bu))
            stock_map[r["std_name"]] = (old_v + val, bu)

        # 聚合需求：(total_base_val, base_unit, earliest_weekday_idx)
        needed_map: Dict[str, Tuple[float, str, int]] = {}
        for r in item_rows:
            wk_idx = WEEKDAYS.index(r["weekday_key"]) if r["weekday_key"] in WEEKDAYS else 0
            dishes = json.loads(r["dishes_json"] or "[]")
            for d in dishes:
                for ing in d.get("ingredients") or []:
                    std = normalize_ingredient_name(str(ing.get("name") or ""))
                    if not std:
                        continue
                    qty = float(ing.get("quantity") or 1.0)
                    unit = str(ing.get("unit") or "份")
                    val, bu = to_grams(std, qty, unit)
                    if std in needed_map:
                        prev_val, prev_u, prev_idx = needed_map[std]
                        needed_map[std] = (prev_val + val, prev_u, min(prev_idx, wk_idx))
                    else:
                        needed_map[std] = (val, bu, wk_idx)

        conn.execute("DELETE FROM shopping_list_items WHERE plan_id = ?", (plan_id,))
        shopping_rows: List[Dict[str, Any]] = []

        for std, (need_val, base_u, earliest_idx) in sorted(needed_map.items()):
            is_staple = 1 if std in STAPLE_SEASONINGS else 0
            _, aisle, tier, _, _ = classify_ingredient(std)
            stock_val, stock_u = stock_map.get(std, (0.0, base_u))
            if stock_u != base_u:
                stock_val = 0.0

            diff_val = max(0.0, need_val - stock_val)
            if not is_staple and diff_val <= 1e-6:
                # 库存完全充足，无需购买
                continue
            if is_staple and stock_val > 0:
                continue

            disp_need, disp_unit = format_human_qty(std, need_val, base_u)
            disp_stock = round(stock_val, 0) if stock_val > 0 else 0.0
            disp_buy, _ = format_human_qty(std, diff_val if diff_val > 0 else need_val, base_u)

            if is_staple:
                timing = "🧂 开火前核对常备调料"
            elif tier == 1 and earliest_idx >= 3:
                timing = "📅 建议周三补买鲜菜/鲜鱼（防放坏）"
            else:
                timing = "🛒 建议周日集中采购"

            entry = {
                "std_name": std,
                "aisle_category": aisle,
                "needed_qty": disp_need,
                "in_stock_qty": disp_stock,
                "to_buy_qty": 0.0 if is_staple else disp_buy,
                "unit": disp_unit,
                "buy_timing": timing,
                "is_staple_check": is_staple,
            }
            conn.execute(
                """INSERT INTO shopping_list_items(
                   plan_id, std_name, aisle_category, needed_qty, in_stock_qty,
                   to_buy_qty, unit, buy_timing, is_staple_check, is_bought)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                (
                    plan_id,
                    entry["std_name"],
                    entry["aisle_category"],
                    entry["needed_qty"],
                    entry["in_stock_qty"],
                    entry["to_buy_qty"],
                    entry["unit"],
                    entry["buy_timing"],
                    entry["is_staple_check"],
                ),
            )
            shopping_rows.append(entry)

        return shopping_rows

    async def generate_weekly_menu(
        self,
        extra_note: str = "",
        ref_monday: Optional[date] = None,
    ) -> str:
        """执行完整两阶段混合排菜算法，生成一周菜单草案与双级备货提醒。"""
        monday = ref_monday or self.target_monday()
        monday = monday - timedelta(days=monday.weekday())
        plan_id = self.plan_id_for_monday(monday)

        all_slots = self.identity.resolve_week_schedule(monday)
        active_slots = [s for s in all_slots if s.enabled]
        if not active_slots:
            return "当前一周排班中所有餐次均被设为“不做”，请先用 `/排班` 开启需要做饭的餐次。"

        inv = self.list_inventory()
        low_alert, low_reason = self.evaluate_stock_sufficiency(inv)
        fav_hint = self._read_favorite_recipes_hint()

        # 构造紧凑清晰的排班与保鲜库存上下文喂给高阶规划节点
        inv_lines = [
            f"- {r['std_name']} {r['quantity']}{r['unit']}（保鲜优先级 Tier{r['freshness_tier']}，{r['storage_zone']}）"
            for r in inv
        ] or ["（当前无库存，请按均衡家常营养自由搭配全部餐次）"]

        slot_lines = []
        for s in active_slots:
            diet_tags = []
            for d in s.diners:
                tag = f"{d.display_name}({d.age_group}"
                if d.child_age_years:
                    tag += f",{d.child_age_years}岁"
                if d.dietary_notes:
                    tag += f",{d.dietary_notes}"
                if d.allergies:
                    tag += f",禁:{'/'.join(d.allergies)}"
                tag += ")"
                diet_tags.append(tag)
            slot_lines.append(
                f"- {s.meal_date} ({s.weekday_cn}) [{s.meal_type}/{s.meal_cn}]｜用餐: {', '.join(diet_tags)}｜规格: {s.spec}"
            )

        sys_prompt = (
            "你是资深中国家庭营养师与适老化家常菜主厨。请严格按照给定的【三餐出席排班表】与【冰箱现有食材】生成一周菜单 JSON。\n"
            "硬性规则：\n"
            "1. 必须覆盖排班表中列出的每一个 (meal_date, meal_type)，一顿都不能漏。\n"
            "2. 保鲜期优先：Tier1（绿叶菜/鲜鱼/豆腐）优先排在周一、周二；Tier2 排周三、周四；Tier3（冻品/根茎）排周五至周日。\n"
            "3. 老人掌勺减负：每道菜 steps 控制在 3 步极简大白话（每步不超过 18 字），不要复杂西餐烘焙。\n"
            "4. 老幼同源分盛：凡是有儿童(child)出席的餐次，严禁无保护重辣或带细刺鱼类；若大人想吃微辣，必须在 elder_kid_tip 写明"
            "『先盛出宝宝和老人清淡软烂份，锅底再加辣给大人』；无辣餐次 elder_kid_tip 写软烂度或去刺营养提醒。\n"
            "5. 每道菜的 ingredients 必须给出明确的中文标准食材名、数值 quantity（数字）与常用单位（克/个）。"
        )
        user_prompt = (
            f"【家庭拿手菜偏好参考】\n{fav_hint}\n\n"
            f"【冰箱现有库存（按保鲜紧急度排序）】\n" + "\n".join(inv_lines) + "\n\n"
            f"【本周需排菜餐次清单（共 {len(active_slots)} 顿）】\n" + "\n".join(slot_lines)
            + (f"\n\n【用户本周特别嘱咐】\n{extra_note}" if extra_note.strip() else "")
        )

        task = TaskProfile(
            task_name="weekly_menu_plan",
            modality="text",
            complexity="high",
            latency_sla="tolerant",
            json_schema=MENU_PLAN_SCHEMA,
            domain_validator=self._build_menu_domain_validator(active_slots),
        )
        ai_res = await self.ai.execute(task, sys_prompt, user_prompt)
        meals_by_key = {
            (str(m["meal_date"]).strip(), str(m["meal_type"]).strip()): m
            for m in (ai_res.data.get("meals") or [])
        }

        now_iso = self.db.now_iso()
        with self.db.tx() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO meal_plans(
                   id, household_id, week_start, status, low_stock_alert, low_stock_reason,
                   plan_json, obsidian_path, video_path, created_at, published_at)
                   VALUES (?, ?, ?, 'draft', ?, ?, ?, '', '', ?, '')""",
                (
                    plan_id,
                    self.hid,
                    monday.isoformat(),
                    1 if low_alert else 0,
                    low_reason,
                    json.dumps(ai_res.data, ensure_ascii=False),
                    now_iso,
                ),
            )
            conn.execute("DELETE FROM meal_plan_items WHERE plan_id = ?", (plan_id,))
            for s in active_slots:
                m_obj = meals_by_key[(s.meal_date, s.meal_type)]
                conn.execute(
                    """INSERT INTO meal_plan_items(
                       plan_id, meal_date, weekday_key, meal_type, diners_json, spec,
                       dishes_json, elder_kid_tip, audio_path, image_path)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '')""",
                    (
                        plan_id,
                        s.meal_date,
                        s.weekday_key,
                        s.meal_type,
                        json.dumps(s.diner_names, ensure_ascii=False),
                        s.spec,
                        json.dumps(m_obj.get("dishes") or [], ensure_ascii=False),
                        str(m_obj.get("elder_kid_tip") or "").strip(),
                    ),
                )
            self._recompute_shopping_list(conn, plan_id)

        return self.format_plan_overview(plan_id, provider_note=ai_res.provider_id)

    def get_latest_plan(self, prefer_published: bool = False) -> Optional[Dict[str, Any]]:
        with self.db.read() as conn:
            if prefer_published:
                row = conn.execute(
                    """SELECT * FROM meal_plans
                       WHERE household_id = ? AND status = 'published'
                       ORDER BY week_start DESC, created_at DESC LIMIT 1""",
                    (self.hid,),
                ).fetchone()
                if row:
                    return dict(row)
            row = conn.execute(
                """SELECT * FROM meal_plans
                   WHERE household_id = ?
                   ORDER BY created_at DESC LIMIT 1""",
                (self.hid,),
            ).fetchone()
        return dict(row) if row else None

    def get_plan_bundle(self, plan_id: Optional[str] = None, prefer_published: bool = False) -> Optional[Dict[str, Any]]:
        with self.db.read() as conn:
            if plan_id:
                p_row = conn.execute(
                    "SELECT * FROM meal_plans WHERE id = ? AND household_id = ?",
                    (plan_id, self.hid),
                ).fetchone()
            else:
                latest = self.get_latest_plan(prefer_published=prefer_published)
                p_row = (
                    conn.execute("SELECT * FROM meal_plans WHERE id = ?", (latest["id"],)).fetchone()
                    if latest
                    else None
                )
            if not p_row:
                return None

            pid = p_row["id"]
            items = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM meal_plan_items WHERE plan_id = ? ORDER BY meal_date ASC, id ASC",
                    (pid,),
                ).fetchall()
            ]
            for it in items:
                it["diners"] = json.loads(it["diners_json"] or "[]")
                it["dishes"] = json.loads(it["dishes_json"] or "[]")
                it["weekday_cn"] = WEEKDAY_CN.get(it["weekday_key"], it["weekday_key"])
                it["meal_cn"] = MEAL_CN.get(it["meal_type"], it["meal_type"])

            shopping = [
                dict(r)
                for r in conn.execute(
                    """SELECT * FROM shopping_list_items
                       WHERE plan_id = ?
                       ORDER BY is_staple_check ASC, aisle_category ASC, std_name ASC""",
                    (pid,),
                ).fetchall()
            ]
            plan_dict = dict(p_row)
            plan_dict["items"] = items
            plan_dict["shopping"] = shopping
            return plan_dict

    async def swap_single_meal(self, slot_selector: str, requirement: str) -> str:
        """对话式局部换菜（如 '/换菜 周三晚餐 换成清蒸鲈鱼和蒜蓉菠菜'），自动重算差额采购清单。"""
        bundle = self.get_plan_bundle()
        if not bundle:
            return "当前还没有菜单草案，请先发送 `/生成菜单`。"

        days, meals = self.identity.parse_slot_selector(slot_selector)
        if len(days) != 1 or len(meals) != 1:
            return "请指明要替换的具体某一餐，例如：`/换菜 周三晚餐 换成清蒸鳕鱼和清炒西兰花`"

        target_wk, target_mt = days[0], meals[0]
        target_item = next(
            (it for it in bundle["items"] if it["weekday_key"] == target_wk and it["meal_type"] == target_mt),
            None,
        )
        if not target_item:
            return f"本周菜单中 {WEEKDAY_CN[target_wk]}{MEAL_CN[target_mt]} 未开启排菜。"

        monday = date.fromisoformat(bundle["week_start"])
        slots = self.identity.resolve_week_schedule(monday)
        slot_obj = next(s for s in slots if s.weekday_key == target_wk and s.meal_type == target_mt)

        def _single_validator(data: Dict[str, Any]) -> Optional[str]:
            wrapped = {
                "meals": [
                    {
                        "meal_date": slot_obj.meal_date,
                        "meal_type": slot_obj.meal_type,
                        "dishes": data.get("dishes") or [],
                        "elder_kid_tip": data.get("elder_kid_tip") or "",
                    }
                ]
            }
            return self._build_menu_domain_validator([slot_obj])(wrapped)

        old_dishes = " + ".join(d["name"] for d in target_item["dishes"])
        sys_prompt = (
            "你是家庭营养主厨。请按用户要求替换指定这一顿饭的菜谱，保持适合老人掌勺（每道菜最多3步极简做法），"
            "若有儿童用餐必须遵守免辣无刺或同源先盛出规范，并输出标准化配料克数/个数。"
        )
        user_prompt = (
            f"餐次：{slot_obj.meal_date}（{slot_obj.weekday_cn}{slot_obj.meal_cn}）\n"
            f"用餐人员：{', '.join(slot_obj.diner_names)}（规格：{slot_obj.spec}）\n"
            f"原定菜品：{old_dishes}\n"
            f"换菜要求：{requirement}"
        )
        task = TaskProfile(
            task_name="swap_single_meal",
            modality="text",
            complexity="medium",
            latency_sla="interactive",
            json_schema=SINGLE_MEAL_SWAP_SCHEMA,
            domain_validator=_single_validator,
        )
        res = await self.ai.execute(task, sys_prompt, user_prompt)
        new_dishes = res.data.get("dishes") or []
        new_tip = str(res.data.get("elder_kid_tip") or "").strip()

        with self.db.tx() as conn:
            conn.execute(
                """UPDATE meal_plan_items
                   SET dishes_json = ?, elder_kid_tip = ?, audio_path = '', image_path = ''
                   WHERE id = ?""",
                (json.dumps(new_dishes, ensure_ascii=False), new_tip, target_item["id"]),
            )
            self._recompute_shopping_list(conn, bundle["id"])

        new_names = " + ".join(d["name"] for d in new_dishes)
        return (
            f"✓ 已替换【{slot_obj.weekday_cn}{slot_obj.meal_cn}】：\n"
            f"· 原菜品：{old_dishes}\n"
            f"· 新菜品：{new_names}\n"
            + (f"· 👵👶 贴心提示：{new_tip}\n" if new_tip else "")
            + "\n🛒 差额备货清单已自动同步更新（发 `/采购单` 查看，满意请发 `/定稿` 发布并推送给家人）。"
        )

    def format_shopping_list(self, shopping: Sequence[Dict[str, Any]]) -> str:
        main_buys = [s for s in shopping if not s["is_staple_check"]]
        staples = [s for s in shopping if s["is_staple_check"]]

        if not main_buys and not staples:
            return "🛒 【备货清单】当前冰箱库存完全覆盖整周菜单，无需额外采购！"

        lines = ["🛒 【本周差额备货清单】（已自动扣除现有库存）"]
        if main_buys:
            by_aisle: Dict[str, List[str]] = {}
            midweek_items: List[str] = []
            for s in main_buys:
                q = int(s["to_buy_qty"]) if float(s["to_buy_qty"]).is_integer() else s["to_buy_qty"]
                stock_note = f"（已有{int(s['in_stock_qty'])}{s['unit']}）" if s["in_stock_qty"] > 0 else ""
                tag = " [周三补鲜]" if "周三" in s["buy_timing"] else ""
                by_aisle.setdefault(s["aisle_category"], []).append(f"{s['std_name']} {q}{s['unit']}{stock_note}{tag}")
                if "周三" in s["buy_timing"]:
                    midweek_items.append(s["std_name"])

            for aisle, arr in by_aisle.items():
                lines.append(f"{aisle}：\n  · " + "；".join(arr))
            if midweek_items:
                lines.append(f"💡 保鲜建议：耐放菜与肉类建议周日一次买齐；{'、'.join(midweek_items)} 建议周三补买防放黄。")
        else:
            lines.append("✅ 主食材库存充足，无需采购主菜！")

        if staples:
            lines.append("🧂 常备辅料开火前扫一眼：" + "、".join(s["std_name"] for s in staples))
        return "\n".join(lines)

    def format_plan_overview(self, plan_id: Optional[str] = None, provider_note: str = "") -> str:
        bundle = self.get_plan_bundle(plan_id)
        if not bundle:
            return "当前还没有生成菜单。发送 `/生成菜单` 即可根据现有食材排好整周三餐！"

        status_badge = "✅ 已定稿发布" if bundle["status"] == "published" else "📝 待确认草案"
        via = f"（AI节点: {provider_note}）" if provider_note else ""
        lines = [f"🍲 【{bundle['id']} 一周家庭菜单】{status_badge}{via}"]

        if bundle["low_stock_alert"] and bundle["low_stock_reason"]:
            lines.append(f"⚠️ 备货提醒：{bundle['low_stock_reason']}")

        by_day: Dict[str, List[Dict[str, Any]]] = {}
        for it in bundle["items"]:
            by_day.setdefault(f"{it['weekday_cn']}({it['meal_date'][5:]})", []).append(it)

        for day_header, meals in by_day.items():
            lines.append(f"\n📅 {day_header}")
            for m in meals:
                d_names = " + ".join(d["name"] for d in m["dishes"])
                who = f"{len(m['diners'])}人"
                lines.append(f"  · {m['meal_cn']}({who})：{d_names}")

        lines.append("\n" + self.format_shopping_list(bundle["shopping"]))
        if bundle["status"] == "draft":
            lines.append(
                "\n👉 下一步操作：\n"
                "· 想调整某顿：`/换菜 周三晚餐 换成清蒸鲈鱼`\n"
                "· 确认无误：发 `/定稿` 归档知识库、生成老人大字语音轮播页与短视频并推送！"
            )
        return "\n".join(lines)

    def format_today_menu(self, target_date: Optional[date] = None, elder_url: str = "") -> str:
        d = (target_date or date.today()).isoformat()
        bundle = self.get_plan_bundle(prefer_published=True) or self.get_plan_bundle()
        if not bundle:
            return "还没有本周菜单，请先发 `/生成菜单`。"
        todays = [it for it in bundle["items"] if it["meal_date"] == d]
        if not todays:
            # 若测试或跨周查看，回退显示该周第一天以便预览
            first_day = bundle["items"][0]["meal_date"] if bundle["items"] else d
            todays = [it for it in bundle["items"] if it["meal_date"] == first_day]
            header = f"🍲 【{first_day}（{todays[0]['weekday_cn']}）三餐安排】"
        else:
            header = f"🍲 【今日 {d}（{todays[0]['weekday_cn']}）三餐安排】"

        lines = [header]
        for m in todays:
            who = "、".join(m["diners"])
            d_names = " + ".join(x["name"] for x in m["dishes"])
            lines.append(f"\n🍽 {m['meal_cn']}（{who}）：{d_names}")
            for x in m["dishes"]:
                steps_txt = " → ".join(x.get("steps") or [])
                if steps_txt:
                    lines.append(f"  做法：{steps_txt}")
            if m.get("elder_kid_tip"):
                lines.append(f"  👵👶 提醒：{m['elder_kid_tip']}")
        if elder_url:
            lines.append(f"\n🔊 老人大字语音播报页：{elder_url}")
        return "\n".join(lines)
