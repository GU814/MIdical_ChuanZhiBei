"""
仓储层 - 各表 DAO,统一 user_id 作用域

所有患者数据查询均强制 user_id 过滤,从根上解决同名串档与越权。
"""

import logging
from datetime import datetime
from typing import Optional

from app.db.connection import get_conn

logger = logging.getLogger(__name__)


# ==================== users ====================

def upsert_user_by_openid(openid: str, union_id: str = None) -> tuple:
    """
    按 openid 新增或更新用户登录时间。
    Returns: (user_id, is_new)
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        cur = conn.execute("SELECT user_id FROM users WHERE openid=?", (openid,))
        row = cur.fetchone()
        if row:
            conn.execute(
                "UPDATE users SET last_login_at=? WHERE user_id=?", (now, row["user_id"])
            )
            conn.commit()
            return row["user_id"], False
        # 新用户
        cur = conn.execute(
            "INSERT INTO users(openid, union_id, created_at, last_login_at) VALUES (?, ?, ?, ?)",
            (openid, union_id, now, now),
        )
        conn.commit()
        return cur.lastrowid, True


def get_user(user_id: int) -> Optional[dict]:
    with get_conn() as conn:
        cur = conn.execute("SELECT * FROM users WHERE user_id=?", (user_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def update_user_profile(user_id: int, nickname: str = None, avatar_url: str = None,
                        phone: str = None, age: int = None, gender: str = None):
    """更新用户资料(仅更新非空字段)"""
    fields, params = [], []
    if nickname is not None:
        fields.append("nickname=?"); params.append(nickname)
    if avatar_url is not None:
        fields.append("avatar_url=?"); params.append(avatar_url)
    if phone is not None:
        fields.append("phone=?"); params.append(phone)
    if age is not None:
        fields.append("profile_age=?"); params.append(int(age))
    if gender is not None:
        fields.append("profile_gender=?"); params.append(gender)
    if not fields:
        return
    params.append(user_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE user_id=?", params)
        conn.commit()


# ==================== consultation_sessions ====================

def save_session(session_id: str, user_id: int, data: dict):
    """upsert 问诊会话(密文由调用方在 service 层加密后传入)"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO consultation_sessions(
                session_id, user_id, stage, patient_name, patient_gender, patient_age,
                chief_complaint, present_illness, past_history, personal_history,
                family_history, system_review, diagnosis, conversation_history,
                is_complete, report, profile_snapshot, history_summary, summary_upto_turn,
                stage_turns, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                stage=excluded.stage, patient_name=excluded.patient_name,
                patient_gender=excluded.patient_gender, patient_age=excluded.patient_age,
                chief_complaint=excluded.chief_complaint, present_illness=excluded.present_illness,
                past_history=excluded.past_history, personal_history=excluded.personal_history,
                family_history=excluded.family_history, system_review=excluded.system_review,
                diagnosis=excluded.diagnosis, conversation_history=excluded.conversation_history,
                is_complete=excluded.is_complete, report=excluded.report,
                profile_snapshot=excluded.profile_snapshot,
                history_summary=excluded.history_summary,
                summary_upto_turn=excluded.summary_upto_turn,
                stage_turns=excluded.stage_turns,
                updated_at=excluded.updated_at
            """,
            (session_id, user_id, data.get("stage", 1),
             data.get("patient_name"), data.get("patient_gender"), data.get("patient_age", 0),
             data.get("chief_complaint"), data.get("present_illness"), data.get("past_history"),
             data.get("personal_history"), data.get("family_history"), data.get("system_review"),
             data.get("diagnosis"), data.get("conversation_history"),
             1 if data.get("is_complete") else 0, data.get("report"),
             data.get("profile_snapshot"),
             data.get("history_summary"), int(data.get("summary_upto_turn") or 0),
             int(data.get("stage_turns") or 0),
             data.get("created_at", now), now),
        )
        conn.commit()


# ==================== session_messages(逐条对话) ====================
# 说明:content 的加密由 service 层完成,本层只做落库与读取。
#      role/kind/turn_index 保持明文,用于按轮排序与「报告气泡不进上下文」的过滤。

def save_message(session_id: str, user_id: int, turn_index: int, role: str,
                 content: str, kind: str = "chat", created_at: str = None):
    """写入一条消息(幂等:同 session/turn/role/kind 重复写入直接忽略)。

    幂等很关键:流式重试、断线重放、回填脚本都会走到同一轮,
    用 INSERT OR IGNORE 而不是覆盖,避免把已落库的原文冲掉。
    """
    now = created_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO session_messages(
                session_id, user_id, turn_index, role, kind, content, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (session_id, user_id, int(turn_index), role, kind, content, now),
        )
        conn.commit()


def load_messages(session_id: str, user_id: int, limit: int = None) -> list:
    """按轮次升序读取消息(不含 content 解密)。

    limit 给定时取「最近 limit 轮」而不是最近 limit 条 —— 按轮取才不会把
    一轮的 user 和 assistant 拆散。
    """
    with get_conn() as conn:
        if limit and limit > 0:
            rows = conn.execute(
                """
                SELECT * FROM session_messages
                WHERE session_id=? AND user_id=?
                  AND turn_index >= (
                      SELECT COALESCE(MAX(turn_index), 0) - ? FROM session_messages
                      WHERE session_id=? AND user_id=?
                  )
                ORDER BY turn_index ASC,
                         CASE role WHEN 'user' THEN 0 ELSE 1 END ASC, id ASC
                """,
                (session_id, user_id, int(limit) - 1, session_id, user_id),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM session_messages
                WHERE session_id=? AND user_id=?
                ORDER BY turn_index ASC,
                         CASE role WHEN 'user' THEN 0 ELSE 1 END ASC, id ASC
                """,
                (session_id, user_id),
            ).fetchall()
        return [dict(r) for r in rows]


