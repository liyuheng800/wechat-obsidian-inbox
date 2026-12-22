"""构造可外发的规划请求。任何原始消息、业务错误、附件或标识都不属于该接口。"""
from __future__ import annotations

import json
import re
from typing import Iterable, Tuple

from .types import TaskProfile

MEAL_INGREDIENTS = frozenset("""
鸡蛋 牛奶 豆腐 豆浆 大米 小米 燕麦 米饭 面条 面粉 馒头 面包 玉米 红薯 山药 南瓜
鸡肉 鸡腿 鸡胸肉 猪肉 瘦肉 排骨 牛肉 牛腩 羊肉 鱼肉 鳕鱼 鲈鱼 三文鱼 虾 虾仁
番茄 西红柿 土豆 马铃薯 胡萝卜 白萝卜 黄瓜 冬瓜 丝瓜 西葫芦 茄子 洋葱 西兰花 菜花
白菜 大白菜 小白菜 青菜 上海青 油菜 菠菜 生菜 娃娃菜 包菜 芹菜 豆角 青椒 西芹 莲藕
香菇 蘑菇 金针菇 木耳 海带 紫菜 黄豆 毛豆 豌豆 豆芽 葱 姜 蒜 香蕉 苹果 橙子 梨 酸奶
""".split())
STUDY_SUBJECTS = frozenset("语文 数学 英语 阅读 口算 识字 书写 听力 朗读 科学 美术 音乐 体育 编程".split())


def _check_result(data):
    items = data.get("suggestions")
    if not isinstance(items, list) or not 1 <= len(items) <= 5:
        return "候选数量不符"
    if any(not isinstance(x, str) or not re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9 、，。（）]{1,48}", x)
           or not x.strip() for x in items):
        return "候选名称无效"
    if set(data) - {"suggestions", "confidence"}:
        return "候选字段不符"
    return None


def proposal(kind: str, ingredients: Iterable[str], servings: int, subject: str,
             minutes: int) -> Tuple[TaskProfile, str, str]:
    if type(minutes) is not int or not 1 <= minutes <= 180:
        raise ValueError("规划时长应为 1 至 180 分钟")
    if type(ingredients) not in (list, tuple) or len(ingredients) > 32:
        raise ValueError("请传入至多 32 种标准食材")
    if type(kind) is not str or type(subject) is not str or type(servings) is not int:
        raise ValueError("规划参数类型无效")
    if kind == "meals":
        if subject or not 1 <= servings <= 20 or any(type(i) is not str or i not in MEAL_INGREDIENTS
                                                     for i in ingredients):
            raise ValueError("只允许标准食材与 1 至 20 人份")
        fields = {"食材": sorted(set(ingredients)), "人份": servings, "分钟": minutes}
        target = "家常菜名"
    elif kind == "study" and not ingredients and servings == 1 and subject in STUDY_SUBJECTS:
        fields = {"科目": subject, "分钟": minutes}
        target = "学习活动"
    else:
        raise ValueError("只接受用餐或标准科目学习规划")
    task = TaskProfile(
        task_name="plan_" + kind, complexity="high", latency_sla="tolerant",
        json_schema={"type": "object", "required": ["suggestions"],
                     "properties": {"suggestions": {"type": "array", "minItems": 1,
                                                    "items": {"type": "string"}}}},
        domain_validator=_check_result,
    )
    system = f"仅返回 JSON 对象，字段 suggestions 为 1 至 5 个{target}的数组，各用一句简短中文，不调用工具。"
    return task, system, json.dumps(fields, ensure_ascii=False)
