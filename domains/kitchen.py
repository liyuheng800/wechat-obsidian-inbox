from __future__ import annotations

import json
import math
import re
from contextlib import nullcontext
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ai_gateway.planning import MEAL_INGREDIENTS
from ai_gateway.router import AdaptiveAIRouter
from ai_gateway.types import AIResult, TaskProfile, validate_against_schema
from domains.recipes import RecipeGap, build_template_menu, forbidden_term
from domains.identity import (
    MEAL_CN,
    MEAL_TYPES,
    WEEKDAY_CN,
    WEEKDAYS,
    IdentityService,
    ResolvedMealSlot,
)
from storage.db import Database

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
    "蒜瓣": "大蒜",
    "蒜末": "大蒜",
    "老姜": "生姜",
    "姜": "生姜",
    "姜片": "生姜",
    "葱": "小葱",
    "香葱": "小葱",
    "葱花": "小葱",
}

STAPLE_SEASONINGS = {
    "小葱", "大葱", "生姜", "大蒜", "香菜", "小米辣", "干辣椒",
    "盐", "食盐", "生抽", "老抽", "酱油", "蚝油", "料酒", "醋", "香醋", "陈醋",
    "白糖", "冰糖", "淀粉", "玉米淀粉", "食用油", "香油", "芝麻油", "番茄酱", "黑胡椒",
}

