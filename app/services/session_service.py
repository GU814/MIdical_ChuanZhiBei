"""
会话服务 - 长对话记忆/持久化/恢复

职责:
- 内存缓存(LRU)+ DB 持久化双轨
- ConsultationSession <-> DB 序列化(经加密)
- 断点续诊:加载用户最近未完成会话
- 对话历史分页

ConsultationSession 的 to_dict/from_dict 在 consultation.py 改造中实现,
本服务负责在序列化 dict 与 DB 行之间做加密/解密转换。
"""

import json
import logging
import threading
import uuid
from datetime import datetime
from typing import Optional

import config
from app.core import crypto
from app.db import repositories

logger = logging.getLogger(__name__)

# 内存缓存:session_id -> ConsultationSession(热数据)
_cache: dict = {}
_cache_lock = threading.Lock()
_CACHE_MAX = 200  # 最多缓存 200 个活跃会话


def _gen_session_id() -> str:
    return str(uuid.uuid4())[:8]


def create_session(user_id: int, session_cls):
    """新建问诊会话(内存 + DB 占位)"""
    session_id = _gen_session_id()
    session = session_cls(session_id=session_id)
    session.user_id = user_id
    fill_from_profile(session, user_id)
    persist(session)
    with _cache_lock:
        _evict_if_needed()
        _cache[session_id] = session
    logger.info(f"创建会话 session_id={session_id} user_id={user_id}")
    return session


# ---------------------------------------------------------------------------
# 个人资料 -> 会话基本信息 的同步
# ---------------------------------------------------------------------------
# 会话字段 <- users 表列 <- 快照键
# 姓名用 nickname:个人资料页没有独立的"姓名"字段,昵称是最接近的可用信息;
# 患者在任何一轮说出真实姓名都会被 _update_patient_info 覆盖(患者口述优先级最高)。
PROFILE_FIELD_MAP = (
    ("patient_name", "nickname", "name"),
    ("patient_gender", "profile_gender", "gender"),
    ("patient_age", "profile_age", "age"),
)
SNAPSHOT_ATTR = "profile_snapshot"


def _norm_name(v) -> str:
    return str(v).strip() if v is not None else ""


def _norm_gender(v) -> str:
    return str(v).strip() if v is not None else ""


def _norm_age(v) -> int:
    """归一化为 int,非法/越界一律返回 0(= 未填写)"""
    try:
        a = int(v)
    except (TypeError, ValueError):
        return 0
    return a if 0 < a < 150 else 0


def _get_snapshot(session) -> dict:
    """读取会话上的资料快照;缺失/类型异常时安全初始化为空 dict"""
    snap = getattr(session, SNAPSHOT_ATTR, None)
    if not isinstance(snap, dict):
        snap = {}
        try:
            setattr(session, SNAPSHOT_ATTR, snap)
        except Exception:  # noqa: BLE001 - 极端情况下不阻断会话
            pass
    return snap


