"""向后兼容门面：真实实现已拆解至 domains/kitchen/safety.py 与 domains/kitchen/planner.py。"""
from __future__ import annotations

from domains.kitchen.planner import RECIPES, Recipe, RecipeGap, build_template_menu
from domains.kitchen.safety import (
    ALLERGEN_CATEGORY_EXPANSIONS,
    EXACT_SYNONYMS,
    FINE_BONE_FISH_KEYWORDS,
    GROUPS,
    SAFE_SPLIT_RE,
    SPICY_KEYWORDS,
    WHOLE_NUT_KEYWORDS,
    check_dish_safety,
    forbidden_term,
)

__all__ = [
    "ALLERGEN_CATEGORY_EXPANSIONS",
    "EXACT_SYNONYMS",
    "FINE_BONE_FISH_KEYWORDS",
    "GROUPS",
    "RECIPES",
    "Recipe",
    "RecipeGap",
    "SAFE_SPLIT_RE",
    "SPICY_KEYWORDS",
    "WHOLE_NUT_KEYWORDS",
    "build_template_menu",
    "check_dish_safety",
    "forbidden_term",
]
