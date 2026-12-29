"""离线家庭菜谱。菜名、步骤和份量均来自本地模板，模型建议只能参与排序。"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from itertools import combinations, product
from typing import Any, Dict, Sequence, Tuple

from domains.identity import MemberProfile, ResolvedMealSlot


class RecipeGap(ValueError):
    """缺少满足本餐所有硬约束的已知菜谱。"""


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

# 纯同义词映射（仅用于同一种食材的不同叫法，绝不跨品类扩散）
EXACT_SYNONYMS = {
    "西红柿": ("番茄", "洋柿子"),
    "番茄": ("西红柿", "洋柿子"),
    "土豆": ("马铃薯", "洋芋"),
    "上海青": ("青菜", "小油菜"),
    "菜花": ("花菜", "有机花菜"),
    "豆腐": ("嫩豆腐", "老豆腐", "北豆腐", "南豆腐"),
    "排骨": ("猪排", "肋排"),
}

# 名称误伤白名单：目标词出现于这些无关联词中时不算命中
_FALSE_POSITIVE_COMPOUNDS = {
    "鱼": ("鱼香肉丝", "鱼香茄子", "鱼香"),
    "米": ("玉米", "小米辣"),
    "奶": ("奶奶", "豆奶", "椰奶", "杏仁奶", "燕麦奶"),
    "豆": ("土豆", "豆角", "四季豆", "豇豆"),
}

# 保留 GROUPS 导出以兼容可能引用它的旧测试，但其语义已收紧为安全展开集合
GROUPS = ALLERGEN_CATEGORY_EXPANSIONS

# 完整辛辣门禁关键词（补齐麻婆豆腐/豆瓣酱/花椒/麻椒/辣油/老干妈/芥末/微辣等，不误杀水煮蛋/水煮虾）
SPICY_KEYWORDS = (
    "麻辣", "麻婆豆腐", "麻婆", "豆瓣酱", "郫县豆瓣", "花椒", "麻椒", "藤椒",
    "辣油", "辣椒油", "老干妈", "芥末", "微辣", "中辣", "重辣", "红油",
    "水煮鱼", "水煮肉", "水煮牛", "剁椒", "辣子", "香辣", "酸辣", "川味",
    "小米辣", "干辣椒", "干椒", "辣椒", "朝天椒", "二荆条", "尖椒", "虎皮青椒", "泡椒", "泡山椒",
)

# 6 岁及以下儿童细刺鱼类与整颗坚果门禁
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
_NEGATION_STRIP_RE = re.compile(r"(?:未放|不放|不含|无|没有|免|去)(?:任何)?[\u4e00-\u9fa5]{1,6}")


def _strip_negated_phrases(text: str) -> str:
    """剔除“未放花生/不含牛奶/无奶制品”等保护性否定描述，防止安全说明反触发过敏误报。"""
    return _NEGATION_STRIP_RE.sub("", text)


def _match_term_in_text(term: str, haystack: str) -> bool:
    if not term or term not in haystack:
        return False
    cleaned = haystack
    for fp in _FALSE_POSITIVE_COMPOUNDS.get(term, ()):
        cleaned = cleaned.replace(fp, "")
    return term in cleaned


def forbidden_term(member: MemberProfile, contents: str) -> str:
    """
    单向食安/过敏原校验（只应传入 菜名 + 配料表 + 有效步骤，严禁传入 elder_kid_tip）：
    - 大类过敏单向展开到子食材，绝不子食材反向污染父类；
    - 剔除否定短语与误伤复合词（如“奶奶”/“鱼香肉丝”/“玉米”）。
    """
    constraints = list(member.allergies)
    notes = member.dietary_notes or ""
    for phrase in re.findall(r"(?:不吃|禁食|忌食|不能吃|不碰|不要吃|不要|忌)[：:]?([^，。；;\s]+)", notes):
        constraints.extend(x for x in re.split(r"[,、/和]", phrase) if x not in ("辣", "辛辣"))
    if "素食" in notes or "吃素" in notes:
        constraints.extend(("猪肉", "牛肉", "鸡肉", "羊肉", "海鲜"))

    haystack = _strip_negated_phrases(re.sub(r"\s+", "", contents))
    for raw_term in constraints:
        term = raw_term.strip().rstrip("类")
        if not term:
            continue
        equivalents = {term}
        if term in ALLERGEN_CATEGORY_EXPANSIONS:
            equivalents.update(ALLERGEN_CATEGORY_EXPANSIONS[term])
        if term in EXACT_SYNONYMS:
            equivalents.update(EXACT_SYNONYMS[term])
        # 防单字“奶”直接匹配，牛奶/奶制品一律用明确多字词组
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
    1. 过敏原与忌口：严禁扫描 meal_tip，仅扫描 菜名 + 配料 + 步骤；
    2. 辣味门禁：有儿童或 avoid_spicy 成员时拦截所有辛辣菜品（除非该菜步骤或定向贴士明确先盛出免辣份）；
    3. 幼童（<=6岁）细刺鱼类与整颗坚果硬拦截。
    """
    steps_txt = " ".join(str(s) for s in (steps or []))
    ing_txt = " ".join(str(i) for i in (ingredient_names or []))
    per_dish_blob = f"{dish_name} {ing_txt} {steps_txt}"

    for diner in slot.diners:
        alg = forbidden_term(diner, per_dish_blob)
        if alg:
            return f"{slot.meal_date} {slot.meal_cn} 的《{dish_name}》与 {diner.display_name} 的过敏原或禁用项冲突：{alg}"

    # 2. 辣味门禁（使用解耦后的 needs_no_spicy）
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

    # 3. 6岁及以下儿童细刺鱼类与整颗坚果门禁
    if slot.has_young_child:
        for fish in FINE_BONE_FISH_KEYWORDS:
            if fish in per_dish_blob:
                return f"{slot.meal_date} {slot.meal_cn} 有 6 岁及以下儿童用餐，禁用细刺鱼类《{dish_name}》（{fish}）"
        for nut in WHOLE_NUT_KEYWORDS:
            if nut in per_dish_blob and "打碎" not in steps_txt and "磨粉" not in steps_txt and "酱" not in dish_name:
                return f"{slot.meal_date} {slot.meal_cn} 有 6 岁及以下儿童用餐，禁用整颗坚果风险菜品《{dish_name}》（{nut}）"

    return None


