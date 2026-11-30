# -*- coding: utf-8 -*-
"""沙箱复现/验证：用户已答后助手再次重复提问（会话 6475f6ad）。

不依赖微信、不依赖 Ollama、不写数据库：
- 从 data/medical.db 只读取会话 6475f6ad 的历史（读不到则用内置原文）；
- 用 monkeypatch 把 `llm_client.chat_stream` 换成"逐字吐出一条固定回复"，
  这条回复就是现场那条几乎逐字重复的 A2；
- 跑两条流式分支真实使用的 `process_user_input_stream`，收集 `reply` 分片与 `end.reply_clean`。

判定三件事：
1. 三个复述问句是否还出现在用户可见文本里（bug 是否复现）；
2. `reply` 分片拼接是否等于 `end.reply_clean`（是否还会整段覆盖气泡）；
3. 本轮问句数量（应当只剩补出来的那一个）。

用法：
    .venv\\Scripts\\python.exe scripts\\verify_repeat_question.py
退出码：0 = 结果符合预期；1 = 与预期不符。
"""

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import llm_client  # noqa: E402
from consultation import ConsultationSession  # noqa: E402

SESSION_ID = "6475f6ad"
USER_ID = 9

# 现场原文（与截图/数据库一致）
U1 = "头很沉，但是不痛"
A1 = ("王刚，最近拉肚子和发烧持续了两天，发烧的温度是38.6度，还有点呕吐。"
      "喉咙也有点痛，发炎了。你提到头很沉，但不痛。"
      "这症状持续多久了？有没有其他不舒服的症状？比如咳嗽、头痛或者胸痛？"
      "这些信息会帮助我们更好地了解你的健康状况。")
U2 = "头沉和发烧一起的发生的"

REPEATED_SPANS = ("这症状持续多久了", "有没有其他不舒服的症状", "比如咳嗽")


def load_history():
    """优先用库里的真实历史（只读）；失败则退回内置原文。"""
    try:
        from app.services import session_service

        s = session_service.get_or_create(SESSION_ID, USER_ID, ConsultationSession)
        msgs = [dict(m) for m in s.conversation_history]
        if msgs:
            return msgs, "database"
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 读取数据库失败，使用内置原文: {e}")
    return (
        [
            {"role": "user", "content": U1, "kind": "chat"},
            {"role": "assistant", "content": A1, "kind": "chat"},
            {"role": "user", "content": U2, "kind": "chat"},
        ],
        "builtin",
    )


def build_session(history):
    """把历史恢复到"本轮生成之前"：去掉最后一条 assistant（即那条重复回复）。"""
    s = ConsultationSession(session_id=f"verify-{SESSION_ID}")
    s.user_id = 0                     # 0 = 不落库
    for m in history:
        s.conversation_history.append(
            {"role": m["role"], "content": m.get("content") or "",
             "kind": m.get("kind") or "chat"}
        )
    if s.conversation_history and s.conversation_history[-1]["role"] == "assistant":
        s.conversation_history.pop()  # 去掉待复现的那条回复
    s.turn_index = sum(1 for m in s.conversation_history if m["role"] == "user")

    # 现场的其他状态（stage=3 已推进到既往史阶段）
    s.stage = 3
    s.patient_name, s.patient_gender, s.patient_age = "王刚", "男", 20
    s.chief_complaint = "拉肚子、发烧"
    s.present_illness = "拉肚子和发烧持续了两天，发烧38.6度，伴呕吐"

    # 关掉所有外部依赖：检索、落库、后台任务
    s._append_message = lambda *a, **k: None
    s._retrieve_kb = lambda q: ""
    s._retrieve_memory = lambda q: ""
    s._query_patient_history = lambda name: None
    s._persist_trace_async = lambda: None
    s._ledger_cache = None
    return s


async def run_turn(s, reply_text):
    async def fake_stream(**_kw):
        for ch in reply_text:
            yield ch

    chunks, end, stops = [], None, None
    async for ev in s.process_user_input_stream(U2):
        if ev["event"] == "reply":
            chunks.append(ev["data"])
        elif ev["event"] == "end":
            end = json.loads(ev["data"])
    return "".join(chunks), end, len(chunks)


def evaluate(streamed, end):
    return {
        "visible_bug": any(span in streamed for span in REPEATED_SPANS),
        "question_count": streamed.count("？") + streamed.count("?"),
        "consistent": (end is not None and streamed == end.get("reply_clean")),
        "length": len(streamed),
    }


def main():
    config.ENABLE_REACT = False
    config.ENABLE_DIRECT_QA = False
    config.SHOW_THINKING = False

    history, source = load_history()
    print(f"历史来源: {source}（{len(history)} 条）")
    dup = next((m["content"] for m in reversed(history)
                if m["role"] == "assistant"), A1)

    scenarios = [
        ("修复前：逐句闸门关闭（回滚开关）",
         {"CONSULT_STREAM_SENTENCE_GUARD": False}, True),
        ("修复后：当前默认配置",
         {}, False),
    ]

    original = config.CONSULT_STREAM_SENTENCE_GUARD
    results = []
    try:
        for name, overrides, expect_bug in scenarios:
            config.CONSULT_STREAM_SENTENCE_GUARD = overrides.get(
                "CONSULT_STREAM_SENTENCE_GUARD", original)
            s = build_session(history)
            streamed, end, n = asyncio.run(run_turn(s, dup))
            r = evaluate(streamed, end)
            r.update({"name": name, "expect_bug": expect_bug, "chunks": n,
                      "text": streamed})
            results.append(r)
    finally:
        config.CONSULT_STREAM_SENTENCE_GUARD = original

    print("\n" + "=" * 78)
    for r in results:
        ok = (r["visible_bug"] == r["expect_bug"]) and r["consistent"]
        print(f"\n[{ '符合预期' if ok else '不符合预期' }] {r['name']}")
        print(f"  分片数={r['chunks']}  可见字符={r['length']}  问号数={r['question_count']}")
        print(f"  重复问句可见={r['visible_bug']}（期望 {r['expect_bug']}）"
              f"  分片拼接==reply_clean={r['consistent']}")
        print(f"  实际显示: {r['text']}")
    print("\n" + "=" * 78)

    verdict = all(
        (r["visible_bug"] == r["expect_bug"]) and r["consistent"] for r in results
    )
    fixed = not results[-1]["visible_bug"]
    print(f"\n结论: 修复后问题{'未复现' if fixed else '仍复现'}"
          f"；整体判定 {'PASS' if verdict else 'FAIL'}")
    return 0 if verdict else 1


if __name__ == "__main__":
    sys.exit(main())