def fill_from_profile(session, user_id: int = None, user: dict = None) -> dict:
    """
    把个人资料页里的基本信息同步进会话。

    设计目标:开新对话时**自动带出**昵称/性别/年龄,后续问诊不再重复询问;
    同时保证"准确"与"可更新"—— 关键在于**不能覆盖患者自己说过的值**,
    所以用 profile_snapshot 记录"上一次是拿哪个资料值填进去的",逐字段判断:

      · 资料有值 且 (会话为空 或 会话值 == 快照值) -> 用最新资料写入(含资料被修改后同步)
      · 资料有值 且 会话值 != 快照值              -> 患者自己说过,保留不动(患者优先)
      · 资料为空 且 会话值 == 快照值              -> 资料被清空,同步清空并移除快照
      · 资料为空 且 会话值 != 快照值              -> 不动;缺失项由问诊继续询问(见 _pending_hint)

    幂等:同一份资料反复调用不会产生任何变化,因此可以在每次咨询前安全调用。

    Returns: {"filled": [...], "updated": [...], "cleared": [...], "kept": [...], "fields": {...}}
    """
    result = {"filled": [], "updated": [], "cleared": [], "kept": [], "fields": {}}
    try:
        if user is None:
            uid = user_id if user_id is not None else getattr(session, "user_id", None)
            if not uid:
                return result
            user = repositories.get_user(uid) or {}
        if not user:
            return result

        snap = _get_snapshot(session)
        changed = False

        for attr, user_key, snap_key in PROFILE_FIELD_MAP:
            profile_val = user.get(user_key)
            if attr == "patient_age":
                profile_val = _norm_age(profile_val)
            elif attr == "patient_gender":
                profile_val = _norm_gender(profile_val)
            else:
                profile_val = _norm_name(profile_val)

            cur = getattr(session, attr, None)
            cur_norm = _norm_age(cur) if attr == "patient_age" else (
                _norm_gender(cur) if attr == "patient_gender" else _norm_name(cur)
            )
            snap_val = snap.get(snap_key)
            snap_norm = _norm_age(snap_val) if attr == "patient_age" else (
                _norm_gender(snap_val) if attr == "patient_gender" else _norm_name(snap_val)
            )
            has_val = cur_norm != 0 if attr == "patient_age" else bool(cur_norm)
            is_from_profile = bool(snap_key in snap) and snap_norm == cur_norm

            if profile_val:
                if not has_val:
                    setattr(session, attr, profile_val)
                    snap[snap_key] = profile_val
                    result["filled"].append(attr)
                    changed = True
                elif is_from_profile and cur_norm != profile_val:
                    setattr(session, attr, profile_val)
                    snap[snap_key] = profile_val
                    result["updated"].append(attr)
                    changed = True
                else:
                    # 患者自己陈述过的值:资料不得覆盖
                    result["kept"].append(attr)
            elif is_from_profile:
                # 资料被清空:把当初由资料带入的值一并清掉,避免残留过期信息
                setattr(session, attr, "" if attr != "patient_age" else 0)
                snap.pop(snap_key, None)
                result["cleared"].append(attr)
                changed = True

            result["fields"][attr] = getattr(session, attr, None)

        if changed:
            session.profile_snapshot = snap
            logger.info(
                "会话已同步个人资料 session_id=%s filled=%s updated=%s cleared=%s kept=%s",
                getattr(session, "session_id", "-"),
                result["filled"], result["updated"], result["cleared"], result["kept"],
            )
        return result
    except Exception as e:  # noqa: BLE001 - 资料同步失败绝不能影响问诊主流程
        logger.warning(f"同步个人资料失败(不影响会话): {e}")
        return result


def _sync_profile(session):
    """
    对已存在的会话做一次幂等同步(读取/恢复路径统一走这里)。

    若确实发生了变更就立即落库:否则快照只活在内存里,服务重启后又退化成
    "不知道哪些字段来自资料",资料更新就无法安全同步了。
    """
    res = fill_from_profile(session)
    if res["filled"] or res["updated"] or res["cleared"]:
        persist(session)
    return session


def get_or_create(session_id: Optional[str], user_id: int, session_cls):
    """
    获取或创建会话:
    1. 内存缓存命中 -> 直接返回(校验 user_id)
    2. DB 命中 -> 反序列化(解密)回内存
    3. 否则新建
    """
    if session_id:
        with _cache_lock:
            cached = _cache.get(session_id)
        if cached is not None and getattr(cached, "user_id", None) == user_id:
            # 热缓存命中也要同步一次:用户可能刚在个人资料页改过年龄/性别,
            # 而这条会话还在内存里(幂等,只补空缺/跟随资料更新,不覆盖患者口述)
            return _sync_profile(cached)

        # 从 DB 恢复
        row = repositories.get_session(session_id, user_id)
        if row:
            session = _row_to_session(row, user_id, session_cls)
            with _cache_lock:
                _evict_if_needed()
                _cache[session_id] = session
            logger.info(f"从 DB 恢复会话 session_id={session_id}")
            return _sync_profile(session)

    # 新建
    return create_session(user_id, session_cls)


def persist(session):
    """将会话序列化(加密)后落库"""
    user_id = getattr(session, "user_id", None)
    if not user_id:
        logger.warning("会话无 user_id,跳过持久化")
        return

    data = session.to_dict()
    # 加密敏感字段
    enc = crypto.encrypt_record(user_id, data, crypto.SESSION_SENSITIVE_FIELDS)
    repositories.save_session(session.session_id, user_id, enc)


# ---------------------------------------------------------------------------
# 逐条消息(短期记忆)
# ---------------------------------------------------------------------------

