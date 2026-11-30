"""滚动摘要 - 把滑出历史窗口的轮次压缩成一段短文,补回上下文。

为什么需要它
------------
上下文窗口只能覆盖最近 N 条消息(默认 12 条 ≈ 6 轮),而一次问诊通常要 8~11 轮。
被滑出的轮次里往往包含关键事实(过敏史、既往检查、已否认的症状),一旦滑出:
- 结构化字段没抽到时,模型就再也看不到;
- 跨会话记忆已下线,本会话之外没有任何补充通道。

结果就是模型反复询问已经回答过的问题。本模块把「滑出窗口的轮次」压缩成
≤300 字的摘要,由 _build_context() 注入,相当于给窗口加了一段可滚动的"远期记忆"。

设计约束
--------
- 后台执行,绝不阻塞本轮回复(调用方用 asyncio.to_thread);
- 失败只 warning,摘要为空时行为退化为纯滑窗(与旧版本一致);
- 摘要含患者原话信息,落库前与对话历史同级加密(AES-256-GCM)。
"""

import logging
import re

import config
import llm_client
from app.core import crypto
from app.db import repositories

logger = logging.getLogger(__name__)

SUMMARY_SYSTEM = """你是病历摘要助手。请把给定的问诊对话压缩成一段简短的病历摘要。

要求:
1. 只保留「患者已经明确回答过的事实」,不要推测、不要补充医学建议;
2. 必须覆盖:主诉与起始时间、症状性质/部位/诱因/缓解因素、伴随症状、
   既往史与过敏史、用药情况、吸烟饮酒等个人史;
3. 明确列出「已经问过并获得回答的问题」,供后续避免重复询问;
4. 不超过 300 字,用分号分隔的短句,不要分点、不要标题、不要 markdown。"""

_MAX_SUMMARY_CHARS = 320


def _strip_reasoning(text: str) -> str:
    """去掉推理模型的思维链标记,只留正文。"""
    if not text:
        return ""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I)
    text = re.sub(r"</?think>", "", text, flags=re.I)
    return text.strip()


def _load_turns(session_id: str, user_id: int, start_turn: int, end_turn: int) -> tuple:
    """取出 [start_turn, end_turn) 区间内的消息并解密,按轮组织成文本。

    Returns:
        (lines, had_rows)
        - lines    : "患者/医生: ..." 对话行列表
        - had_rows : 区间内是否**存在** chat 消息行(无论解密是否成功)。
                     用于区分「区间确实无消息」与「有消息但全部解析失败」——
                     后者绝不能推进摘要游标(见 maybe_update)。
    """
    rows = repositories.load_messages(session_id, user_id)
    buckets: dict = {}
    had_rows = False
    for row in rows:
        turn = int(row.get("turn_index") or 0)
        if not (start_turn <= turn < end_turn):
            continue
        if (row.get("kind") or "chat") != "chat":
            continue
        had_rows = True
        text = crypto.decrypt_field(user_id, row.get("content"))
        if not text:
            continue
        buckets.setdefault(turn, []).append((row.get("role"), text))

    lines = []
    for turn in sorted(buckets):
        for role, text in buckets[turn]:
            speaker = "患者" if role == "user" else "医生"
            lines.append(f"{speaker}: {text}")
    return lines, had_rows


def maybe_update(session) -> bool:
    """在「滑出窗口的轮次足够多」时更新滚动摘要。

    Returns: 是否真的更新了摘要。
    本函数是同步的,调用方必须放进线程里执行(不要在事件循环里直接调用)。
    """
    if not getattr(config, "ENABLE_HISTORY_SUMMARY", True):
        return False
    user_id = getattr(session, "user_id", None)
    if not user_id:
        return False

    try:
        total = repositories.count_turns(session.session_id, user_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("统计轮次失败,跳过摘要 session=%s: %s", session.session_id, e)
        return False

    try:
        window_turns = max(1, int(getattr(config, "CONSULT_HISTORY_TURNS", 12)) // 2)
        trigger = max(1, int(getattr(config, "HISTORY_SUMMARY_TRIGGER_TURNS", 3)))
    except (TypeError, ValueError):
        window_turns, trigger = 6, 3

    # 窗口覆盖最后 window_turns 轮;之前的都被视为"已滑出"
    overflow_end = total - window_turns
    start = int(getattr(session, "summary_upto_turn", 0) or 0)
    if overflow_end - start < trigger:
        return False

    lines, had_rows = _load_turns(session.session_id, user_id, start, overflow_end)
    if not lines:
        # 2026-10-20 修复(游标推进 bug):区间里明明有 chat 消息却一行都没解出来
        # (解密失败/内容为空)时,绝不能推进 summary_upto_turn —— 否则这段轮次
        # 永久失去被摘要的机会,早期信息对模型不可见,只能靠重复提问找回。
        # 保留游标,下轮重试。
        if had_rows:
            logger.warning(
                "摘要区间[%s,%s)有消息但全部解析失败,不推进游标,下轮重试 session=%s",
                start, overflow_end, session.session_id,
            )
            return False
        # 区间确实无消息(如全是 report 气泡):把游标推进,避免每轮都重复尝试
        try:
            repositories.save_summary(session.session_id, user_id,
                                      session.history_summary or "", overflow_end)
            session.summary_upto_turn = overflow_end
        except Exception:  # noqa: BLE001
            pass
        return False

    previous = getattr(session, "history_summary", "") or ""
    user_prompt = ""
    if previous:
        user_prompt += f"【已有摘要】\n{previous}\n\n"
    user_prompt += "【需要并入摘要的对话】\n" + "\n".join(lines)
    user_prompt += "\n\n请输出合并后的完整摘要(≤300 字)。"

    try:
        raw = llm_client.chat(
            system_prompt=SUMMARY_SYSTEM,
            user_prompt=user_prompt,
            history=None,
            temperature=0.1,
            model=config.CONSULT_MODEL_NAME,
            max_tokens=getattr(config, "HISTORY_SUMMARY_MAX_TOKENS", 400),
        )
    except Exception as e:  # noqa: BLE001 - 摘要失败不影响主流程
        logger.warning("摘要生成失败 session=%s: %s", session.session_id, e)
        return False

    summary = _strip_reasoning(raw or "").strip()
    if not summary:
        logger.warning("摘要为空,保留原文滑窗 session=%s", session.session_id)
        return False
    summary = summary[:_MAX_SUMMARY_CHARS]

    try:
        enc = crypto.encrypt_field(user_id, summary)
        repositories.save_summary(session.session_id, user_id, enc, overflow_end)
    except Exception as e:  # noqa: BLE001
        logger.warning("摘要落库失败 session=%s: %s", session.session_id, e)
        return False

    session.history_summary = summary
    session.summary_upto_turn = overflow_end
    logger.info(
        "滚动摘要已更新 session=%s 覆盖轮次[%s,%s) 长度=%s",
        session.session_id, start, overflow_end, len(summary),
    )
    return True
