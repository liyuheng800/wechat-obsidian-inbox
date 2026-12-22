"""家庭 AI 网关。"""
from .planning import MEAL_INGREDIENTS, STUDY_SUBJECTS
from .router import AdaptiveAIRouter
from .types import AIResult, TaskProfile
from .usage import request_scope

__all__ = ["AdaptiveAIRouter", "AIResult", "TaskProfile", "request_scope",
           "MEAL_INGREDIENTS", "STUDY_SUBJECTS"]