def persist_message(session, role: str, content: str, kind: str = "chat",
                    turn_index: int = None) -> bool:
    """把一条消息单独加密落库(session_messages)。

    与 persist() 的分工:persist() 负责「会话结构化状态」(stage/字段/报告),
    本函数负责「消息流水」。分开后:
    - 断线只影响当前这一条,不再丢整段历史;
    - 同一会话并发写不同消息不会互相覆盖(last-write-wins 只发生在状态列)。
    """
    user_id = getattr(session, "user_id", None)
    if not user_id:
        return False
    if turn_index is None:
        turn_index = getattr(session, "turn_index", 0)
    try:
        enc = crypto.encrypt_field(user_id, content or "")
        repositories.save_message(
            session.session_id, user_id, int(turn_index), role, enc, kind=kind
        )
        return True
    except Exception as e:  # noqa: BLE001 - 消息落库失败不应中断问诊
        logger.warning("消息落库失败(session=%s role=%s): %s", session.session_id, role, e)
        return False


def load_messages(session_id: str, user_id: int, limit_turns: int = None) -> tuple:
    """读取会话消息(逐条解密)。

    Returns: (messages, degraded)
      messages: [{"role","content","turn_index","kind"}]
      degraded: 有消息解密失败时为 True(前端可提示"历史可能不完整"),
                该条被跳过而不是让整段历史变空。
    """
    rows = repositories.load_messages(session_id, user_id, limit=limit_turns)
    out, degraded = [], False
    for row in rows:
        try:
            text = crypto.decrypt_field(user_id, row.get("content"))
        except Exception as e:  # noqa: BLE001
            logger.warning("消息解密失败(session=%s turn=%s role=%s): %s",
                           session_id, row.get("turn_index"), row.get("role"), e)
            degraded = True
            continue
        if not text:
            # 空串可能是解密失败的静默返回,也可能是真的空消息
            degraded = degraded or bool(row.get("content"))
        out.append({
            "role": row.get("role"),
            "content": text,
            "turn_index": row.get("turn_index"),
            "kind": row.get("kind") or "chat",
        })
    return out, degraded



def get_latest_unfinished(user_id: int, session_cls):
    """断点续诊:获取用户最近未完成会话"""
    row = repositories.get_latest_session(user_id)
    if not row:
        return None
    return _sync_profile(_row_to_session(row, user_id, session_cls))


def get_latest_any(user_id: int, session_cls):
    """
    获取用户最近一条会话(不论是否完成)。
    进入问诊页时用它复用已有会话,避免"上一条已完成 -> 新建空会话 -> 历史看似丢失"。
    """
    row = repositories.get_latest_any_session(user_id)
    if not row:
        return None
    return _sync_profile(_row_to_session(row, user_id, session_cls))


def list_sessions(user_id: int, limit: int = 20) -> list:
    """
    会话列表(供历史会话切换)。返回轻量摘要,解密 conversation_history 取出首条
    用户消息作为标题预览;单条解密失败不影响其余条目。
    """
    rows = repositories.list_sessions(user_id, limit=limit)
    items = []
    for row in rows:
        title = ""
        msg_count = 0
        try:
            if getattr(config, "READ_FROM_MESSAGES", True):
                msgs, _ = load_messages(row.get("session_id"), user_id)
                history = [{"role": m["role"], "content": m["content"]} for m in msgs]
            else:
                history = []
            if not history:
                dec = crypto.decrypt_record(user_id, row, crypto.SESSION_SENSITIVE_FIELDS)
                history_raw = dec.get("conversation_history") or ""
                history = json.loads(history_raw) if history_raw else []
        except Exception:
            history = []
        if isinstance(history, list):
            msg_count = len(history)
            for m in history:
                if isinstance(m, dict) and m.get("role") == "user" and m.get("content"):
                    title = str(m["content"]).strip().replace("\n", " ")
                    break
        items.append({
            "session_id": row.get("session_id"),
            "stage": row.get("stage"),
            "is_complete": bool(row.get("is_complete")),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
            "message_count": msg_count,
            "title": title[:40] if title else "",
        })
    return items


