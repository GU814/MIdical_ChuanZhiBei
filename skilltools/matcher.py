"""确定性触发匹配：用于模式 A，在意图分类之后识别明确的 skill 请求。"""

from __future__ import annotations

from typing import Dict, Optional, Tuple

import config

from .loader import SkillManifest
from .registry import Registry

# "当地/这里"这类指代没有明确地点，只有配置了演示默认地点时才解析为具体城市。
_LOCAL_HINTS = ("当地", "本地", "这里", "这儿", "附近", "当前位置")


def guess_args(text: str, manifest: SkillManifest) -> Dict[str, str]:
    """从用户话语里猜静态清单里声明过的地点；仅作参考实现的确定性抽取。"""
    args: Dict[str, str] = {}
    values = manifest.invoke.get("values") or {}
    for name in values:
        if name != "*" and name in (text or ""):
            args["location"] = str(name)
            break
    if not args.get("location") and config.SKILL_DEFAULT_LOCATION:
        if any(hint in (text or "") for hint in _LOCAL_HINTS):
            args["location"] = config.SKILL_DEFAULT_LOCATION
    return args


def match_with_args(
    text: str, registry: Registry, require_args: bool = True
) -> Optional[Tuple[SkillManifest, Dict[str, str]]]:
    """
    返回 (触发词最长命中的启用 skill, 猜出的入参)；未命中返回 None。

    require_args=True 时要求清单声明的 required 字段都能确定性抽出，避免
    "室内温度高会不会中暑"这类医疗问题被天气 skill 抢走（触发器含"温度"）。
    """
    body = text or ""
    best: Optional[Tuple[SkillManifest, Dict[str, str]]] = None
    best_len = 0
    for manifest in registry.enabled():
        args = guess_args(body, manifest)
        if require_args:
            missing = [k for k in manifest.input_schema.get("required", []) if k not in args]
            if missing:
                continue
        for trigger in manifest.triggers:
            if trigger and trigger in body and len(trigger) > best_len:
                best, best_len = (manifest, args), len(trigger)
    return best


def match(text: str, registry: Registry) -> Optional[SkillManifest]:
    """只取 skill 本体，保留原调用签名。"""
    found = match_with_args(text, registry)
    return found[0] if found else None