def count_turns(session_id: str, user_id: int) -> int:
    """统计会话已发生的轮次数(以出现过的最大 turn_index + 1 计)。"""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(turn_index), -1) AS m FROM session_messages WHERE session_id=? AND user_id=?",
            (session_id, user_id),
        ).fetchone()
        # 注意:不能用 `m or -1` —— turn_index=0 时会被误判为假值,导致首轮统计成 0 轮
        m = row["m"] if row is not None and row["m"] is not None else -1
        return int(m) + 1


def save_summary(session_id: str, user_id: int, summary: str, upto_turn: int):
    """更新会话的滚动摘要与「已摘要到第几轮」。"""
    with get_conn() as conn:
        conn.execute(
            "UPDATE consultation_sessions SET history_summary=?, summary_upto_turn=? WHERE session_id=? AND user_id=?",
            (summary, int(upto_turn), session_id, user_id),
        )
        conn.commit()


# ==================== session_steps(推理过程 / 知识溯源) ====================
# 说明:调用方(service 层)负责列级加密,这里只做落库与读取。
#       user_id / session_id / turn_index / seq 保持明文,便于统计与排序。

def save_session_steps(user_id: int, session_id: str, turn_index: int, steps: list,
                       branch: str = "", fallback_reason: str = None):
    """批量写入一轮的推理步骤(幂等:同 session/turn/seq 已存在时先删后插)。

    steps 元素需为 dict,且 text/refs/sentences/args 已由调用方加密。
    """
    if not steps:
        return 0
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM session_steps WHERE session_id=? AND turn_index=?",
            (session_id, turn_index),
        )
        conn.executemany(
            """
            INSERT INTO session_steps(
                user_id, session_id, turn_index, seq, step_type, status, branch,
                tool, args_json, text, refs_json, sentences_json,
                elapsed_ms, ts, fallback_reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    user_id, session_id, turn_index,
                    int(s.get("seq", 0)),
                    s.get("step_type", ""),
                    s.get("status"),
                    branch,
                    s.get("tool"),
                    s.get("args"),
                    s.get("text"),
                    s.get("refs"),
                    s.get("sentences"),
                    int(s.get("elapsed_ms") or 0),
                    s.get("ts"),
                    fallback_reason,
                    now,
                )
                for s in steps
            ],
        )
        conn.commit()
    return len(steps)


def get_session_steps(session_id: str, user_id: int, turn_index: int = None) -> list:
    """读取推理步骤。turn_index 为空时返回该会话全部轮次,按轮次/序号升序。"""
    with get_conn() as conn:
        if turn_index is None:
            cur = conn.execute(
                "SELECT * FROM session_steps WHERE session_id=? AND user_id=? "
                "ORDER BY turn_index ASC, seq ASC",
                (session_id, user_id),
            )
        else:
            cur = conn.execute(
                "SELECT * FROM session_steps WHERE session_id=? AND user_id=? AND turn_index=? "
                "ORDER BY seq ASC",
                (session_id, user_id, turn_index),
            )
        return [dict(r) for r in cur.fetchall()]


def delete_session_steps(session_id: str, user_id: int):
    """会话重置时一并清理推理步骤(与 delete_session 对应)。"""
    with get_conn() as conn:
        conn.execute("DELETE FROM session_steps WHERE session_id=? AND user_id=?",
                     (session_id, user_id))
        conn.commit()


def get_session(session_id: str, user_id: int) -> Optional[dict]:
    """获取会话(强制 user_id 作用域)"""
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT * FROM consultation_sessions WHERE session_id=? AND user_id=?",
            (session_id, user_id),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def get_latest_session(user_id: int) -> Optional[dict]:
    """获取用户最近未完成会话(用于断点续诊)"""
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT * FROM consultation_sessions WHERE user_id=? AND is_complete=0 "
            "ORDER BY updated_at DESC LIMIT 1",
            (user_id,),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def get_latest_any_session(user_id: int) -> Optional[dict]:
    """
    获取用户「最近一条」会话(不论是否已完成)。

    用于进入问诊页时复用已有会话,而不是因为「上一条已完成」就新建一个空会话,
    导致用户看不到历史消息。
    """
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT * FROM consultation_sessions WHERE user_id=? "
            "ORDER BY updated_at DESC LIMIT 1",
            (user_id,),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def list_sessions(user_id: int, limit: int = 20) -> list:
    """会话列表(最近更新优先),不含明细,供前端做历史会话切换。"""
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT session_id, stage, is_complete, chief_complaint, "
            "conversation_history, created_at, updated_at "
            "FROM consultation_sessions WHERE user_id=? "
            "ORDER BY updated_at DESC LIMIT ?",
            (user_id, max(1, min(int(limit or 20), 100))),
        )
        return [dict(r) for r in cur.fetchall()]


def delete_session(session_id: str, user_id: int):
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM consultation_sessions WHERE session_id=? AND user_id=?",
            (session_id, user_id),
        )
        conn.commit()


# ==================== patients_info(历史就诊记录) ====================

def save_patient_record(user_id: int, data: dict) -> Optional[int]:
    """
    保存患者问诊记录(密文 + preview 由 service 层处理)。
    Returns: 新记录 id
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # 计算就诊次数
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT COUNT(*) AS c FROM patients_info WHERE user_id=? AND patient_name=?",
            (user_id, data.get("patient_name_enc")),
        )
        visit_count = cur.fetchone()["c"] + 1

        cur = conn.execute(
            """
            INSERT INTO patients_info(
                user_id, patient_name, patient_gender, patient_age,
                chief_complaint, present_illness, past_history, system_review,
                personal_history, family_history, diagnosis, full_report,
                visit_date, visit_count, chief_complaint_preview
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, data.get("patient_name_enc"), data.get("patient_gender"),
             data.get("patient_age", 0), data.get("chief_complaint_enc"),
             data.get("present_illness_enc"), data.get("past_history_enc"),
             data.get("system_review_enc"), data.get("personal_history_enc"),
             data.get("family_history_enc"), data.get("diagnosis_enc"),
             data.get("full_report_enc"), now, visit_count,
             data.get("chief_complaint_preview")),
        )
        conn.commit()
        return cur.lastrowid


def query_patient_records(user_id: int, name_enc: str = None) -> list:
    """查询患者历史记录(强制 user_id 作用域;name 为密文,精确匹配)"""
    with get_conn() as conn:
        if name_enc:
            cur = conn.execute(
                "SELECT * FROM patients_info WHERE user_id=? AND patient_name=? ORDER BY visit_date DESC",
                (user_id, name_enc),
            )
        else:
            cur = conn.execute(
                "SELECT * FROM patients_info WHERE user_id=? ORDER BY visit_date DESC",
                (user_id,),
            )
        return [dict(r) for r in cur.fetchall()]


def list_records(user_id: int, page: int = 1, size: int = 10,
                 start: str = None, end: str = None) -> tuple:
    """
    分页列表(强制 user_id 作用域,按时间倒序)。
    Returns: (items, total)
    """
    where = ["user_id=?"]
    params: list = [user_id]
    if start:
        where.append("visit_date>=?"); params.append(start)
    if end:
        where.append("visit_date<=?"); params.append(end)
    where_sql = " AND ".join(where)
    offset = (page - 1) * size
    with get_conn() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM patients_info WHERE {where_sql}", params
        ).fetchone()["c"]
        cur = conn.execute(
            f"SELECT id, visit_date, visit_count, chief_complaint_preview "
            f"FROM patients_info WHERE {where_sql} ORDER BY visit_date DESC LIMIT ? OFFSET ?",
            params + [size, offset],
        )
        items = [dict(r) for r in cur.fetchall()]
    return items, total


def get_record(record_id: int, user_id: int) -> Optional[dict]:
    """获取单条记录(强制 user_id 作用域,防越权)"""
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT * FROM patients_info WHERE id=? AND user_id=?", (record_id, user_id)
        )
        row = cur.fetchone()
        return dict(row) if row else None


# ==================== user_locations(地理位置) ====================

def add_location(user_id: int, name: str, address: str = None,
                 latitude: float = None, longitude: float = None, is_default: bool = False) -> int:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        if is_default:
            conn.execute("UPDATE user_locations SET is_default=0 WHERE user_id=?", (user_id,))
        cur = conn.execute(
            "INSERT INTO user_locations(user_id, name, address, latitude, longitude, is_default, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, name, address, latitude, longitude, 1 if is_default else 0, now),
        )
        conn.commit()
        return cur.lastrowid


def list_locations(user_id: int) -> list:
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT * FROM user_locations WHERE user_id=? "
            "ORDER BY is_default DESC, created_at DESC",
            (user_id,),
        )
        return [dict(r) for r in cur.fetchall()]


def delete_location(loc_id: int, user_id: int):
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM user_locations WHERE id=? AND user_id=?", (loc_id, user_id)
        )
        conn.commit()


def set_default_location(loc_id: int, user_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE user_locations SET is_default=0 WHERE user_id=?", (user_id,))
        conn.execute(
            "UPDATE user_locations SET is_default=1 WHERE id=? AND user_id=?", (loc_id, user_id)
        )
        conn.commit()


# ==================== user_subscriptions(订阅授权) ====================

def upsert_subscription(user_id: int, template_id: str, scene: str = None):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO user_subscriptions(user_id, template_id, scene, authorized_at, status) "
            "VALUES (?, ?, ?, ?, 'authorized') "
            "ON CONFLICT(user_id, template_id) DO UPDATE SET "
            "scene=excluded.scene, authorized_at=excluded.authorized_at, status='authorized'",
            (user_id, template_id, scene, now),
        )
        conn.commit()


# ==================== reminders(提醒) ====================

def create_reminder(user_id: int, template_id: str, data_json: str, scheduled_at: str) -> int:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO reminders(user_id, template_id, data_json, status, scheduled_at, created_at) "
            "VALUES (?, ?, ?, 'scheduled', ?, ?)",
            (user_id, template_id, data_json, scheduled_at, now),
        )
        conn.commit()
        return cur.lastrowid


def list_reminders(user_id: int) -> list:
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT * FROM reminders WHERE user_id=? ORDER BY scheduled_at DESC", (user_id,)
        )
        return [dict(r) for r in cur.fetchall()]


def mark_reminder_sent(reminder_id: int):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            "UPDATE reminders SET status='sent', sent_at=? WHERE id=?", (now, reminder_id)
        )
        conn.commit()


def mark_reminder_failed(reminder_id: int, reason: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE reminders SET status='failed', fail_reason=? WHERE id=?", (reason, reminder_id)
        )
        conn.commit()


# ==================== family_members(家庭成员) ====================
# 业务字段由迁移 v9 补充:member_openid / member_user_id / phone / can_view_status /
# emergency_contact / notify_on_emergency / address_shared / invite_token /
# invite_status / bound_at / updated_at。

def add_family_member(user_id: int, member_name: str, relationship: str = None,
                      gender: str = None, birth_date: str = None, phone: str = None,
                      member_openid: str = None, member_user_id: int = None,
                      wx_nickname: str = None,
                      can_view_status: bool = True, emergency_contact: bool = False,
                      notify_on_emergency: bool = True, address_shared: bool = True,
                      invite_token: str = None, invite_status: str = "pending") -> int:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO family_members("
            "user_id, member_name, relationship, gender, birth_date, phone, "
            "member_openid, member_user_id, wx_nickname, can_view_status, emergency_contact, "
            "notify_on_emergency, address_shared, invite_token, invite_status, "
            "created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                user_id, member_name, relationship, gender, birth_date, phone,
                member_openid, member_user_id, wx_nickname,
                1 if can_view_status else 0,
                1 if emergency_contact else 0,
                1 if notify_on_emergency else 0,
                1 if address_shared else 0,
                invite_token, invite_status, now, now,
            ),
        )
        conn.commit()
        return cur.lastrowid


def list_family_members(user_id: int) -> list:
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT * FROM family_members WHERE user_id=? ORDER BY emergency_contact DESC, created_at ASC",
            (user_id,),
        )
        return [dict(r) for r in cur.fetchall()]


def get_family_member(member_id: int, user_id: int) -> Optional[dict]:
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT * FROM family_members WHERE id=? AND user_id=?", (member_id, user_id)
        )
        row = cur.fetchone()
        return dict(row) if row else None


def get_family_member_by_token(token: str) -> Optional[dict]:
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT * FROM family_members WHERE invite_token=?", (token,)
        )
        row = cur.fetchone()
        return dict(row) if row else None


def update_family_member(member_id: int, user_id: int, **fields) -> bool:
    allowed = {
        "member_name", "relationship", "gender", "birth_date", "phone",
        "member_openid", "member_user_id", "wx_nickname",
        "can_view_status", "emergency_contact",
        "notify_on_emergency", "address_shared", "invite_status",
    }
    sets, params = [], []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k in ("can_view_status", "emergency_contact", "notify_on_emergency", "address_shared"):
            v = 1 if v else 0
        sets.append(f"{k}=?")
        params.append(v)
    if not sets:
        return False
    params.append(member_id)
    params.append(user_id)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            f"UPDATE family_members SET {', '.join(sets)}, updated_at=? "
            f"WHERE id=? AND user_id=?",
            [now, *params],
        )
        conn.commit()
    return True


def bind_family_member(token: str, member_openid: str, member_user_id: int = None,
                       wx_nickname: str = None) -> Optional[dict]:
    """家庭成员接受邀请:把其微信号/账号绑定到邀请记录,状态置为 bound。"""
    member = get_family_member_by_token(token)
    if not member:
        return None
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            "UPDATE family_members SET member_openid=?, member_user_id=?, wx_nickname=?, "
            "invite_status='bound', bound_at=?, updated_at=? WHERE invite_token=?",
            (member_openid, member_user_id, wx_nickname, now, now, token),
        )
        conn.commit()
    return get_family_member_by_token(token)


def delete_family_member(member_id: int, user_id: int):
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM family_members WHERE id=? AND user_id=?", (member_id, user_id)
        )
        conn.commit()


def list_emergency_contacts(user_id: int) -> list:
    """该用户勾选「重大情况推送」且**已完成绑定**的家庭成员(推送目标)。

    必须同时要求 invite_status='bound':pending 记录虽然可以开启 notify_on_emergency
    (默认就是 1),但它还没有 member_openid,把它们算进「应送达人数」会让
    「已通知 2/3 位家人」里的分母永远是虚的。
    """
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT * FROM family_members "
            "WHERE user_id=? AND notify_on_emergency=1 AND invite_status='bound' "
            "ORDER BY emergency_contact DESC, created_at ASC",
            (user_id,),
        )
        return [dict(r) for r in cur.fetchall()]


# ==================== emergency_events(紧急求助事件) ====================
# 表由迁移 v14 建立。症状/原文由 service 层加密后写入(symptom_enc / emergency_text_enc)。

def add_emergency_event(
    user_id: int,
    *,
    trigger_source: str = "page",
    symptom_enc: str = None,
    emergency_text_enc: str = None,
    latitude: float = None,
    longitude: float = None,
    address: str = None,
    target_count: int = 0,
    delivered_count: int = 0,
    failed_count: int = 0,
    skipped_count: int = 0,
    sms_count: int = 0,
    channel_summary: str = None,
    dedupe_key: str = None,
) -> int:
    """写入一条紧急求助事件,返回 event_id。

    dedupe_key 上有唯一索引:并发重复触发时后到者会抛 IntegrityError,
    由 service 层捕获并转成「已去重」响应(这是跨进程也有效的幂等,不靠内存)。
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO emergency_events("
            "user_id, trigger_source, symptom_enc, emergency_text_enc, "
            "latitude, longitude, address, target_count, delivered_count, "
            "failed_count, skipped_count, sms_count, channel_summary, dedupe_key, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                user_id, trigger_source, symptom_enc, emergency_text_enc,
                latitude, longitude, address, target_count, delivered_count,
                failed_count, skipped_count, sms_count, channel_summary, dedupe_key, now,
            ),
        )
        conn.commit()
        return cur.lastrowid


