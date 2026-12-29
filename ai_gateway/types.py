from __future__ import annotations

import copy
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional


class ProviderError(Exception):
    """AI 节点调用基础异常。"""

    unbilled_reason = ""


class ProviderRateLimitError(ProviderError):
    """429 或订阅窗口速率配额超限，应进入指数退避冷却。"""


class ProviderQuotaExhaustedError(ProviderError):
    """402 预付费现金余额耗尽，应永久冻结直至配置刷新。"""


class ProviderAuthError(ProviderError):
    """401/403 API Key 错误或本地 CLI 登录态失效。"""


class ProviderTemporaryError(ProviderError):
    """网络抖动、超时或输出 JSON 无法解析。"""


class ProviderNotSentError(ProviderTemporaryError):
    """仅适用于进入网络发送函数之前的确定失败。"""

    unbilled_reason = "not_sent"


@dataclass
class TaskProfile:
    task_name: str
    modality: str = "text"              # "text" | "vision" | "audio" | "image" | "tools"
    complexity: str = "low"             # "low" | "medium" | "high"
    latency_sla: str = "interactive"    # "interactive" (<5s) | "tolerant" (<180s)
    privacy: str = "normal"             # "normal" | "strict_local"
    json_schema: Optional[Dict[str, Any]] = None
    confidence_threshold: float = 0.82
    total_timeout_seconds: float = 240.0
    domain_validator: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None


@dataclass
class AIResult:
    data: Dict[str, Any]
    provider_id: str
    latency_ms: float
    escalated_from: List[str] = field(default_factory=list)
    confidence: float = 1.0


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Dict[str, Any]


@dataclass
class ToolResult:
    tool_calls: List[ToolCall]
    text: str = ""
    provider_id: str = ""
    model: str = ""
    latency_ms: float = 0.0
    escalated_from: List[str] = field(default_factory=list)


@dataclass
class AudioTranscriptionResult:
    text: str
    provider_id: str
    model: str = ""
    latency_ms: float = 0.0
    duration_seconds: float = 0.0


@dataclass
class ImageGenerationResult:
    image_bytes: bytes
    mime_type: str = "image/png"
    provider_id: str = ""
    model: str = ""
    latency_ms: float = 0.0


def to_openai_strict_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    """
    将标准 JSON Schema 递归转换为完全符合 OpenAI Structured Outputs / Strict Tool Calling 规范的 Strict Schema：
    1. 所有层级的 object 强制添加 `"additionalProperties": False`；
    2. 所有层级的 object 强制将 `properties` 中的全部键纳入 `"required"`；
    3. 对于原 Schema 中非必填的可选属性，自动将其类型扩展为 `[原类型, "null"]`，避免模型无值可填时报错。
    """
    root = copy.deepcopy(schema)

    def _transform(node: Any) -> Any:
        if not isinstance(node, dict):
            return node
        ntype = node.get("type")
        if ntype == "object" or "properties" in node:
            props = node.get("properties") or {}
            orig_req = set(node.get("required") or [])
            new_props: Dict[str, Any] = {}
            for k, v in props.items():
                child = _transform(v)
                if k not in orig_req and isinstance(child, dict) and "type" in child:
                    ct = child["type"]
                    if isinstance(ct, str) and ct != "null":
                        child = dict(child)
                        child["type"] = [ct, "null"]
                    elif isinstance(ct, list) and "null" not in ct:
                        child = dict(child)
                        child["type"] = list(ct) + ["null"]
                new_props[k] = child
            node["type"] = "object"
            node["properties"] = new_props
            node["required"] = list(new_props.keys())
            node["additionalProperties"] = False
        elif ntype == "array" or "items" in node:
            if "items" in node:
                node["items"] = _transform(node["items"])

        for comb in ("anyOf", "oneOf", "allOf"):
            if comb in node and isinstance(node[comb], list):
                node[comb] = [_transform(x) for x in node[comb]]
        return node

    return _transform(root)


def extract_json_object(raw: str) -> Dict[str, Any]:
    """从模型或 CLI 输出中稳健提取第一个顶层 JSON 对象（兼容 ```json 代码块包裹）。"""
    text = (raw or "").strip()
    if not text:
        raise ValueError("模型返回内容为空")

    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S | re.I)
    for block in fenced:
        try:
            obj = json.loads(block)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue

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


def validate_against_schema(data: Any, schema: Optional[Dict[str, Any]], path: str = "$") -> Optional[str]:
    """
    递归 JSON Schema 与业务数值合法性校验器：
    - 递归检查所有嵌套 object 与 array.items
    - 校验有限数值（拒绝 NaN / Inf / bool 伪装数值）、quantity > 0、名称类必填字符串非空、confidence 位于 [0, 1]
    """
    if not schema:
        return None
    if not isinstance(schema, dict):
        return None

    if "enum" in schema and not any(
        data == value and isinstance(data, bool) == isinstance(value, bool)
        for value in schema["enum"]
    ):
        return f"{path} 不在允许的选项中"
    expected_type = schema.get("type")
    if isinstance(expected_type, list):
        if any(validate_against_schema(data, dict(schema, type=t), path) is None for t in expected_type):
            return None
        return f"{path} 不属于允许的类型"
    if expected_type == "null":
        return None if data is None else f"{path} 应为 null"

    if expected_type == "object" or "properties" in schema:
        if not isinstance(data, dict):
            return f"{path} 必须是 JSON Object"
        required = schema.get("required") or []
        for req_key in required:
            if req_key not in data:
                return f"{path} 缺少必填字段: {req_key}"
        props = schema.get("properties") or {}
        for key, sub_spec in props.items():
            if key not in data:
                continue
            err = validate_against_schema(data[key], sub_spec, path=f"{path}.{key}")
            if err:
                return err
            val = data[key]
            if key in ("name", "meal_date", "meal_type") and isinstance(val, str) and not val.strip():
                return f"{path}.{key} 不能为空字符串"
            if key == "quantity" and isinstance(val, (int, float)) and val <= 0:
                return f"{path}.quantity 必须大于 0（实际为 {val}）"
            if key == "confidence" and isinstance(val, (int, float)) and not (0.0 <= float(val) <= 1.0):
                return f"{path}.confidence 必须在 0~1 之间（实际为 {val}）"
        return None

    if expected_type == "array" or "items" in schema:
        if not isinstance(data, list):
            return f"{path} 必须是数组 (array)"
        min_items = int(schema.get("minItems") or 0)
        if len(data) < min_items:
            return f"{path} 数组元素数量不足（至少需要 {min_items} 项）"
        item_spec = schema.get("items")
        if item_spec:
            for idx, elem in enumerate(data):
                err = validate_against_schema(elem, item_spec, path=f"{path}[{idx}]")
                if err:
                    return err
        return None

    if expected_type == "string":
        if not isinstance(data, str):
            return f"{path} 应为字符串类型"
        return None

    if expected_type == "boolean":
        if not isinstance(data, bool):
            return f"{path} 应为布尔类型"
        return None

    if expected_type == "integer":
        if isinstance(data, bool) or not isinstance(data, int):
            return f"{path} 应为整数类型"
        return None

    if expected_type == "number":
        if isinstance(data, bool) or not isinstance(data, (int, float)) or not math.isfinite(float(data)):
            return f"{path} 应为合法的有限数值"
        return None

    return None
