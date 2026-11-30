"""外部来源拉取：local / http / git。

拉取结果只写入缓存目录，不直接启用；必须经审核把 enabled 改为 true 才会暴露给 Planner。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List

import httpx

import config


def _abs(path: str) -> Path:
    p = Path(path)
    if p.is_absolute():
        return p
    root = Path(getattr(config, "_app_dir", "."))
    return root / p


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_skill(target_dir: Path, filename: str, data: bytes, expected_sha: str = "") -> str:
    if expected_sha and _sha256(data) != expected_sha.lower():
        return f"{filename}: sha256 校验失败"
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / filename).write_bytes(data)
    return ""


def _pull_local(source: Dict[str, Any], target_dir: Path) -> List[str]:
    src = _abs(str(source.get("path") or ""))
    if not src.exists() or not src.is_dir():
        return [f"local source 不存在: {src}"]
    errors = []
    for path in sorted(src.glob("*.skill")):
        err = _write_skill(target_dir, path.name, path.read_bytes())
        if err:
            errors.append(err)
    return errors


def _pull_http(source: Dict[str, Any], target_dir: Path) -> List[str]:
    url = str(source.get("url") or "")
    if not url.startswith("https://"):
        return ["http source.url 必须是 https:// 开头"]
    timeout_s = float(getattr(config, "SKILL_HTTP_TIMEOUT_MS", 5000)) / 1000.0
    errors: List[str] = []
    try:
        with httpx.Client(timeout=timeout_s, follow_redirects=False) as client:
            index_resp = client.get(url)
            index_resp.raise_for_status()
            entries = index_resp.json()
            if isinstance(entries, dict):
                entries = entries.get("skills") or entries.get("items") or []
            if not isinstance(entries, list):
                return ["http 索引必须是数组或含 skills/items 数组"]
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                skill_url = str(entry.get("url") or "")
                sid = str(entry.get("id") or "skill")
                if not skill_url.startswith("https://"):
                    errors.append(f"{sid}: url 非法")
                    continue
                resp = client.get(skill_url)
                resp.raise_for_status()
                err = _write_skill(target_dir, f"{sid}.skill", resp.content, str(entry.get("sha256") or ""))
                if err:
                    errors.append(err)
    except Exception as exc:
        errors.append(f"http 拉取失败: {exc}")
    return errors


def _pull_git(source: Dict[str, Any], target_dir: Path) -> List[str]:
    repo = str(source.get("repo") or "")
    if not repo:
        return ["git source.repo 为空"]
    sub_path = str(source.get("path") or "")
    tmp = Path(tempfile.mkdtemp(prefix="skilltools-git-"))
    errors: List[str] = []
    try:
        proc = subprocess.run(
            ["git", "clone", "--depth", "1", repo, str(tmp / "repo")],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            return [f"git clone 失败: {proc.stderr.strip()[:200]}"]
        src = tmp / "repo" / sub_path if sub_path else tmp / "repo"
        if not src.exists():
            return [f"git 仓库内路径不存在: {sub_path}"]
        for path in sorted(src.glob("*.skill")):
            err = _write_skill(target_dir, path.name, path.read_bytes())
            if err:
                errors.append(err)
    except Exception as exc:
        errors.append(f"git 拉取失败: {exc}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return errors


def pull(source: Dict[str, Any], cache_dir: str) -> List[str]:
    """拉取单个来源，返回错误列表（空列表代表成功）。"""
    kind = str(source.get("kind") or "")
    target = _abs(cache_dir) / "manifests"
    if kind == "local":
        return _pull_local(source, target)
    if kind == "http":
        return _pull_http(source, target)
    if kind == "git":
        return _pull_git(source, target)
    return [f"未知 source.kind={kind}"]


def pull_all(sources: List[Dict[str, Any]], cache_dir: str) -> Dict[str, List[str]]:
    """批量拉取，结果按来源 name 索引。"""
    report: Dict[str, List[str]] = {}
    for source in sources:
        name = str(source.get("name") or source.get("kind") or "source")
        report[name] = pull(source, cache_dir)
    return report


def load_sources(path: str = "") -> List[Dict[str, Any]]:
    """优先读 env SKILL_SOURCES_JSON，其次读 skills/sources.json。"""
    raw = str(getattr(config, "SKILL_SOURCES_JSON", "") or "").strip()
    if raw:
        try:
            data = json.loads(raw)
            return list(data.get("sources", data)) if isinstance(data, (dict, list)) else []
        except json.JSONDecodeError as exc:
            raise ValueError(f"SKILL_SOURCES_JSON 解析失败: {exc}") from exc
    p = _abs(path or "skills/sources.json")
    if not p.exists():
        return []
    data = json.loads(p.read_text(encoding="utf-8"))
    return list(data.get("sources", [])) if isinstance(data, dict) else list(data)