def get_emergency_event(event_id: int, user_id: int) -> Optional[dict]:
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT * FROM emergency_events WHERE id=? AND user_id=?", (event_id, user_id)
        )
        row = cur.fetchone()
        return dict(row) if row else None


def get_emergency_event_by_dedupe(dedupe_key: str) -> Optional[dict]:
    """按幂等键回查(无 user_id 作用域:键本身已含 user_id,仅供服务层内部使用)。"""
    if not dedupe_key:
        return None
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT * FROM emergency_events WHERE dedupe_key=?", (dedupe_key,)
        )
        row = cur.fetchone()
        return dict(row) if row else None


def count_emergency_events_since(user_id: int, since: str) -> int:
    """某时间点之后的事件数(小时配额用)。"""
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT COUNT(1) AS c FROM emergency_events WHERE user_id=? AND created_at>=?",
            (user_id, since),
        )
        return int((cur.fetchone() or {})["c"] or 0)


def sum_sms_count_since(user_id: int, since: str) -> int:
    """某时间点之后累计发出的短信条数(短信小时限流用)。"""
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT COALESCE(SUM(sms_count), 0) AS c FROM emergency_events "
            "WHERE user_id=? AND created_at>=?",
            (user_id, since),
        )
        return int((cur.fetchone() or {})["c"] or 0)


