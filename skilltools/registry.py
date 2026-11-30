"""Skill 发现与注册：本地目录 + 外部拉取缓存。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import config

from .loader import SkillManifest, load_skill_file

_DEFAULT_MANIFEST_DIR = "skills/manifests"
_DEFAULT_CACHE_DIR = "data/skill_cache"


@dataclass
class Registry:
    """一次发现的结果。skills 按 id 索引；errors 收集坏清单，不让单个错误拖垮全局。"""

    skills: Dict[str, SkillManifest] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)

    def enabled(self) -> List[SkillManifest]:
        return [m for m in self.skills.values() if m.enabled]

    def get(self, name_or_id: str) -> Optional[SkillManifest]:
        key = name_or_id[len("skill."):] if name_or_id.startswith("skill.") else name_or_id
        return self.skills.get(key)

    def descriptors(self) -> List[Dict[str, Any]]:
        return [m.to_descriptor() for m in self.enabled()]

    def describe_lines(self) -> List[str]:
        return [m.describe_line() for m in self.enabled()]


def discover(manifest_dir: Optional[str] = None, cache_dir: Optional[str] = None) -> Registry:
    """扫描本地清单与外部缓存，生成本次运行时 Registry。"""
    reg = Registry()
    root_dir = getattr(config, "_app_dir", None)
    local_root = Path(manifest_dir or getattr(config, "SKILL_MANIFEST_DIR", _DEFAULT_MANIFEST_DIR))
    cache_root = Path(cache_dir or getattr(config, "SKILL_CACHE_DIR", _DEFAULT_CACHE_DIR)) / "manifests"
    if not local_root.is_absolute() and root_dir:
        local_root = Path(root_dir) / local_root
    if not cache_root.is_absolute() and root_dir:
        cache_root = Path(root_dir) / cache_root

    for root, trust in ((local_root, "local"), (cache_root, "external")):
        if not root.exists():
            continue
        for path in sorted(root.glob("*.skill")):
            try:
                manifest = load_skill_file(path)
            except Exception as exc:
                reg.errors.append(f"{path.name}: {exc}")
                continue
            existing = reg.skills.get(manifest.id)
            if existing is None:
                reg.skills[manifest.id] = manifest
                continue
            # 本地清单优先；外部同 id 不自动覆盖，留待人工确认版本。
            if trust == "local" and existing.source.get("kind") != "local":
                reg.skills[manifest.id] = manifest
            else:
                reg.errors.append(
                    f"{path.name}: 重复 id={manifest.id}，已保留 {existing.path}"
                )
    return reg
