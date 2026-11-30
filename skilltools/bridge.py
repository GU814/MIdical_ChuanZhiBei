"""Skill 接入桥：把 .skill 能力接到问诊主链路与 ReAct Planner。

职责边界：
- 只做发现缓存、名称白名单、触发匹配与调用转发；
- 不碰 consult/knowledge/llm_client，也不执行下载的任意代码；
- 所有结果都是 executor.SkillResult 的固定信封，调用方不得改写字段。
"""

from __future__ import annotations

import logging
from typing import Dict, List, Optional, Set

import config

from . import matcher
from .executor import SkillResult, invoke
from .loader import SkillManifest
from .registry import Registry, discover

logger = logging.getLogger("skilltools")

_registry: Optional[Registry] = None
_registry_sig: tuple = ()


def _signature(reg: Registry) -> tuple:
    return tuple(
        sorted((m.path, m.sha256, m.enabled) for m in reg.skills.values())
    )


def get_registry(refresh: bool = False) -> Registry:
    """发现缓存：清单文件 sha256 或 enabled 变化时自动重建，避免每轮 I/O。"""
    global _registry, _registry_sig
    if refresh or _registry is None:
        reg = discover()
        _registry, _registry_sig = reg, _signature(reg)
        return reg
    current = discover()
    sig = _signature(current)
    if sig != _registry_sig:
        _registry, _registry_sig = current, sig
    return _registry


def reset_cache() -> None:
    global _registry, _registry_sig
    _registry, _registry_sig = None, ()


def skills_enabled() -> bool:
    return bool(getattr(config, "ENABLE_SKILL_TOOLS", False))


def available_names() -> Set[str]:
    """Planner 可选择的 skill 工具名（仅启用项）。"""
    if not skills_enabled() or not getattr(config, "SKILL_MODE_B", True):
        return set()
    return {m.tool_name for m in get_registry().enabled()}


def describe_skills() -> List[str]:
    """追加给 Planner 的工具说明（一行一个，复用 manifest.describe_line）。"""
    return [m.describe_line() for m in get_registry().enabled()] if skills_enabled() else []


def invoke_name(name: str, args: Optional[Dict[str, object]] = None) -> SkillResult:
    """按工具名调用：只接受注册且启用的 skill，其余一律 not_found/disabled。"""
    reg = get_registry()
    manifest = reg.get(name or "")
    if manifest is None:
        return SkillResult(ok=False, tool_id=str(name), display="工具不可用。", error="not_found")
    return invoke(manifest, args or {})


async def invoke_async(name: str, args: Optional[Dict[str, object]] = None) -> SkillResult:
    """异步封装留给不经过 ReAct 的调用方；ReAct 侧沿用 to_thread + wait_for。"""
    import asyncio

    return await asyncio.to_thread(invoke_name, name, args)


def try_direct(user_input: str) -> Optional[SkillResult]:
    """模式 A：触发词 + 必填入参都能确定性识别时直接调用，否则返回 None 交回原流程。"""
    if not (skills_enabled() and getattr(config, "SKILL_MODE_A", True)):
        return None
    found = matcher.match_with_args(user_input, get_registry())
    if found is None:
        return None
    manifest, args = found
    logger.info("[skilltools] 模式A命中 %s args=%s", manifest.tool_name, sorted(args))
    return invoke(manifest, args)


def has_skill_hint(user_input: str) -> bool:
    """
    文本里是否出现任一启用 skill 的触发词（不要求入参完整）。

    用于 ReAct 的零证据严格模式：有 skill 线索时不能因为知识库零命中就不让
    Planner 规划，否则"当地天气"这类问题永远走不到 ask_user / skill 调用。
    """
    if not (skills_enabled() and getattr(config, "SKILL_MODE_B", True)):
        return False
    return matcher.match_with_args(user_input, get_registry(), require_args=False) is not None