def get_latest_record(user_id: int) -> Optional[dict]:
    """用户最近一条就诊记录(供家庭成员查看用户状态)。"""
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT visit_date, chief_complaint_preview, diagnosis, full_report, created_at "
            "FROM patients_info WHERE user_id=? ORDER BY created_at DESC LIMIT 1",
            (user_id,),
        )
        row = cur.fetchone()
        return dict(row) if row else None


# ==================== medication_plans(用药方案) ====================
# 表由迁移 v15 建立。drug_name_enc / instructions_enc 由 service 层加密,
# drug_name_preview 为明文截断(列表展示与关键词检索用)。
# 所有查询强制 user_id 作用域;软删(status='deleted')的记录默认不出现在列表中。

_PLAN_UPDATABLE_FIELDS = {
    "drug_name_enc", "drug_name_preview", "dosage_value", "dosage_unit",
    "frequency_type", "times_json", "weekdays_json", "interval_days",
    "meal_relation", "start_date", "end_date", "instructions_enc",
    "status", "reminder_enabled", "paused_at", "finished_at", "deleted_at",
}


def create_medication_plan(user_id: int, data: dict) -> int:
    """新建用药方案,返回 plan_id。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO medication_plans(
                user_id, drug_name_enc, drug_name_preview, dosage_value, dosage_unit,
                frequency_type, times_json, weekdays_json, interval_days, meal_relation,
                start_date, end_date, instructions_enc, status, reminder_enabled,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                data["drug_name_enc"],
                data["drug_name_preview"],
                data.get("dosage_value"),
                data.get("dosage_unit"),
                data.get("frequency_type", "daily"),
                data.get("times_json", "[]"),
                data.get("weekdays_json", "[]"),
                int(data.get("interval_days") or 1),
                data.get("meal_relation", "none"),
                data["start_date"],
                data.get("end_date"),
                data.get("instructions_enc"),
                data.get("status", "active"),
                1 if data.get("reminder_enabled", True) else 0,
                now,
                now,
            ),
        )
        conn.commit()
        return cur.lastrowid


def list_medication_plans(user_id: int, status: str = None, keyword: str = None,
                          page: int = 1, size: int = 20) -> tuple:
    """分页列出用药方案(默认排除已删除)。

    status 显式传 'all' 时返回除已删除外的全部;传具体状态则精确过滤。
    Returns: (items, total)
    """
    where = ["user_id=?"]
    params: list = [user_id]
    if status and status != "all":
        where.append("status=?")
        params.append(status)
    else:
        where.append("status<>'deleted'")
    if keyword:
        where.append("drug_name_preview LIKE ?")
        params.append(f"%{keyword.strip()}%")
    where_sql = " AND ".join(where)
    page = max(1, int(page or 1))
    size = max(1, min(int(size or 20), 100))
    offset = (page - 1) * size
    with get_conn() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM medication_plans WHERE {where_sql}", params
        ).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM medication_plans WHERE {where_sql} "
            f"ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END, "
            f"updated_at DESC, id DESC LIMIT ? OFFSET ?",
            params + [size, offset],
        ).fetchall()
        return [dict(r) for r in rows], total


def list_active_medication_plans(user_id: int) -> list:
    """列出该用户全部进行中/已暂停的方案(待办计算与提醒生成用,不分页)。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM medication_plans WHERE user_id=? AND status IN ('active','paused') "
            "ORDER BY updated_at DESC, id DESC",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_medication_plan(plan_id: int, user_id: int, include_deleted: bool = False) -> Optional[dict]:
    """获取单个方案(强制 user_id 作用域,防越权)。"""
    sql = "SELECT * FROM medication_plans WHERE id=? AND user_id=?"
    if not include_deleted:
        sql += " AND status<>'deleted'"
    with get_conn() as conn:
        row = conn.execute(sql, (plan_id, user_id)).fetchone()
        return dict(row) if row else None


