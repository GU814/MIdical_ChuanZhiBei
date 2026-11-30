"""声明式 Skill 工具参考实现。

工具特指由 .skill 文件声明、有固定入参与出参格式的能力（如天气查询），
不包含 react/tools.py 里的内置控制动作（kb_search / finish / ask_user）。

本包默认不接入现有问诊主链路；由 config.ENABLE_SKILL_TOOLS 控制后续接线。
"""

from .loader import SkillManifest, SkillManifestError, load_skill_file
from .registry import Registry, discover
from .executor import SkillResult, invoke

__all__ = [
    "SkillManifest",
    "SkillManifestError",
    "load_skill_file",
    "Registry",
    "discover",
    "SkillResult",
    "invoke",
]
