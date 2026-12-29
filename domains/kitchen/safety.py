"""双层食品安全门禁与菜单 JSON Schema 定义。"""
from __future__ import annotations

import math
import re
from typing import Any, Callable, Dict, Optional, Sequence

from ai_gateway.types import validate_against_schema
from domains.identity import MemberProfile, ResolvedMealSlot
from knowledge.ingredients import normalize_ingredient_name, to_base_amount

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

# 单向大类展开表（严格 大类 -> 子食材，严禁子食材反向污染父类，绝不含单字“奶”防误杀“奶奶/豆奶/椰奶”）
ALLERGEN_CATEGORY_EXPANSIONS = {
    "奶": ("牛奶", "奶粉", "酸奶", "黄油", "奶酪", "乳制品", "乳清", "奶油", "芝士", "炼乳", "鲜奶"),
    "牛奶": ("牛奶", "奶粉", "酸奶", "黄油", "奶酪", "乳制品", "乳清", "奶油", "芝士", "炼乳", "鲜奶"),
    "乳制品": ("牛奶", "奶粉", "酸奶", "黄油", "奶酪", "乳制品", "乳清", "奶油", "芝士", "炼乳", "鲜奶"),
    "奶制品": ("牛奶", "奶粉", "酸奶", "黄油", "奶酪", "乳制品", "乳清", "奶油", "芝士", "炼乳", "鲜奶"),
    "蛋": ("鸡蛋", "鸭蛋", "鹌鹑蛋", "蛋液", "水煮蛋", "蒸蛋", "炒蛋", "滑蛋", "蛋花", "蛋羹", "蛋黄", "蛋白", "鸡子"),
    "鸡蛋": ("鸡蛋", "蛋液", "水煮蛋", "蒸蛋", "炒蛋", "滑蛋", "蛋花", "蛋羹", "蛋黄", "蛋白", "鸡子"),
    "大豆": ("黄豆", "豆腐", "嫩豆腐", "老豆腐", "豆浆", "豆干", "酱油", "生抽", "老抽", "豆皮", "毛豆", "豆制品", "千张", "腐竹"),
    "豆制品": ("豆腐", "嫩豆腐", "老豆腐", "豆浆", "豆干", "豆皮", "千张", "腐竹", "豆制品"),
    "小麦": ("面条", "面粉", "馒头", "花卷", "面包", "挂面", "麦麸", "麸质", "饺子皮", "馄饨皮"),
    "麸质": ("面条", "面粉", "馒头", "花卷", "面包", "挂面", "麦麸", "麸质"),
    "海鲜": ("鱼", "鲈鱼", "鳕鱼", "鲫鱼", "三文鱼", "巴沙鱼", "草鱼", "带鱼", "虾", "虾仁", "鲜虾", "虾皮", "蟹", "蚝油", "贝", "蛤", "鱿", "海参", "扇贝", "花蛤"),
    "坚果": ("花生", "腰果", "核桃", "杏仁", "榛子", "巴旦木", "开心果", "松子", "夏威夷果"),
    "花生": ("花生", "落花生", "花生油", "花生酱", "花生碎"),
    "鱼": ("鱼肉", "鱼片", "鳕鱼", "鲈鱼", "鲫鱼", "三文鱼", "巴沙鱼", "草鱼", "带鱼", "鲤鱼", "秋刀鱼", "清蒸鱼", "红烧鱼", "鱼汤"),
    "虾": ("虾仁", "鲜虾", "虾皮", "青虾", "大虾", "基围虾"),
    "猪肉": ("猪肉", "里脊肉", "肉末", "肉馅", "排骨", "五花肉", "猪蹄", "猪肝", "瘦肉"),
    "牛肉": ("牛肉", "肥牛", "牛腩", "牛排", "牛腱"),
    "鸡肉": ("鸡肉", "鸡胸肉", "鸡胸", "鸡腿", "鸡丝", "鸡丁", "鸡翅", "鸡中翅"),
    "辣椒": ("辣椒", "小米辣", "尖椒", "泡椒", "剁椒", "青椒", "二荆条", "干辣椒", "辣椒油", "辣油"),
}