@dataclass(frozen=True)
class Recipe:
    kind: str
    name: str
    grams: Dict[str, int]
    steps: Tuple[str, ...]

    def scaled(self, portions: float) -> Dict[str, Any]:
        ingredients = []
        for name, grams in self.grams.items():
            qty = math.ceil(grams * portions)
            if name == "鸡蛋":
                qty = 55 * math.ceil(qty / 55)
            ingredients.append({"name": name, "quantity": qty, "unit": "克"})
        return {"name": self.name, "ingredients": ingredients, "steps": list(self.steps)}


RECIPES = (
    Recipe("早", "南瓜小米粥", {"南瓜": 90, "小米": 45}, ("南瓜去皮切丁", "和小米加水熬至软烂")),
    Recipe("早", "山药大米粥", {"山药": 90, "大米": 45}, ("山药去皮切丁", "与大米加水煮成软粥")),
    Recipe("早", "红薯燕麦粥", {"红薯": 90, "燕麦": 40}, ("红薯去皮切丁煮软", "加燕麦熬熟")),
    Recipe("早", "番茄鸡蛋面", {"西红柿": 90, "鸡蛋": 55, "面条": 65}, ("番茄切丁煮出汁", "加水煮面", "淋入蛋液煮至全熟")),
    Recipe("早", "牛奶燕麦粥", {"牛奶": 200, "燕麦": 45}, ("燕麦加水煮熟", "加入牛奶搅拌煮热")),
    Recipe("早", "菠菜鸡丝面", {"菠菜": 100, "鸡胸肉": 65, "面条": 65}, ("菠菜焯水切碎", "鸡肉切丝煮熟", "加入面条和菠菜煮软")),
    Recipe("早", "蒸红薯配水煮蛋", {"红薯": 160, "鸡蛋": 55}, ("红薯去皮蒸软", "鸡蛋煮至全熟后剥壳切小块")),
    Recipe("荤", "番茄炒蛋", {"西红柿": 100, "鸡蛋": 55}, ("番茄切丁炒出汁", "加入蛋液炒至全熟")),
    Recipe("荤", "土豆焖鸡", {"土豆": 80, "鸡胸肉": 95}, ("鸡胸肉和土豆切小块", "加水焖至熟透软烂")),
    Recipe("荤", "胡萝卜炖牛肉", {"胡萝卜": 80, "牛肉": 90}, ("牛肉切块焯水", "与胡萝卜加水炖至软烂")),
    Recipe("荤", "肉末豆腐", {"猪肉": 75, "豆腐": 90}, ("猪肉剁碎炒熟", "加入豆腐烧至入味")),
    Recipe("荤", "菠菜蒸蛋", {"菠菜": 65, "鸡蛋": 55}, ("菠菜焯水切细", "拌入蛋液加温水", "上锅蒸至全熟")),
    Recipe("荤", "香菇鸡丁", {"香菇": 55, "鸡胸肉": 95}, ("香菇和鸡胸肉切丁", "少油炒香后加水焖熟透")),
    Recipe("荤", "番茄炖牛腩", {"西红柿": 90, "牛腩": 95}, ("牛腩切块焯水", "加番茄和水炖至软烂")),
    Recipe("荤", "白菜炖肉", {"大白菜": 90, "猪肉": 85}, ("白菜切段猪肉切片", "猪肉烧熟加入白菜炖软")),
    Recipe("素", "清炒菠菜", {"菠菜": 120}, ("菠菜焯水切段", "少油翻炒至熟")),
    Recipe("素", "清炒西兰花", {"西兰花": 115}, ("西兰花洗净切小朵", "焯水后少油炒熟")),
    Recipe("素", "清蒸南瓜", {"南瓜": 130}, ("南瓜去皮切块", "上锅蒸软")),
    Recipe("素", "清炒上海青", {"上海青": 120}, ("上海青洗净切段", "少油炒熟")),
    Recipe("素", "清炒大白菜", {"大白菜": 130}, ("大白菜切小段", "少油炒软出锅")),
    Recipe("素", "土豆炖胡萝卜", {"土豆": 80, "胡萝卜": 60}, ("洗净去皮切块", "加水焖至软烂")),
    Recipe("汤", "番茄蛋花汤", {"西红柿": 60, "鸡蛋": 25}, ("番茄切块煮出汁", "淋入蛋液煮至全熟")),
    Recipe("汤", "冬瓜豆腐汤", {"冬瓜": 85, "豆腐": 55}, ("冬瓜去皮切片", "与切块豆腐加水煮熟")),
    Recipe("汤", "萝卜玉米汤", {"白萝卜": 75, "玉米": 55}, ("白萝卜切块玉米取粒切碎", "加水煮软")),
    Recipe("汤", "香菇白菜汤", {"香菇": 35, "大白菜": 70}, ("香菇白菜洗净切丝", "水开下锅煮熟")),
    Recipe("饭", "米饭", {"大米": 75}, ("大米淘洗后加水煮成软饭",)),
    Recipe("饭", "蒸红薯", {"红薯": 180}, ("红薯去皮切块上锅蒸软",)),
    Recipe("饭", "蒸土豆", {"土豆": 180}, ("土豆去皮切块上锅蒸软",)),
)


