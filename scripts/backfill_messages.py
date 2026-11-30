"""把历史会话的整段 conversation_history 回填到 session_messages。

背景
----
v12 之前,一个会话的全部对话以 JSON 存在 consultation_sessions.conversation_history
一列里(整体加密)。v12 新增 session_messages 后,新消息会逐条落库,但**已有会话**
仍然只有那一段 JSON。本脚本把它们拆成逐条记录,使：
- 历史窗口可以按轮读取(不再整段解密再切);
- 单条损坏不影响其余历史;
- 滚动摘要能覆盖到老会话。

用法
----
    .venv\\Scripts\\python.exe scripts\\backfill_messages.py --dry-run   # 只统计,不写库
    .venv\\Scripts\\python.exe scripts\\backfill_messages.py             # 实际回填
    .venv\\Scripts\\python.exe scripts\\backfill_messages.py --session 24af7cb6

安全性
------
- 幂等：session_messages 上有 UNIQUE(session_id, turn_index, role, kind),
  重复执行由 INSERT OR IGNORE 兜住,不会覆盖已存在的新消息。
- 只读原字段：不修改 conversation_history,回滚时把 READ_FROM_MESSAGES 置 false 即可。
- 单条解密失败只跳过该条并计数,不会中断整批。
"""

import argparse
import json
import logging
import os
import sys

# 允许以 `python scripts/backfill_messages.py` 直接运行
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from app.core import crypto  # noqa: E402
from app.db import repositories  # noqa: E402
from app.db.connection import get_conn  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("backfill_messages")

REPORT_PREFIX = "## "


def _iter_sessions(session_id=None):
    with get_conn() as conn:
        if session_id:
            rows = conn.execute(
                "SELECT * FROM consultation_sessions WHERE session_id=?", (session_id,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM consultation_sessions ORDER BY updated_at ASC"
            ).fetchall()
        return [dict(r) for r in rows]


def _split_turns(messages):
    """把消息数组转成 (turn_index, role, kind, content)。

    规则与运行时一致:user 消息推进轮次,assistant 复用同一轮次。
    报告气泡(以 "## " 开头)标为 kind=report,不进入上下文窗口。
    """
    turn = -1
    out = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        if role == "user":
            turn += 1
        idx = max(turn, 0)
        kind = "report" if (role == "assistant" and content.startswith(REPORT_PREFIX)) else "chat"
        out.append((idx, role, kind, content))
    return out


def backfill(session_id=None, dry_run=False):
    sessions = _iter_sessions(session_id)
    stats = {"sessions": 0, "messages": 0, "skipped": 0, "failed": 0}

    for row in sessions:
        sid = row.get("session_id")
        uid = row.get("user_id")
        raw = row.get("conversation_history")
        if not raw:
            continue
        stats["sessions"] += 1

        try:
            plain = crypto.decrypt_field(uid, raw)
        except Exception as e:  # noqa: BLE001
            logger.warning("解密失败 session=%s: %s", sid, e)
            stats["failed"] += 1
            continue
        if not plain:
            # 空历史(新建会话的占位行)会以空串返回,属正常
            stats["skipped"] += 1
            continue

        try:
            messages = json.loads(plain)
        except (json.JSONDecodeError, TypeError) as e:
            logger.warning("JSON 解析失败 session=%s: %s", sid, e)
            stats["failed"] += 1
            continue
        if not isinstance(messages, list):
            stats["skipped"] += 1
            continue

        items = _split_turns(messages)
        for idx, role, kind, content in items:
            if dry_run:
                stats["messages"] += 1
                continue
            enc = crypto.encrypt_field(uid, content)
            repositories.save_message(sid, uid, idx, role, enc, kind=kind)
            stats["messages"] += 1

        if items:
            logger.info(
                "session=%s user=%s 回填 %s 条(轮次 0..%s)%s",
                sid, uid, len(items), items[-1][0], "(dry-run)" if dry_run else "",
            )

    return stats


def main():
    parser = argparse.ArgumentParser(description="回填 conversation_history 到 session_messages")
    parser.add_argument("--dry-run", action="store_true", help="只统计,不写库")
    parser.add_argument("--session", help="只处理指定 session_id")
    args = parser.parse_args()

    if not getattr(config, "READ_FROM_MESSAGES", True):
        logger.warning("READ_FROM_MESSAGES=false,回填后不会生效(读取仍走旧字段)")

    stats = backfill(session_id=args.session, dry_run=args.dry_run)
    logger.info(
        "完成%s:会话 %s 个,消息 %s 条,空历史跳过 %s,失败 %s",
        "(dry-run)" if args.dry_run else "", stats["sessions"], stats["messages"],
        stats["skipped"], stats["failed"],
    )


if __name__ == "__main__":
    main()