# (category, aisle_category, freshness_tier, default_storage, approx_grams_per_whole_unit)
INGREDIENT_CATALOG: Dict[str, Tuple[str, str, int, str, float]] = {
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

# 精准辛辣词表（避免裸 "水煮" 误伤清淡的《水煮蛋》《水煮虾》）
SPICY_KEYWORDS = (
    "麻辣", "水煮鱼", "水煮肉", "水煮牛", "剁椒", "辣子", "香辣", "酸辣",
    "小米辣", "干辣椒", "辣椒", "朝天椒", "二荆条", "尖椒", "虎皮青椒", "泡椒", "藤椒",
)
SAFE_SPLIT = re.compile(r"(?:先盛|先分|另盛|分盛|单独).{0,12}(?:孩子|小孩|老幼|宝宝|儿童|免辣|清淡|小朋友)"
                        r"|(?:孩子|小孩|老幼|宝宝|儿童|小朋友).{0,8}(?:免辣|不放辣|不加辣|单独盛)")

INVENTORY_EXTRACT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "required": ["items", "confidence"],
    "properties": {
        "items": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["name", "quantity", "unit", "storage_zone"],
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
    "required": ["meals", "nutrition_note", "confidence"],
    "properties": {
        "nutrition_note": {"type": "string"},
        "confidence": {"type": "number"},
        "meals": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["meal_date", "meal_type", "elder_kid_tip", "dishes"],
                "properties": {
                    "meal_date": {"type": "string"},
                    "meal_type": {"type": "string"},
                    "elder_kid_tip": {"type": "string"},
                    "dishes": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "required": ["name", "steps", "ingredients"],
                            "properties": {
                                "name": {"type": "string"},
                                "steps": {
                                    "type": "array",
                                    "minItems": 1,
                                    "items": {"type": "string"},
                                },
                                "ingredients": {
                                    "type": "array",
                                    "minItems": 1,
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
    "required": ["dishes", "elder_kid_tip", "confidence"],
    "properties": {
        "elder_kid_tip": {"type": "string"},
        "confidence": {"type": "number"},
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
        return ("常备调料", "🧂 常备辅料核对区", 3, "常温", 15.0)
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


def to_base_amount(std_name: str, qty: float, unit: str) -> Tuple[float, str]:
    """
    严密量纲归一化函数：
    - 常见质量、液体容量、鸡蛋枚数（1个=55g）及标准整件厨房量词统一折算为 ('克')，彻底消除鸡蛋 '个' 与 '克' 混加或牛奶 '250毫升' 被盲乘 250g 的算术 Bug；
    - 小辅料量词（瓣/片/勺）按实际小克重（8~15g）折算；
    - 无法识别的自定义单位保留原单位独立核算，绝不盲目乘以整份重量。
    """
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
    if u in ("ml", "毫升"):
        return float(qty) * 1.0, "克"
    if u in ("l", "升"):
        return float(qty) * 1000.0, "克"
    # 小量词（姜片、蒜瓣、调料勺）
    if u in ("瓣", "片", "小勺", "茶匙"):
        return float(qty) * 8.0, "克"
    if u in ("勺", "汤匙", "大勺"):
        return float(qty) * 15.0, "克"
    # 鸡蛋统一按每枚 55 克折入基准克重，展示阶段再换算回整数枚
    if std_name == "鸡蛋" and u in ("个", "颗", "只", "枚"):
        return float(qty) * 55.0, "克"
    # 明确受支持的整件自然量词
    if std_name in INGREDIENT_CATALOG and u in ("个", "颗", "根", "把", "块", "条", "只", "枚", "棵"):
        return float(qty) * approx_g, "克"

    # 未知单位：保持原始单位维度，不猜算放大
    return float(qty), u


def format_purchase_suggestion(std_name: str, exact_val: float, base_unit: str) -> Tuple[float, str]:
    """
    在展示阶段将精确差额克重转换为方便买菜的建议采购规格（一律向上取整防少买！）：
    - 鸡蛋自动折回整数 '个'（55g/个）；
    - 克重食材按 50g 档位向上取整（如缺 124g 建议买 150g，绝不向下舍入成 100g 造成不够做）。
    """
    if base_unit == "克" and std_name == "鸡蛋":
        eggs = max(1, int(math.ceil(exact_val / 55.0 - 1e-6)))
        return float(eggs), "个"
    if base_unit == "克":
        up_50 = max(50.0, float(math.ceil(exact_val / 50.0 - 1e-6) * 50.0))
        return up_50, "克"
    return max(0.01, math.ceil(exact_val * 100 - 1e-6) / 100), base_unit


CN_NUM_MAP: Dict[str, float] = {
    "半": 0.5, "一": 1.0, "二": 2.0, "两": 2.0, "三": 3.0, "四": 4.0,
    "五": 5.0, "六": 6.0, "七": 7.0, "八": 8.0, "九": 9.0, "十": 10.0,
}


def _parse_cn_number_expr(num_str: str) -> Optional[float]:
    s = num_str.strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    if s in CN_NUM_MAP:
        return CN_NUM_MAP[s]
    tens = re.fullmatch(r"([一二三四五六七八九]?)十([一二三四五六七八九]?)", s)
    if tens:
        return 10 * CN_NUM_MAP.get(tens[1], 1.0) + CN_NUM_MAP.get(tens[2], 0.0)
    return None


def try_fast_parse_inventory_text(text: str) -> Optional[List[Dict[str, Any]]]:
    """
    Tier 0 零模型快速食材文本解析器：
    完整支持：
    - 名称+数字+单位：'牛腩500克'、'牛奶250毫升'
    - 数字/中文数词+单位+名称：'两块牛腩'、'一把菠菜'、'半颗大白菜'、'一斤半排骨'
    - 名称+中文数词+单位（口语后置）：'菠菜一把'、'鸡蛋两个'、'番茄半斤'、'排骨一斤半'
    - 纯食材名（严禁含数词或量词字，含未匹配数词时返回 None 转交 AI）
    """
    cleaned = re.sub(r"^(食材|库存|加菜|买菜|录入|添加|冰箱里还有|冰箱还有|家里还有)[：:\s]*", "", text.strip())
    if not cleaned:
        return None
    parts = [p.strip() for p in re.split(r"[,，、;；\n]+", cleaned) if p.strip()]
    if not parts:
        return None

    parsed: List[Dict[str, Any]] = []
    unit_pat = r"(千克|公斤|毫升|ml|kg|克|g|升|l|斤|两|个|颗|根|把|盒|块|条|袋|包|份|只|枚|棵|瓣|片)"
    cn_num_pat = r"(?:\d+(?:\.\d+)?|[一二三四五六七八九]?十[一二三四五六七八九]?|[半一二两三四五六七八九])"

    for seg in parts:
        zone = "冷冻" if ("冷冻" in seg or "冻" in seg) else "冷藏"
        s = re.sub(r"^(冷冻室有|冷藏室有|还有|有)", "", seg).strip()

        # 特殊口语复合量词：X斤半（如 一斤半排骨 / 排骨一斤半 / 1斤半牛肉）
        m_half_before = re.fullmatch(rf"({cn_num_pat})\s*斤半(?:的)?\s*([\u4e00-\u9fa5A-Za-z]+)", s)
        if m_half_before:
            qv = _parse_cn_number_expr(m_half_before.group(1))
            if qv is not None:
                parsed.append({"name": m_half_before.group(2), "quantity": qv + 0.5, "unit": "斤", "storage_zone": zone})
                continue

        m_half_after = re.fullmatch(rf"([\u4e00-\u9fa5A-Za-z]+?)\s*({cn_num_pat})\s*斤半", s)
        if m_half_after:
            qv = _parse_cn_number_expr(m_half_after.group(2))
            if qv is not None:
                parsed.append({"name": m_half_after.group(1), "quantity": qv + 0.5, "unit": "斤", "storage_zone": zone})
                continue

        # 模式 A: 食材名 + 阿拉伯数字/中文数词 + 单位（如 牛腩500克 / 菠菜一把 / 鸡蛋两个 / 番茄半斤）
        m1 = re.fullmatch(rf"([\u4e00-\u9fa5A-Za-z]+?)\s*({cn_num_pat})\s*{unit_pat}儿?", s, re.I)
        if m1 and m1.group(1):
            qv = _parse_cn_number_expr(m1.group(2))
            if qv is not None and qv > 0:
                parsed.append({"name": m1.group(1), "quantity": qv, "unit": m1.group(3), "storage_zone": zone})
                continue

        # 模式 B: 阿拉伯数字/中文数词 + 单位 + 食材名（如 4个西红柿 / 两块牛腩 / 一把菠菜 / 半斤猪肉）
        m2 = re.fullmatch(rf"({cn_num_pat})\s*{unit_pat}(?:的)?\s*([\u4e00-\u9fa5A-Za-z]+)", s, re.I)
        if m2:
            amount, unit, name = m2.groups()
            # “两盒儿豆腐”中的儿化属于量词。只剥离已知食材前的儿化，保留“儿童…”等原名。
            if name.startswith("儿"):
                food = name[1:].removeprefix("的")
                if normalize_ingredient_name(food) in INGREDIENT_CATALOG:
                    name = food
            qv = _parse_cn_number_expr(amount)
            if qv is not None and qv > 0:
                parsed.append({"name": name, "quantity": qv, "unit": unit, "storage_zone": zone})
                continue

        # 模式 C: 纯短食材名（严格禁止包含任何数字、中文数词或量词字，防止将 '菠菜两捆' 误作名称）
        if (
            re.fullmatch(r"[\u4e00-\u9fa5]{2,5}", s)
            and not re.search(r"[半一二两三四五六七八九十百千万斤克两升把盒块条袋包瓶罐颗枚只个根]", s)
            and not any(v in s for v in ("今天", "明天", "买了", "吃了", "怎么", "录入", "添加"))
        ):
            parsed.append({"name": s, "quantity": 1.0, "unit": "份", "storage_zone": zone})
            continue

        return None

    return parsed if parsed else None


class KitchenService:
    """智能厨房核心服务：食材库存管理、草稿/发布双版本隔离排菜、双级备货提醒、对话换菜与定稿编排。"""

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
        with db.tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(shopping_list_items)")}
            if "first_shortage_date" not in cols:
                conn.execute("ALTER TABLE shopping_list_items ADD COLUMN first_shortage_date TEXT NOT NULL DEFAULT ''")
            # 入库与盘点独立于某周的菜单和采购清单，重排不能抹掉实购记录。
            conn.execute("""CREATE TABLE IF NOT EXISTS kitchen_stock_events (
                id INTEGER PRIMARY KEY, household_id TEXT NOT NULL,
                std_name TEXT NOT NULL, unit TEXT NOT NULL, action TEXT NOT NULL,
                quantity REAL NOT NULL, balance REAL NOT NULL, recorded_at TEXT NOT NULL
            )""")
            # 兼容旧清单勾选，勾选没有可靠的到货数量，不能再次抵扣余额。
            conn.execute("""CREATE TABLE IF NOT EXISTS kitchen_purchase_marks (
                household_id TEXT NOT NULL, week_key TEXT NOT NULL, std_name TEXT NOT NULL,
                unit TEXT NOT NULL, recorded_at TEXT NOT NULL,
                PRIMARY KEY (household_id, week_key, std_name, unit)
            )""")
            self._remember_purchases(conn)

    @property
    def hid(self) -> str:
        return self.identity.household_id

    @staticmethod
    def week_key_for_monday(monday: date) -> str:
        iso_year, iso_week, _ = monday.isocalendar()
        return f"{iso_year}-W{iso_week:02d}"

    def make_plan_uid(self, week_key: str, status: str) -> str:
        """多家庭与草稿/发布双版本物理隔离主键，如 'home_default:2026-W51:draft' vs 'home_default:2026-W51:pub'。"""
        suffix = "pub" if status == "published" else "draft"
        return f"{self.hid}:{week_key}:{suffix}"

    # ───────────────────────── 1. 冰箱食材库存管理 ─────────────────────────

    def upsert_inventory_items(self, items: Sequence[Dict[str, Any]], replace_all: bool = False,
                               *, conn: Any = None, snapshot: bool = False) -> List[Dict[str, Any]]:
        """
        先在内存中完成整批食材同义词归一化与同基准量纲聚合，再写入数据库；
        盘点只校准已列出的食材，未出现的保持原值。提供连接时由调用方控制提交或回滚。
        自动在同一事务内刷新本家庭草稿和已发布菜单的差额采购单。
        """
        if snapshot and replace_all:
            raise ValueError("局部盘点不能同时整库重置")
        aggregated: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for it in items:
            raw_name = str(it.get("name") or "").strip()
            if not raw_name:
                continue
            if isinstance(it.get("quantity"), bool):
                continue
            qty_raw = float(it.get("quantity") or 0.0)
            if not math.isfinite(qty_raw) or qty_raw <= 0:
                continue
            std_name = normalize_ingredient_name(raw_name)
            if not std_name:
                continue
            cat, _, tier, def_zone, _ = classify_ingredient(std_name)
            unit_raw = str(it.get("unit") or "份").strip() or "份"
            base_val, base_unit = to_base_amount(std_name, qty_raw, unit_raw)
            if not math.isfinite(base_val) or round(base_val, 2) <= 0:
                continue
            zone = str(it.get("storage_zone") or def_zone).strip() or def_zone

            agg_key = (std_name, base_unit)
            if agg_key in aggregated:
                if snapshot:
                    if aggregated[agg_key]["quantity"] != round(base_val, 2):
                        raise ValueError(f"{std_name} 有不同的盘点数量，请确认余额")
                    continue
                amount = aggregated[agg_key]["quantity"] + base_val
                if not math.isfinite(amount):
                    raise ValueError("食材总量超出范围")
                aggregated[agg_key]["quantity"] = round(amount, 2)
            else:
                aggregated[agg_key] = {
                    "std_name": std_name,
                    "raw_name": raw_name,
                    "category": cat,
                    "quantity": round(base_val, 2),
                    "unit": base_unit,
                    "tier": tier,
                    "zone": zone,
                }

        if not aggregated:
            return []

        now = self.db.now_iso()
        saved: List[Dict[str, Any]] = []
        with (self.db.tx() if conn is None else nullcontext(conn)) as conn:
            if replace_all:
                conn.execute(
                    "DELETE FROM ingredients_inventory WHERE household_id = ? AND status = 'in_stock'",
                    (self.hid,),
                )
            for (std_name, base_unit), entry in aggregated.items():
                existing = conn.execute(
                    """SELECT id, quantity FROM ingredients_inventory
                       WHERE household_id = ? AND std_name = ? AND unit = ? AND status = 'in_stock'""",
                    (self.hid, std_name, base_unit),
                ).fetchone()
                if existing:
                    new_qty = entry["quantity"] if snapshot else round(float(existing["quantity"]) + entry["quantity"], 2)
                    if not math.isfinite(new_qty):
                        raise ValueError("食材总量超出范围")
                    conn.execute(
                        """UPDATE ingredients_inventory
                           SET raw_name = ?, quantity = ?, category = ?, freshness_tier = ?,
                               storage_zone = ?, updated_at = ?
                           WHERE id = ?""",
                        (entry["raw_name"], new_qty, entry["category"], entry["tier"], entry["zone"], now, existing["id"]),
                    )
                    saved.append({"std_name": std_name, "quantity": new_qty, "unit": base_unit, "tier": entry["tier"]})
                else:
                    conn.execute(
                        """INSERT INTO ingredients_inventory(
                           household_id, std_name, raw_name, category, quantity, unit,
                           freshness_tier, storage_zone, status, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'in_stock', ?)""",
                        (
                            self.hid,
                            std_name,
                            entry["raw_name"],
                            entry["category"],
                            entry["quantity"],
                            base_unit,
                            entry["tier"],
                            entry["zone"],
                            now,
                        ),
                    )
                    saved.append({"std_name": std_name, "quantity": entry["quantity"], "unit": base_unit, "tier": entry["tier"]})
                conn.execute(
                    """INSERT INTO kitchen_stock_events
                       (household_id, std_name, unit, action, quantity, balance, recorded_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (self.hid, std_name, base_unit, "snapshot" if snapshot else "reset" if replace_all else "add",
                     entry["quantity"], saved[-1]["quantity"], now),
                )

            self._bump_inventory_and_refresh_drafts(conn)
        return saved

    def _bump_inventory_and_refresh_drafts(self, conn: Any) -> None:
        """递增库存版本，按最新实物库存重算全家未完成的餐次。"""
        conn.execute(
            "UPDATE households SET inventory_ver = inventory_ver + 1, updated_at = ? WHERE id = ?",
            (self.db.now_iso(), self.hid),
        )
        self.refresh_shopping_lists(conn)

    def refresh_shopping_lists(self, conn: Any, after: str = "") -> None:
        """在同一事务内按当前自然日、已核销餐次和在库实数更新缺口。"""
        plans = conn.execute(
            """SELECT id FROM meal_plans WHERE household_id = ? AND status IN ('draft','published')
               AND week_end >= ? AND week_start > ? ORDER BY week_start""",
            (self.hid, date.today().isoformat(), after),
        ).fetchall()
        for plan in plans:
            self._recompute_shopping_list(conn, plan["id"], refresh_later=False)

    async def ingest_inventory(
        self,
        text: str = "",
        image_paths: Optional[List[Path]] = None,
        replace_all: bool = False,
    ) -> str:
        items: Optional[List[Dict[str, Any]]] = None
        used_provider = "fast_rule"

        if text and not image_paths:
            items = try_fast_parse_inventory_text(text)

        if items is None:
            is_vision = bool(image_paths)
            task = TaskProfile(
                task_name="inventory_extract",
                privacy="strict_local",
                modality="vision" if is_vision else "text",
                complexity="medium" if is_vision else "low",
                latency_sla="interactive",
                json_schema=INVENTORY_EXTRACT_SCHEMA,
            )
            sys_prompt = (
                "你是家庭厨房食材盘点助手。请从用户的语音转写文本、冰箱照片或买菜订单截图中提取所有食材，"
                "标准化名称（如西红柿、土豆、牛腩、菠菜、鸡蛋、牛奶），给出大于 0 的数量与常用单位（克、毫升、个、把、盒、条），"
                "判断存放位置（冷藏/冷冻/常温），并输出 0~1 的 confidence。"
            )
            u_prompt = text.strip() or "请识别图片中的所有食材及估算分量。"
            res = await self.ai.execute(task, sys_prompt, u_prompt, image_paths=image_paths)
            items = res.data.get("items") or []
            used_provider = res.provider_id

        snapshot = bool(image_paths)
        saved = self.upsert_inventory_items(items, replace_all=replace_all and not snapshot, snapshot=snapshot)
        if not saved:
            return "未识别到有效食材，请重试（例如：`食材：牛腩500克，西红柿4个，菠菜一把` 或拍冰箱照片）。"

        mode_str = "已局部盘点" if snapshot else "已重置并录入" if replace_all else "已补充入库"
        via = "" if used_provider == "fast_rule" else f"（由 {used_provider} 识别）"
        return f"✓ {mode_str} {len(saved)} 种标准食材{via}！\n\n" + self.format_inventory_summary()

    def clear_inventory(self, arg: str = "") -> str:
        """安全清空或移除单项库存：无参数时不直接删全库，必须显式带 '确认' 防止手误。"""
        s = (arg or "").strip()
        if not s:
            return "⚠️ 为防止误删全部库存：\n· 移除单个食材请发：`/清库存 菠菜`\n· 确认清空全部冰箱库存请发：`/清库存 确认`"
        with self.db.tx() as conn:
            if s.lower() in ("确认", "全部", "confirm", "all"):
                conn.execute("DELETE FROM ingredients_inventory WHERE household_id = ?", (self.hid,))
                self._bump_inventory_and_refresh_drafts(conn)
                return "✓ 已清空当前冰箱全部食材库存（待定稿采购单已同步更新）。"
            std = normalize_ingredient_name(s)
            cur = conn.execute(
                "DELETE FROM ingredients_inventory WHERE household_id = ? AND std_name = ?",
                (self.hid, std),
            )
            if cur.rowcount:
                self._bump_inventory_and_refresh_drafts(conn)
                return f"✓ 已从库存移除：{std}（待定稿采购单已同步更新）"
            return f"库存中没有找到：{std}"

    def deduct_inventory(self, expr: str = "", ref_date: Optional[date] = None) -> str:
        """
        库存减量与按已发布餐次幂等核销（分离于 /清库存）：
        - `/扣库存 今日`（或无参数默认核销今日已做餐次）：按当天已发布菜单的配料用量自动扣减库存，同一餐次不会重复扣减；
        - `/扣库存 牛腩 250克` 或 `/扣库存 鸡蛋2个`：按精确用量扣减并保留剩余量。
        """
        s = (expr or "").strip()
        if not s or s in ("今日", "今天", "today"):
            return self.deduct_published_meals_for_date(ref_date or date.today())

        parsed = try_fast_parse_inventory_text(s)
        if not parsed:
            return "用法：\n· `/扣库存 今日`（按今天已发布菜单自动核销配料，防重复扣减）\n· `/扣库存 牛腩250克，鸡蛋2个`（按指定用量扣减）"

        changes: List[str] = []
        with self.db.tx() as conn:
            for it in parsed:
                std = normalize_ingredient_name(it["name"])
                sub_val, sub_unit = to_base_amount(std, float(it["quantity"]), str(it["unit"]))
                row = conn.execute(
                    """SELECT id, quantity FROM ingredients_inventory
                       WHERE household_id = ? AND std_name = ? AND unit = ? AND status = 'in_stock'""",
                    (self.hid, std, sub_unit),
                ).fetchone()
                if not row:
                    changes.append(f"{std}（不在库，跳过）")
                    continue
                rem = round(float(row["quantity"]) - sub_val, 2)
                if rem <= 1e-6:
                    conn.execute("DELETE FROM ingredients_inventory WHERE id = ?", (row["id"],))
                    changes.append(f"{std}（已用完移除）")
                else:
                    conn.execute(
                        "UPDATE ingredients_inventory SET quantity = ?, updated_at = ? WHERE id = ?",
                        (rem, self.db.now_iso(), row["id"]),
                    )
                    changes.append(f"{std}（剩余 {self._human_stock_str(std, rem, sub_unit)}）")
            self._bump_inventory_and_refresh_drafts(conn)
        return "✓ 已核销扣减库存：\n· " + "\n· ".join(changes)

    def deduct_published_meals_for_date(self, target_date: date) -> str:
        d_str = target_date.isoformat()
        bundle = self.get_published_bundle_for_date(target_date)
        if not bundle:
            return f"日期 {d_str} 没有已定稿发布的菜单，无法自动核销。"
        day_items = [it for it in bundle["items"] if it["meal_date"] == d_str]
        if not day_items:
            return f"日期 {d_str} 未安排在家用餐，无需核销库存。"

        now_iso = self.db.now_iso()
        deducted_meals: List[str] = []
        skipped_meals: List[str] = []
        with self.db.tx() as conn:
            for it in day_items:
                mt = it["meal_type"]
                done = conn.execute(
                    """SELECT 1 FROM inventory_deductions
                       WHERE household_id = ? AND meal_date = ? AND meal_type = ?""",
                    (self.hid, d_str, mt),
                ).fetchone()
                if done:
                    skipped_meals.append(it["meal_cn"])
                    continue
                for d in it["dishes"]:
                    for ing in d.get("ingredients") or []:
                        std = normalize_ingredient_name(str(ing.get("name") or ""))
                        if not std:
                            continue
                        sub_val, sub_unit = to_base_amount(std, float(ing.get("quantity") or 0), str(ing.get("unit") or "克"))
                        row = conn.execute(
                            """SELECT id, quantity FROM ingredients_inventory
                               WHERE household_id = ? AND std_name = ? AND unit = ? AND status = 'in_stock'""",
                            (self.hid, std, sub_unit),
                        ).fetchone()
                        if row:
                            rem = round(float(row["quantity"]) - sub_val, 2)
                            if rem <= 1e-6:
                                conn.execute("DELETE FROM ingredients_inventory WHERE id = ?", (row["id"],))
                            else:
                                conn.execute(
                                    "UPDATE ingredients_inventory SET quantity = ?, updated_at = ? WHERE id = ?",
                                    (rem, now_iso, row["id"]),
                                )
                conn.execute(
                    """INSERT INTO inventory_deductions(household_id, meal_date, meal_type, plan_id, deducted_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (self.hid, d_str, mt, bundle["id"], now_iso),
                )
                deducted_meals.append(it["meal_cn"])
            if deducted_meals:
                self._bump_inventory_and_refresh_drafts(conn)

        if not deducted_meals and skipped_meals:
            return f"ℹ️ {d_str} 的 {'、'.join(skipped_meals)} 此前已核销过，未重复扣减。"
        msg = f"✓ 已按 {d_str} 定稿菜谱自动核销：{'、'.join(deducted_meals)}"
        if skipped_meals:
            msg += f"（已跳过重复核销：{'、'.join(skipped_meals)}）"
        return msg

    @staticmethod
    def _human_stock_str(std_name: str, qty: float, unit: str) -> str:
        if std_name == "鸡蛋" and unit == "克":
            approx_n = round(qty / 55.0, 1)
            n_str = int(approx_n) if float(approx_n).is_integer() else approx_n
            return f"{n_str}个({int(round(qty))}克)"
        q = int(qty) if float(qty).is_integer() else round(qty, 1)
        return f"{q}{unit}"

    def list_inventory(self) -> List[Dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                """SELECT * FROM ingredients_inventory
                   WHERE household_id = ? AND status = 'in_stock'
                   ORDER BY freshness_tier ASC, category ASC, std_name ASC""",
                (self.hid,),
            ).fetchall()
        return [dict(r) for r in rows]

    def evaluate_stock_sufficiency(
        self,
        inv: Sequence[Dict[str, Any]],
        upcoming_slots: Optional[Sequence[ResolvedMealSlot]] = None,
        *,
        plan_items: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Tuple[bool, str]:
        """
        基于实际可用克重与未来 3 天排班用餐人次数综合评估库存充足度：
        防止 '5 种食材各 1 克' 被误判为充足，也允许 '3 种大分量肉菜（足够吃 3 天）' 通过评估。
        """
        main_items = [x for x in inv if x["std_name"] not in STAPLE_SEASONINGS]
        if not main_items:
            return (
                True,
                "当前可用主食材为空，请对照备货清单核对冰箱后再采购。",
            )

        # 按正餐人次粗估备料。这里只统计食材重量。
        if plan_items:
            meals = [(i["meal_date"], i["meal_type"], len(i["diners"])) for i in plan_items]
        else:
            meals = [(s.meal_date, s.meal_type, len(s.diners)) for s in upcoming_slots or () if s.enabled]
        first_3_dates = sorted({day for day, _, _ in meals})[:3]
        headcount_3d = sum(n for day, kind, n in meals
                           if day in first_3_dates and kind in ("lunch", "dinner")) if meals else 15
        headcount_3d = max(6, headcount_3d)

        min_meat_egg_g = headcount_3d * 75.0
        min_veggie_g = headcount_3d * 110.0

        meat_egg_g = sum(
            float(x["quantity"]) for x in main_items
            if x["category"] in ("肉禽水产", "蛋奶豆制") and x["unit"] == "克"
        )
        veggie_g = sum(
            float(x["quantity"]) for x in main_items
            if x["category"] in ("绿叶蔬菜", "瓜茄菌菇", "根茎耐储") and x["unit"] == "克"
        )

        missing_parts: List[str] = []
        if meat_egg_g < min_meat_egg_g * 0.6:
            missing_parts.append(f"肉禽水产和蛋奶豆制品共约 {meat_egg_g:g} 克")
        if veggie_g < min_veggie_g * 0.6:
            missing_parts.append(f"蔬菜菌菇约 {veggie_g:g} 克")

        total_g = meat_egg_g + veggie_g
        min_total_g = min_meat_egg_g + min_veggie_g
        if total_g < min_total_g * 0.75 or missing_parts:
            reason = "按食材重量估算，前 3 天正餐备料可能不足。"
            if missing_parts:
                reason += "，".join(missing_parts) + "。"
            unknown = [f"{x['std_name']}{x['quantity']:g}{x['unit']}" for x in main_items
                       if x["unit"] != "克"]
            if unknown:
                reason += "、".join(unknown) + "未计入重量。"
            return True, reason
        return False, ""

    def format_inventory_summary(self) -> str:
        inv = self.list_inventory()
        if not inv:
            return "🧊 已确认库存为空。"
        tier_labels = {
            1: "🔴 优先吃",
            2: "🟡 随后吃",
            3: "🟢 耐放或冷冻",
        }
        grouped: Dict[int, List[str]] = {1: [], 2: [], 3: []}
        for r in inv:
            q_str = self._human_stock_str(r["std_name"], float(r["quantity"]), r["unit"])
            grouped.setdefault(int(r["freshness_tier"]), []).append(f"{r['std_name']} {q_str}({r['storage_zone']})")
        lines = [f"🧊 已确认库存（共 {len(inv)} 项）"]
        for t in (1, 2, 3):
            if grouped.get(t):
                lines.append(f"{tier_labels[t]}  " + "、".join(grouped[t]))
        low_alert, reason = self.evaluate_stock_sufficiency(inv)
        if low_alert:
            lines.append(f"\n⚠️ 备货提示：{reason}")
        return "\n".join(lines)

    # ───────────────────────── 2. 两阶段混合一周菜单引擎 ─────────────────────────

    @staticmethod
    def target_monday(ref_date: Optional[date] = None, week_hint: str = "") -> date:
        """
        统一目标周解析：
        - 显式指定 '本周' / '这周' -> 当周周一
        - 显式指定 '下周' / '次周' -> 下周周一
        - 未指定时：周五~周日默认规划下周，周一~周四默认规划本周
        """
        d = ref_date or date.today()
        cur_mon = d - timedelta(days=d.weekday())
        hint = (week_hint or "").strip()
        if any(k in hint for k in ("本周", "这周")):
            return cur_mon
        if any(k in hint for k in ("下周", "次周")):
            return cur_mon + timedelta(days=7)
        if d.weekday() >= 4:
            return cur_mon + timedelta(days=7)
        return cur_mon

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
        """
        逐道菜合并 (菜名 + 结构化配料名称 + 步骤) 校验成员过敏原与儿童免辣硬约束：
        - 对已知的禁用项及其常见别名执行保守筛查；
        - 区分每道菜独立的辣味与分盛保护，防止一道菜写了 '盛出' 误放行同餐另一道纯辣菜；
        - 精准词表不误伤《水煮蛋》《水煮虾》。
        """
        slot_lookup = {(s.meal_date, s.meal_type): s for s in active_slots}

        def _validate(data: Dict[str, Any]) -> Optional[str]:
            meals = data.get("meals") or []
            err = validate_against_schema(meals, MENU_PLAN_SCHEMA["properties"]["meals"])
            if err:
                return err
            got_keys = set()
            for m in meals:
                md = str(m.get("meal_date") or "").strip()
                mt = str(m.get("meal_type") or "").strip()
                key = (md, mt)
                if key not in slot_lookup:
                    return f"{md} {mt} 不在有效排班内"
                if key in got_keys:
                    return f"{md} {mt} 重复排餐"
                dishes = m.get("dishes") or []
                if not dishes:
                    return f"{md} {mt} 菜品列表为空"
                got_keys.add(key)

                slot = slot_lookup[key]
                meal_tip = str(m.get("elder_kid_tip") or "")

                unprotected_spicy_dishes: List[str] = []

                for d in dishes:
                    d_name = str(d.get("name") or "")
                    d_steps = " ".join(str(s) for s in (d.get("steps") or []))
                    if not d_steps.strip():
                        return f"{md} {slot.meal_cn} 的《{d_name}》缺少做法"
                    for ing in d["ingredients"]:
                        std = normalize_ingredient_name(ing["name"])
                        val, _ = to_base_amount(std, ing["quantity"], ing["unit"])
                        if not std or not ing["unit"].strip() or not math.isfinite(val) or round(val, 2) <= 0:
                            return f"{md} {slot.meal_cn} 的《{d_name}》配料数量或单位无效"
                    ing_names = [
                        normalize_ingredient_name(str(i.get("name") or "")) + " " + str(i.get("name") or "")
                        for i in (d.get("ingredients") or [])
                    ]
                    per_dish_blob = f"{d_name} {' '.join(ing_names)} {d_steps}"

                    # 1. 逐道菜 + 配料表检查全部出席成员过敏原
                    for diner in slot.diners:
                        alg = forbidden_term(diner, f"{per_dish_blob} {meal_tip}")
                        if alg:
                            return f"{md} {slot.meal_cn} 的《{d_name}》与 {diner.display_name} 的过敏原或禁用项冲突：{alg}"

                    # 2. 逐道菜辣味检测
                    is_dish_spicy = any(sp in per_dish_blob for sp in SPICY_KEYWORDS)
                    if is_dish_spicy:
                        dish_has_split = SAFE_SPLIT.search(d_steps)
                        meal_tip_mentions_this = (
                            SAFE_SPLIT.search(meal_tip)
                            and (len(dishes) == 1 or d_name in meal_tip)
                        )
                        if not (dish_has_split or meal_tip_mentions_this):
                            unprotected_spicy_dishes.append(d_name)

                if slot.has_child and unprotected_spicy_dishes:
                    return (
                        f"{md} {slot.meal_cn} 有儿童用餐，菜品《{'、'.join(unprotected_spicy_dishes)}》含辣椒/辛辣配料，"
                        "且未提供明确的『先盛出儿童清淡份再加辣』或免辣措施"
                    )

            missing = set(slot_lookup.keys()) - got_keys
            if missing:
                sample = sorted(missing)[:3]
                return f"遗漏了应排餐次：{sample}（共漏排 {len(missing)} 顿）"
            return None

        return _validate

    def validate_bundle(self, bundle: Dict[str, Any]) -> Optional[str]:
        """按最新家庭成员及排班检查实际餐次，不能只读原始模型输出。"""
        if bundle.get("household_id") != self.hid:
            return "菜单不属于当前家庭"
        slots = self.identity.resolve_week_schedule(date.fromisoformat(bundle["week_start"]))
        active = [s for s in slots if s.enabled]
        items = bundle.get("items") or []
        reason = self._build_menu_domain_validator(active)({"meals": items})
        if reason:
            return reason
        by_key = {(s.meal_date, s.meal_type): s for s in active}
        for item in items:
            slot = by_key[(item["meal_date"].strip(), item["meal_type"].strip())]
            if item["diners"] != slot.diner_names or item["spec"] != slot.spec:
                return f"{slot.weekday_cn}{slot.meal_cn} 用餐成员或规格已变化，请重新排菜"
        return None

    def _sync_plan_json(self, conn: Any, draft_uid: str) -> None:
        """换菜与排班调整后更新原始快照，避免投影或后续发布带上旧配料。"""
        row = conn.execute(
            "SELECT plan_json FROM meal_plans WHERE id=? AND household_id=? AND status='draft'",
            (draft_uid, self.hid),
        ).fetchone()
        if not row:
            return
        plan = json.loads(row["plan_json"])
        plan["meals"] = [
            {"meal_date": r["meal_date"], "meal_type": r["meal_type"],
             "dishes": json.loads(r["dishes_json"]), "elder_kid_tip": r["elder_kid_tip"]}
            for r in conn.execute(
                """SELECT meal_date, meal_type, dishes_json, elder_kid_tip FROM meal_plan_items
                   WHERE plan_id = ? ORDER BY meal_date,
                   CASE meal_type WHEN 'breakfast' THEN 0 WHEN 'lunch' THEN 1 ELSE 2 END""", (draft_uid,),
            )
        ]
        conn.execute("UPDATE meal_plans SET plan_json=? WHERE id=?",
                     (json.dumps(plan, ensure_ascii=False), draft_uid))

    def _remember_purchases(self, conn: Any) -> None:
        conn.execute(
            """INSERT OR IGNORE INTO kitchen_purchase_marks
               (household_id, week_key, std_name, unit, recorded_at)
               SELECT p.household_id, p.week_key, s.std_name, s.unit, ?
               FROM shopping_list_items s JOIN meal_plans p ON s.plan_id = p.id
               WHERE p.household_id = ? AND s.is_bought = 1""",
            (self.db.now_iso(), self.hid),
        )

    def _available_before_week(self, conn: Any, week_start: str) -> Dict[Tuple[str, str], float]:
        """仅在内存分配早于目标周、尚未执行的正式菜单。其他草稿不占用实物。"""
        inv = conn.execute(
            """SELECT std_name, quantity, unit FROM ingredients_inventory
               WHERE household_id = ? AND status = 'in_stock'""", (self.hid,),
        ).fetchall()
        remaining = {(r["std_name"], r["unit"]): float(r["quantity"]) for r in inv}
        earlier = conn.execute(
            """SELECT i.dishes_json FROM meal_plan_items i JOIN meal_plans p ON p.id = i.plan_id
               WHERE p.household_id = ? AND p.status = 'published'
               AND i.meal_date >= ? AND i.meal_date < ?
               AND NOT EXISTS (SELECT 1 FROM inventory_deductions d
                   WHERE d.household_id = p.household_id AND d.meal_date = i.meal_date
                   AND d.meal_type = i.meal_type)""",
            (self.hid, date.today().isoformat(), week_start),
        )
        for row in earlier:
            for dish in json.loads(row["dishes_json"]):
                for ing in dish["ingredients"]:
                    std = normalize_ingredient_name(ing["name"])
                    amount, unit = to_base_amount(std, ing["quantity"], ing["unit"])
                    key = (std, unit)
                    remaining[key] = max(0.0, remaining.get(key, 0.0) - amount)
        return remaining

    @staticmethod
    def classify_shopping(rows, stock):
        """数据库保留同单位差额。展示和提醒共用同一规则，其他单位的库存不猜重。"""
        available = sorted(stock.items())
        result = []
        for row in rows:
            item = dict(row, stock_check="")
            name, unit = item["std_name"], item["unit"]
            other = [f"{qty:g}{u}" for (n, u), qty in available
                     if n == name and u != unit and qty > 0]
            if other and not item.get("is_staple_check") and item["to_buy_qty"] > 0:
                note = f"{name} 需{item['needed_qty']:g}{unit}"
                if item["in_stock_qty"]:
                    note += f"，已抵{item['in_stock_qty']:g}{unit}"
                note += "，库存" + "、".join(other) + "未换算"
                item.update(stock_check=note, to_buy_qty=0, display_buy_qty=0, buy_timing="")
            result.append(item)
        return result

    def _recompute_shopping_list(self, conn: Any, plan_uid: str,
                                 *, refresh_later: bool = True) -> List[Dict[str, Any]]:
        """
        阶段 3（Python 确定性算术）：
        - 按用餐日期时间顺序依次分配抵扣现有库存；
        - 持久化精确未舍入的需求、库存抵扣与净缺口（克重），同时生成向上取整的友好采购规格；
        - 按『库存耗尽后首次产生净缺口的实际星期』决定易腐鲜菜是周日买还是周三补鲜菜！
        """
        plan = conn.execute(
            "SELECT week_key, week_start, status FROM meal_plans WHERE household_id = ? AND id = ?",
            (self.hid, plan_uid),
        ).fetchone()
        if not plan:
            raise ValueError("当前家庭未找到该菜单")
        self._remember_purchases(conn)
        bought = {(r["std_name"], r["unit"]) for r in conn.execute(
            "SELECT std_name, unit FROM kitchen_purchase_marks WHERE household_id = ? AND week_key = ?",
            (self.hid, plan["week_key"]),
        )}
        item_rows = conn.execute(
            """SELECT i.meal_date, i.weekday_key, i.meal_type, i.dishes_json FROM meal_plan_items i
               WHERE i.plan_id = ? AND i.meal_date >= ?
               AND NOT EXISTS (SELECT 1 FROM inventory_deductions d
                   WHERE d.household_id = ? AND d.meal_date = i.meal_date AND d.meal_type = i.meal_type)
               ORDER BY i.meal_date, CASE i.meal_type WHEN 'breakfast' THEN 0 WHEN 'lunch' THEN 1 ELSE 2 END""",
            (plan_uid, date.today().isoformat(), self.hid),
        ).fetchall()
        total_initial_stock = self._available_before_week(conn, plan["week_start"])
        remaining_stock = total_initial_stock.copy()

        # 按天顺序累计需求并模拟扣减库存，记录首次出现净缺口的星期索引与周初/周后半段缺口拆分
        agg_needed: Dict[Tuple[str, str], float] = {}
        first_shortage_wk: Dict[Tuple[str, str], int] = {}
        first_shortage_slot: Dict[Tuple[str, str], str] = {}
        first_shortage_date: Dict[Tuple[str, str], str] = {}
        early_shortage: Dict[Tuple[str, str], float] = {}  # 周一~周三缺口
        late_shortage: Dict[Tuple[str, str], float] = {}   # 周四~周日缺口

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
                    val, bu = to_base_amount(std, qty, unit)
                    k = (std, bu)
                    agg_needed[k] = agg_needed.get(k, 0.0) + val

                    avail = remaining_stock.get(k, 0.0)
                    if avail >= val:
                        remaining_stock[k] = avail - val
                    else:
                        deficit = val - avail
                        remaining_stock[k] = 0.0
                        if k not in first_shortage_wk:
                            first_shortage_wk[k] = wk_idx
                            first_shortage_slot[k] = WEEKDAY_CN[r["weekday_key"]] + MEAL_CN[r["meal_type"]]
                            first_shortage_date[k] = r["meal_date"]
                        if wk_idx <= 2:
                            early_shortage[k] = early_shortage.get(k, 0.0) + deficit
                        else:
                            late_shortage[k] = late_shortage.get(k, 0.0) + deficit

        conn.execute("DELETE FROM shopping_list_items WHERE plan_id = ?", (plan_uid,))
        shopping_rows: List[Dict[str, Any]] = []

        for (std, base_u), need_val in sorted(agg_needed.items()):
            is_staple = 1 if std in STAPLE_SEASONINGS else 0
            _, aisle, tier, _, _ = classify_ingredient(std)
            init_stock = total_initial_stock.get((std, base_u), 0.0)
            exact_diff = max(0.0, round(need_val - init_stock, 2))

            if not is_staple and exact_diff <= 1e-6:
                continue
            if is_staple and init_stock > 0:
                continue

            disp_buy, disp_unit = format_purchase_suggestion(std, exact_diff if exact_diff > 0 else need_val, base_u)
            shortage_wk = first_shortage_wk.get((std, base_u), 0)
            e_short = early_shortage.get((std, base_u), 0.0)
            l_short = late_shortage.get((std, base_u), 0.0)

            if is_staple:
                timing = "🧂 开火前核对常备调料"
            elif tier == 1 and e_short > 1e-6 and l_short > 1e-6:
                # 周总量只取整一次。周初多买的余量能用于后半周，不能再给第二批独立进位。
                early = min(disp_buy, format_purchase_suggestion(std, e_short, base_u)[0])
                late = round(disp_buy - early, 2)
                first = first_shortage_slot[(std, base_u)]
                timing = (f"首批在{first}前备好，前一周日买{early:g}{disp_unit} + 周三补{late:g}{disp_unit}"
                          if late > 0 else f"{first}前备齐")
            elif tier == 1 and shortage_wk >= 3:
                timing = f"{first_shortage_slot[(std, base_u)]}前备齐，周三补买"
            else:
                timing = f"{first_shortage_slot[(std, base_u)]}前备齐"

            entry = {
                "std_name": std,
                "aisle_category": aisle,
                "needed_qty": round(need_val, 2),
                "in_stock_qty": round(min(init_stock, need_val), 2),
                "to_buy_qty": 0.0 if is_staple else exact_diff,
                "display_buy_qty": 0.0 if is_staple else disp_buy,
                "unit": base_u,
                "display_unit": disp_unit,
                "buy_timing": timing,
                "is_staple_check": is_staple,
                "is_bought": int((std, base_u) in bought),
                "first_shortage_date": "" if is_staple else first_shortage_date[(std, base_u)],
            }
            conn.execute(
                """INSERT INTO shopping_list_items(
                   plan_id, std_name, aisle_category, needed_qty, in_stock_qty,
                   to_buy_qty, display_buy_qty, unit, display_unit, buy_timing, is_staple_check, is_bought, first_shortage_date)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    plan_uid,
                    entry["std_name"],
                    entry["aisle_category"],
                    entry["needed_qty"],
                    entry["in_stock_qty"],
                    entry["to_buy_qty"],
                    entry["display_buy_qty"],
                    entry["unit"],
                    entry["display_unit"],
                    entry["buy_timing"],
                    entry["is_staple_check"],
                    entry["is_bought"],
                    entry["first_shortage_date"],
                ),
            )
            shopping_rows.append(entry)

        if refresh_later and plan["status"] == "published":
            self.refresh_shopping_lists(conn, after=plan["week_start"])
        return self.classify_shopping(shopping_rows, total_initial_stock)

    async def generate_weekly_menu(
        self,
        extra_note: str = "",
        ref_monday: Optional[date] = None,
    ) -> str:
        """
        生成一周菜单草稿（写入独立的 `:draft` 记录，绝不覆盖或破坏线上正在服务的 `:pub` 已发布版本）。
        """
        monday = ref_monday or self.target_monday(week_hint=extra_note)
        monday = monday - timedelta(days=monday.weekday())
        sunday = monday + timedelta(days=6)
        week_key = self.week_key_for_monday(monday)
        draft_uid = self.make_plan_uid(week_key, "draft")
        pub_uid = self.make_plan_uid(week_key, "published")

        all_slots = self.identity.resolve_week_schedule(monday)
        active_slots = [s for s in all_slots if s.enabled]
        if not active_slots:
            return "当前一周排班中所有餐次均被设为“不做”，请先用 `/排班` 开启需要做饭的餐次。"

        inv = self.list_inventory()
        with self.db.read() as conn:
            stock = self._available_before_week(conn, monday.isoformat())
        inv = [dict(r, quantity=stock[(r["std_name"], r["unit"])]) for r in inv
               if stock.get((r["std_name"], r["unit"]), 0.0) > 0]
        low_alert, low_reason = self.evaluate_stock_sufficiency(inv, upcoming_slots=active_slots)
        fav_hint = self._read_favorite_recipes_hint()

        inv_lines = [
            f"- {r['std_name']} {self._human_stock_str(r['std_name'], float(r['quantity']), r['unit'])}（保鲜 Tier{r['freshness_tier']}，{r['storage_zone']}）"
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
                    tag += f",严禁过敏原:{'/'.join(d.allergies)}"
                tag += ")"
                diet_tags.append(tag)
            slot_lines.append(
                f"- {s.meal_date} ({s.weekday_cn}) [{s.meal_type}/{s.meal_cn}]｜用餐: {', '.join(diet_tags)}｜规格: {s.spec}"
            )

        sys_prompt = (
            "你是资深中国家庭营养师与适老化家常菜主厨。请严格按照给定的【三餐出席排班表】与【冰箱现有食材】生成一周菜单 JSON（附 0~1 的 confidence）。\n"
            "硬性规则：\n"
            "1. 必须覆盖排班表中列出的每一个 (meal_date, meal_type)，一顿都不能漏。\n"
            "2. 保鲜期优先：Tier1（绿叶菜/鲜鱼/豆腐）优先排在周一、周二；Tier2 排周三、周四；Tier3（冻品/根茎）排周五至周日。\n"
            "3. 老人掌勺减负：每道菜 steps 控制在 3 步极简大白话（每步不超过 18 字），不要复杂西餐烘焙。\n"
            "4. 过敏原与老幼同源分盛：严禁使用任何出席成员的过敏原食材！凡有儿童(child)出席的餐次，严禁无保护重辣或带细刺鱼类；"
            "若大人菜需微辣，必须在该菜 steps 及 elder_kid_tip 写明『先盛出宝宝和老人清淡软烂份，锅底再加辣给大人』。\n"
            "5. 每道菜的 ingredients 必须给出明确的中文标准食材名、大于 0 的数值 quantity 与常用单位（克/毫升/个）。\n"
            "6. 在满足禁用项和排班的前提下，同餐不同菜和主食尽量不重复主料，相邻餐次轮换主料。"
        )
        user_prompt = (
            f"【家庭拿手菜偏好参考】\n{fav_hint}\n\n"
            f"【冰箱现有库存（按保鲜紧急度排序）】\n" + "\n".join(inv_lines) + "\n\n"
            f"【本周需排菜餐次清单（共 {len(active_slots)} 顿）】\n" + "\n".join(slot_lines)
            + (f"\n\n【用户本周特别嘱咐】\n{extra_note}" if extra_note.strip() else "")
        )

        task = TaskProfile(
            task_name="weekly_menu_plan",
            privacy="strict_local",
            modality="text",
            complexity="high",
            latency_sla="tolerant",
            json_schema=MENU_PLAN_SCHEMA,
            domain_validator=self._build_menu_domain_validator(active_slots),
        )
        # 试用可直接生成模板草稿，避免整周推理超时使其他本地任务进入冷却。
        policy = getattr(self.ai, "policy", {}) or {}
        template_only = policy.get("template_weekly_menu") is True
        ai_res = None
        if not template_only:
            try:
                ai_res = await self.ai.execute(task, sys_prompt, user_prompt)
            except RuntimeError:
                pass
        if ai_res is None:
            suggestions: Sequence[str] = ()
            grams = {name: qty for (name, unit), qty in stock.items() if unit == "克" and qty > 0}
            if not template_only and policy.get("meal_candidates") is True:
                names = sorted(set(grams).intersection(MEAL_INGREDIENTS))[:32]
                if names:
                    try:
                        proposal = await self.ai.plan_candidates(
                            kind="meals", ingredients=names, servings=max(len(s.diners) for s in active_slots),
                        )
                        suggestions = proposal.data["suggestions"]
                    except (RuntimeError, ValueError):
                        pass
            try:
                data = build_template_menu(active_slots, grams, suggestions=suggestions, note=extra_note)
            except RecipeGap as gap:
                return f"未生成菜单，原计划保留。{gap}。"
            ai_res = AIResult(data=data, provider_id="本地家常模板", latency_ms=0)
        reason = validate_against_schema(ai_res.data, MENU_PLAN_SCHEMA) or task.domain_validator(ai_res.data)
        if reason:
            return f"菜单校验未通过，原计划保留。{reason}"
        meals_by_key = {
            (str(m["meal_date"]).strip(), str(m["meal_type"]).strip()): m
            for m in (ai_res.data.get("meals") or [])
        }

        now_iso = self.db.now_iso()
        with self.db.tx() as conn:
            if all_slots != self.identity.resolve_week_schedule(monday):
                return "排菜期间家庭成员或排班发生变化，请按最新安排重新生成。"
            self._remember_purchases(conn)
            pub_row = conn.execute(
                "SELECT revision FROM meal_plans WHERE id = ?", (pub_uid,)
            ).fetchone()
            next_rev = (int(pub_row["revision"]) + 1) if pub_row else 1

            conn.execute(
                """INSERT OR REPLACE INTO meal_plans(
                   id, household_id, week_key, week_start, week_end, status, revision,
                   low_stock_alert, low_stock_reason, plan_json, obsidian_path, video_path, created_at, published_at)
                   VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, '', '', ?, '')""",
                (
                    draft_uid,
                    self.hid,
                    week_key,
                    monday.isoformat(),
                    sunday.isoformat(),
                    next_rev,
                    1 if low_alert else 0,
                    low_reason,
                    json.dumps(ai_res.data, ensure_ascii=False),
                    now_iso,
                ),
            )
            conn.execute("DELETE FROM meal_plan_items WHERE plan_id = ?", (draft_uid,))
            for s in active_slots:
                m_obj = meals_by_key[(s.meal_date, s.meal_type)]
                conn.execute(
                    """INSERT INTO meal_plan_items(
                       plan_id, meal_date, weekday_key, meal_type, diners_json, spec,
                       dishes_json, elder_kid_tip, audio_path, image_path)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '')""",
                    (
                        draft_uid,
                        s.meal_date,
                        s.weekday_key,
                        s.meal_type,
                        json.dumps(s.diner_names, ensure_ascii=False),
                        s.spec,
                        json.dumps(m_obj.get("dishes") or [], ensure_ascii=False),
                        str(m_obj.get("elder_kid_tip") or "").strip(),
                    ),
                )
            self._recompute_shopping_list(conn, draft_uid)

        return self.format_plan_overview(draft_uid, provider_note=ai_res.provider_id, preview=True)

    def _hydrate_bundle(self, conn: Any, p_row: Any) -> Dict[str, Any]:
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
        plan_dict["display_id"] = plan_dict.get("week_key") or pid.split(":")[1] if ":" in pid else pid
        plan_dict["items"] = items
        stock = self._available_before_week(conn, p_row["week_start"])
        plan_dict["shopping"] = self.classify_shopping(shopping, stock)
        # 草稿生成后可能重新盘点，预览和定稿都按当前可用量提示，避免复用旧文案。
        if p_row["week_end"] >= date.today().isoformat():
            inv = [dict(std_name=name, unit=u, quantity=q, category=classify_ingredient(name)[0])
                   for (name, u), q in stock.items() if q > 0]
            alert, reason = self.evaluate_stock_sufficiency(inv, plan_items=items)
            plan_dict.update(low_stock_alert=int(alert), low_stock_reason=reason)
        return plan_dict

    def get_plan_bundle(self, plan_uid: Optional[str] = None, week_hint: str = "") -> Optional[Dict[str, Any]]:
        """管理员视角获取当前活跃菜单（优先指定周或最新编辑的草稿 draft，无草稿时查看最新 published）。"""
        with self.db.read() as conn:
            if plan_uid:
                p_row = conn.execute(
                    "SELECT * FROM meal_plans WHERE id = ? AND household_id = ?",
                    (plan_uid, self.hid),
                ).fetchone()
                return self._hydrate_bundle(conn, p_row) if p_row else None

            if any(k in week_hint for k in ("本周", "这周", "下周", "次周")):
                mon = self.target_monday(week_hint=week_hint)
                wk = self.week_key_for_monday(mon)
                p_row = conn.execute(
                    """SELECT * FROM meal_plans
                       WHERE household_id = ? AND week_key = ?
                       ORDER BY CASE WHEN status = 'draft' THEN 0 ELSE 1 END LIMIT 1""",
                    (self.hid, wk),
                ).fetchone()
                return self._hydrate_bundle(conn, p_row) if p_row else None

            # 默认优先取最新待定稿草稿，若无待定稿草稿则取当前日期所在已发布周或最新已发布周
            p_row = conn.execute(
                """SELECT * FROM meal_plans
                   WHERE household_id = ? AND status = 'draft'
                   ORDER BY created_at DESC LIMIT 1""",
                (self.hid,),
            ).fetchone()
            if p_row:
                return self._hydrate_bundle(conn, p_row)

        return self.get_published_bundle_for_date(date.today()) or self.get_latest_published_bundle()

    def get_published_bundle_for_date(self, target_date: date) -> Optional[Dict[str, Any]]:
        """严格按自然日查询已定稿发布（published）的那一周菜单（彻底杜绝未定稿泄漏与周五定稿下周冲掉本周菜单）。"""
        d_str = target_date.isoformat()
        with self.db.read() as conn:
            p_row = conn.execute(
                """SELECT * FROM meal_plans
                   WHERE household_id = ? AND status = 'published'
                     AND week_start <= ? AND week_end >= ?
                   ORDER BY published_at DESC LIMIT 1""",
                (self.hid, d_str, d_str),
            ).fetchone()
            return self._hydrate_bundle(conn, p_row) if p_row else None

    def get_latest_published_bundle(self) -> Optional[Dict[str, Any]]:
        """严格只读最新已定稿（published）菜单，绝不回退到 draft。"""
        with self.db.read() as conn:
            p_row = conn.execute(
                """SELECT * FROM meal_plans
                   WHERE household_id = ? AND status = 'published'
                   ORDER BY week_start DESC, published_at DESC LIMIT 1""",
                (self.hid,),
            ).fetchone()
            return self._hydrate_bundle(conn, p_row) if p_row else None

    def get_elder_web_bundle(self, ref_date: Optional[date] = None) -> Optional[Dict[str, Any]]:
        """供适老化网页专用：优先展示今天所属的已发布周菜单；若本周尚未发布但已提前定稿下周，则展示下周已发布菜单；绝不返回草稿。"""
        d = ref_date or date.today()
        cur_pub = self.get_published_bundle_for_date(d)
        if cur_pub:
            return cur_pub
        return self.get_latest_published_bundle()

    def _ensure_editable_draft_for_week(self, conn: Any, week_key: str) -> Optional[str]:
        """
        确保目标周存在可安全编辑的 `:draft` 副本：
        - 若已有 `:draft` 直接返回其 ID；
        - 若仅有 `:pub`（已发布菜单），自动将其完整克隆为 `:draft` 供换菜编辑，线上 `:pub` 与旧视频纹丝不动！
        """
        draft_uid = self.make_plan_uid(week_key, "draft")
        d_row = conn.execute("SELECT id FROM meal_plans WHERE id = ?", (draft_uid,)).fetchone()
        if d_row:
            return draft_uid

        pub_uid = self.make_plan_uid(week_key, "published")
        p_row = conn.execute("SELECT * FROM meal_plans WHERE id = ?", (pub_uid,)).fetchone()
        if not p_row:
            return None

        now_iso = self.db.now_iso()
        conn.execute(
            """INSERT INTO meal_plans(
               id, household_id, week_key, week_start, week_end, status, revision,
               low_stock_alert, low_stock_reason, plan_json, obsidian_path, video_path, created_at, published_at)
               VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, '', '', ?, '')""",
            (
                draft_uid,
                self.hid,
                p_row["week_key"],
                p_row["week_start"],
                p_row["week_end"],
                int(p_row["revision"] or 1) + 1,
                p_row["low_stock_alert"],
                p_row["low_stock_reason"],
                p_row["plan_json"],
                now_iso,
            ),
        )
        items = conn.execute(
            "SELECT * FROM meal_plan_items WHERE plan_id = ? ORDER BY meal_date ASC, id ASC",
            (pub_uid,),
        ).fetchall()
        for it in items:
            conn.execute(
                """INSERT INTO meal_plan_items(
                   plan_id, meal_date, weekday_key, meal_type, diners_json, spec,
                   dishes_json, elder_kid_tip, audio_path, image_path)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '')""",
                (
                    draft_uid,
                    it["meal_date"],
                    it["weekday_key"],
                    it["meal_type"],
                    it["diners_json"],
                    it["spec"],
                    it["dishes_json"],
                    it["elder_kid_tip"],
                ),
            )
        self._recompute_shopping_list(conn, draft_uid)
        return draft_uid

    def sync_draft_with_latest_schedule(self, conn: Any, draft_uid: str) -> List[str]:
        """移除不再做饭的餐次，返回新增餐次或需要重新计算份量的餐次。"""
        p_row = conn.execute(
            "SELECT week_start FROM meal_plans WHERE id = ? AND household_id = ? AND status = 'draft'",
            (draft_uid, self.hid),
        ).fetchone()
        if not p_row:
            return ["未找到当前家庭的菜单草稿"]
        monday = date.fromisoformat(p_row["week_start"])
        slots = self.identity.resolve_week_schedule(monday)
        slot_map = {(s.meal_date, s.meal_type): s for s in slots}
        missing_enabled_slots: List[str] = []

        existing_rows = conn.execute(
            "SELECT id, meal_date, meal_type, diners_json, spec FROM meal_plan_items WHERE plan_id = ?",
            (draft_uid,),
        ).fetchall()
        existing_keys = set()
        for r in existing_rows:
            k = (r["meal_date"], r["meal_type"])
            existing_keys.add(k)
            s_obj = slot_map.get(k)
            if not s_obj or not s_obj.enabled:
                conn.execute("DELETE FROM meal_plan_items WHERE id = ?", (r["id"],))
            elif json.loads(r["diners_json"]) != s_obj.diner_names or r["spec"] != s_obj.spec:
                # 原菜谱份量与出席人员绑定，不能仅更新人数沿用旧份量。
                missing_enabled_slots.append(f"{s_obj.weekday_cn}{s_obj.meal_cn}（人数或菜式规格已变）")

        for s in slots:
            if s.enabled and (s.meal_date, s.meal_type) not in existing_keys:
                missing_enabled_slots.append(f"{s.weekday_cn}{s.meal_cn}")

        self._sync_plan_json(conn, draft_uid)
        self._recompute_shopping_list(conn, draft_uid)
        return missing_enabled_slots

    async def swap_single_meal(self, slot_selector: str, requirement: str) -> str:
        """
        对话式局部换菜：
        - 若对已发布菜单换菜，自动派生 `:draft` 草稿修改，绝不破坏线上已发布菜单与旧视频；
        - 严格检查最新排班（已设为“不做”的餐次拒绝换菜），并完整注入出席成员年龄、忌口与过敏原！
        """
        base_bundle = self.get_plan_bundle(week_hint=slot_selector)
        if not base_bundle:
            return "当前还没有对应周的菜单，请先发送 `/生成菜单`。"

        days, meals = self.identity.parse_slot_selector(slot_selector)
        if len(days) != 1 or len(meals) != 1:
            return "请指明要替换的具体某一餐，例如：`/换菜 周三晚餐 换成清蒸鳕鱼和清炒西兰花`"

        target_wk, target_mt = days[0], meals[0]
        monday = date.fromisoformat(base_bundle["week_start"])
        slots = self.identity.resolve_week_schedule(monday)
        slot_obj = next(s for s in slots if s.weekday_key == target_wk and s.meal_type == target_mt)

        if not slot_obj.enabled:
            with self.db.tx() as conn:
                d_uid = self._ensure_editable_draft_for_week(conn, base_bundle["week_key"])
                if d_uid:
                    self.sync_draft_with_latest_schedule(conn, d_uid)
            return f"排班中【{slot_obj.weekday_cn}{slot_obj.meal_cn}】当前已设为“不做/外出”，无需换菜（若需在家吃请先用 `/排班` 或 `/临时排班` 开启）。"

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

        prev_item = next(
            (it for it in base_bundle["items"] if it["weekday_key"] == target_wk and it["meal_type"] == target_mt),
            None,
        )
        old_dishes = " + ".join(d["name"] for d in prev_item["dishes"]) if prev_item else "（新增开启餐次）"

        diner_profiles_desc = []
        for d in slot_obj.diners:
            desc = f"{d.display_name}({d.age_group}"
            if d.child_age_years:
                desc += f",{d.child_age_years}岁"
            if d.dietary_notes:
                desc += f",{d.dietary_notes}"
            if d.allergies:
                desc += f",严禁过敏原:{'/'.join(d.allergies)}"
            desc += ")"
            diner_profiles_desc.append(desc)

        sys_prompt = (
            "你是家庭营养主厨。请按用户要求替换指定这一顿饭的菜谱（附 0~1 的 confidence），保持适合老人掌勺（每道菜最多3步极简做法），"
            "严禁包含任何出席成员的过敏原食材；若有儿童用餐必须遵守免辣无刺或同源先盛出规范，并输出标准化配料克数/个数。"
            "同餐的菜品与主食尽量避免重复主料。"
        )
        user_prompt = (
            f"餐次：{slot_obj.meal_date}（{slot_obj.weekday_cn}{slot_obj.meal_cn}）\n"
            f"用餐成员详情：{', '.join(diner_profiles_desc)}（规格：{slot_obj.spec}）\n"
            f"原定菜品：{old_dishes}\n"
            f"换菜要求：{requirement}"
        )
        task = TaskProfile(
            task_name="swap_single_meal",
            privacy="strict_local",
            modality="text",
            complexity="medium",
            latency_sla="interactive",
            json_schema=SINGLE_MEAL_SWAP_SCHEMA,
            domain_validator=_single_validator,
        )
        try:
            res = await self.ai.execute(task, sys_prompt, user_prompt)
        except RuntimeError:
            with self.db.read() as conn:
                stock = self._available_before_week(conn, monday.isoformat())
            try:
                fallback = build_template_menu(
                    [slot_obj], {name: qty for (name, unit), qty in stock.items() if unit == "克"},
                    swap=requirement or "换", previous=[d["name"] for d in prev_item["dishes"]] if prev_item else [],
                )
            except RecipeGap as gap:
                return f"没有换菜，原菜单保留。{gap}。"
            res = AIResult(data=dict(fallback["meals"][0], confidence=1.0), provider_id="本地家常模板", latency_ms=0)
        reason = validate_against_schema(res.data, SINGLE_MEAL_SWAP_SCHEMA) or _single_validator(res.data)
        if reason:
            return f"没有换菜，原菜单保留。{reason}"
        new_dishes = res.data.get("dishes") or []
        new_tip = str(res.data.get("elder_kid_tip") or "").strip()

        cloned_from_pub = (base_bundle["status"] == "published")
        with self.db.tx() as conn:
            if slots != self.identity.resolve_week_schedule(monday):
                return "换菜期间家庭成员或排班发生变化，请按最新安排重试。"
            draft_uid = self._ensure_editable_draft_for_week(conn, base_bundle["week_key"])
            assert draft_uid is not None
            self.sync_draft_with_latest_schedule(conn, draft_uid)
            row = conn.execute(
                "SELECT id FROM meal_plan_items WHERE plan_id = ? AND meal_date = ? AND meal_type = ?",
                (draft_uid, slot_obj.meal_date, slot_obj.meal_type),
            ).fetchone()
            if row:
                conn.execute(
                    """UPDATE meal_plan_items
                       SET diners_json = ?, spec = ?, dishes_json = ?, elder_kid_tip = ?, audio_path = '', image_path = ''
                       WHERE id = ?""",
                    (
                        json.dumps(slot_obj.diner_names, ensure_ascii=False),
                        slot_obj.spec,
                        json.dumps(new_dishes, ensure_ascii=False),
                        new_tip,
                        row["id"],
                    ),
                )
            else:
                conn.execute(
                    """INSERT INTO meal_plan_items(
                       plan_id, meal_date, weekday_key, meal_type, diners_json, spec,
                       dishes_json, elder_kid_tip, audio_path, image_path)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '')""",
                    (
                        draft_uid,
                        slot_obj.meal_date,
                        slot_obj.weekday_key,
                        slot_obj.meal_type,
                        json.dumps(slot_obj.diner_names, ensure_ascii=False),
                        slot_obj.spec,
                        json.dumps(new_dishes, ensure_ascii=False),
                        new_tip,
                    ),
                )
            self._sync_plan_json(conn, draft_uid)
            self._recompute_shopping_list(conn, draft_uid)

        new_names = " + ".join(d["name"] for d in new_dishes)
        draft_tip = "（已从已发布菜单派生新草稿，原老人网页不受影响；确认后请发 `/定稿` 更新语音与视频）" if cloned_from_pub else ""
        return (
            f"✓ 已在草稿中替换【{slot_obj.weekday_cn}{slot_obj.meal_cn}】{draft_tip}：\n"
            f"· 原菜品：{old_dishes}\n"
            f"· 新菜品：{new_names}\n"
            + (f"· 👵👶 贴心提示：{new_tip}\n" if new_tip else "")
            + "\n🛒 差额备货清单已自动同步更新（发 `/采购单` 查看，满意请发 `/定稿` 正式发布）。"
        )

    def _week_label(self, week_start: str) -> str:
        for hint in ("本周", "下周"):
            if week_start == self.target_monday(week_hint=hint).isoformat():
                return hint
        return ""

    def format_shopping_list(self, shopping: Sequence[Dict[str, Any]], page: int = 1,
                             page_limit_chars: int = 500, *, week_start: str = "") -> str:
        week = self._week_label(week_start)
        head = f"🛒 {week or week_start}备货清单"
        if not shopping:
            return head + "\n剩余餐次暂无采购缺口。"

        if any("stock_check" not in row for row in shopping):
            with self.db.read() as conn:
                stock = self._available_before_week(conn, week_start or date.today().isoformat())
            shopping = self.classify_shopping(shopping, stock)
        checks = [row["stock_check"] for row in shopping if row["stock_check"]]
        by_aisle: Dict[str, List[str]] = {}
        if checks:
            by_aisle["⚖️ 待核重，核对后再决定是否购买"] = checks
        for row in shopping:
            if row["stock_check"]:
                continue
            name, unit = row["std_name"], row["unit"]
            if row["is_staple_check"]:
                by_aisle.setdefault("🧂 核对常备辅料", []).append(name)
                continue
            qty = row.get("display_buy_qty") or row["to_buy_qty"]
            display_unit = row.get("display_unit") or unit
            line = f"{name} {qty:g}{display_unit} · {row['buy_timing']}"
            if row["in_stock_qty"] > 0:
                credit = self._human_stock_str(name, row["in_stock_qty"], unit)
                line += f"\n  已抵{credit}，净缺{row['to_buy_qty']:g}{unit}"
            if row.get("is_bought"):
                line += "\n  曾标记已购，仍有缺口，请核对实物"
            by_aisle.setdefault(row["aisle_category"], []).append(line)

        # 每页最多 12 项，按剩余项数均分。优先在分区边界换页，整条保留分批建议。
        entries = [(aisle, line) for aisle, lines in by_aisle.items() for line in lines]
        pages: List[str] = []
        start = 0
        while start < len(entries):
            left = len(entries) - start
            n_pages = math.ceil(left / 12)
            target = start + math.ceil(left / n_pages)
            end = target
            if n_pages > 1:
                for cut in (target, target - 1, target + 1):
                    if (cut - start <= 12 and len(entries) - cut <= 12 * (n_pages - 1)
                            and entries[cut - 1][0] != entries[cut][0]):
                        end = cut
                        break
            current = ""
            for idx in range(start, end):
                aisle, entry = entries[idx]
                header = aisle + "\n" if not current or aisle != entries[idx - 1][0] else ""
                block = header + "· " + entry
                if current and len(current) + len(block) + 1 > page_limit_chars:
                    break
                current += ("\n" if current else "") + block
                start = idx + 1
            pages.append(current)
        number = max(1, min(page, len(pages)))
        if len(pages) > 1:
            head += f" · 第 {number}/{len(pages)} 页"
        out = head + "\n" + pages[number - 1]
        if number < len(pages):
            command = " ".join(filter(None, ("/采购单", week, str(number + 1))))
            out += f"\n下一页发 {command}"
        return out

    def format_plan_overview(self, plan_uid: Optional[str] = None, provider_note: str = "",
                             week_hint: str = "", *, preview: bool = False) -> str:
        bundle = self.get_plan_bundle(plan_uid, week_hint=week_hint)
        if not bundle:
            return "还没有这周的菜单。可以发 /生成菜单 下周。"

        draft = bundle["status"] == "draft"
        week = self._week_label(bundle["week_start"])
        status = "📝 待确认草稿" if draft else "✅ 已定稿发布"
        lines = [f"🍲 {week}家庭菜单 {bundle['week_start']} 至 {bundle['week_end'][5:]}",
                 f"{status} · 共 {len(bundle['items'])} 餐" + (f" · {provider_note}" if provider_note else "")]
        if provider_note == "本地家常模板":
            lines.append("份量为估算值，请核对配料、禁用项和人数。")
        if preview and bundle["low_stock_alert"] and bundle["low_stock_reason"]:
            lines.append(f"⚠️ {bundle['low_stock_reason']}")

        by_day: Dict[str, List[Dict[str, Any]]] = {}
        for it in bundle["items"]:
            by_day.setdefault(f"{it['weekday_cn']} {it['meal_date'][5:]}", []).append(it)
        for day_header, meals in by_day.items():
            lines.append(f"\n{'首日预览 · ' if preview else ''}{day_header}")
            for meal in meals:
                dishes = " + ".join(d["name"] for d in meal["dishes"])
                lines.append(f"{meal['meal_cn']}（{len(meal['diners'])}人）{dishes}")
            if preview:
                break

        count = sum(1 for s in bundle["shopping"] if not s["is_staple_check"] and not s["stock_check"])
        checks = sum(1 for s in bundle["shopping"] if s["stock_check"])
        summary = f"待买 {count} 项" + (f"，另有 {checks} 项待核重" if checks else "")
        suffix = " " + week if week else ""
        lines.append("")
        if preview:
            lines.append(f"查看整周发 /菜单{suffix}")
        lines.append(f"{summary}，查看明细发 /采购单{suffix}")
        if not preview:
            lines.append(f"换菜示例 /换菜 {week}星期三晚餐 换成清蒸鲈鱼")
            if draft:
                lines.append(f"核对后发布请发 /定稿{suffix}，通知按家庭设置执行。")
        return "\n".join(lines)

    def format_today_menu(self, target_date: Optional[date] = None, elder_url: str = "") -> str:
        """严格按实际自然日查询今日已定稿菜单；当天无餐时明确告知，绝不错误回退到下周一。"""
        t_date = target_date or date.today()
        d_str = t_date.isoformat()
        wk_cn = WEEKDAY_CN[WEEKDAYS[t_date.weekday()]]

        bundle = self.get_published_bundle_for_date(t_date)
        if not bundle:
            draft = self.get_plan_bundle()
            if draft and draft["status"] == "draft" and draft["week_start"] <= d_str <= draft["week_end"]:
                return f"📝 今日（{d_str} {wk_cn}）所属的周菜单尚处于【待确认草稿】状态，请先检查 `/菜单` 并发送 `/定稿` 发布。"
            return f"📭 今日（{d_str} {wk_cn}）暂无已定稿发布的家庭菜单（可发送 `/生成菜单 本周` 并 `/定稿`）。"

        todays = [it for it in bundle["items"] if it["meal_date"] == d_str]
        if not todays:
            return f"🍽 今日（{d_str} {wk_cn}）排班设为不在家做饭，无排菜安排。"

        lines = [f"🍲 【今日 {d_str}（{wk_cn}）三餐安排】"]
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
