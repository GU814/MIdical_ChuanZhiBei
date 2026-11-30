"""Skill 工具命令行：validate / list / pull / call。

运行示例（项目根目录）：
  .venv/Scripts/python.exe -m skilltools.cli validate
  .venv/Scripts/python.exe -m skilltools.cli list
  .venv/Scripts/python.exe -m skilltools.cli call weather.local --args "{\"location\":\"北京\"}"
"""

from __future__ import annotations

import argparse
import json

import config

from .executor import invoke
from .registry import discover
from .sources import load_sources, pull_all


def _reg():
    return discover(
        manifest_dir=getattr(config, "SKILL_MANIFEST_DIR", None),
        cache_dir=getattr(config, "SKILL_CACHE_DIR", None),
    )


def cmd_validate(_args: argparse.Namespace) -> int:
    reg = _reg()
    if reg.errors:
        for err in reg.errors:
            print("ERROR", err)
        return 1
    print(f"OK: {len(reg.skills)} 个 skill 清单格式合法，其中启用 {len(reg.enabled())} 个。")
    return 0


def cmd_list(_args: argparse.Namespace) -> int:
    reg = _reg()
    for manifest in reg.skills.values():
        state = "enabled" if manifest.enabled else "disabled"
        print(f"{manifest.tool_name:32} {state:8} v{manifest.version:8} {manifest.name}")
    for err in reg.errors:
        print("ERROR", err)
    return 0


def cmd_pull(args: argparse.Namespace) -> int:
    sources = load_sources(args.sources)
    if not sources:
        print("没有配置外部来源：设置 SKILL_SOURCES_JSON 或创建 skills/sources.json")
        return 0
    report = pull_all(sources, getattr(config, "SKILL_CACHE_DIR", "data/skill_cache"))
    for name, errors in report.items():
        if errors:
            for err in errors:
                print(f"ERROR [{name}] {err}")
        else:
            print(f"OK [{name}] 拉取完成")
    return 0 if all(not e for e in report.values()) else 1


def cmd_call(args: argparse.Namespace) -> int:
    reg = _reg()
    manifest = reg.get(args.tool)
    if manifest is None:
        print(json.dumps({"ok": False, "error": "not_found", "tool_id": args.tool}, ensure_ascii=False))
        return 1
    try:
        parsed = json.loads(args.args or "{}")
    except json.JSONDecodeError as exc:
        print(json.dumps({"ok": False, "error": "invalid_args", "detail": str(exc)}, ensure_ascii=False))
        return 1
    result = invoke(manifest, parsed)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="声明式 skill 工具管理")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("validate", help="校验所有 .skill 清单").set_defaults(func=cmd_validate)
    sub.add_parser("list", help="列出发现的 skill").set_defaults(func=cmd_list)

    pull_parser = sub.add_parser("pull", help="从外部来源拉取 skill 到缓存")
    pull_parser.add_argument("--sources", default="", help="来源配置 JSON 路径，默认 skills/sources.json")
    pull_parser.set_defaults(func=cmd_pull)

    call_parser = sub.add_parser("call", help="按固定格式调用一个 skill")
    call_parser.add_argument("tool", help="skill id，如 weather.local（也接受 skill.weather.local）")
    call_parser.add_argument("--args", default="{}", help="JSON 格式入参")
    call_parser.set_defaults(func=cmd_call)

    args = parser.parse_args()
    raise SystemExit(args.func(args))


if __name__ == "__main__":
    main()