def _row_to_session(row: dict, user_id: int, session_cls):
    """DB 行(含密文)解密后还原为 ConsultationSession

    历史来源优先级:
    1. session_messages(逐条、单条损坏不影响其它、可按轮增量读)
    2. conversation_history 整段 JSON(旧数据/回退开关)
    """
    dec = crypto.decrypt_record(user_id, row, crypto.SESSION_SENSITIVE_FIELDS)

    restored = []
    if getattr(config, "READ_FROM_MESSAGES", True):
        try:
            msgs, _degraded = load_messages(row.get("session_id"), user_id)
            # 保留 kind:报告气泡(kind=report)恢复后也不能进入上下文窗口
            restored = [
                {"role": m["role"], "content": m["content"], "kind": m.get("kind") or "chat"}
                for m in msgs
            ]
        except Exception as e:  # noqa: BLE001 - 消息表不可用时退回整段 JSON
            logger.warning("从 session_messages 恢复失败,回退 conversation_history: %s", e)

    if restored:
        dec["conversation_history"] = restored
    elif dec.get("conversation_history"):
        try:
            dec["conversation_history"] = json.loads(dec["conversation_history"])
        except (json.JSONDecodeError, TypeError):
            dec["conversation_history"] = []
    else:
        dec["conversation_history"] = []
    dec["user_id"] = user_id
    dec["is_complete"] = bool(dec.get("is_complete"))
    return session_cls.from_dict(dec)


def reset_session(session_id: str, user_id: int, session_cls):
    """重置会话:删除旧会话(内存+DB),新建"""
    with _cache_lock:
        _cache.pop(session_id, None)
    repositories.delete_session(session_id, user_id)
    # 推理步骤是随会话产生的附属数据,会话删除时一并清理,避免孤儿记录
    repositories.delete_session_steps(session_id, user_id)
    return create_session(user_id, session_cls)


def get_history(session_id: str, user_id: int, cursor: int = 0, size: int = 20):
    """
    分页获取对话历史。

    注意:conversation_history 在落库时是密文(见 persist -> crypto.encrypt_record),
    这里必须先按用户密钥解密再 json.loads。之前直接对密文 json.loads 必然抛
    JSONDecodeError,被下面的 except 吞掉后返回空列表 —— 表现为"历史记录查不出来"。
    """
    row = repositories.get_session(session_id, user_id)
    if not row:
        return {"items": [], "next_cursor": None, "degraded": False}

    degraded = False
    history = []
    if getattr(config, "READ_FROM_MESSAGES", True):
        try:
            msgs, degraded = load_messages(session_id, user_id)
            history = [{"role": m["role"], "content": m["content"]} for m in msgs]
            logger.info(f"从 session_messages 读取了 {len(history)} 条消息 session_id={session_id}")
        except Exception as e:  # noqa: BLE001
            logger.error("读取 session_messages 失败,回退整段 JSON session_id=%s: %s", session_id, e, exc_info=True)

    if not history:
        try:
            dec = crypto.decrypt_record(user_id, row, crypto.SESSION_SENSITIVE_FIELDS)
            raw = dec.get("conversation_history") or ""
            logger.info(f"会话历史解密成功 session_id={session_id} raw_len={len(raw)}")
        except Exception as e:
            logger.error("会话历史解密失败,返回空历史 session_id=%s: %s", session_id, e, exc_info=True)
            # 修复:解密失败时不应返回密文,而是返回空列表
            raw = ""
        try:
            history = json.loads(raw) if raw else []
        except (json.JSONDecodeError, TypeError) as e:
            logger.error("会话历史 JSON 解析失败 session_id=%s: %s", session_id, e)
            history = []
    if not isinstance(history, list):
        history = []
    total = len(history)
    end = min(cursor + size, total)
    items = history[cursor:end]
    next_cursor = end if end < total else None
    return {"items": items, "next_cursor": next_cursor, "degraded": degraded}


# ==================== 推理过程(session_steps) ====================


def persist_session_trace(session, trace) -> bool:
    """
    落库一轮的推理过程(步骤 + 知识引用)。

    - text/refs/sentences/args 走列级加密(与会话历史同一套密钥体系);
    - 失败只记日志,绝不向上抛 —— 推理过程属于增强能力,不能影响回答本身。
    """
    user_id = getattr(session, "user_id", 0)
    if not config.REACT_PERSIST:
        return False
    # 桌面模式 user_id=0 也照样落库:否则桌面端产生的推理过程永远查不到,
    # 历史回放只能给出「为什么没有」的兜底文案,与可解释性的目标相悖。
    if not user_id:
        logger.debug("ReAct 轨迹以 user_id=0 落库(桌面模式)")
    steps = []
    try:
        for s in trace.steps:
            payload = {
                "seq": s.seq,
                "step_type": s.type,
                "status": s.status,
                "tool": s.tool,
                "args": json.dumps(s.args or {}, ensure_ascii=False) if s.args else None,
                "text": s.text or None,
                "refs": json.dumps([r.to_dict() for r in s.refs], ensure_ascii=False) if s.refs else None,
                "sentences": json.dumps(s.sentences, ensure_ascii=False) if s.sentences else None,
                "elapsed_ms": s.elapsed_ms,
                "ts": s.ts,
            }
            steps.append(crypto.encrypt_record(user_id, payload, crypto.STEP_SENSITIVE_FIELDS))
        repositories.save_session_steps(
            user_id, trace.session_id, trace.turn_index, steps,
            branch=trace.branch, fallback_reason=trace.fallback_reason,
        )
        return True
    except Exception as e:
        # 带堆栈:曾经出现过只报「FOREIGN KEY constraint failed」却无从定位的情况
        logger.warning(f"推理过程落库失败(不影响回答): {e}", exc_info=True)
        return False


