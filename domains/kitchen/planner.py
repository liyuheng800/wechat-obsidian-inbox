"""离线家庭菜谱库（64道家常适老菜谱）与 Top-K 束搜索排菜引擎（防组合爆炸）。"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from itertools import combinations
from typing import Any, Dict, List, Optional, Sequence, Tuple

from domains.identity import ResolvedMealSlot
from domains.kitchen.safety import check_dish_safety


class RecipeGap(ValueError):
    """缺少满足本餐所有硬约束的已知菜谱。"""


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


# 64 道适老化、老幼友好家常菜谱（涵盖早/荤/素/汤/饭，包含清蒸鲈鱼/葱油鳕鱼/鲜虾/鸡/牛/猪/豆制品/丰富时蔬）
RECIPES: Tuple[Recipe, ...] = (
    # ── 早餐（12道）──
    Recipe("早", "南瓜小米粥", {"南瓜": 90, "小米": 45}, ("南瓜去皮切丁", "和小米加水熬至软烂")),
    Recipe("早", "山药大米粥", {"山药": 90, "大米": 45}, ("山药去皮切丁", "与大米加水煮成软粥")),
    Recipe("早", "红薯燕麦粥", {"红薯": 90, "燕麦": 40}, ("红薯去皮切丁煮软", "加燕麦熬熟")),
    Recipe("早", "番茄鸡蛋面", {"西红柿": 90, "鸡蛋": 55, "面条": 65}, ("番茄切丁煮出汁", "加水煮面", "淋入蛋液煮至全熟")),
    Recipe("早", "牛奶燕麦粥", {"牛奶": 200, "燕麦": 45}, ("燕麦加水煮熟", "加入牛奶搅拌煮热")),
    Recipe("早", "菠菜鸡丝面", {"菠菜": 100, "鸡胸肉": 65, "面条": 65}, ("菠菜焯水切碎", "鸡肉切丝煮熟", "加入面条和菠菜煮软")),
    Recipe("早", "蒸红薯配水煮蛋", {"红薯": 160, "鸡蛋": 55}, ("红薯去皮蒸软", "鸡蛋煮至全熟后剥壳切小块")),
    Recipe("早", "胡萝卜瘦肉粥", {"胡萝卜": 60, "猪肉": 55, "大米": 45}, ("胡萝卜切碎猪肉剁细", "大米煮开花后下锅煮熟")),
    Recipe("早", "青菜鸡蛋面", {"上海青": 90, "鸡蛋": 55, "面条": 65}, ("水开先下鸡蛋煮熟", "放面条和上海青煮软调味")),
    Recipe("早", "玉米面糊配蒸蛋", {"玉米": 75, "鸡蛋": 55}, ("玉米煮软打糊或熬粥", "鸡蛋加温水蒸成嫩蛋羹")),
    Recipe("早", "土豆泥配牛奶", {"土豆": 130, "牛奶": 180}, ("土豆蒸熟压成细泥", "配温热牛奶拌匀食用")),
    Recipe("早", "银耳莲藕软粥", {"银耳": 20, "莲藕": 80, "大米": 45}, ("银耳提前泡发撕小朵，莲藕去皮切丁", "与大米小火熬成软糯清粥")),
    # ── 荤菜（22道，含无细刺深海/鲜鱼、虾仁、禽肉、牛猪肉与蛋豆荤素搭配）──
    Recipe("荤", "番茄炒蛋", {"西红柿": 100, "鸡蛋": 55}, ("番茄切丁炒出汁", "加入蛋液炒至全熟")),
    Recipe("荤", "土豆焖鸡", {"土豆": 80, "鸡胸肉": 95}, ("鸡胸肉和土豆切小块", "加水焖至熟透软烂")),
    Recipe("荤", "胡萝卜炖牛肉", {"胡萝卜": 80, "牛肉": 90}, ("牛肉切块焯水", "与胡萝卜加水炖至软烂")),
    Recipe("荤", "肉末豆腐", {"猪肉": 75, "豆腐": 90}, ("猪肉剁碎炒熟", "加入豆腐烧至入味")),
    Recipe("荤", "菠菜蒸蛋", {"菠菜": 65, "鸡蛋": 55}, ("菠菜焯水切细", "拌入蛋液加温水", "上锅蒸至全熟")),
    Recipe("荤", "香菇鸡丁", {"香菇": 55, "鸡胸肉": 95}, ("香菇和鸡胸肉切丁", "少油炒香后加水焖熟透")),
    Recipe("荤", "番茄炖牛腩", {"西红柿": 90, "牛腩": 95}, ("牛腩切块焯水", "加番茄和水炖至软烂")),
    Recipe("荤", "白菜炖肉", {"大白菜": 90, "猪肉": 85}, ("白菜切段猪肉切片", "猪肉烧熟加入白菜炖软")),
    Recipe("荤", "清蒸鲈鱼", {"鲈鱼": 110, "生姜": 5}, ("鲈鱼洗净改刀抹薄盐", "水开上锅大火蒸8分钟", "淋少许低盐生抽热油")),
    Recipe("荤", "葱油清蒸鳕鱼", {"鳕鱼": 110, "小葱": 10}, ("鳕鱼解冻擦干放姜葱", "水开蒸7分钟倒去腥水", "淋少许清蒸酱油")),
    Recipe("荤", "滑蛋鲜虾仁", {"鲜虾": 85, "鸡蛋": 55}, ("鲜虾仁焯水断生", "拌入蛋液小火滑炒至全熟")),
    Recipe("荤", "番茄巴沙鱼", {"巴沙鱼": 110, "西红柿": 90}, ("巴沙鱼切块焯水去腥", "番茄炒出浓汁", "下鱼块煮熟软烂")),
    Recipe("荤", "香煎嫩三文鱼", {"三文鱼": 100, "西兰花": 50}, ("三文鱼切块小火煎至全熟", "配焯熟西兰花装盘")),
    Recipe("荤", "土豆烧排骨", {"排骨": 105, "土豆": 85}, ("排骨冷水焯水洗净", "加土豆小火慢焖至软烂脱骨")),
    Recipe("荤", "山药焖鸡腿", {"鸡腿": 105, "山药": 80}, ("鸡腿去骨切块焯水", "加山药焖至软糯入味")),
    Recipe("荤", "红烧鸡中翅", {"鸡中翅": 100, "胡萝卜": 50}, ("鸡翅划刀冷水焯水", "少油煎香加胡萝卜焖熟")),
    Recipe("荤", "冬瓜丸子烧肉末", {"猪肉": 80, "冬瓜": 95}, ("猪肉末团成小丸子", "下冬瓜片小火焖煮至软")),
    Recipe("荤", "木耳炒鸡片", {"鸡胸肉": 90, "木耳": 45, "胡萝卜": 45}, ("木耳泡发焯水", "鸡片滑熟后合炒出锅")),
    Recipe("荤", "黄瓜炒肉片", {"猪肉": 80, "黄瓜": 95}, ("猪肉切片少油炒熟", "下黄瓜片翻炒断生调味")),
    Recipe("荤", "豆腐蒸虾仁", {"豆腐": 95, "鲜虾": 80}, ("嫩豆腐切块铺盘", "摆上虾仁上锅蒸8分钟")),
    Recipe("荤", "芹菜炒牛肉丝", {"牛肉": 85, "芹菜": 80}, ("牛肉切细丝滑炒变色", "加焯软的芹菜合炒入味")),
    Recipe("荤", "丝瓜炒蛋", {"丝瓜": 105, "鸡蛋": 55}, ("丝瓜去皮切滚刀块", "鸡蛋炒熟后下丝瓜焖软")),
    # ── 素菜（14道）──
    Recipe("素", "清炒菠菜", {"菠菜": 120}, ("菠菜焯水切段", "少油翻炒至熟")),
    Recipe("素", "清炒西兰花", {"西兰花": 115}, ("西兰花洗净切小朵", "焯水后少油炒熟")),
    Recipe("素", "清蒸南瓜", {"南瓜": 130}, ("南瓜去皮切块", "上锅蒸软")),
    Recipe("素", "清炒上海青", {"上海青": 120}, ("上海青洗净切段", "少油炒熟")),
    Recipe("素", "清炒大白菜", {"大白菜": 130}, ("大白菜切小段", "少油炒软出锅")),
    Recipe("素", "土豆炖胡萝卜", {"土豆": 80, "胡萝卜": 60}, ("洗净去皮切块", "加水焖至软烂")),
    Recipe("素", "清炒油麦菜", {"油麦菜": 120}, ("油麦菜洗净切段", "少油快炒至软出锅")),
    Recipe("素", "白灼生菜", {"生菜": 120}, ("生菜沸水烫熟捞出", "淋少许低盐生抽")),
    Recipe("素", "蒜蓉清炒菜花", {"菜花": 120, "大蒜": 5}, ("菜花掰小朵焯水2分钟", "蒜末爆香后翻炒熟透")),
    Recipe("素", "清炒西葫芦", {"西葫芦": 125}, ("西葫芦切片少油翻炒", "加少许清水焖软调味")),
    Recipe("素", "香菇扒油菜", {"香菇": 60, "上海青": 95}, ("上海青焯水摆盘", "香菇切片炒软勾薄芡淋上")),
    Recipe("素", "清炒莲藕片", {"莲藕": 115}, ("莲藕去皮切薄片焯水", "少油翻炒至软脆适口")),
    Recipe("素", "红烧嫩茄子", {"茄子": 125, "西红柿": 50}, ("茄子去皮切条蒸软", "加番茄丁少油烧至入味")),
    Recipe("素", "清炒黄瓜木耳", {"黄瓜": 95, "木耳": 45}, ("木耳泡发焯熟", "与黄瓜片少油快炒出锅")),
    # ── 汤品（10道）──
    Recipe("汤", "番茄蛋花汤", {"西红柿": 60, "鸡蛋": 25}, ("番茄切块煮出汁", "淋入蛋液煮至全熟")),
    Recipe("汤", "冬瓜豆腐汤", {"冬瓜": 85, "豆腐": 55}, ("冬瓜去皮切片", "与切块豆腐加水煮熟")),
    Recipe("汤", "萝卜玉米汤", {"白萝卜": 75, "玉米": 55}, ("白萝卜切块玉米取粒切碎", "加水煮软")),
    Recipe("汤", "香菇白菜汤", {"香菇": 35, "大白菜": 70}, ("香菇白菜洗净切丝", "水开下锅煮熟")),
    Recipe("汤", "山药排骨汤", {"排骨": 85, "山药": 75}, ("排骨焯水后慢炖35分钟", "放山药再炖15分钟")),
    Recipe("汤", "海带冬瓜汤", {"海带": 50, "冬瓜": 80, "白萝卜": 45}, ("海带泡发洗净切段，冬瓜萝卜切片", "加水慢煮至软烂清甜")),
    Recipe("汤", "紫菜嫩豆腐蛋汤", {"紫菜": 10, "豆腐": 60, "鸡蛋": 25}, ("水开下嫩豆腐丁和撕碎紫菜煮沸", "淋入蛋液煮熟调味")),
    Recipe("汤", "丝瓜菌菇汤", {"丝瓜": 75, "香菇": 40}, ("丝瓜去皮切片香菇切丁", "少油炒香加水煮软")),
    Recipe("汤", "莲藕排骨汤", {"排骨": 85, "莲藕": 75}, ("排骨焯水与莲藕同炖", "小火慢煲至莲藕粉糯")),
    Recipe("汤", "鸡丝玉米羹", {"鸡胸肉": 50, "玉米": 65}, ("玉米煮软切碎鸡丝煮熟", "勾薄芡煮成温热软羹")),
    # ── 主食（6道）──
    Recipe("饭", "米饭", {"大米": 75}, ("大米淘洗后加水煮成软饭",)),
    Recipe("饭", "蒸红薯", {"红薯": 180}, ("红薯去皮切块上锅蒸软",)),
    Recipe("饭", "蒸土豆", {"土豆": 180}, ("土豆去皮切块上锅蒸软",)),
    Recipe("饭", "小米二米饭", {"大米": 55, "小米": 25}, ("大米小米淘洗干净", "多加少许水焖成软饭")),
    Recipe("饭", "软糯南瓜饭", {"大米": 65, "南瓜": 65}, ("南瓜去皮切小丁", "铺在大米上一起蒸熟")),
    Recipe("饭", "清汤软挂面", {"面条": 75}, ("水开下面条煮至软烂", "淋少许香油清汤盛出")),
)

# 束搜索剪枝参数：保证 500 道大菜谱库下 21 餐排菜依然 < 0.5s
_PER_KIND_TOP_K = 14
_PER_KIND_COMBO_CAP = 24
_BEAM_WIDTH = 24


def _meal_kinds(slot: ResolvedMealSlot) -> str:
    if slot.meal_type == "breakfast":
        return "早"
    parts = re.findall(r"(\d+)(荤|素|汤)", slot.spec)
    if not parts:
        return "荤饭"
    if sum(int(n) for n, _ in parts) > 8:
        raise RecipeGap(f"{slot.weekday_cn}{slot.meal_cn} 菜数超出家常模板范围")
    return "".join(kind * int(n) for n, kind in parts) + "饭"


def _top_combinations_for_kind(
    recipes: Sequence[Recipe],
    need: int,
    scores: Dict[str, float],
    requested: set,
    *,
    max_combos: int = _PER_KIND_COMBO_CAP,
) -> List[Tuple[Recipe, ...]]:
    """对单类候选菜谱先按单菜得分截断 Top-K，再生成有界组合列表，彻底杜绝 C(N, k) 爆炸。"""
    ranked = sorted(
        recipes,
        key=lambda r: (1 if r.name in requested else 0, scores[r.name]),
        reverse=True,
    )
    top_k = max(_PER_KIND_TOP_K, need + 6)
    pool = ranked[:top_k]
    if need == 1:
        return [(r,) for r in pool[:max_combos]]

    # 按单菜得分和从高到低贪心截取前 max_combos 个组合（优先覆盖含 requested 的组合）
    all_combos = list(combinations(pool, need))
    all_combos.sort(
        key=lambda grp: (
            1 if any(r.name in requested for r in grp) else 0,
            sum(scores[r.name] for r in grp),
        ),
        reverse=True,
    )
    return all_combos[:max_combos]


def build_template_menu(
    slots: Sequence[ResolvedMealSlot],
    stock: Dict[str, float],
    *,
    suggestions: Sequence[str] = (),
    swap: str = "",
    previous: Sequence[str] = (),
    note: str = "",
    recipes: Optional[Sequence[Recipe]] = None,
) -> Dict[str, Any]:
    """按餐次递减模拟可用克重，结合 Top-K 束搜索生成安全、少重复的家常草稿菜单。"""
    recipe_pool = tuple(recipes) if recipes is not None else RECIPES
    remaining = dict(stock)
    counts: Counter = Counter()
    recent: List[set] = []
    last_by_type: Dict[str, set] = {}
    meals = []

    wanted = re.sub(r"^(?:请)?(?:帮我)?(?:换成|改成|换为|想吃|换个|换一道|换)", "", swap.strip())
    wanted = {"西红柿炒蛋": "番茄炒蛋", "西红柿炒鸡蛋": "番茄炒蛋", "番茄炒鸡蛋": "番茄炒蛋"}.get(wanted, wanted)
    if wanted in ("其他菜", "别的菜", "别的", "清淡点", "清淡的", "一道菜", "一个菜"):
        wanted = ""
    if re.sub(r"下周|这周|本周|次周|下星期|清淡|少油|少盐|免辣|不辣|软烂|为主|[，、。\s]", "", note):
        raise RecipeGap("本地模板无法确认这条额外要求，请先在成员资料登记禁食项或简化要求后重试")

    sugg_set = set(suggestions or ())
    prev_set = set(previous or ())

    for slot in slots:
        if not slot.enabled:
            continue
        portions = sum(0.6 if d.age_group == "child" else 1.0 for d in slot.diners)
        kinds = _meal_kinds(slot)
        kind_counts = Counter(kinds)
        ordered_kinds = list(kind_counts.keys())

        options: Dict[str, List[Recipe]] = {k: [] for k in ordered_kinds}
        scaled: Dict[str, Dict[str, Any]] = {}
        requested = set()
        scores: Dict[str, float] = {}

        for recipe in recipe_pool:
            if recipe.kind not in options:
                continue
            if check_dish_safety(slot, recipe.name, list(recipe.grams.keys()), recipe.steps):
                continue
            if wanted and (recipe.name == wanted or wanted in recipe.grams):
                requested.add(recipe.name)
            elif swap and recipe.name in prev_set and recipe.kind != "饭":
                continue
            options[recipe.kind].append(recipe)
            dish = scaled[recipe.name] = recipe.scaled(portions / kind_counts[recipe.kind])
            available = [min(1.0, remaining.get(i["name"], 0.0) / i["quantity"]) for i in dish["ingredients"]]
            sugg_bonus = 0.5 if (recipe.name in sugg_set and not counts[recipe.name]) else 0.0
            scores[recipe.name] = sum(available) / len(available) - 0.35 * counts[recipe.name] + sugg_bonus

        for kind in ordered_kinds:
            if len(options[kind]) < kind_counts[kind]:
                raise RecipeGap(f"{slot.weekday_cn}{slot.meal_cn} 缺少符合禁用项和用餐规格的{kind}类菜谱")
        if wanted and not requested:
            raise RecipeGap(f"{slot.weekday_cn}{slot.meal_cn} 没有符合换菜要求及禁用项的本地菜谱")

        last_dishes = last_by_type.get(slot.meal_type, set())

        def rank(menu: Tuple[Recipe, ...]) -> Tuple[Any, ...]:
            ingredients = [name for r in menu for name in r.grams]
            unique = set(ingredients)
            return (
                len(unique) - len(ingredients),
                -len(unique & recent[0]) if recent else 0,
                -sum(r.name in last_dishes for r in menu),
                -len(unique & recent[1]) if len(recent) > 1 else 0,
                sum(r.name in sugg_set and not counts[r.name] for r in menu),
                -sum(counts[r.name] for r in menu if r.kind == "早"),
                sum(scores[r.name] for r in menu),
                -sum(counts[r.name] for r in menu),
            )

        # 逐类扩展的 Top-K 束搜索（Beam Search），总扩展上限为 O(|kinds| * BEAM_WIDTH * PER_KIND_COMBO_CAP)
        beam: List[Tuple[Recipe, ...]] = [()]
        for kind in ordered_kinds:
            group_candidates = _top_combinations_for_kind(
                options[kind], kind_counts[kind], scores, requested
            )
            next_beam: List[Tuple[Recipe, ...]] = []
            for partial in beam:
                for grp in group_candidates:
                    next_beam.append(partial + grp)
            if wanted:
                # 尽量同时保留含目标菜和不含目标菜的高分前束，直到最后一步再做强制过滤
                with_req = [m for m in next_beam if any(r.name in requested for r in m)]
                without_req = [m for m in next_beam if not any(r.name in requested for r in m)]
                with_req.sort(key=rank, reverse=True)
                without_req.sort(key=rank, reverse=True)
                half = max(8, _BEAM_WIDTH // 2)
                beam = with_req[:half] + without_req[: _BEAM_WIDTH - min(len(with_req), half)]
            else:
                next_beam.sort(key=rank, reverse=True)
                beam = next_beam[:_BEAM_WIDTH]

        valid_menus = [m for m in beam if not wanted or any(r.name in requested for r in m)]
        if not valid_menus:
            raise RecipeGap(f"{slot.weekday_cn}{slot.meal_cn} 没有符合换菜要求及禁用项的本地菜谱")
        selected = max(valid_menus, key=rank)

        last_by_type[slot.meal_type] = {r.name for r in selected}
        recent = [{name for r in selected for name in r.grams}, *recent[:1]]
        dishes = [scaled[r.name] for r in selected]
        for dish in dishes:
            counts[dish["name"]] += 1
            for ingredient in dish["ingredients"]:
                name = ingredient["name"]
                remaining[name] = max(0.0, remaining.get(name, 0.0) - ingredient["quantity"])
        meals.append({
            "meal_date": slot.meal_date,
            "meal_type": slot.meal_type,
            "elder_kid_tip": "少油少盐，切小块，煮软后分盛。",
            "dishes": dishes,
        })
    return {
        "meals": meals,
        "nutrition_note": "本地家常模板估算，定稿前请核对配料、禁用项及人数。",
        "confidence": 1.0,
    }
