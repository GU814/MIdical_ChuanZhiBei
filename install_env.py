#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一键环境安装脚本（比赛评审 / 新机器部署用）

流程：
  1. 检查 Python 版本
  2. 创建虚拟环境 .venv
  3. 安装 requirements.txt 依赖（失败自动切清华镜像）
  4. 生成 .env（自动填入 MASTER_KEY / SECRET_KEY，杜绝 dev 模式密钥漂移）
  5. 检查 Ollama 服务与所需模型，缺失自动 pull
  6. 初始化 SQLite 数据库（data/medical.db 不存在时执行 init_db.py）

用法：
  双击 install_env.bat
  或命令行：python install_env.py [--skip-pull]

说明：
  本脚本只使用标准库，可在任何 Python 3.9+ 环境直接运行；
  check_env.py 会复用本文件的函数，请保留在同目录。
"""

import base64
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV_DIR = ROOT / ".venv"
ENV_FILE = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"
DB_FILE = ROOT / "data" / "medical.db"
OLLAMA_BASE = "http://127.0.0.1:11434"
PY_MIN = (3, 9)
IS_WIN = os.name == "nt"

# 常见 Ollama 安装位置（Windows 默认装在用户目录）
OLLAMA_EXTRA_PATHS = [
    Path.home() / "AppData" / "Local" / "Programs" / "Ollama" / "ollama.exe",
    Path("C:/Program Files/Ollama/ollama.exe"),
]


def venv_python() -> Path:
    """返回 .venv 里的 python 解释器路径"""
    return VENV_DIR / ("Scripts/python.exe" if IS_WIN else "bin/python")


def venv_ready() -> bool:
    return venv_python().exists()


def banner(msg: str) -> None:
    print("\n" + "=" * 10, msg, "=" * 10)


def ok(msg: str) -> None:
    print(f"  [OK]   {msg}")


def warn(msg: str) -> None:
    print(f"  [警告] {msg}")


def fail(msg: str) -> None:
    print(f"  [错误] {msg}")


# ---------------------------------------------------------------- 步骤 1
def check_python() -> None:
    banner("步骤 1/6 检查 Python")
    v = sys.version_info
    if (v.major, v.minor) < PY_MIN:
        fail(f"需要 Python {PY_MIN[0]}.{PY_MIN[1]}+，当前为 {v.major}.{v.minor}.{v.micro}")
        print("         请到 https://www.python.org/downloads/ 安装后重试。")
        sys.exit(1)
    ok(f"Python {v.major}.{v.minor}.{v.micro}")


# ---------------------------------------------------------------- 步骤 2
def create_venv() -> None:
    banner("步骤 2/6 创建虚拟环境 .venv")
    if venv_ready():
        ok("已存在，跳过")
        return
    print("  正在创建（约 30 秒）...")
    subprocess.check_call([sys.executable, "-m", "venv", str(VENV_DIR)])
    ok(f"创建完成：{VENV_DIR}")


# ---------------------------------------------------------------- 步骤 3
def install_deps() -> None:
    banner("步骤 3/6 安装 Python 依赖（首次约 5~15 分钟，请耐心等待）")
    py = str(venv_python())
    rc = subprocess.call(
        [py, "-m", "pip", "install", "-r", "requirements.txt"], cwd=str(ROOT)
    )
    if rc != 0:
        warn("默认源安装失败，改用清华镜像重试...")
        subprocess.check_call(
            [py, "-m", "pip", "install", "-r", "requirements.txt",
             "-i", "https://pypi.tuna.tsinghua.edu.cn/simple"],
            cwd=str(ROOT),
        )
    ok("依赖安装完成")


# ---------------------------------------------------------------- 步骤 4
def ensure_env_file() -> bool:
    """生成 .env（已存在则不动）。返回是否新生成。"""
    if ENV_FILE.exists():
        return False
    master = base64.b64encode(os.urandom(32)).decode()   # 字段加密主密钥（32 字节 base64）
    secret = secrets.token_urlsafe(32)                    # JWT 签名密钥
    if ENV_EXAMPLE.exists():
        lines = []
        for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
            if line.startswith("MASTER_KEY="):
                line = f"MASTER_KEY={master}"
            elif line.startswith("SECRET_KEY="):
                line = f"SECRET_KEY={secret}"
            lines.append(line)
        ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    else:
        ENV_FILE.write_text(
            f"MASTER_KEY={master}\nSECRET_KEY={secret}\n", encoding="utf-8"
        )
    return True


def ensure_env_step() -> None:
    banner("步骤 4/6 生成 .env 配置")
    if ensure_env_file():
        ok("已生成 .env（MASTER_KEY / SECRET_KEY 已自动随机填入并持久化，重启不再变化）")
    else:
        ok("已存在 .env，保留现有配置")


def read_env() -> dict:
    """读取 .env 中的 KEY=VALUE（不含 # 注释行），供模型清单解析使用"""
    env = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip()
    return env