def get_session_steps(session_id: str, user_id: int, turn_index: int = None) -> dict:
    """
    读取推理过程供历史回放。

    返回:
      {"session_id", "turns": [{"turn_index", "branch", "fallback_reason", "steps": [...]}],
       "missing_reason": 整个会话一条记录都没有时的说明文案}

    注意:历史回放不允许出现「暂无推理过程」这类空态文案,缺数据时必须给出
    「为什么缺」的具体原因(见 _missing_reason),前端据此渲染提示。
    """
    rows = repositories.get_session_steps(session_id, user_id, turn_index)
    if not rows:
        return {
            "session_id": session_id,
            "turns": [],
            "missing_reason": _missing_reason(session_id, user_id, turn_index, rows),
        }

    by_turn: dict = {}
    branch = ""
    fallback_reason = None
    for r in rows:
        ti = r.get("turn_index")
        branch = r.get("branch") or branch
        fallback_reason = r.get("fallback_reason") or fallback_reason
        try:
            dec = crypto.decrypt_record(user_id, r, crypto.STEP_SENSITIVE_FIELDS)
        except Exception:
            dec = {k: r.get(k) for k in
                   ("seq", "step_type", "status", "tool", "elapsed_ms", "ts")}
        step = {
            "seq": dec.get("seq"),
            "type": dec.get("step_type"),
            "status": dec.get("status"),
            "tool": dec.get("tool"),
            "text": dec.get("text") or "",
            "elapsed_ms": dec.get("elapsed_ms") or 0,
            "ts": dec.get("ts"),
        }
        refs_raw = dec.get("refs")
        if refs_raw:
            try:
                step["refs"] = json.loads(refs_raw)
            except (json.JSONDecodeError, TypeError):
                step["refs"] = []
        else:
            step["refs"] = []
        sentences_raw = dec.get("sentences")
        if sentences_raw:
            try:
                step["sentences"] = json.loads(sentences_raw)
            except (json.JSONDecodeError, TypeError):
                step["sentences"] = None
        by_turn.setdefault(ti, []).append(step)

    turns = []
    for ti in sorted(by_turn.keys()):
        steps = sorted(by_turn[ti], key=lambda x: (x.get("seq") or 0))
        turns.append({
            "turn_index": ti,
            "branch": branch,
            "fallback_reason": fallback_reason,
            "steps": steps,
            "total_ms": sum(s.get("elapsed_ms") or 0 for s in steps),
        })
    # 指定轮次但无记录时,给出该轮缺失原因(同样不允许空态)
    if turn_index is not None and not any(t["turn_index"] == turn_index for t in turns):
        return {
            "session_id": session_id,
            "turns": [],
            "missing_reason": _missing_reason(session_id, user_id, turn_index, rows),
        }
    return {"session_id": session_id, "turns": turns, "missing_reason": None}


def _missing_reason(session_id: str, user_id: int, turn_index, rows: list) -> str:
    """解释「为什么这段历史没有推理过程」,供前端直接展示,避免空文案。"""
    if turn_index is not None:
        return (
            f"第 {turn_index + 1} 轮问答未记录推理过程。"
            f"可能原因:该轮由「推理过程」功能上线前的版本产生,或当时该轮未命中直接问答分支。"
        )
    if not config.ENABLE_REACT:
        return "当前服务未启用推理过程记录(ENABLE_REACT=false),因此本会话的历史对话不含推理步骤。"
    return (
        "本会话的对话早于「推理过程」功能上线,当时未记录推理步骤;"
        "如需查看推理过程,请开启 ENABLE_REACT 后重新发起一轮问答。"
    )


def _evict_if_needed():
    """LRU 淘汰:超过上限移除最早的(简单实现,非严格 LRU)"""
    if len(_cache) > _CACHE_MAX:
        oldest = next(iter(_cache))
        _cache.pop(oldest, None)