def _meal_kinds(slot: ResolvedMealSlot) -> str:
    if slot.meal_type == "breakfast":
        return "早"
    parts = re.findall(r"(\d+)(荤|素|汤)", slot.spec)
    if not parts:
        return "荤饭"
    if sum(int(n) for n, _ in parts) > 8:
        raise RecipeGap(f"{slot.weekday_cn}{slot.meal_cn} 菜数超出家常模板范围")
    return "".join(kind * int(n) for n, kind in parts) + "饭"


def build_template_menu(slots: Sequence[ResolvedMealSlot], stock: Dict[str, float], *,
                        suggestions: Sequence[str] = (), swap: str = "", previous: Sequence[str] = (),
                        note: str = "") -> Dict[str, Any]:
    """按餐次递减模拟可用克重，仅生成待确认草稿。未识别的要求不得悄悄略过。"""
    remaining = dict(stock)
    counts: Counter = Counter()
    recent = []
    last_by_type = {}
    meals = []
    wanted = re.sub(r"^(?:请)?(?:帮我)?(?:换成|改成|换为|想吃|换个|换一道|换)", "", swap.strip())
    wanted = {"西红柿炒蛋": "番茄炒蛋", "西红柿炒鸡蛋": "番茄炒蛋", "番茄炒鸡蛋": "番茄炒蛋"}.get(wanted, wanted)
    if wanted in ("其他菜", "别的菜", "别的", "清淡点", "清淡的", "一道菜", "一个菜"):
        wanted = ""
    if re.sub(r"下周|这周|本周|次周|下星期|清淡|少油|少盐|免辣|不辣|软烂|为主|[，、。\s]", "", note):
        raise RecipeGap("本地模板无法确认这条额外要求，请先在成员资料登记禁食项或简化要求后重试")
    for slot in slots:
        if not slot.enabled:
            continue
        portions = sum(0.6 if d.age_group == "child" else 1.0 for d in slot.diners)
        kinds = _meal_kinds(slot)
        # 先排除禁用项和换菜时不再保留的菜，再比较整餐组合。避免先选的菜
        # 占用了后续唯一可选的食材，例如土豆焖鸡配蒸土豆。
        options = {kind: [] for kind in kinds}
        scaled = {}
        requested = set()
        scores = {}
        for recipe in RECIPES:
            if recipe.kind not in options:
                continue
            if check_dish_safety(slot, recipe.name, list(recipe.grams.keys()), recipe.steps):
                continue
            if wanted and (recipe.name == wanted or wanted in recipe.grams):
                requested.add(recipe.name)
            elif swap and recipe.name in previous and recipe.kind != "饭":
                continue
            options[recipe.kind].append(recipe)
            dish = scaled[recipe.name] = recipe.scaled(portions / kinds.count(recipe.kind))
            available = [min(1.0, remaining.get(i["name"], 0.0) / i["quantity"]) for i in dish["ingredients"]]
            scores[recipe.name] = sum(available) / len(available) - 0.35 * counts[recipe.name]

        choices = []
        for kind, recipes in options.items():
            if len(recipes) < kinds.count(kind):
                raise RecipeGap(f"{slot.weekday_cn}{slot.meal_cn} 缺少符合禁用项和用餐规格的{kind}类菜谱")
            choices.append(combinations(recipes, kinds.count(kind)))
        if wanted and not requested:
            raise RecipeGap(f"{slot.weekday_cn}{slot.meal_cn} 没有符合换菜要求及禁用项的本地菜谱")

        last_dishes = last_by_type.get(slot.meal_type, set())

        def rank(menu):
            ingredients = [name for r in menu for name in r.grams]
            unique = set(ingredients)
            # 仅在符合硬约束的组合中择优。菜单受限时允许最少量的重复。
            return (len(unique) - len(ingredients),
                    -len(unique & recent[0]) if recent else 0,
                    -sum(r.name in last_dishes for r in menu),
                    -len(unique & recent[1]) if len(recent) > 1 else 0,
                    sum(r.name in suggestions and not counts[r.name] for r in menu),
                    -sum(counts[r.name] for r in menu if r.kind == "早"),
                    sum(scores[r.name] for r in menu),
                    -sum(counts[r.name] for r in menu))

        menus = (tuple(r for group in parts for r in group) for parts in product(*choices))
        selected = max((m for m in menus if not wanted or any(r.name in requested for r in m)), key=rank)
        last_by_type[slot.meal_type] = {r.name for r in selected}
        recent = [{name for r in selected for name in r.grams}, *recent[:1]]
        dishes = [scaled[r.name] for r in selected]
        for dish in dishes:
            counts[dish["name"]] += 1
            for ingredient in dish["ingredients"]:
                name = ingredient["name"]
                remaining[name] = max(0.0, remaining.get(name, 0.0) - ingredient["quantity"])
        meals.append({"meal_date": slot.meal_date, "meal_type": slot.meal_type,
                      "elder_kid_tip": "少油少盐，切小块，煮软后分盛。", "dishes": dishes})
    return {"meals": meals, "nutrition_note": "本地家常模板估算，定稿前请核对配料、禁用项及人数。", "confidence": 1.0}