# ---------------------------------------------------------------- 步骤 5
def required_models(env: dict) -> list:
    """根据 .env / config.py 默认值计算必须存在的 Ollama 模型清单"""
    model = env.get("MODEL_NAME") or "deepseek-r1:8b"          # config.py 默认值
    consult = env.get("CONSULT_MODEL_NAME") or model           # 留空回退 MODEL_NAME
    report = env.get("REPORT_MODEL_NAME") or model
    embed = env.get("EMBEDDING_MODEL") or "nomic-embed-text"
    # dict.fromkeys 去重且保序
    return list(dict.fromkeys(m for m in (consult, report, embed) if m))


def ollama_running(timeout: float = 3.0) -> bool:
    try:
        urllib.request.urlopen(OLLAMA_BASE + "/api/tags", timeout=timeout)
        return True
    except Exception:
        return False


def find_ollama_exe():
    exe = shutil.which("ollama")
    if exe:
        return exe
    for p in OLLAMA_EXTRA_PATHS:
        if p.exists():
            return str(p)
    return None


def start_ollama(wait_seconds: int = 60) -> bool:
    """尝试拉起 ollama serve 并等待就绪"""
    exe = find_ollama_exe()
    if not exe:
        return False
    print(f"  正在启动 Ollama（{exe}）...")
    flags = subprocess.CREATE_NO_WINDOW if IS_WIN else 0
    try:
        subprocess.Popen(
            [exe, "serve"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except Exception as e:
        warn(f"启动失败：{e}")
        return False
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if ollama_running(timeout=2):
            return True
        time.sleep(2)
    return False


def installed_models() -> list:
    with urllib.request.urlopen(OLLAMA_BASE + "/api/tags", timeout=5) as r:
        data = json.load(r)
    return [m.get("name", "") for m in data.get("models", [])]


def _has_model(have: list, name: str) -> bool:
    """模型名匹配：支持 :latest 省略写法"""
    if name in have:
        return True
    base = name.split(":")[0]
    return any(h == f"{base}:latest" or h.split(":")[0] == base for h in have)


def ensure_models(env: dict, do_pull: bool = True) -> bool:
    """检查 Ollama 与模型；缺失时按需 pull。返回所有模型是否就绪。"""
    banner("步骤 5/6 检查 Ollama 与模型")
    if not ollama_running():
        warn("Ollama 服务未运行，尝试自动启动...")
        if not start_ollama():
            fail("无法启动 Ollama。请先安装 Ollama（https://ollama.com/download）")
            print("         安装后重新运行本脚本即可继续。")
            return False
    ok("Ollama 服务正常（127.0.0.1:11434）")

    have = installed_models()
    needed = required_models(env)
    print(f"  所需模型清单：{needed}")
    missing = [m for m in needed if not _has_model(have, m)]

    if not missing:
        ok("所有模型均已就绪")
        return True

    all_ok = True
    for m in missing:
        if not do_pull:
            warn(f"缺少模型 {m}（--skip-pull 跳过拉取）")
            all_ok = False
            continue
        print(f"\n  正在拉取模型 {m}（体积较大，视网速需数分钟到数十分钟）...")
        rc = subprocess.call(["ollama", "pull", m])
        if rc == 0:
            ok(f"{m} 拉取完成")
        else:
            fail(f"{m} 拉取失败，请检查网络后重跑本脚本（离线导入见 models/模型文件说明.md）")
            all_ok = False
    return all_ok


# ---------------------------------------------------------------- 步骤 6
def init_db() -> None:
    banner("步骤 6/6 初始化数据库")
    if DB_FILE.exists():
        ok("data/medical.db 已存在，跳过")
        return
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    subprocess.check_call([str(venv_python()), "init_db.py"], cwd=str(ROOT))
    ok("已初始化 data/medical.db")


# ---------------------------------------------------------------- 主流程
def main() -> None:
    skip_pull = "--skip-pull" in sys.argv
    print("=" * 46)
    print("  医学问诊智能体 - 一键环境安装")
    print("=" * 46)

    check_python()
    create_venv()
    install_deps()
    ensure_env_step()
    env = read_env()
    models_ok = ensure_models(env, do_pull=not skip_pull)
    init_db()

    banner("安装完成")
    print("""
后续步骤：
  1. 双击 start-all.bat 一键启动（自动体检 → 启动服务 → 打开接口文档）
  2. 用微信开发者工具导入 miniapp/dist/ 目录即可预览小程序
  3. 遇到问题先双击 一键体检.bat 自查，或查阅 TROUBLESHOOTING.md
""")
    sys.exit(0 if models_ok else 2)


if __name__ == "__main__":
    main()