def update_medication_plan(plan_id: int, user_id: int, fields: dict) -> bool:
    """按白名单增量更新方案。返回是否有字段被更新。"""
    sets, params = [], []
    for k, v in fields.items():
        if k not in _PLAN_UPDATABLE_FIELDS:
            continue
        if k == "reminder_enabled":
            v = 1 if v else 0
        sets.append(f"{k}=?")
        params.append(v)
    if not sets:
        return False
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            f"UPDATE medication_plans SET {', '.join(sets)}, updated_at=? WHERE id=? AND user_id=?",
            [*params, now, plan_id, user_id],
        )
        conn.commit()
    return True


def count_medication_plans_by_status(user_id: int) -> dict:
    """各状态方案数量(概览卡片用)。已删除不计入。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS c FROM medication_plans "
            "WHERE user_id=? AND status<>'deleted' GROUP BY status",
            (user_id,),
        ).fetchall()
    out = {"active": 0, "paused": 0, "finished": 0, "total": 0}
    for r in rows:
        out[r["status"]] = int(r["c"])
        out["total"] += int(r["c"])
    return out


# ==================== medication_logs(用药记录) ====================

def upsert_medication_log(user_id: int, plan_id: int, plan_date: str, plan_time: str,
                          action: str, dosage_value: float = None, dosage_unit: str = None,
                          note_enc: str = None) -> int:
    """写入/覆盖一条服药记录(同一 user+plan+date+time 唯一条目)。

    幂等:重复打卡同一时点只更新结论,不产生第二条记录 ——
    否则「今日完成率」会被重复点击放大。
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO medication_logs(
                user_id, plan_id, plan_date, plan_time, action,
                dosage_value, dosage_unit, note_enc, recorded_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, plan_id, plan_date, plan_time) DO UPDATE SET
                action=excluded.action,
                dosage_value=excluded.dosage_value,
                dosage_unit=excluded.dosage_unit,
                note_enc=excluded.note_enc,
                recorded_at=excluded.recorded_at
            """,
            (user_id, plan_id, plan_date, plan_time, action,
             dosage_value, dosage_unit, note_enc, now, now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id FROM medication_logs WHERE user_id=? AND plan_id=? AND plan_date=? AND plan_time=?",
            (user_id, plan_id, plan_date, plan_time),
        ).fetchone()
        return int(row["id"]) if row else 0


def list_medication_logs(user_id: int, plan_id: int = None, start: str = None,
                         end: str = None, page: int = 1, size: int = 20) -> tuple:
    """分页查询用药记录(按计划日期倒序)。Returns: (items, total)"""
    where = ["user_id=?"]
    params: list = [user_id]
    if plan_id:
        where.append("plan_id=?")
        params.append(plan_id)
    if start:
        where.append("plan_date>=?")
        params.append(start)
    if end:
        where.append("plan_date<=?")
        params.append(end)
    where_sql = " AND ".join(where)
    page = max(1, int(page or 1))
    size = max(1, min(int(size or 20), 100))
    offset = (page - 1) * size
    with get_conn() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM medication_logs WHERE {where_sql}", params
        ).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM medication_logs WHERE {where_sql} "
            f"ORDER BY plan_date DESC, plan_time DESC, id DESC LIMIT ? OFFSET ?",
            params + [size, offset],
        ).fetchall()
        return [dict(r) for r in rows], total


def list_medication_logs_in_range(user_id: int, start: str, end: str) -> list:
    """读取某日期区间的全部记录(待办合并与完成率统计用,不分页)。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM medication_logs WHERE user_id=? AND plan_date>=? AND plan_date<=? "
            "ORDER BY plan_date ASC, plan_time ASC",
            (user_id, start, end),
        ).fetchall()
        return [dict(r) for r in rows]


