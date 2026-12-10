from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


class ProviderError(Exception):
    """AI 节点调用基础异常。"""


class ProviderRateLimitError(ProviderError):
    """429 或订阅窗口速率配额超限，应进入指数退避冷却。"""


class ProviderQuotaExhaustedError(ProviderError):
    """402 预付费现金余额耗尽（如 DeepSeek 余额用完），应永久冻结直至配置刷新。"""


class ProviderAuthError(ProviderError):
    """401/403 API Key 错误或本地 CLI 登录态失效。"""


class ProviderTemporaryError(ProviderError):
    """网络抖动、超时或输出 JSON 无法解析。"""


@dataclass
class TaskProfile:
    task_name: str
    modality: str = "text"              # "text" | "vision"
    complexity: str = "low"             # "low" | "medium" | "high"
    latency_sla: str = "interactive"    # "interactive" (<5s) | "tolerant" (<60s)
    privacy: str = "normal"             # "normal" | "strict_local"
    json_schema: Optional[Dict[str, Any]] = None
    confidence_threshold: float = 0.82
    domain_validator: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None


@dataclass
class AIResult:
    data: Dict[str, Any]
    provider_id: str
    latency_ms: float
    escalated_from: List[str] = field(default_factory=list)
    confidence: float = 1.0


def extract_json_object(raw: str) -> Dict[str, Any]:
    """从模型或 CLI 输出中稳健提取第一个顶层 JSON 对象（兼容 ```json 代码块包裹）。"""
    import json
    import re

    text = (raw or "").strip()
    if not text:
        raise ValueError("模型返回内容为空")

    # 1. 直接解析
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    # 2. 提取 Markdown ```json ... ``` 代码块
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S | re.I)
    for block in fenced:
        try:
            obj = json.loads(block)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue

    # 3. 括号配对扫描第一个完整 {...}
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        esc = False
        for idx in range(start, len(text)):
            ch = text[idx]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        candidate = text[start:idx + 1]
                        try:
                            obj = json.loads(candidate)
                            if isinstance(obj, dict):
                                return obj
                        except Exception:
                            break
        start = text.find("{", start + 1)

    raise ValueError(f"无法从输出中解析出合法 JSON 对象：{text[:240]}")


def validate_against_schema(data: Dict[str, Any], schema: Optional[Dict[str, Any]]) -> Optional[str]:
    """轻量纯标准库 JSON Schema 核心约束校验（校验 required 必填项与基础类型，免引入重型依赖）。"""
    if not schema:
        return None
    if not isinstance(data, dict):
        return "顶层结构必须是 JSON Object"
    required = schema.get("required") or []
    for req_key in required:
        if req_key not in data or data[req_key] is None:
            return f"缺少必填字段: {req_key}"
    props = schema.get("properties") or {}
    type_map = {
        "string": str,
        "array": list,
        "object": dict,
        "boolean": bool,
        "integer": int,
        "number": (int, float),
    }
    for key, spec in props.items():
        if key not in data or data[key] is None:
            continue
        expected_type = spec.get("type")
        if isinstance(expected_type, str) and expected_type in type_map:
            if expected_type == "number" and isinstance(data[key], bool):
                return f"字段 {key} 应为数值类型"
            if not isinstance(data[key], type_map[expected_type]):
                return f"字段 {key} 类型错误，期望 {expected_type}"
    return None
