#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
环境体检脚本：逐项检查"评委双击就能跑"的全部前置条件，绿勾红叉一目了然。

检查项：
  1. Python 版本
  2. 虚拟环境 .venv
  3. 核心依赖（fastapi / uvicorn / chromadb / openai / pydantic）
  4. .env 与密钥（MASTER_KEY / SECRET_KEY）
  5. SQLite 数据库 data/medical.db
  6. 知识库数据（data/knowledge + data/chroma_db）
  7. Ollama 服务与所需模型
  8. 小程序构建产物 miniapp/dist/project.config.json

用法：
  python check_env.py            # 只体检，不改动任何东西
  python check_env.py --fix      # 体检 + 自动修复可修复项
                                 #   （生成 .env / 启动 Ollama / 拉取缺失模型 / 初始化数据库）
"""

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# 复用 install_env 的函数（本脚本自身只依赖标准库，可在未装依赖时运行）
from install_env import (  # noqa: E402
    DB_FILE, ENV_FILE, OLLAMA_BASE, ROOT, VENV_DIR,
    ensure_env_file, ensure_models, init_db, ollama_running,
    read_env, start_ollama, venv_python, venv_ready,
    PY_MIN, IS_WIN,
)

RESULTS = []  # (名称, 是否通过, 说明)


def record(name: str, passed: bool, note: str = "") -> None:
    RESULTS.append((name, passed, note))
    mark = "[OK]  " if passed else "[FAIL]"
    print(f"  {mark} {name}" + (f" —— {note}" if note else ""))


def check_python():
    v = sys.version_info
    passed = (v.major, v.minor) >= PY_MIN
    record("Python 版本", passed,
           f"{v.major}.{v.minor}.{v.micro}（需 {PY_MIN[0]}.{PY_MIN[1]}+）")


def check_venv():
    record("虚拟环境 .venv", venv_ready(),
           "存在" if venv_ready() else "缺失 —— 请先运行 install_env.bat")


def check_deps():
    if not venv_ready():
        record("核心依赖", False, ".venv 不存在，无法检查")
        return
    rc = subprocess.call(
        [str(venv_python()), "-c",
         "import fastapi, uvicorn, chromadb, openai, pydantic"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    record("核心依赖(fastapi/uvicorn/chromadb/openai/pydantic)", rc == 0,
           "可正常导入" if rc == 0 else "导入失败 —— 请重跑 install_env.bat")


def check_env_file():
    if not ENV_FILE.exists():
        record(".env 配置", False, "不存在（--fix 可自动生成，含随机密钥）")
        return
    env = read_env()
    mk = env.get("MASTER_KEY", "")
    sk = env.get("SECRET_KEY", "")
    passed = bool(mk) and bool(sk) and not mk.startswith("dev-insecure")
    record(".env 与密钥(MASTER_KEY/SECRET_KEY)", passed,
           "已配置" if passed else "密钥为空或使用了 dev 弱密钥 —— --fix 可重新生成 .env")


def check_db():
    record("SQLite 数据库 data/medical.db", DB_FILE.exists(),
           "存在" if DB_FILE.exists() else "缺失 —— --fix 可自动执行 init_db.py")


def check_knowledge():
    kb = (ROOT / "data" / "knowledge").exists()
    chroma = (ROOT / "data" / "chroma_db").exists()
    record("知识库文档 data/knowledge", kb)
    record("向量索引 data/chroma_db", chroma,
           "" if chroma else "缺失 —— 需运行 init_knowledge*.py / rebuild_index.py 重建")


def check_ollama_and_models():
    running = ollama_running()
    if not running:
        record("Ollama 服务", False, f"未运行（{OLLAMA_BASE}）—— --fix 可尝试自动启动")
        return
    record("Ollama 服务", True, "运行中")
    # 模型清单检查交由 ensure_models（do_pull=False 只报缺，不拉取）
    env = read_env()
    import io, json, urllib.request
    try:
        with urllib.request.urlopen(OLLAMA_BASE + "/api/tags", timeout=5) as r:
            have = [m.get("name", "") for m in json.load(r).get("models", [])]
    except Exception as e:
        record("Ollama 模型", False, f"查询失败：{e}")
        return
    from install_env import required_models, _has_model
    needed = required_models(env)
    missing = [m for m in needed if not _has_model(have, m)]
    record("Ollama 所需模型", not missing,
           "全部就绪：" + ", ".join(needed) if not missing
           else f"缺少 {missing} —— --fix 可自动 pull（离线导入见 models/模型文件说明.md）")


def check_miniapp_dist():
    p = ROOT / "miniapp" / "dist" / "project.config.json"
    record("小程序构建产物 miniapp/dist", p.exists(),
           "可直接导入微信开发者工具" if p.exists()
           else "缺失 —— 需在 miniapp/ 下执行 npm install && npm run build:weapp")


def fix():
    print("\n" + "=" * 10, "--fix 自动修复", "=" * 10)
    if not ENV_FILE.exists():
        if ensure_env_file():
            print("  [OK]   已生成 .env（含随机 MASTER_KEY / SECRET_KEY）")
    if not ollama_running():
        print("  ...尝试启动 Ollama...")
        if start_ollama():
            print("  [OK]   Ollama 已启动")
        else:
            print("  [错误] Ollama 启动失败，请手动安装/启动后重试")
    if not DB_FILE.exists() and venv_ready():
        init_db()
    env = read_env()
    if ollama_running():
        ensure_models(env, do_pull=True)


def main():
    print("=" * 46)
    print("  医学问诊智能体 - 环境体检")
    print("=" * 46)
    check_python()
    check_venv()
    check_deps()
    check_env_file()
    check_db()
    check_knowledge()
    check_ollama_and_models()
    check_miniapp_dist()

    n_fail = sum(1 for _, p, _ in RESULTS if not p)
    print("\n" + "=" * 46)
    if n_fail == 0:
        print("  体检通过！双击 start-all.bat 即可启动系统。")
        print("  小程序：用微信开发者工具导入 miniapp/dist/ 目录。")
        code = 0
    else:
        print(f"  体检发现 {n_fail} 项未通过。")
        print("  可执行  python check_env.py --fix  尝试自动修复，")
        print("  或按各项提示处理后重跑；更多帮助见 TROUBLESHOOTING.md。")
        code = 1
    print("=" * 46)
    sys.exit(code)


if __name__ == "__main__":
    if "--fix" in sys.argv:
        fix()
        print()
    main()
