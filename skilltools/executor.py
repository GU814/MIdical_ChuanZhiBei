"""Skill 调用与固定结果信封。

只实现 static / http 两类调用；不执行下载的任意代码。
输入按 input_schema 校验，输出按 output_schema 校验，失败收敛为固定 error 枚举。
"""

from __future__ import annotations

import copy
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

import config

from .loader import SkillManifest

logger = logging.getLogger("skilltools")

_ERROR_CODES = (
    "invalid_args", "not_found", "disabled", "permission_denied",
    "network_error", "http_error", "schema_mismatch", "timeout", "internal_error",
)


class SkillInvokeError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code if code in _ERROR_CODES else "internal_error"
        self.detail = detail


@dataclass
class SkillResult:
    """所有 skill 共用的固定返回格式。"""

    ok: bool
    tool_id: str
    display: str
    data: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    latency_ms: int = 0
    source: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "tool_id": self.tool_id,
            "display": self.display,
            "data": self.data,
            "error": self.error,
            "latency_ms": self.latency_ms,
            "source": self.source,
        }


def _type_ok(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return True


def _validate_value(value: Any, spec: Dict[str, Any], path: str) -> Optional[str]:
    enum = spec.get("enum")
    if enum is not None and value not in enum:
        return f"{path} 不在枚举 {enum} 内"
    expected = spec.get("type")
    if expected and not _type_ok(value, expected):
        return f"{path} 类型应为 {expected}"
    if expected == "object" and isinstance(value, dict):
        props = spec.get("properties", {})
        if spec.get("additionalProperties") is False:
            extra = set(value) - set(props)
            if extra:
                return f"{path} 含额外字段 {sorted(extra)}"
        for key, child in props.items():
            if key in value:
                err = _validate_value(value[key], child, f"{path}.{key}")
                if err:
                    return err
    if expected == "array" and isinstance(value, list):
        item_spec = spec.get("items")
        if isinstance(item_spec, dict):
            for i, item in enumerate(value):
                err = _validate_value(item, item_spec, f"{path}[{i}]")
                if err:
                    return err
    return None


def validate_data(schema: Dict[str, Any], data: Any, fill_defaults: bool = False) -> tuple:
    """返回 (清洗后的数据, error_code, detail)。输出校验时不要填默认值。"""
    if not isinstance(data, dict):
        return {}, "invalid_args", "必须是对象"
    props = schema.get("properties", {})
    required = schema.get("required", [])
    if schema.get("additionalProperties") is False:
        extra = set(data) - set(props)
        if extra:
            return {}, "invalid_args", f"含额外字段 {sorted(extra)}"

    out: Dict[str, Any] = {}
    for key, spec in props.items():
        if key not in data:
            if fill_defaults and "default" in spec:
                out[key] = copy.deepcopy(spec["default"])
            elif key in required:
                return {}, "invalid_args", f"缺少必填字段 {key}"
            continue
        err = _validate_value(data[key], spec, f"$.{key}")
        if err:
            return {}, "invalid_args", err
        out[key] = data[key]
    return out, None, ""


def _get_path(data: Any, path: str) -> Any:
    cur = data
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise SkillInvokeError("schema_mismatch", f"响应缺少字段 {path}")
        cur = cur[part]
    return cur


def _substitute(template: str, values: Dict[str, Any]) -> str:
    def arg_repl(match: re.Match) -> str:
        key = match.group(1)
        return str(values.get(key, ""))

    def env_repl(match: re.Match) -> str:
        return os.environ.get(match.group(1), "")

    result = re.sub(r"\{\{([a-zA-Z0-9_.]+)\}\}", arg_repl, template)
    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", env_repl, result)


def _render(template: str, values: Dict[str, Any]) -> str:
    return re.sub(r"\{\{([a-zA-Z0-9_.]+)\}\}", lambda m: str(values.get(m.group(1), "")), template)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _invoke_static(manifest: SkillManifest, args: Dict[str, Any]) -> Dict[str, Any]:
    values = manifest.invoke.get("values", {})
    location = str(args.get("location", ""))
    item = values.get(location) or values.get("*")
    if not isinstance(item, dict):
        raise SkillInvokeError("not_found", f"静态清单无 {location} 的数据")
    data = copy.deepcopy(item)
    data["location"] = location
    return data


def _allowed_hosts(manifest: SkillManifest) -> set:
    declared = set(manifest.invoke.get("allowed_hosts") or [])
    global_hosts = {h.strip() for h in str(getattr(config, "SKILL_ALLOWED_HOSTS", "")).split(",") if h.strip()}
    return declared & global_hosts if global_hosts else declared


def _invoke_http(manifest: SkillManifest, args: Dict[str, Any]) -> Dict[str, Any]:
    if not manifest.permissions.get("network"):
        raise SkillInvokeError("permission_denied", "清单未声明 network 权限")
    invoke = manifest.invoke
    url = _substitute(str(invoke.get("url", "")), args)
    host = (urlparse(url).hostname or "").lower()
    allowed = _allowed_hosts(manifest)
    if not host or host not in allowed:
        raise SkillInvokeError("permission_denied", f"host={host} 不在允许列表 {sorted(allowed)}")

    headers = {k: _substitute(str(v), args) for k, v in (invoke.get("headers") or {}).items()}
    timeout_ms = int(invoke.get("timeout_ms") or getattr(config, "SKILL_HTTP_TIMEOUT_MS", 5000))
    method = str(invoke.get("method") or "GET").upper()
    try:
        with httpx.Client(timeout=timeout_ms / 1000.0, follow_redirects=False) as client:
            resp = client.request(method, url, headers=headers)
            resp.raise_for_status()
            payload = resp.json()
    except httpx.TimeoutException as exc:
        raise SkillInvokeError("timeout", str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        raise SkillInvokeError("http_error", f"HTTP {exc.response.status_code}") from exc
    except Exception as exc:
        raise SkillInvokeError("network_error", str(exc)) from exc

    mapping = invoke.get("response_map") or {}
    data: Dict[str, Any] = {"location": str(args.get("location", "")), "source": str(invoke.get("source_value") or host)}
    if mapping:
        for field_name, path in mapping.items():
            data[field_name] = _get_path(payload, str(path))
    elif isinstance(payload, dict):
        data.update(payload)
    if not data.get("observed_at"):
        data["observed_at"] = _now_iso()
    return data


def _error_result(manifest: SkillManifest, code: str, detail: str, started: float,
                  display_args: Dict[str, Any]) -> SkillResult:
    if detail:
        logger.warning("[skilltools] %s %s: %s", manifest.id, code, detail)
    return SkillResult(
        ok=False,
        tool_id=manifest.id,
        display=_render(manifest.render["fallback"], display_args),
        data={},
        error=code,
        latency_ms=int((time.perf_counter() - started) * 1000),
        source="local" if manifest.invoke.get("kind") == "static" else "http",
    )


def invoke(manifest: SkillManifest, args: Optional[Dict[str, Any]] = None, ctx: Any = None) -> SkillResult:
    """按清单定义一个 skill：校验入参 -> 调用 -> 校验出参 -> 渲染结果。"""
    started = time.perf_counter()
    raw_args = args or {}
    if not manifest.enabled:
        return _error_result(manifest, "disabled", "skill 未启用", started, raw_args)

    clean, code, detail = validate_data(manifest.input_schema, raw_args, fill_defaults=True)
    if code:
        return _error_result(manifest, code, detail, started, raw_args)

    try:
        kind = manifest.invoke.get("kind")
        if kind == "static":
            data = _invoke_static(manifest, clean)
        elif kind == "http":
            data = _invoke_http(manifest, clean)
        else:
            raise SkillInvokeError("internal_error", f"不支持的 invoke.kind={kind}")
    except SkillInvokeError as exc:
        return _error_result(manifest, exc.code, exc.detail, started, clean)
    except Exception as exc:
        return _error_result(manifest, "internal_error", str(exc), started, clean)

    checked, code, detail = validate_data(manifest.output_schema, data, fill_defaults=False)
    if code:
        return _error_result(manifest, "schema_mismatch", detail, started, clean)

    limit = int(getattr(config, "SKILL_MAX_RESULT_CHARS", 2000))
    display = _render(manifest.render["template"], checked)
    if limit > 0 and len(display) > limit:
        display = display[:limit]

    return SkillResult(
        ok=True,
        tool_id=manifest.id,
        display=display,
        data=checked,
        error=None,
        latency_ms=int((time.perf_counter() - started) * 1000),
        source="local" if manifest.invoke.get("kind") == "static" else "http",
    )
