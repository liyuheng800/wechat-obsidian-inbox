"""智能厨房领域包：导出向后兼容的全部符号与统一日期入口（便于测试 patch domains.kitchen.date）。"""
from __future__ import annotations

from datetime import date

from domains.kitchen.planner import RECIPES, Recipe, RecipeGap, build_template_menu
from domains.kitchen.safety import (
    ALLERGEN_CATEGORY_EXPANSIONS,
    EXACT_SYNONYMS,
    FINE_BONE_FISH_KEYWORDS,
    GROUPS,
    INVENTORY_EXTRACT_SCHEMA,
    MENU_PLAN_SCHEMA,
    SAFE_SPLIT_RE as SAFE_SPLIT,
    SINGLE_MEAL_SWAP_SCHEMA,
    SPICY_KEYWORDS,
    WHOLE_NUT_KEYWORDS,
    build_menu_domain_validator,
    check_dish_safety,
    forbidden_term,
)
from domains.kitchen.service import KitchenService
from knowledge.cn_parser import parse_cn_number as _parse_cn_number_expr
from knowledge.cn_parser import parse_inventory_items as try_fast_parse_inventory_text
from knowledge.ingredients import (
    INGREDIENT_CATALOG,
    INGREDIENT_SYNONYMS,
    STAPLE_SEASONINGS,
    classify_ingredient,
    format_purchase_suggestion,
    normalize_ingredient_name,
    to_base_amount,
)

__all__ = [
    "date",
    "KitchenService",
    "Recipe",
    "RecipeGap",
    "RECIPES",
    "build_template_menu",
    "INVENTORY_EXTRACT_SCHEMA",
    "MENU_PLAN_SCHEMA",
    "SINGLE_MEAL_SWAP_SCHEMA",
    "ALLERGEN_CATEGORY_EXPANSIONS",
    "EXACT_SYNONYMS",
    "GROUPS",
    "SPICY_KEYWORDS",
    "FINE_BONE_FISH_KEYWORDS",
    "WHOLE_NUT_KEYWORDS",
    "SAFE_SPLIT",
    "build_menu_domain_validator",
    "check_dish_safety",
    "forbidden_term",
    "INGREDIENT_CATALOG",
    "INGREDIENT_SYNONYMS",
    "STAPLE_SEASONINGS",
    "classify_ingredient",
    "format_purchase_suggestion",
    "normalize_ingredient_name",
    "to_base_amount",
    "try_fast_parse_inventory_text",
    "_parse_cn_number_expr",
]