EXACT_SYNONYMS = {
    "西红柿": ("番茄", "洋柿子"),
    "番茄": ("西红柿", "洋柿子"),
    "土豆": ("马铃薯", "洋芋"),
    "上海青": ("青菜", "小油菜"),
    "菜花": ("花菜", "有机花菜"),
    "豆腐": ("嫩豆腐", "老豆腐", "北豆腐", "南豆腐"),
    "排骨": ("猪排", "肋排"),
}

_FALSE_POSITIVE_COMPOUNDS = {
    "鱼": ("鱼香肉丝", "鱼香茄子", "鱼香"),
    "米": ("玉米", "小米辣"),
    "奶": ("奶奶", "豆奶", "椰奶", "杏仁奶", "燕麦奶"),
    "豆": ("土豆", "豆角", "四季豆", "豇豆"),
}

GROUPS = ALLERGEN_CATEGORY_EXPANSIONS

SPICY_KEYWORDS = (
    "麻辣", "麻婆豆腐", "麻婆", "豆瓣酱", "郫县豆瓣", "花椒", "麻椒", "藤椒",
    "辣油", "辣椒油", "老干妈", "芥末", "微辣", "中辣", "重辣", "红油",
    "水煮鱼", "水煮肉", "水煮牛", "剁椒", "辣子", "香辣", "酸辣", "川味",
    "小米辣", "干辣椒", "干椒", "辣椒", "朝天椒", "二荆条", "尖椒", "虎皮青椒", "泡椒", "泡山椒",
)

FINE_BONE_FISH_KEYWORDS = (
    "鲫鱼", "草鱼", "带鱼", "鲤鱼", "鲢鱼", "鳙鱼", "鳊鱼", "武昌鱼", "秋刀鱼", "多刺鱼", "小黄鱼",
)
WHOLE_NUT_KEYWORDS = (
    "整颗花生", "花生米", "腰果", "核桃仁", "杏仁", "巴旦木", "开心果", "松子",
)
SAFE_SPLIT_RE = re.compile(
    r"(?:先盛|先分|另盛|分盛|单独).{0,12}(?:孩子|小孩|老幼|宝宝|儿童|免辣|清淡|小朋友)"
    r"|(?:孩子|小孩|老幼|宝宝|儿童|小朋友).{0,8}(?:免辣|不放辣|不加辣|单独盛)"
)
_NEGATION_STRIP_RE = re.compile(r"(?:未放|不放|不含|未加|不加|无|没有|免放|免加)(?:任何)?[\u4e00-\u9fa5]{1,4}")


def _strip_negated_phrases(text: str) -> str:
    return _NEGATION_STRIP_RE.sub("", text)


def _match_term_in_text(term: str, haystack: str) -> bool:
    if not term or term not in haystack:
        return False
    cleaned = haystack
    for fp in _FALSE_POSITIVE_COMPOUNDS.get(term, ()):
        cleaned = cleaned.replace(fp, "")
    return term in cleaned


def forbidden_term(member: MemberProfile, contents: str, *, allow_negation_strip: bool = True) -> str:
    """单向食安/过敏原校验（结构化菜名与配料严禁做否定词剥离，步骤文本仅剥离明确免除短语，严禁扫描 elder_kid_tip）。"""
    constraints = list(member.allergies)
    notes = member.dietary_notes or ""
    for phrase in re.findall(r"(?:不吃|禁食|忌食|不能吃|不碰|不要吃|不要|忌)[：:]?([^，。；;\s]+)", notes):
        constraints.extend(x for x in re.split(r"[,、/和]", phrase) if x not in ("辣", "辛辣"))
    if "素食" in notes or "吃素" in notes:
        constraints.extend(("猪肉", "牛肉", "鸡肉", "羊肉", "海鲜"))

    compact = re.sub(r"\s+", "", contents)
    haystack = _strip_negated_phrases(compact) if allow_negation_strip else compact
    for raw_term in constraints:
        term = raw_term.strip().rstrip("类")
        if not term:
            continue
        equivalents = {term}
        if term in ALLERGEN_CATEGORY_EXPANSIONS:
            equivalents.update(ALLERGEN_CATEGORY_EXPANSIONS[term])
        if term in EXACT_SYNONYMS:
            equivalents.update(EXACT_SYNONYMS[term])
        equivalents.discard("奶")
        if any(_match_term_in_text(name, haystack) for name in equivalents):
            return term
    return ""