def get_medication_log(log_id: int, user_id: int) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM medication_logs WHERE id=? AND user_id=?", (log_id, user_id)
        ).fetchone()
        return dict(row) if row else None


def find_medication_log(user_id: int, plan_id: int, plan_date: str, plan_time: str) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM medication_logs WHERE user_id=? AND plan_id=? AND plan_date=? AND plan_time=?",
            (user_id, plan_id, plan_date, plan_time),
        ).fetchone()
        return dict(row) if row else None


def delete_medication_log(log_id: int, user_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM medication_logs WHERE id=? AND user_id=?", (log_id, user_id)
        )
        conn.commit()
        return cur.rowcount > 0


def delete_medication_logs_of_plan(plan_id: int, user_id: int):
    """方案被删除时清理其记录(FK 已级联,此函数用于显式场景/兜底)。"""
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM medication_logs WHERE plan_id=? AND user_id=?", (plan_id, user_id)
        )
        conn.commit()


# ==================== medication_reminders(提醒任务) ====================

def ensure_medication_reminders(rows: list) -> int:
    """批量写入提醒任务(幂等:同 plan+date+time 已存在则忽略),返回新增条数。

    只生成不存在的时点,已有记录(含已发送)不受影响 ——
    因此每天补生成时可以安全重跑。
    """
    if not rows:
        return 0
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    inserted = 0
    with get_conn() as conn:
        for r in rows:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO medication_reminders(
                    user_id, plan_id, plan_date, plan_time, scheduled_at,
                    channel, status, attempts, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?)
                """,
                (
                    r["user_id"], r["plan_id"], r["plan_date"], r["plan_time"],
                    r["scheduled_at"], r.get("channel", "inapp"), now,
                ),
            )
            inserted += cur.rowcount
        conn.commit()
    return inserted


def list_due_medication_reminders(now_str: str, limit: int = 50, user_id: int = None) -> list:
    """取到期未发送的任务。

    user_id 为 None 时跨用户扫描(仅供后台调度器内部使用);
    传 user_id 时只取该用户的(供「手动补发我的提醒」端点使用)。
    调用方不得把跨用户结果直接返回给客户端。
    """
    sql = "SELECT * FROM medication_reminders WHERE status='pending' AND scheduled_at<=?"
    params: list = [now_str]
    if user_id is not None:
        sql += " AND user_id=?"
        params.append(int(user_id))
    sql += " ORDER BY scheduled_at ASC LIMIT ?"
    params.append(max(1, min(int(limit or 50), 200)))
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


def mark_medication_reminder_sent(reminder_id: int, channel: str = None):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        if channel:
            conn.execute(
                "UPDATE medication_reminders SET status='sent', sent_at=?, attempts=attempts+1, "
                "channel=? WHERE id=?",
                (now, channel, reminder_id),
            )
        else:
            conn.execute(
                "UPDATE medication_reminders SET status='sent', sent_at=?, attempts=attempts+1 "
                "WHERE id=?",
                (now, reminder_id),
            )
        conn.commit()


def mark_medication_reminder_failed(reminder_id: int, reason: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE medication_reminders SET status='failed', attempts=attempts+1, fail_reason=? "
            "WHERE id=?",
            (reason[:200], reminder_id),
        )
        conn.commit()


def set_medication_reminder_status(reminder_id: int, status: str, reason: str = None):
    """把提醒任务置为指定状态(sent / failed / cancelled / pending)。

    与 mark_* 系列的区别:这里保留 attempts 计数语义,仅用于「无需发送」的
    终态(已打卡、方案失效),避免把这类情况计成发送失败而污染失败率。
    """
    with get_conn() as conn:
        conn.execute(
            "UPDATE medication_reminders SET status=?, fail_reason=? WHERE id=?",
            (status, (reason[:200] if reason else None), reminder_id),
        )
        conn.commit()


def cancel_medication_reminders(plan_id: int, user_id: int, from_date: str = None):
    """取消某方案未发送的提醒(暂停/结束/删除/改时间时调用)。

    from_date 给定时只取消该日期及之后的,已过期的历史任务保持原状,
    避免「昨天没发出去的 pending」被误标记为 cancelled 而丢失排障线索。
    """
    sql = "UPDATE medication_reminders SET status='cancelled' WHERE plan_id=? AND user_id=? AND status='pending'"
    params: list = [plan_id, user_id]
    if from_date:
        sql += " AND plan_date>=?"
        params.append(from_date)
    with get_conn() as conn:
        conn.execute(sql, params)
        conn.commit()


def count_medication_reminders(user_id: int, status: str = None) -> int:
    sql = "SELECT COUNT(*) AS c FROM medication_reminders WHERE user_id=?"
    params: list = [user_id]
    if status:
        sql += " AND status=?"
        params.append(status)
    with get_conn() as conn:
        return int(conn.execute(sql, params).fetchone()["c"])
