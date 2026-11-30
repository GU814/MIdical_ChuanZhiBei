"""加载并校验 .skill 清单。

清单协议版本固定为 1.0；顶层字段固定，缺字段或字段类型不对的清单不进 Registry。
依赖 PyYAML（已加入 requirements.txt）；JSON 也是合法 YAML，可直接解析。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Union

import yaml

SCHEMA_VERSION = "1.0"
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{1,63}$")
_REQUIRED = (
    "schema_version", "id", "name", "version", "description", "triggers",
    "permissions", "input_schema", "output_schema", "invoke", "render", "enabled",
)


class SkillManifestError(ValueError):
    """清单格式非法。"""


@dataclass
class SkillManifest:
    """一个 .skill 清单的运行时表示。"""

    id: str
    name: str
    version: str
    description: str
    triggers: List[str]
    permissions: Dict[str, bool]
    input_schema: Dict[str, Any]
    output_schema: Dict[str, Any]
    invoke: Dict[str, Any]
    render: Dict[str, str]
    enabled: bool
    schema_version: str = SCHEMA_VERSION
    tags: List[str] = field(default_factory=list)
    source: Dict[str, Any] = field(default_factory=dict)
    path: str = ""
    sha256: str = ""

    @property
    def tool_name(self) -> str:
        return f"skill.{self.id}"

    def describe_line(self) -> str:
        """给 Planner 的一行工具说明（旧 prompt 协议用）。"""
        ins = ", ".join(self.input_schema.get("properties", {}).keys()) or "无"
        outs = ", ".join(self.output_schema.get("properties", {}).keys()) or "无"
        desc = self.description.rstrip("。")
        return f"- {self.tool_name}: {self.name}：{desc}。入参: {ins}；输出: {outs}"

    def to_descriptor(self) -> Dict[str, Any]:
        """给原生 function calling / 通用工具表的描述符。"""
        return {
            "name": self.tool_name,
            "description": f"{self.name}：{self.description}",
            "parameters": self.input_schema,
            "returns": self.output_schema,
            "triggers": list(self.triggers),
            "version": self.version,
        }


def _need_dict(data: Dict[str, Any], key: str) -> Dict[str, Any]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise SkillManifestError(f"{key} 必须是对象")
    return value


def _check_io_schema(data: Dict[str, Any], key: str) -> None:
    schema = _need_dict(data, key)
    if schema.get("type") != "object":
        raise SkillManifestError(f"{key}.type 必须是 object")
    if not isinstance(schema.get("properties"), dict):
        raise SkillManifestError(f"{key}.properties 必须是对象")
    if "additionalProperties" in schema and schema["additionalProperties"] is not False:
        raise SkillManifestError(f"{key}.additionalProperties 必须为 false")
    required = schema.get("required", [])
    if not isinstance(required, list) or any(r not in schema["properties"] for r in required):
        raise SkillManifestError(f"{key}.required 必须是 properties 中的键列表")


def load_skill_file(path: Union[str, Path]) -> SkillManifest:
    """读取一个 .skill 文件并校验固定字段。"""
    p = Path(path)
    raw = p.read_bytes()
    try:
        data = yaml.safe_load(raw.decode("utf-8"))
    except Exception as exc:
        raise SkillManifestError(f"YAML 解析失败: {exc}") from exc
    if not isinstance(data, dict):
        raise SkillManifestError("清单顶层必须是对象")

    missing = [k for k in _REQUIRED if k not in data]
    if missing:
        raise SkillManifestError("缺少必填字段: " + ", ".join(missing))

    if data["schema_version"] != SCHEMA_VERSION:
        raise SkillManifestError(f"schema_version 必须为 {SCHEMA_VERSION}")
    sid = data["id"]
    if not isinstance(sid, str) or not _ID_RE.match(sid):
        raise SkillManifestError("id 必须是 2-64 位小写字母/数字/点/横线，且以字母数字开头")
    for key in ("name", "version", "description"):
        if not isinstance(data[key], str) or not data[key].strip():
            raise SkillManifestError(f"{key} 必须是非空字符串")
    triggers = data["triggers"]
    if not isinstance(triggers, list) or not triggers or not all(isinstance(t, str) and t for t in triggers):
        raise SkillManifestError("triggers 必须是非空字符串数组")

    permissions = _need_dict(data, "permissions")
    for key in ("network", "user_data", "side_effect"):
        if not isinstance(permissions.get(key), bool):
            raise SkillManifestError(f"permissions.{key} 必须是布尔值")

    _check_io_schema(data, "input_schema")
    _check_io_schema(data, "output_schema")

    invoke = _need_dict(data, "invoke")
    if invoke.get("kind") not in ("static", "http"):
        raise SkillManifestError("invoke.kind 必须是 static 或 http")
    if invoke["kind"] == "static" and not isinstance(invoke.get("values"), dict):
        raise SkillManifestError("invoke.values 必须是对象")
    if invoke["kind"] == "http":
        if not isinstance(invoke.get("url"), str) or not invoke["url"].startswith("https://"):
            raise SkillManifestError("invoke.url 必须是 https:// 开头的字符串")
        hosts = invoke.get("allowed_hosts")
        if not isinstance(hosts, list) or not hosts:
            raise SkillManifestError("http 工具必须声明 allowed_hosts")

    render = _need_dict(data, "render")
    for key in ("template", "fallback"):
        if not isinstance(render.get(key), str) or not render[key].strip():
            raise SkillManifestError(f"render.{key} 必须是非空字符串")
    if not isinstance(data["enabled"], bool):
        raise SkillManifestError("enabled 必须是布尔值")

    return SkillManifest(
        id=sid,
        name=data["name"],
        version=data["version"],
        description=data["description"],
        triggers=list(triggers),
        permissions=dict(permissions),
        input_schema=data["input_schema"],
        output_schema=data["output_schema"],
        invoke=dict(invoke),
        render={"template": render["template"], "fallback": render["fallback"]},
        enabled=data["enabled"],
        tags=list(data.get("tags") or []),
        source=dict(data.get("source") or {}),
        path=str(p.resolve()),
        sha256=hashlib.sha256(raw).hexdigest(),
    )