def check_dish_safety(
    slot: ResolvedMealSlot,
    dish_name: str,
    ingredient_names: Sequence[str],
    steps: Sequence[str],
    meal_tip: str = "",
    *,
    dish_count: int = 1,
) -> Optional[str]:
    """
    双层食安门禁统一判定（单道菜粒度）：
    1. 过敏原与忌口：严禁扫描 meal_tip；先对结构化菜名+配料表做零剥离强校验，再对步骤文本做安全校验；
    2. 辣味门禁：有儿童或 avoid_spicy 成员时拦截所有辛辣菜品（除非该菜步骤或定向贴士明确先盛出免辣份）；
    3. 6 岁及以下儿童细刺鱼类与整颗坚果硬拦截。
    """
    steps_txt = " ".join(str(s) for s in (steps or []))
    ing_txt = " ".join(str(i) for i in (ingredient_names or []))
    structured_blob = f"{dish_name} {ing_txt}"
    per_dish_blob = f"{structured_blob} {steps_txt}"

    for diner in slot.diners:
        alg = forbidden_term(diner, structured_blob, allow_negation_strip=False)
        if not alg:
            alg = forbidden_term(diner, steps_txt, allow_negation_strip=True)
        if alg:
            return f"{slot.meal_date} {slot.meal_cn} 的《{dish_name}》与 {diner.display_name} 的过敏原或禁用项冲突：{alg}"

    cleaned_spicy_blob = _strip_negated_phrases(per_dish_blob)
    is_dish_spicy = any(sp in cleaned_spicy_blob for sp in SPICY_KEYWORDS)
    if is_dish_spicy and slot.needs_no_spicy:
        dish_has_split = bool(SAFE_SPLIT_RE.search(steps_txt))
        meal_tip_mentions_this = bool(
            SAFE_SPLIT_RE.search(meal_tip or "") and (dish_count == 1 or dish_name in (meal_tip or ""))
        )
        if not (dish_has_split or meal_tip_mentions_this):
            return (
                f"{slot.meal_date} {slot.meal_cn} 有免辣/儿童成员用餐，菜品《{dish_name}》含辛辣/麻辣成分，"
                "且未提供明确的『先盛出清淡免辣份』措施"
            )

    if slot.has_young_child:
        for fish in FINE_BONE_FISH_KEYWORDS:
            if fish in per_dish_blob:
                return f"{slot.meal_date} {slot.meal_cn} 有 6 岁及以下儿童用餐，禁用细刺鱼类《{dish_name}》（{fish}）"
        for nut in WHOLE_NUT_KEYWORDS:
            if nut in per_dish_blob and "打碎" not in steps_txt and "磨粉" not in steps_txt and "酱" not in dish_name:
                return f"{slot.meal_date} {slot.meal_cn} 有 6 岁及以下儿童用餐，禁用整颗坚果风险菜品《{dish_name}》（{nut}）"

    return None


def build_menu_domain_validator(active_slots: Sequence[ResolvedMealSlot]) -> Callable[[Dict[str, Any]], Optional[str]]:
    """构建整周菜单或单餐换菜的确定性领域校验器。"""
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
            for d in dishes:
                d_name = str(d.get("name") or "")
                d_steps_list = [str(s) for s in (d.get("steps") or [])]
                d_steps = " ".join(d_steps_list)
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
                safety_err = check_dish_safety(
                    slot, d_name, ing_names, d_steps_list, meal_tip, dish_count=len(dishes)
                )
                if safety_err:
                    return safety_err

        missing = set(slot_lookup.keys()) - got_keys
        if missing:
            sample = sorted(missing)[:3]
            return f"遗漏了应排餐次：{sample}（共漏排 {len(missing)} 顿）"
        return None

    return _validate
