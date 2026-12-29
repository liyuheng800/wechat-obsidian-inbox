"""
单一真源食材本体注册表（V3.1）：
- 彻底消除全库 4 套重复食材表漂移；
- 按 (食材, 量词) 精确映射克重（如 鲜虾 1只=20g，豆腐 1盒=350g，排骨 1块=60g，鸡中翅 1个=45g）；
- 精确区分蔬菜、肉禽水产、蛋奶豆制、主食粮油、常备调料（杜绝豆角算入肉蛋蛋白、菜籽油归为绿叶菜）；
- 显式提供默认存放区（default_zone）及单向食安标签（allergen_tags / has_fine_bones / is_spicy）。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Optional, Set, Tuple


@dataclass(frozen=True)
class IngredientSpec:
    std_name: str
    category: str                  # 绿叶蔬菜 | 瓜茄菌菇 | 根茎耐储 | 肉禽水产 | 蛋奶豆制 | 主食粮油 | 常备调料 | 水果
    aisle_category: str            # 超市分区
    freshness_tier: int            # 1(1~2天鲜品) | 2(3~5天中保鲜) | 3(7天+耐储/冷冻)
    default_zone: str              # 冷藏 | 冷冻 | 常温 | 常温/冷藏
    unit_grams: Dict[str, float] = field(default_factory=dict)
    aliases: Tuple[str, ...] = ()
    allergen_tags: Tuple[str, ...] = ()
    has_fine_bones: bool = False
    is_spicy: bool = False
    is_staple: bool = False

    @property
    def approx_whole_grams(self) -> float:
        for k in ("份", "个", "颗", "把", "条", "盒", "块", "根", "棵"):
            if k in self.unit_grams:
                return self.unit_grams[k]
        return next(iter(self.unit_grams.values()), 250.0)


def _spec(
    name: str,
    cat: str,
    aisle: str,
    tier: int,
    zone: str,
    units: Dict[str, float],
    aliases: Tuple[str, ...] = (),
    allergens: Tuple[str, ...] = (),
    fine_bones: bool = False,
    spicy: bool = False,
    staple: bool = False,
) -> IngredientSpec:
    return IngredientSpec(
        std_name=name,
        category=cat,
        aisle_category=aisle,
        freshness_tier=tier,
        default_zone=zone,
        unit_grams=dict(units),
        aliases=aliases,
        allergen_tags=allergens,
        has_fine_bones=fine_bones,
        is_spicy=spicy,
        is_staple=staple,
    )


_VEG = "🥬 鲜蔬菌菇区"
_MEAT = "🥩 肉禽水产区"
_DAIRY = "🥚 蛋奶豆制品区"
_GRAIN = "🍚 主食干货区"
_SPICE = "🧂 常备辅料核对区"
_FRUIT = "🍎 水果区"

_RAW_SPECS: Tuple[IngredientSpec, ...] = (
    # ── 1. 绿叶蔬菜（Tier 1）──
    _spec("菠菜", "绿叶蔬菜", _VEG, 1, "冷藏", {"把": 300, "袋": 300, "份": 300, "棵": 50}),
    _spec("生菜", "绿叶蔬菜", _VEG, 1, "冷藏", {"颗": 300, "棵": 300, "把": 250, "份": 300}),
    _spec("油麦菜", "绿叶蔬菜", _VEG, 1, "冷藏", {"把": 300, "棵": 150, "份": 300}),
    _spec("上海青", "绿叶蔬菜", _VEG, 1, "冷藏", {"把": 300, "棵": 80, "份": 300}, aliases=("青菜", "小油菜", "油菜")),
    _spec("小白菜", "绿叶蔬菜", _VEG, 1, "冷藏", {"把": 300, "棵": 100, "份": 300}),
    _spec("空心菜", "绿叶蔬菜", _VEG, 1, "冷藏", {"把": 300, "份": 300}),
    _spec("茼蒿", "绿叶蔬菜", _VEG, 1, "冷藏", {"把": 250, "份": 250}),
    _spec("韭菜", "绿叶蔬菜", _VEG, 1, "冷藏", {"把": 250, "份": 250}),
    _spec("芹菜", "绿叶蔬菜", _VEG, 2, "冷藏", {"把": 350, "根": 120, "棵": 350}, aliases=("西芹",)),
    _spec("蒜薹", "绿叶蔬菜", _VEG, 2, "冷藏", {"把": 250, "根": 25}, aliases=("蒜苔",)),
    _spec("芥兰", "绿叶蔬菜", _VEG, 1, "冷藏", {"把": 300, "份": 300}, aliases=("芥蓝",)),
    _spec("苋菜", "绿叶蔬菜", _VEG, 1, "冷藏", {"把": 300, "份": 300}),
    _spec("芦笋", "绿叶蔬菜", _VEG, 1, "冷藏", {"把": 250, "根": 25}),
    _spec("豌豆苗", "绿叶蔬菜", _VEG, 1, "冷藏", {"盒": 200, "袋": 200, "把": 200}, aliases=("豆苗",)),

    # ── 2. 瓜茄豆菜菌菇（Tier 2）──
    _spec("西红柿", "瓜茄菌菇", _VEG, 2, "冷藏", {"个": 180, "颗": 180, "只": 180, "盒": 500}, aliases=("番茄", "洋柿子")),
    _spec("黄瓜", "瓜茄菌菇", _VEG, 2, "冷藏", {"根": 200, "条": 200, "个": 200}, aliases=("青瓜",)),
    _spec("西兰花", "瓜茄菌菇", _VEG, 2, "冷藏", {"颗": 350, "棵": 350, "个": 350, "朵": 350}),
    _spec("菜花", "瓜茄菌菇", _VEG, 2, "冷藏", {"颗": 400, "棵": 400, "个": 400}, aliases=("花菜", "有机花菜", "松花菜")),
    _spec("茄子", "瓜茄菌菇", _VEG, 2, "冷藏", {"根": 250, "个": 250, "条": 250}),
    _spec("青椒", "瓜茄菌菇", _VEG, 2, "冷藏", {"个": 90, "根": 90}, aliases=("甜椒", "彩椒", "灯笼椒")),
    _spec("香菇", "瓜茄菌菇", _VEG, 2, "冷藏", {"个": 25, "朵": 25, "颗": 25, "盒": 200, "袋": 200}),
    _spec("金针菇", "瓜茄菌菇", _VEG, 2, "冷藏", {"把": 200, "袋": 200, "包": 200, "盒": 200}),
    _spec("平菇", "瓜茄菌菇", _VEG, 2, "冷藏", {"袋": 250, "盒": 250, "份": 250}),
    _spec("杏鲍菇", "瓜茄菌菇", _VEG, 2, "冷藏", {"根": 150, "个": 150, "盒": 300}),
    _spec("口蘑", "瓜茄菌菇", _VEG, 2, "冷藏", {"个": 25, "颗": 25, "盒": 200}),
    _spec("木耳", "瓜茄菌菇", _GRAIN, 3, "常温", {"袋": 150, "把": 30, "朵": 10}, aliases=("黑木耳",)),
    _spec("四季豆", "瓜茄菌菇", _VEG, 2, "冷藏", {"把": 300, "袋": 300, "份": 300}, aliases=("芸豆", "豆角", "豇豆", "长豆角")),
    _spec("豌豆", "瓜茄菌菇", _VEG, 2, "冷藏", {"袋": 250, "盒": 250, "份": 200}, aliases=("荷兰豆", "甜豆")),
    _spec("毛豆", "瓜茄菌菇", _VEG, 2, "冷藏", {"袋": 300, "份": 300}, allergens=("大豆",)),
    _spec("豆芽", "瓜茄菌菇", _VEG, 1, "冷藏", {"袋": 300, "盒": 300, "把": 200}, aliases=("绿豆芽", "黄豆芽")),
    _spec("冬瓜", "瓜茄菌菇", _VEG, 2, "冷藏", {"块": 500, "片": 100, "份": 500}),
    _spec("丝瓜", "瓜茄菌菇", _VEG, 2, "冷藏", {"根": 250, "条": 250}),
    _spec("西葫芦", "瓜茄菌菇", _VEG, 2, "冷藏", {"根": 300, "个": 300}),
    _spec("苦瓜", "瓜茄菌菇", _VEG, 2, "冷藏", {"根": 250, "个": 250}),
    _spec("秋葵", "瓜茄菌菇", _VEG, 2, "冷藏", {"根": 15, "盒": 200, "袋": 200}),
    _spec("包菜", "瓜茄菌菇", _VEG, 3, "冷藏", {"颗": 700, "个": 700}, aliases=("卷心菜", "圆白菜", "甘蓝", "手撕包菜")),
    _spec("元白菜", "瓜茄菌菇", _VEG, 3, "冷藏", {"颗": 700, "个": 700}),

    # ── 3. 根茎耐储（Tier 3）──
    _spec("土豆", "根茎耐储", _VEG, 3, "常温/冷藏", {"个": 200, "颗": 200, "袋": 1000}, aliases=("马铃薯", "洋芋", "土豆丝")),
    _spec("胡萝卜", "根茎耐储", _VEG, 3, "冷藏", {"根": 150, "个": 150}),
    _spec("白萝卜", "根茎耐储", _VEG, 3, "冷藏", {"根": 500, "个": 500}, aliases=("青萝卜", "萝卜")),
    _spec("山药", "根茎耐储", _VEG, 3, "常温/冷藏", {"根": 350, "段": 150}, aliases=("铁棍山药",)),
    _spec("红薯", "根茎耐储", _VEG, 3, "常温", {"个": 220, "根": 220, "块": 220}, aliases=("地瓜", "番薯", "紫薯")),
    _spec("南瓜", "根茎耐储", _VEG, 3, "常温", {"块": 500, "个": 800}, aliases=("贝贝南瓜",)),
    _spec("莲藕", "根茎耐储", _VEG, 3, "冷藏", {"节": 250, "根": 500, "段": 250}, aliases=("藕",)),
    _spec("大白菜", "根茎耐储", _VEG, 3, "冷藏", {"颗": 800, "棵": 800, "个": 800}, aliases=("白菜",)),
    _spec("娃娃菜", "根茎耐储", _VEG, 3, "冷藏", {"颗": 200, "棵": 200, "袋": 450}),
    _spec("洋葱", "根茎耐储", _VEG, 3, "常温", {"个": 200, "颗": 200}),
    _spec("玉米", "根茎耐储", _VEG, 3, "冷藏", {"根": 250, "个": 250, "棒": 250, "盒": 250}, aliases=("甜玉米", "糯玉米")),
    _spec("芋头", "根茎耐储", _VEG, 3, "常温", {"个": 150, "袋": 500}),

    # ── 4. 肉禽水产（按单件精确克重与默认存放区！）──
    _spec("猪肉", "肉禽水产", _MEAT, 2, "冷藏", {"块": 300, "盒": 350, "袋": 400, "份": 300}, aliases=("瘦肉", "猪瘦肉", "梅花肉", "前腿肉"), allergens=("猪肉",)),
    _spec("五花肉", "肉禽水产", _MEAT, 2, "冷藏", {"块": 350, "条": 350, "盒": 350}, allergens=("猪肉",)),
    _spec("里脊肉", "肉禽水产", _MEAT, 2, "冷藏", {"条": 350, "块": 350, "盒": 300}, aliases=("猪里脊",), allergens=("猪肉",)),
    _spec("肉末", "肉禽水产", _MEAT, 2, "冷藏", {"盒": 300, "份": 250, "袋": 300}, aliases=("肉馅", "猪肉末", "猪肉馅"), allergens=("猪肉",)),
    _spec("排骨", "肉禽水产", _MEAT, 2, "冷藏", {"块": 60, "根": 80, "盒": 450, "袋": 500, "份": 450}, aliases=("猪排", "肋排", "小排"), allergens=("猪肉",)),
    _spec("牛肉", "肉禽水产", _MEAT, 3, "冷冻", {"块": 400, "盒": 350, "袋": 500, "片": 25}, aliases=("牛里脊", "牛腱"), allergens=("牛肉",)),
    _spec("牛腩", "肉禽水产", _MEAT, 3, "冷冻", {"块": 450, "盒": 400}, allergens=("牛肉",)),
    _spec("肥牛", "肉禽水产", _MEAT, 3, "冷冻", {"盒": 300, "袋": 350, "卷": 25}, aliases=("肥牛卷",), allergens=("牛肉",)),
    _spec("羊肉", "肉禽水产", _MEAT, 3, "冷冻", {"块": 400, "盒": 350, "袋": 500}, aliases=("羊排", "羊肉卷"), allergens=("羊肉",)),
    _spec("鸡胸肉", "肉禽水产", _MEAT, 2, "冷藏", {"块": 220, "片": 150, "盒": 300, "袋": 400}, aliases=("鸡胸", "鸡肉", "鸡脯肉"), allergens=("鸡肉",)),
    _spec("鸡腿", "肉禽水产", _MEAT, 2, "冷藏", {"个": 180, "只": 180, "根": 180, "盒": 400}, aliases=("鸡腿肉", "琵琶腿", "鸡全腿"), allergens=("鸡肉",)),
    _spec("鸡中翅", "肉禽水产", _MEAT, 3, "冷冻", {"个": 45, "只": 45, "块": 45, "盒": 350, "袋": 500}, aliases=("鸡翅中", "翅中", "鸡翅"), allergens=("鸡肉",)),
    _spec("鸭肉", "肉禽水产", _MEAT, 3, "冷冻", {"块": 400, "只": 1200, "盒": 450}, aliases=("鸭腿",)),
    _spec("鲈鱼", "肉禽水产", _MEAT, 1, "冷藏", {"条": 500, "只": 500, "份": 450}, allergens=("鱼", "海鲜")),
    _spec("鳕鱼", "肉禽水产", _MEAT, 3, "冷冻", {"块": 150, "片": 150, "盒": 300, "袋": 350}, aliases=("银鳕鱼", "真鳕鱼"), allergens=("鱼", "海鲜")),
    _spec("三文鱼", "肉禽水产", _MEAT, 1, "冷藏", {"块": 200, "片": 40, "盒": 250}, allergens=("鱼", "海鲜")),
    _spec("巴沙鱼", "肉禽水产", _MEAT, 3, "冷冻", {"条": 300, "片": 250, "袋": 400, "块": 250}, aliases=("龙利鱼", "巴沙鱼柳"), allergens=("鱼", "海鲜")),
    _spec("黄花鱼", "肉禽水产", _MEAT, 1, "冷藏", {"条": 350, "只": 350}, aliases=("大黄鱼",), allergens=("鱼", "海鲜")),
    _spec("鲫鱼", "肉禽水产", _MEAT, 1, "冷藏", {"条": 400, "只": 400}, allergens=("鱼", "海鲜"), fine_bones=True),
    _spec("草鱼", "肉禽水产", _MEAT, 1, "冷藏", {"条": 1000, "块": 400}, allergens=("鱼", "海鲜"), fine_bones=True),
    _spec("带鱼", "肉禽水产", _MEAT, 3, "冷冻", {"条": 350, "段": 60, "盒": 400}, allergens=("鱼", "海鲜"), fine_bones=True),
    _spec("鲜虾", "肉禽水产", _MEAT, 1, "冷冻", {"只": 20, "个": 20, "盒": 300, "袋": 400}, aliases=("青虾", "大虾", "基围虾", "明虾", "白虾"), allergens=("虾", "海鲜")),
    _spec("虾仁", "肉禽水产", _MEAT, 3, "冷冻", {"只": 15, "个": 15, "盒": 250, "袋": 250}, aliases=("冻虾仁", "鲜虾仁"), allergens=("虾", "海鲜")),
    _spec("花蛤", "肉禽水产", _MEAT, 1, "冷藏", {"袋": 500, "盒": 500, "份": 500}, aliases=("蛤蜊", "蚬子"), allergens=("海鲜",)),
    _spec("扇贝", "肉禽水产", _MEAT, 3, "冷冻", {"个": 40, "只": 40, "袋": 300}, aliases=("扇贝肉",), allergens=("海鲜",)),

    # ── 5. 蛋奶豆制 ──
    _spec("鸡蛋", "蛋奶豆制", _DAIRY, 3, "冷藏", {"个": 55, "颗": 55, "枚": 55, "只": 55, "盒": 550, "板": 1650}, aliases=("鸡子", "土鸡蛋", "柴鸡蛋", "蛋"), allergens=("蛋", "鸡蛋")),
    _spec("鹌鹑蛋", "蛋奶豆制", _DAIRY, 3, "冷藏", {"个": 12, "颗": 12, "盒": 240}, allergens=("蛋",)),
    _spec("牛奶", "蛋奶豆制", _DAIRY, 2, "冷藏", {"盒": 250, "瓶": 250, "袋": 220, "杯": 250}, aliases=("纯牛奶", "鲜牛奶"), allergens=("奶", "牛奶", "乳制品")),
    _spec("酸奶", "蛋奶豆制", _DAIRY, 2, "冷藏", {"杯": 150, "盒": 150, "瓶": 200}, allergens=("奶", "牛奶", "乳制品")),
    _spec("奶酪", "蛋奶豆制", _DAIRY, 3, "冷藏", {"片": 20, "块": 20, "盒": 120}, aliases=("芝士", "芝士片"), allergens=("奶", "牛奶", "乳制品")),
    _spec("豆腐", "蛋奶豆制", _DAIRY, 1, "冷藏", {"块": 350, "盒": 350}, aliases=("老豆腐", "北豆腐", "卤水豆腐"), allergens=("大豆", "豆制品")),
    _spec("嫩豆腐", "蛋奶豆制", _DAIRY, 1, "冷藏", {"盒": 350, "块": 350}, aliases=("内酯豆腐", "南豆腐", "水豆腐", "日本豆腐"), allergens=("大豆", "豆制品")),
    _spec("豆干", "蛋奶豆制", _DAIRY, 2, "冷藏", {"块": 50, "袋": 200, "盒": 200}, aliases=("香干", "豆腐干", "千张", "豆皮"), allergens=("大豆", "豆制品")),
    _spec("腐竹", "蛋奶豆制", _GRAIN, 3, "常温", {"根": 30, "袋": 200}, allergens=("大豆", "豆制品")),
    _spec("豆浆", "蛋奶豆制", _DAIRY, 1, "冷藏", {"杯": 250, "瓶": 300, "袋": 250}, allergens=("大豆", "豆制品")),

    # ── 6. 主食粮油 ──
    _spec("大米", "主食粮油", _GRAIN, 3, "常温", {"袋": 5000, "碗": 100, "杯": 150}, aliases=("米", "东北大米", "粳米")),
    _spec("小米", "主食粮油", _GRAIN, 3, "常温", {"袋": 500, "把": 45}),
    _spec("燕麦", "主食粮油", _GRAIN, 3, "常温", {"袋": 500, "罐": 500, "勺": 15}, aliases=("燕麦片", "麦片")),
    _spec("面条", "主食粮油", _GRAIN, 3, "常温", {"把": 100, "袋": 500, "份": 120}, aliases=("挂面", "细面", "鲜面条", "乌冬面"), allergens=("小麦", "麸质")),
    _spec("面粉", "主食粮油", _GRAIN, 3, "常温", {"袋": 1000}, allergens=("小麦", "麸质")),
    _spec("馒头", "主食粮油", _GRAIN, 2, "冷冻", {"个": 100, "袋": 500}, aliases=("花卷", "包子"), allergens=("小麦", "麸质")),
    _spec("饺子", "主食粮油", _GRAIN, 3, "冷冻", {"个": 20, "袋": 500, "盒": 350}, aliases=("水饺", "速冻水饺", "馄饨", "云吞"), allergens=("小麦", "麸质")),
    _spec("年糕", "主食粮油", _GRAIN, 3, "冷藏", {"袋": 400, "条": 150, "片": 25}),
    _spec("粉丝", "主食粮油", _GRAIN, 3, "常温", {"把": 50, "袋": 250, "捆": 50}, aliases=("龙口粉丝", "粉条")),

    # ── 7. 水果（不归蔬菜也不归蛋白）──
    _spec("苹果", "水果", _FRUIT, 3, "常温/冷藏", {"个": 200, "颗": 200}),
    _spec("香蕉", "水果", _FRUIT, 1, "常温", {"根": 120, "把": 600}),
    _spec("梨", "水果", _FRUIT, 3, "冷藏", {"个": 220}, aliases=("雪梨", "香梨")),
    _spec("橙子", "水果", _FRUIT, 3, "常温/冷藏", {"个": 200}, aliases=("橘子", "砂糖橘")),
    _spec("草莓", "水果", _FRUIT, 1, "冷藏", {"盒": 300, "颗": 20}),
    _spec("蓝莓", "水果", _FRUIT, 1, "冷藏", {"盒": 125}),

    # ── 8. 常备调料与干货（绝不误归绿叶菜）──
    _spec("小葱", "常备调料", _SPICE, 2, "冷藏", {"根": 15, "把": 80}, aliases=("葱", "香葱", "葱花"), staple=True),
    _spec("大葱", "常备调料", _SPICE, 3, "冷藏", {"根": 150, "段": 30}, staple=True),
    _spec("生姜", "常备调料", _SPICE, 3, "常温", {"块": 80, "片": 8}, aliases=("姜", "老姜", "姜片", "姜丝"), staple=True),
    _spec("大蒜", "常备调料", _SPICE, 3, "常温", {"头": 50, "瓣": 8}, aliases=("蒜", "蒜头", "蒜瓣", "蒜末"), staple=True),
    _spec("香菜", "常备调料", _SPICE, 1, "冷藏", {"把": 50, "根": 10}, staple=True),
    _spec("小米辣", "常备调料", _SPICE, 2, "冷藏", {"个": 8, "根": 8}, aliases=("干辣椒", "辣椒", "朝天椒"), spicy=True, staple=True),
    _spec("盐", "常备调料", _SPICE, 3, "常温", {"袋": 400, "勺": 5}, aliases=("食盐",), staple=True),
    _spec("生抽", "常备调料", _SPICE, 3, "常温", {"瓶": 500, "勺": 15}, aliases=("低盐生抽", "酱油"), allergens=("大豆",), staple=True),
    _spec("老抽", "常备调料", _SPICE, 3, "常温", {"瓶": 500, "勺": 15}, allergens=("大豆",), staple=True),
    _spec("蚝油", "常备调料", _SPICE, 3, "冷藏", {"瓶": 500, "勺": 15}, allergens=("海鲜",), staple=True),
    _spec("料酒", "常备调料", _SPICE, 3, "常温", {"瓶": 500, "勺": 15}, staple=True),
    _spec("醋", "常备调料", _SPICE, 3, "常温", {"瓶": 500, "勺": 15}, aliases=("香醋", "陈醋", "米醋"), staple=True),
    _spec("白糖", "常备调料", _SPICE, 3, "常温", {"袋": 400, "勺": 10}, aliases=("冰糖", "糖"), staple=True),
    _spec("淀粉", "常备调料", _SPICE, 3, "常温", {"袋": 250, "勺": 10}, aliases=("玉米淀粉", "生粉"), staple=True),
    _spec("食用油", "常备调料", _SPICE, 3, "常温", {"瓶": 900, "桶": 5000, "勺": 15}, aliases=("菜籽油", "橄榄油", "葵花籽油", "玉米油", "植物油"), staple=True),
    _spec("花生油", "常备调料", _SPICE, 3, "常温", {"瓶": 900, "桶": 5000, "勺": 15}, allergens=("花生", "坚果"), staple=True),
    _spec("香油", "常备调料", _SPICE, 3, "常温", {"瓶": 250, "勺": 10}, aliases=("芝麻油",), staple=True),
    _spec("番茄酱", "常备调料", _SPICE, 3, "冷藏", {"瓶": 300, "袋": 200, "勺": 15}, staple=True),
    _spec("黑胡椒", "常备调料", _SPICE, 3, "常温", {"瓶": 50}, aliases=("白胡椒", "胡椒粉"), staple=True),
    _spec("豆瓣酱", "常备调料", _SPICE, 3, "冷藏", {"瓶": 300, "勺": 15}, aliases=("郫县豆瓣", "老干妈"), allergens=("大豆",), spicy=True, staple=True),
    _spec("榨菜", "常备调料", _GRAIN, 3, "常温", {"袋": 80, "包": 80}, staple=True),
    _spec("紫菜", "常备调料", _GRAIN, 3, "常温", {"袋": 50, "包": 50, "片": 10}, aliases=("海苔",), staple=True),
    _spec("海带", "瓜茄菌菇", _VEG, 3, "常温", {"袋": 100, "把": 100, "根": 150, "片": 50}, aliases=("干海带", "海带结", "海带丝")),
    _spec("银耳", "瓜茄菌菇", _VEG, 3, "常温", {"朵": 30, "袋": 100, "包": 100}, aliases=("白木耳", "雪耳")),
    _spec("虾皮", "常备调料", _GRAIN, 3, "冷冻", {"袋": 100, "把": 15}, allergens=("虾", "海鲜"), staple=True),
    _spec("芝麻酱", "常备调料", _SPICE, 3, "常温", {"瓶": 250, "勺": 15}, staple=True),
)

INGREDIENT_SPECS: Dict[str, IngredientSpec] = {sp.std_name: sp for sp in _RAW_SPECS}

INGREDIENT_SYNONYMS: Dict[str, str] = {}
for _sp in _RAW_SPECS:
    for _al in _sp.aliases:
        INGREDIENT_SYNONYMS[_al] = _sp.std_name

STAPLE_SEASONINGS: FrozenSet[str] = frozenset(
    {sp.std_name for sp in _RAW_SPECS if sp.is_staple}
    | {al for sp in _RAW_SPECS if sp.is_staple for al in sp.aliases}
)

# 兼容旧调用方的 5 元组字典接口：(category, aisle_category, freshness_tier, default_storage, approx_grams_per_whole_unit)
INGREDIENT_CATALOG: Dict[str, Tuple[str, str, int, str, float]] = {
    sp.std_name: (sp.category, sp.aisle_category, sp.freshness_tier, sp.default_zone, sp.approx_whole_grams)
    for sp in _RAW_SPECS
}

ALL_FOOD_NAMES: FrozenSet[str] = frozenset(INGREDIENT_SPECS.keys()) | frozenset(INGREDIENT_SYNONYMS.keys())

# 兼容旧测试中明确要求“待核重（不盲算克重）”的包装量词配置：
# 注意：当某食材在 unit_grams 中显式定义了该量词（如 鲜虾-只=20g、排骨-块=60g、鸡蛋-个=55g），直接按精确克重换算；
# 若未定义（如 未知食材-袋），保持原单位独立核算并进入待核重队列。
_UNIVERSAL_MASS_UNITS: Dict[str, float] = {
    "g": 1.0,
    "克": 1.0,
    "kg": 1000.0,
    "千克": 1000.0,
    "公斤": 1000.0,
    "斤": 500.0,
    "两": 50.0,
    "ml": 1.0,
    "毫升": 1.0,
    "l": 1000.0,
    "升": 1000.0,
}

_SMALL_SEASONING_UNITS: Dict[str, float] = {
    "瓣": 8.0,
    "片": 8.0,
    "小勺": 8.0,
    "茶匙": 8.0,
    "勺": 15.0,
    "汤匙": 15.0,
    "大勺": 15.0,
}


def normalize_ingredient_name(raw: str) -> str:
    s = re.sub(r"[（）()\[\]【】\s]+", "", (raw or "").strip())
    for prefix in ("新鲜", "冷冻", "冰鲜", "有机", "精选", "鲜活", "农家", "散装"):
        if s.startswith(prefix) and len(s) > len(prefix):
            s = s[len(prefix):]
    return INGREDIENT_SYNONYMS.get(s, s)


def get_spec(name: str) -> Optional[IngredientSpec]:
    std = normalize_ingredient_name(name)
    return INGREDIENT_SPECS.get(std)


def is_known_food(name: str) -> bool:
    std = normalize_ingredient_name(name)
    return std in INGREDIENT_SPECS


def default_storage_zone(name: str) -> str:
    sp = get_spec(name)
    return sp.default_zone if sp else classify_ingredient(normalize_ingredient_name(name))[3]


def classify_ingredient(std_name: str) -> Tuple[str, str, int, str, float]:
    """精确分类兜底（修复豆角/土豆归为蛋奶豆制、菜籽油/榨菜/紫菜归为绿叶菜等误分类 Bug）。"""
    std = normalize_ingredient_name(std_name)
    if std in INGREDIENT_CATALOG:
        return INGREDIENT_CATALOG[std]
    if std in STAPLE_SEASONINGS or any(std.endswith(k) for k in ("油", "酱", "醋", "盐", "糖", "粉", "调料")):
        return ("常备调料", _SPICE, 3, "常温", 15.0)
    if any(k in std for k in ("榨菜", "紫菜", "海带", "梅干菜", "雪菜")):
        return ("常备调料", _GRAIN, 3, "常温", 80.0)
    if any(k in std for k in ("豆角", "豌豆", "毛豆", "豆芽", "土豆", "茄", "瓜", "椒", "菇", "萝卜", "笋")):
        return ("瓜茄菌菇", _VEG, 2, "冷藏", 250.0)
    if any(k in std for k in ("菜", "苗", "叶", "芹", "茼蒿", "菠菜", "韭菜")):
        return ("绿叶蔬菜", _VEG, 1, "冷藏", 300.0)
    if any(k in std for k in ("鱼", "虾", "蟹", "贝", "蛤", "鱿")):
        return ("肉禽水产", _MEAT, 1, "冷藏", 350.0)
    if any(k in std for k in ("肉", "牛", "羊", "猪", "鸡", "鸭", "排", "翅", "腿")):
        return ("肉禽水产", _MEAT, 2, "冷藏/冷冻", 350.0)
    if any(k in std for k in ("鸡蛋", "鸭蛋", "鹌鹑蛋", "牛奶", "酸奶", "奶酪", "豆腐", "豆干", "腐竹", "豆浆")):
        return ("蛋奶豆制", _DAIRY, 2, "冷藏", 250.0)
    if any(k in std for k in ("米", "面", "馒头", "包", "饺", "粥", "燕麦", "年糕")):
        return ("主食粮油", _GRAIN, 3, "常温/冷冻", 200.0)
    return ("瓜茄菌菇", _VEG, 2, "冷藏", 250.0)


def to_base_amount(
    std_name: str,
    qty: float,
    unit: str,
    *,
    household_overrides: Optional[Dict[Tuple[str, str], float]] = None,
    convert_package_units: bool = True,
) -> Tuple[float, str]:
    """
    按 (食材, 量词) 精确折算基准克重：
    1. 优先查家庭自定义包装规格 `household_overrides[(std_name, unit)]`；
    2. 通用质量/容量单位直接换算克；
    3. 查单一真源 `IngredientSpec.unit_grams[unit]`（如 鲜虾10只=200g、排骨5块=300g、鸡中翅8个=360g、香菇6个=150g）；
    4. 小调料量词（瓣/片/勺）按 8~15g 折算；
    5. 未知包装单位（如 牛腩1袋 若未开启/未定规格）保留原单位独立核算并供采购单核重提示。
    """
    std = normalize_ingredient_name(std_name)
    u = (unit or "份").strip().lower()
    if u == "枚":
        u_lookup = "枚"
    else:
        u_lookup = u

    if household_overrides and (std, u_lookup) in household_overrides:
        return float(qty) * float(household_overrides[(std, u_lookup)]), "克"

    if u_lookup in _UNIVERSAL_MASS_UNITS:
        return float(qty) * _UNIVERSAL_MASS_UNITS[u_lookup], "克"

    spec = INGREDIENT_SPECS.get(std)
    if spec is not None and u_lookup in spec.unit_grams:
        if not convert_package_units and u_lookup in ("盒", "袋", "包", "瓶", "罐", "桶"):
            return float(qty), u_lookup
        return float(qty) * float(spec.unit_grams[u_lookup]), "克"

    if u_lookup in _SMALL_SEASONING_UNITS:
        return float(qty) * _SMALL_SEASONING_UNITS[u_lookup], "克"

    return float(qty), u_lookup


def format_purchase_suggestion(std_name: str, exact_val: float, base_unit: str) -> Tuple[float, str]:
    """
    展示阶段向上取整为自然采购规格（防少买）：
    - 鸡蛋折回整数 '个'（55g/个）；
    - 克重食材按 50g 向上取整。
    """
    std = normalize_ingredient_name(std_name)
    if base_unit == "克" and std == "鸡蛋":
        eggs = max(1, int(math.ceil(exact_val / 55.0 - 1e-6)))
        return float(eggs), "个"
    if base_unit == "克":
        up_50 = max(50.0, float(math.ceil(exact_val / 50.0 - 1e-6) * 50.0))
        return up_50, "克"
    return max(0.01, math.ceil(exact_val * 100 - 1e-6) / 100), base_unit
