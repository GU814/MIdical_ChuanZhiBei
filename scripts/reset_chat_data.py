"""
清空问诊历史数据(会话 / 消息 / ReAct 步骤)。

为什么需要它:
微信开发者工具里的「清除缓存」只清**小程序本地 Storage**(token / mb_session_id),
后端 SQLite(data/medical.db)里该用户的会话与消息完全不受影响;而问诊页的
`loadSession()` 在拿不到缓存时会主动调 `/api/sessions/latest` 复用最近一条会话,
于是"清了缓存、重启了服务,聊天记录照样还在"。要真正意义上的干净,必须清后端库。

用法(默认 dry-run,只报数不删):
    .venv\\Scripts\\python.exe scripts\\reset_chat_data.py --all
    .venv\\Scripts\\python.exe scripts\\reset_chat_data.py --user oz2V03ZbMxCtAbmzt5EnhAH3deMA
    .venv\\Scripts\\python.exe scripts\\reset_chat_data.py --user 9           # 也可以给 user_id

真正删除(加 --execute):
    .venv\\Scripts\\python.exe scripts\\reset_chat_data.py --all --execute

顺带清掉患者资料(昵称/性别/年龄也会一起重置):
    .venv\\Scripts\\python.exe scripts\\reset_chat_data.py --all --include-profile --execute

⚠️ 必须**先停掉后端**(start-api.bat 窗口 Ctrl+C / 关闭),否则 SQLite 上有活跃连接,
   删除会锁表或被运行中的服务重新写入。
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402

# 聊天相关的表,按"先子后父"的顺序删,避免残留孤儿行
CHAT_TABLES = [
    "session_messages",  # 逐条消息(历史气泡的来源)
    "session_steps",     # ReAct 推理步骤
    "consultation_sessions",  # 会话本体(还存着加密的 conversation_history / report)
]
PROFILE_TABLES = ["patients_info"]


def resolve_user_id(conn: sqlite3.Connection, user: str) -> int | None:
    """--user 既接受 user_id 也接受 openid"""
    if user.isdigit():
        row = conn.execute("SELECT user_id FROM users WHERE user_id = ?", (int(user),)).fetchone()
        return row[0] if row else None
    row = conn.execute("SELECT user_id FROM users WHERE openid = ?", (user,)).fetchone()
    return row[0] if row else None


def main() -> int:
    ap = argparse.ArgumentParser(description="清空问诊历史数据")
    ap.add_argument("--user", help="只清某个用户(openid 或 user_id),不传则需 --all")
    ap.add_argument("--all", action="store_true", help="清空所有用户")
    ap.add_argument("--include-profile", action="store_true", help="同时清空患者资料表")
    ap.add_argument("--execute", action="store_true", help="真正执行删除(默认只 dry-run)")
    args = ap.parse_args()

    if not args.all and not args.user:
        ap.error("必须指定 --all 或 --user")

    db_path = config.DB_PATH
    if not os.path.exists(db_path):
        print(f"找不到数据库:{db_path}")
        return 1

    conn = sqlite3.connect(db_path)
    try:
        uid: int | None = None
        if args.user:
            uid = resolve_user_id(conn, args.user)
            if uid is None:
                print(f"找不到用户:{args.user}")
                print("已存在的用户(可复制 openid):")
                for r in conn.execute(
                    "SELECT user_id, openid, nickname FROM users ORDER BY user_id"
                ):
                    print(f"  user_id={r[0]}  openid={r[1]}  nickname={r[2]}")
                return 1
            print(f"目标用户:user_id={uid}")
            where, params = " WHERE user_id = ?", (uid,)
        else:
            where, params = "", ()

        tables = CHAT_TABLES + (PROFILE_TABLES if args.include_profile else [])
        print(f"数据库:{db_path}")
        print(f"模式:{'执行删除' if args.execute else 'DRY-RUN(只查看,不删)'}")
        print("-" * 60)

        total = 0
        for t in tables:
            n = conn.execute(f"SELECT COUNT(*) FROM {t}{where}", params).fetchone()[0]
            total += n
            print(f"  {t:<22} {n:>6} 行")
        print("-" * 60)
        print(f"  合计                    {total:>6} 行")

        if not args.execute:
            print("\n这是 dry-run。确认无误后加 --execute 真正删除。")
            return 0
        if total == 0:
            print("\n没有可删除的数据。")
            return 0

        for t in tables:
            conn.execute(f"DELETE FROM {t}{where}", params)
        conn.commit()
        # 收缩文件,避免 db 体积只增不减
        conn.execute("VACUUM")
        conn.commit()

        print("\n已删除。剩余行数:")
        for t in tables:
            n = conn.execute(f"SELECT COUNT(*) FROM {t}{where}", params).fetchone()[0]
            print(f"  {t:<22} {n:>6} 行")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
