"""
用药管理服务 - 方案的增删改查 / 今日待办计算 / 打卡记录 / 提醒排程

设计要点(与项目既有约定一致):
1. user_id 作用域:所有入口都以当前登录用户为主键,DAO 层再强制过滤一次,
   避免任何「知道 plan_id 就能读别人用药方案」的越权。
2. 字段级加密:药名、用法备注、记录备注属健康敏感信息,走 crypto.encrypt_field;
   同时保留 drug_name_preview(明文前若干字)供列表展示与关键词检索 ——
   密文无法 SQL LIKE,与 patients_info.chief_complaint_preview 的处理一致。
3. 待办不落库:某天该吃几次、吃没吃,由「方案 + 记录」实时算出。
   只有提醒任务落库(medication_reminders),因为它需要被后台调度器游标式扫描。
4. 改方案不回溯:编辑只影响「今天及以后」的待办与提醒,
   已经发生的记录一律保留 —— 否则用户改一次剂量,历史依从性统计就全废了。
5. 提醒双通道:
   - 站内待办(inapp):不依赖任何微信模板,永远可用,是本功能的可靠底座;
   - 微信订阅(wx_subscribe):仅在后台申请到模板后才启用。
   未配置模板时不假装「已推送」,任务直接以 inapp 通道标记完成。
"""

import json
import logging
import threading
from datetime import date, datetime, timedelta
from typing import Optional

import config
from app.core import crypto
from app.db import repositories
from app.services import subscribe_service

logger = logging.getLogger(__name__)

# ==================== 取值域(与前端文案一一对应) ====================

FREQUENCY_TYPES = ("daily", "every_n_days", "weekly", "as_needed")
MEAL_RELATIONS = ("before", "after", "with", "none")
LOG_ACTIONS = ("taken", "skipped")
PLAN_STATUSES = ("active", "paused", "finished")
DOSAGE_UNITS = ("片", "粒", "袋", "支", "ml", "mg", "g", "滴", "喷", "单位", "勺")

FREQUENCY_LABELS = {
    "daily": "每天",
    "every_n_days": "隔 N 天",
    "weekly": "每周指定日",
    "as_needed": "按需服用",
}
MEAL_LABELS = {"before": "饭前", "after": "饭后", "with": "随餐", "none": "不限"}
ACTION_LABELS = {"taken": "已服", "skipped": "跳过"}

# 今日待办/记录的状态
STATUS_PENDING = "pending"     # 未到点,待服
STATUS_DONE = "taken"          # 已打卡服用
STATUS_SKIPPED = "skipped"     # 主动跳过
STATUS_OVERDUE = "overdue"     # 今天已过点但未记录
STATUS_MISSED = "missed"       # 历史日期未记录(漏服)

# 订阅消息场景名
MEDICATION_SCENE = "medication_reminder"

# 订阅消息模板字段映射:不同账号申请的模板字段名不同(thing1/time2/…),
# 无法硬编码。默认给出常见组合,可通过环境变量 MEDICATION_SUBSCRIBE_FIELDS 覆盖。
# 键固定为 drug/time/tip,值为该模板里对应的字段名。
_DEFAULT_FIELD_MAP = {"drug": "thing1", "time": "time2", "tip": "thing3"}

# 「补排提醒」节流:同一用户每个自然日只补排一次。
# 待办是 GET 高频接口,每次都跑一遍 INSERT OR IGNORE 虽幂等,但没必要抢写锁。
_SYNCED_ON: dict = {}
_SYNCED_LOCK = threading.Lock()


class MedicationValidationError(ValueError):
    """用药相关入参不合法。router 层统一转 400,避免把校验细节泄露成 500。"""


# ==================== 基础工具 ====================

def _now() -> datetime:
    return datetime.now()


def _today() -> date:
    return _now().date()


def _fmt_date(d: date) -> str:
    return d.strftime("%Y-%m-%d")


def _fmt_dt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def parse_date(value: str, field: str = "日期") -> date:
    """解析 YYYY-MM-DD。空值或格式错误抛 MedicationValidationError。"""
    if not value:
        raise MedicationValidationError(f"{field}不能为空")
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError:
        raise MedicationValidationError(f"{field}格式应为 YYYY-MM-DD:{value}")


def parse_time(value: str) -> str:
    """校验并归一化 HH:MM(补零)。返回标准两位小时/分钟字符串。"""
    if not value:
        raise MedicationValidationError("服药时间不能为空")
    raw = str(value).strip()
    try:
        t = datetime.strptime(raw, "%H:%M")
    except ValueError:
        raise MedicationValidationError(f"服药时间格式应为 HH:MM:{raw}")
    return t.strftime("%H:%M")


def normalize_times(times) -> list:
    """去重 + 按时间升序。空列表在非 as_needed 场景由调用方判定为错误。"""
    if not times:
        return []
    out = sorted({parse_time(t) for t in times if str(t or "").strip()})
    return out


def normalize_weekdays(weekdays) -> list:
    """校验 1-7(1=周一),去重升序。"""
    out = set()
    for w in weekdays or []:
        try:
            n = int(w)
        except (TypeError, ValueError):
            raise MedicationValidationError(f"星期取值不合法:{w}")
        if n < 1 or n > 7:
            raise MedicationValidationError(f"星期应为 1-7(1=周一):{n}")
        out.add(n)
    return sorted(out)


def _json_list(raw) -> list:
    """安全解析 JSON 数组列(坏数据按空数组处理,不让整行 500)。"""
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else []
    except (TypeError, ValueError):
        logger.warning(f"[medication] JSON 列解析失败,按空处理: {raw!r}")
        return []


def _truthy(v) -> bool:
    return bool(int(v)) if isinstance(v, (int, float)) else bool(v)


# ==================== 频率判定(纯函数,便于单测) ====================

def plan_occurs_on(plan: dict, day: date) -> bool:
    """判断某方案在指定日期是否「应该服药」。

    规则:
      daily        —— 起始日之后每天(受 end_date 约束)
      every_n_days —— 从起始日起每 N 天命中一次(起始日当天必命中)
      weekly       —— 星期几命中 weekdays
      as_needed    —— 永不自动排程(按需,不产生提醒与待办)
    边界:早于 start_date、晚于 end_date 一律不命中。
    """
    freq = (plan.get("frequency_type") or "daily").strip()
    start_raw = plan.get("start_date")
    if not start_raw:
        return False
    try:
        start = parse_date(start_raw, "开始日期")
    except MedicationValidationError:
        return False
    if day < start:
        return False
    end_raw = plan.get("end_date")
    if end_raw:
        try:
            if day > parse_date(end_raw, "结束日期"):
                return False
        except MedicationValidationError:
            return False

    if freq == "as_needed":
        return False
    if freq == "daily":
        return True
    if freq == "every_n_days":
        n = int(plan.get("interval_days") or 1)
        n = max(1, n)
        # (day - start).days 在 start 当天为 0,0 % n == 0 → 当天必命中
        return (day - start).days % n == 0
    if freq == "weekly":
        wds = _json_list(plan.get("weekdays_json"))
        try:
            wds = [int(w) for w in wds]
        except (TypeError, ValueError):
            return False
        return day.isoweekday() in wds
    return False


def plan_times(plan: dict) -> list:
    """方案的每日服药时点(已排序去重)。"""
    raw = _json_list(plan.get("times_json"))
    try:
        return normalize_times(raw)
    except MedicationValidationError:
        return []


def build_day_slots(plan: dict, day: date) -> list:
    """某方案在某天的全部计划时点。不命中的日期返回空列表。"""
    if not plan_occurs_on(plan, day):
        return []
    return [{"plan_date": _fmt_date(day), "plan_time": t} for t in plan_times(plan)]


def next_dose_at(plan: dict, from_dt: datetime = None, lookahead_days: int = 30) -> Optional[dict]:
    """计算下一次服药时点(供详情页/列表页展示「下次 今天 20:00」)。

    找不到(方案结束/按需/时点为空)返回 None。
    """
    from_dt = from_dt or _now()
    freq = (plan.get("frequency_type") or "daily").strip()
    if freq == "as_needed":
        return None
    times = plan_times(plan)
    if not times:
        return None
    for offset in range(0, max(1, lookahead_days) + 1):
        day = from_dt.date() + timedelta(days=offset)
        if not plan_occurs_on(plan, day):
            continue
        for t in times:
            hh, mm = t.split(":")
            slot = datetime(day.year, day.month, day.day, int(hh), int(mm))
            if slot >= from_dt:
                return {"plan_date": _fmt_date(day), "plan_time": t, "at": _fmt_dt(slot)}
    return None


# ==================== 序列化 ====================

def _decrypt(user_id: int, value) -> str:
    """解密并兜底:解密失败返回空串(参见 crypto.decrypt_field 的容错)。"""
    if not value:
        return ""
    try:
        return crypto.decrypt_field(user_id, value) or ""
    except Exception as e:  # 单字段失败不应阻断整行
        logger.error(f"[medication] 解密失败: {e}")
        return ""


def _drug_name(user_id: int, row: dict) -> str:
    name = _decrypt(user_id, row.get("drug_name_enc"))
    if name:
        return name
    # 解密失败时退回明文预览,至少让列表不出现空白项
    return row.get("drug_name_preview") or ""


def _preview(name: str, limit: int = 20) -> str:
    text = (name or "").strip()
    return text[:limit]


def to_public_plan(user_id: int, row: dict, now: datetime = None) -> dict:
    """DB 行 → 前端结构(解密 + 附加派生字段),不暴露 _enc 列。"""
    if not row:
        return {}
    now = now or _now()
    freq = row.get("frequency_type") or "daily"
    times = plan_times(row)
    wds = []
    try:
        wds = [int(w) for w in _json_list(row.get("weekdays_json"))]
    except (TypeError, ValueError):
        wds = []
    status = row.get("status") or "active"
    out = {
        "id": row["id"],
        "drug_name": _drug_name(user_id, row),
        "dosage_value": row.get("dosage_value"),
        "dosage_unit": row.get("dosage_unit") or "",
        "dosage_text": _dosage_text(row.get("dosage_value"), row.get("dosage_unit")),
        "frequency_type": freq,
        "frequency_label": FREQUENCY_LABELS.get(freq, freq),
        "frequency_text": _frequency_text(freq, row, times, wds),
        "times": times,
        "weekdays": wds,
        "interval_days": int(row.get("interval_days") or 1),
        "meal_relation": row.get("meal_relation") or "none",
        "meal_label": MEAL_LABELS.get(row.get("meal_relation") or "none", "不限"),
        "start_date": row.get("start_date"),
        "end_date": row.get("end_date"),
        "instructions": _decrypt(user_id, row.get("instructions_enc")),
        "status": status,
        "reminder_enabled": _truthy(row.get("reminder_enabled")),
        "paused_at": row.get("paused_at"),
        "finished_at": row.get("finished_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }
    # 派生:仅进行中的方案展示「下次服药」与「今日次数」
    out["today_slots"] = len(build_day_slots(row, now.date())) if status == "active" else 0
    out["next_dose"] = next_dose_at(row, now) if status == "active" else None
    return out


def _dosage_text(value, unit) -> str:
    if value is None or value == "":
        return unit or ""
    # 1.0 → "1",1.5 → "1.5":避免前端显示 "1.0 片"
    try:
        f = float(value)
        num = int(f) if abs(f - int(f)) < 1e-9 else f
    except (TypeError, ValueError):
        num = value
    return f"{num}{unit or ''}"


def _frequency_text(freq: str, row: dict, times: list, weekdays: list) -> str:
    if freq == "as_needed":
        return "按需服用"
    if not times:
        return "未设置时间"
    slot_text = "、".join(times)
    if freq == "daily":
        return f"每天 {len(times)} 次 · {slot_text}"
    if freq == "every_n_days":
        n = int(row.get("interval_days") or 1)
        return f"每 {n} 天 {len(times)} 次 · {slot_text}"
    if freq == "weekly":
        names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
        days = "、".join(names[w - 1] for w in weekdays if 1 <= w <= 7)
        return f"每周 {days or '未选'} · {slot_text}"
    return slot_text


def _public_log(user_id: int, row: dict) -> dict:
    return {
        "id": row["id"],
        "plan_id": row["plan_id"],
        "plan_date": row["plan_date"],
        "plan_time": row["plan_time"],
        "action": row["action"],
        "action_label": ACTION_LABELS.get(row["action"], row["action"]),
        "dosage_value": row.get("dosage_value"),
        "dosage_unit": row.get("dosage_unit") or "",
        "dosage_text": _dosage_text(row.get("dosage_value"), row.get("dosage_unit")),
        "note": _decrypt(user_id, row.get("note_enc")),
        "recorded_at": row.get("recorded_at"),
    }


# ==================== 入参归一化 ====================

def _normalize_plan_payload(payload: dict, base: dict = None) -> dict:
    """把创建/编辑入参合并成一个校验过的、可直接写库的字段字典。

    base 为 None 表示创建;否则为编辑(在旧值基础上覆盖显式传入的字段)。
    校验集中在 _validate_rules 里,任何非法组合都在写库前拒绝。
    """
    base = base or {}
    out = dict(base)

    # 药名
    if "drug_name" in payload and payload["drug_name"] is not None:
        name = str(payload["drug_name"]).strip()
        if not name:
            raise MedicationValidationError("药品名称不能为空")
        if len(name) > 60:
            raise MedicationValidationError("药品名称过长(最多 60 字)")
        out["drug_name"] = name

    # 剂量
    if "dosage_value" in payload:
        v = payload["dosage_value"]
        if v is None or v == "":
            out["dosage_value"] = None
        else:
            try:
                f = float(v)
            except (TypeError, ValueError):
                raise MedicationValidationError(f"剂量数值不合法:{v}")
            if f < 0:
                raise MedicationValidationError("剂量不能为负数")
            out["dosage_value"] = f
    if "dosage_unit" in payload:
        unit = (payload.get("dosage_unit") or "").strip()
        if unit and unit not in DOSAGE_UNITS:
            raise MedicationValidationError(f"剂量单位不支持:{unit}")
        out["dosage_unit"] = unit or None

    # 频率
    if "frequency_type" in payload and payload.get("frequency_type"):
        freq = str(payload["frequency_type"]).strip()
        if freq not in FREQUENCY_TYPES:
            raise MedicationValidationError(f"服药频率不支持:{freq}")
        out["frequency_type"] = freq
    if "times" in payload:
        out["times"] = normalize_times(payload.get("times"))
    if "weekdays" in payload:
        out["weekdays"] = normalize_weekdays(payload.get("weekdays"))
    if "interval_days" in payload:
        n = payload.get("interval_days")
        try:
            n = int(n)
        except (TypeError, ValueError):
            raise MedicationValidationError(f"间隔天数不合法:{n}")
        if n < 1 or n > 90:
            raise MedicationValidationError("间隔天数应在 1-90 之间")
        out["interval_days"] = n
    if "meal_relation" in payload and payload.get("meal_relation"):
        meal = str(payload["meal_relation"]).strip()
        if meal not in MEAL_RELATIONS:
            raise MedicationValidationError(f"服药与进餐关系不支持:{meal}")
        out["meal_relation"] = meal

    # 日期
    if "start_date" in payload:
        sd = payload.get("start_date")
        out["start_date"] = _fmt_date(parse_date(sd, "开始日期")) if sd else _fmt_date(_today())
    if "end_date" in payload:
        ed = payload.get("end_date")
        out["end_date"] = _fmt_date(parse_date(ed, "结束日期")) if ed else None

    # 备注
    if "instructions" in payload:
        note = (payload.get("instructions") or "").strip()
        if len(note) > 200:
            raise MedicationValidationError("用法备注过长(最多 200 字)")
        out["instructions"] = note or None

    if "reminder_enabled" in payload and payload["reminder_enabled"] is not None:
        out["reminder_enabled"] = bool(payload["reminder_enabled"])

    _validate_rules(out)
    return out


def _validate_rules(p: dict):
    """跨字段校验:频率与时间/星期的组合必须自洽。"""
    if not p.get("drug_name"):
        raise MedicationValidationError("药品名称不能为空")

    freq = p.get("frequency_type") or "daily"
    times = p.get("times") or []
    weekdays = p.get("weekdays") or []

    if freq != "as_needed":
        if not times:
            raise MedicationValidationError("请至少设置一个服药时间")
        if len(times) > 8:
            raise MedicationValidationError("每天服药时点最多 8 个")
    if freq == "weekly" and not weekdays:
        raise MedicationValidationError("每周服药需选择至少一个星期")
    if freq == "every_n_days" and int(p.get("interval_days") or 1) < 1:
        raise MedicationValidationError("间隔天数至少为 1")

    sd = p.get("start_date")
    ed = p.get("end_date")
    if sd and ed:
        if parse_date(ed, "结束日期") < parse_date(sd, "开始日期"):
            raise MedicationValidationError("结束日期不能早于开始日期")


# ==================== 方案 CRUD ====================

def create_plan(user_id: int, req) -> dict:
    """创建用药方案;创建成功后立即排入提醒队列。"""
    payload = req.model_dump(exclude_unset=False)
    data = _normalize_plan_payload(payload)
    name = data["drug_name"]

    row = {
        "drug_name_enc": crypto.encrypt_field(user_id, name),
        "drug_name_preview": _preview(name),
        "dosage_value": data.get("dosage_value"),
        "dosage_unit": data.get("dosage_unit"),
        "frequency_type": data.get("frequency_type") or "daily",
        "times_json": json.dumps(data.get("times") or [], ensure_ascii=False),
        "weekdays_json": json.dumps(data.get("weekdays") or [], ensure_ascii=False),
        "interval_days": int(data.get("interval_days") or 1),
        "meal_relation": data.get("meal_relation") or "none",
        "start_date": data.get("start_date") or _fmt_date(_today()),
        "end_date": data.get("end_date"),
        "instructions_enc": crypto.encrypt_field(user_id, data.get("instructions")),
        "status": "active",
        "reminder_enabled": data.get("reminder_enabled", True),
    }
    plan_id = repositories.create_medication_plan(user_id, row)
    stored = repositories.get_medication_plan(plan_id, user_id)
    sync_reminders(user_id, stored)
    logger.info(f"[medication] 用户 {user_id} 创建用药方案 #{plan_id}")
    return to_public_plan(user_id, stored)


def update_plan(user_id: int, plan_id: int, req) -> dict:
    """编辑方案。

    只更新显式传入的字段(model_dump(exclude_unset=True)),
    因此 PATCH 语义下「不想改 times」不必把原值回传。
    频率/时间/日期变更后:取消今天及以后未发送的提醒,并按新配置重排;
    历史记录一律保留,不做回溯。
    """
    stored = repositories.get_medication_plan(plan_id, user_id)
    if not stored:
        raise LookupError("用药方案不存在")

    payload = req.model_dump(exclude_unset=True)
    merged = {
        "drug_name": _drug_name(user_id, stored),
        "dosage_value": stored.get("dosage_value"),
        "dosage_unit": stored.get("dosage_unit"),
        "frequency_type": stored.get("frequency_type") or "daily",
        "times": plan_times(stored),
        "weekdays": _json_list(stored.get("weekdays_json")),
        "interval_days": int(stored.get("interval_days") or 1),
        "meal_relation": stored.get("meal_relation") or "none",
        "start_date": stored.get("start_date"),
        "end_date": stored.get("end_date"),
        "instructions": _decrypt(user_id, stored.get("instructions_enc")),
        "reminder_enabled": _truthy(stored.get("reminder_enabled")),
    }
    data = _normalize_plan_payload(payload, base=merged)

    fields = {
        "drug_name_enc": crypto.encrypt_field(user_id, data["drug_name"]),
        "drug_name_preview": _preview(data["drug_name"]),
        "dosage_value": data.get("dosage_value"),
        "dosage_unit": data.get("dosage_unit"),
        "frequency_type": data.get("frequency_type") or "daily",
        "times_json": json.dumps(data.get("times") or [], ensure_ascii=False),
        "weekdays_json": json.dumps(data.get("weekdays") or [], ensure_ascii=False),
        "interval_days": int(data.get("interval_days") or 1),
        "meal_relation": data.get("meal_relation") or "none",
        "start_date": data.get("start_date"),
        "end_date": data.get("end_date"),
        "instructions_enc": crypto.encrypt_field(user_id, data.get("instructions")),
        "reminder_enabled": data.get("reminder_enabled", True),
    }
    repositories.update_medication_plan(plan_id, user_id, fields)

    # 排程变更:先清掉未来 pending,再按新配置补生成
    schedule_changed = any(
        k in payload for k in ("frequency_type", "times", "weekdays",
                               "interval_days", "start_date", "end_date", "reminder_enabled")
    )
    if schedule_changed:
        repositories.cancel_medication_reminders(plan_id, user_id, from_date=_fmt_date(_today()))

    fresh = repositories.get_medication_plan(plan_id, user_id)
    sync_reminders(user_id, fresh)
    logger.info(f"[medication] 用户 {user_id} 更新用药方案 #{plan_id}: {sorted(payload.keys())}")
    return to_public_plan(user_id, fresh)


def set_plan_status(user_id: int, plan_id: int, status: str) -> dict:
    """暂停 / 恢复 / 结束。"""
    status = (status or "").strip()
    if status not in PLAN_STATUSES:
        raise MedicationValidationError(f"不支持的方案状态:{status}")
    stored = repositories.get_medication_plan(plan_id, user_id)
    if not stored:
        raise LookupError("用药方案不存在")

    now = _fmt_dt(_now())
    fields = {"status": status}
    if status == "paused":
        fields["paused_at"] = now
    elif status == "active":
        fields["paused_at"] = None
        fields["finished_at"] = None
    elif status == "finished":
        fields["finished_at"] = now

    repositories.update_medication_plan(plan_id, user_id, fields)

    if status == "active":
        fresh = repositories.get_medication_plan(plan_id, user_id)
        sync_reminders(user_id, fresh)
    else:
        # 暂停/结束后不再补发提醒,已排队的未来任务一并取消
        repositories.cancel_medication_reminders(plan_id, user_id, from_date=_fmt_date(_today()))
    logger.info(f"[medication] 用户 {user_id} 方案 #{plan_id} 状态 → {status}")
    return to_public_plan(user_id, repositories.get_medication_plan(plan_id, user_id))


def delete_plan(user_id: int, plan_id: int) -> dict:
    """软删除:立即停止待办与提醒,历史服药记录保留(可追溯)。

    不物理删除的理由:依从性统计与「吃过什么药」的追溯价值高于存储成本,
    且物理删除会连带给家属共享的状态摘要造成空洞。
    """
    stored = repositories.get_medication_plan(plan_id, user_id)
    if not stored:
        raise LookupError("用药方案不存在")

    repositories.update_medication_plan(
        plan_id, user_id,
        {"status": "deleted", "deleted_at": _fmt_dt(_now())},
    )
    repositories.cancel_medication_reminders(plan_id, user_id, from_date=_fmt_date(_today()))
    logger.info(f"[medication] 用户 {user_id} 删除用药方案 #{plan_id}(软删)")
    return {"id": plan_id, "deleted": True}


def list_plans(user_id: int, status: str = None, keyword: str = None,
               page: int = 1, size: int = 20) -> dict:
    """分页列出用药方案(默认排除已删除;status='all' 返回除删除外全部)。"""
    if status and status not in ("all", "active", "paused", "finished"):
        raise MedicationValidationError(f"不支持的筛选状态:{status}")
    rows, total = repositories.list_medication_plans(
        user_id, status=status, keyword=keyword, page=page, size=size
    )
    now = _now()
    return {
        "items": [to_public_plan(user_id, r, now) for r in rows],
        "total": total,
        "page": max(1, int(page or 1)),
        "size": max(1, min(int(size or 20), 100)),
    }


def get_plan_detail(user_id: int, plan_id: int, log_limit: int = 20) -> dict:
    stored = repositories.get_medication_plan(plan_id, user_id)
    if not stored:
        raise LookupError("用药方案不存在")
    out = to_public_plan(user_id, stored)
    # log_limit=0 表示「只要方案本身,不要记录」(编辑页回填用):
    # 底层 size 会被夹到 ≥1,所以这里显式短路,避免多查 20 条又丢掉。
    if log_limit and int(log_limit) > 0:
        logs, total = repositories.list_medication_logs(
            user_id, plan_id=plan_id, page=1, size=int(log_limit)
        )
    else:
        logs = []
        _, total = repositories.list_medication_logs(user_id, plan_id=plan_id, page=1, size=1)
    out["recent_logs"] = [_public_log(user_id, r) for r in logs]
    out["log_total"] = total
    out["stats"] = _plan_stats(user_id, stored)
    return out


def _plan_stats(user_id: int, plan: dict) -> dict:
    """方案维度统计:近 7 天应服/已服/跳过/漏服。"""
    today = _today()
    start = today - timedelta(days=6)
    logs = repositories.list_medication_logs_in_range(user_id, _fmt_date(start), _fmt_date(today))
    by_key = {(r["plan_id"], r["plan_date"], r["plan_time"]): r for r in logs}

    expected = taken = skipped = missed = 0
    now = _now()
    for offset in range(7):
        day = start + timedelta(days=offset)
        for slot in build_day_slots(plan, day):
            expected += 1
            hit = by_key.get((plan["id"], slot["plan_date"], slot["plan_time"]))
            if hit:
                if hit["action"] == "taken":
                    taken += 1
                else:
                    skipped += 1
            elif _is_overdue(slot["plan_date"], slot["plan_time"], now):
                missed += 1
    return {
        "days": 7,
        "expected": expected,
        "taken": taken,
        "skipped": skipped,
        "missed": missed,
        "adherence": round(taken / expected * 100, 1) if expected else 0.0,
    }


# ==================== 今日待办 ====================

def _slot_datetime(plan_date: str, plan_time: str) -> Optional[datetime]:
    try:
        d = datetime.strptime(plan_date, "%Y-%m-%d")
        hh, mm = plan_time.split(":")
        return d.replace(hour=int(hh), minute=int(mm))
    except (ValueError, AttributeError):
        return None


def _is_overdue(plan_date: str, plan_time: str, now: datetime) -> bool:
    """是否已过点且超过宽限期(宽限期内仍算「待服」,给用户留出补打卡的余地)。"""
    slot = _slot_datetime(plan_date, plan_time)
    if slot is None:
        return False
    grace = int(getattr(config, "MEDICATION_GRACE_MINUTES", 30) or 30)
    return now > slot + timedelta(minutes=grace)


def _should_sync_today(user_id: int) -> bool:
    """当天是否还需要为该用户补排提醒(进程内节流,多进程重复也无害)。"""
    today = _fmt_date(_today())
    with _SYNCED_LOCK:
        if _SYNCED_ON.get(user_id) == today:
            return False
        if len(_SYNCED_ON) > 5000:  # 极简上限,防止长期运行内存无界
            _SYNCED_ON.clear()
        _SYNCED_ON[user_id] = today
        return True


def get_day_todos(user_id: int, day: date = None) -> dict:
    """某天的服药待办(默认今天),由「方案 + 记录」实时计算。

    返回 items 按时间升序,并给出汇总计数与完成率。
    只统计 active 方案;paused/finished/deleted 一律不产生待办。
    """
    day = day or _today()
    now = _now()
    plans = [p for p in repositories.list_active_medication_plans(user_id)
             if (p.get("status") == "active")]
    logs = repositories.list_medication_logs_in_range(user_id, _fmt_date(day), _fmt_date(day))
    by_key = {(r["plan_id"], r["plan_time"]): r for r in logs}

    # 顺带补排未来提醒窗口(幂等),避免长期不用后窗口过期导致提醒断档
    need_sync = _should_sync_today(user_id)

    items = []
    for plan in plans:
        if need_sync:
            try:
                sync_reminders(user_id, plan)
            except Exception as e:  # 排程失败不得影响待办查询
                logger.warning(f"[medication] 补排提醒失败 plan#{plan.get('id')}: {e}")
        for slot in build_day_slots(plan, day):
            hit = by_key.get((plan["id"], slot["plan_time"]))
            if hit:
                st = STATUS_DONE if hit["action"] == "taken" else STATUS_SKIPPED
            elif _is_overdue(slot["plan_date"], slot["plan_time"], now):
                st = STATUS_OVERDUE if day >= _today() else STATUS_MISSED
            else:
                st = STATUS_PENDING
            items.append({
                "plan_id": plan["id"],
                "drug_name": _drug_name(user_id, plan),
                "plan_date": slot["plan_date"],
                "plan_time": slot["plan_time"],
                "dosage_text": _dosage_text(plan.get("dosage_value"), plan.get("dosage_unit")),
                "meal_label": MEAL_LABELS.get(plan.get("meal_relation") or "none", "不限"),
                "instructions": _decrypt(user_id, plan.get("instructions_enc")),
                "status": st,
                "log_id": hit["id"] if hit else None,
                "recorded_at": hit.get("recorded_at") if hit else None,
            })

    items.sort(key=lambda x: (x["plan_time"], x["plan_id"]))
    total = len(items)
    done = sum(1 for i in items if i["status"] == STATUS_DONE)
    skipped = sum(1 for i in items if i["status"] == STATUS_SKIPPED)
    overdue = sum(1 for i in items if i["status"] == STATUS_OVERDUE)
    pending = sum(1 for i in items if i["status"] == STATUS_PENDING)
    pending_plan_ids = {i["plan_id"] for i in items if i["status"] in (STATUS_PENDING, STATUS_OVERDUE)}

    return {
        "date": _fmt_date(day),
        "is_today": day == _today(),
        "items": items,
        "summary": {
            "total": total,
            "done": done,
            "skipped": skipped,
            "overdue": overdue,
            "pending": pending,
            "completion_rate": round(done / total * 100, 1) if total else 0.0,
            "pending_plan_count": len(pending_plan_ids),
        },
    }


# ==================== 服药记录 ====================

def record_log(user_id: int, req) -> dict:
    """记录一次服药/跳过。

    校验该时点确实属于方案的计划时点(按需方案除外),避免把随手一记
    变成一条「计划外的完成」把依从性刷高。
    同一时点重复提交按覆盖处理(见 repositories.upsert_medication_log)。
    """
    action = (req.action or "").strip()
    if action not in LOG_ACTIONS:
        raise MedicationValidationError(f"记录动作不支持:{action}")

    plan = repositories.get_medication_plan(req.plan_id, user_id)
    if not plan:
        raise LookupError("用药方案不存在")

    plan_date = _fmt_date(parse_date(req.plan_date, "用药日期"))
    plan_time = parse_time(req.plan_time)
    day = parse_date(plan_date, "用药日期")
    if day > _today():
        raise MedicationValidationError("不能提前记录未来的服药")

    freq = plan.get("frequency_type") or "daily"
    if freq != "as_needed":
        if not plan_occurs_on(plan, day):
            raise MedicationValidationError("该日期不在用药计划内")
        if plan_time not in plan_times(plan):
            raise MedicationValidationError("该时间不在用药计划的时点内")

    dosage_value = req.dosage_value
    if dosage_value is None:
        dosage_value = plan.get("dosage_value")
    dosage_unit = (req.dosage_unit or plan.get("dosage_unit") or "")[:10]

    log_id = repositories.upsert_medication_log(
        user_id=user_id,
        plan_id=req.plan_id,
        plan_date=plan_date,
        plan_time=plan_time,
        action=action,
        dosage_value=dosage_value,
        dosage_unit=dosage_unit or None,
        note_enc=crypto.encrypt_field(user_id, (req.note or "").strip() or None),
    )
    logger.info(f"[medication] 用户 {user_id} 记录 #{log_id}: plan#{req.plan_id} "
                f"{plan_date} {plan_time} {action}")
    row = repositories.find_medication_log(user_id, req.plan_id, plan_date, plan_time)
    return _public_log(user_id, row) if row else {"id": log_id}


def delete_log(user_id: int, log_id: int) -> dict:
    """撤销一条记录(误打卡)。"""
    if not repositories.delete_medication_log(log_id, user_id):
        raise LookupError("记录不存在")
    logger.info(f"[medication] 用户 {user_id} 撤销记录 #{log_id}")
    return {"id": log_id, "deleted": True}


def list_logs(user_id: int, plan_id: int = None, start: str = None, end: str = None,
              page: int = 1, size: int = 20) -> dict:
    rows, total = repositories.list_medication_logs(
        user_id, plan_id=plan_id, start=start, end=end, page=page, size=size
    )
    items = [_public_log(user_id, r) for r in rows]
    # 记录列表需要展示药名:一次性取方案名,避免 N+1 查询
    name_map = {}
    for pid in {r["plan_id"] for r in rows}:
        p = repositories.get_medication_plan(pid, user_id, include_deleted=True)
        if p:
            name_map[pid] = _drug_name(user_id, p)
    for item in items:
        item["drug_name"] = name_map.get(item["plan_id"], "")
    return {"items": items, "total": total, "page": page, "size": size}


def summary(user_id: int) -> dict:
    """用药概览:方案计数 + 今日进度 + 近 7 日依从性。"""
    counts = repositories.count_medication_plans_by_status(user_id)
    today = get_day_todos(user_id)
    plans = [p for p in repositories.list_active_medication_plans(user_id)
             if p.get("status") == "active"]

    week_start = _today() - timedelta(days=6)
    logs = repositories.list_medication_logs_in_range(
        user_id, _fmt_date(week_start), _fmt_date(_today())
    )
    by_key = {(r["plan_id"], r["plan_date"], r["plan_time"]): r for r in logs}
    expected = taken = 0
    now = _now()
    for plan in plans:
        for offset in range(7):
            day = week_start + timedelta(days=offset)
            for slot in build_day_slots(plan, day):
                expected += 1
                hit = by_key.get((plan["id"], slot["plan_date"], slot["plan_time"]))
                if hit and hit["action"] == "taken":
                    taken += 1

    return {
        "plans": counts,
        "today": today["summary"],
        "week": {
            "days": 7,
            "expected": expected,
            "taken": taken,
            "adherence": round(taken / expected * 100, 1) if expected else 0.0,
        },
        "reminder": reminder_config(),
    }


# ==================== 提醒排程 ====================

def reminder_config() -> dict:
    """提醒可用性:模板是否已配置(未配置时只有站内待办,不谎报已推送)。"""
    tpl = ""
    try:
        tpl = (getattr(config, "WX_SUBSCRIBE_TEMPLATES", {}) or {}).get(MEDICATION_SCENE) or ""
    except Exception:
        tpl = ""
    return {
        "scene": MEDICATION_SCENE,
        "template_id": tpl,
        "configured": bool(tpl),
        "channel": "wx_subscribe" if tpl else "inapp",
        "horizon_days": int(getattr(config, "MEDICATION_REMINDER_HORIZON_DAYS", 7) or 7),
        "note": (
            "已接入微信订阅消息" if tpl
            else "未配置订阅消息模板,仅提供小程序内待办提醒(不影响打卡与记录)"
        ),
    }


def sync_reminders(user_id: int, plan: dict, horizon_days: int = None) -> int:
    """为某方案补排未来提醒任务(幂等)。

    只排「当前时间之后」的时点:刚创建的方案不会收到今天早上已经过去的时点。
    as_needed / 已暂停 / 已结束 / 关闭提醒的方案不做任何排程。
    """
    if not plan:
        return 0
    if (plan.get("status") or "") != "active":
        return 0
    if not _truthy(plan.get("reminder_enabled", 1)):
        return 0
    if (plan.get("frequency_type") or "daily") == "as_needed":
        return 0

    horizon = int(horizon_days or getattr(config, "MEDICATION_REMINDER_HORIZON_DAYS", 7) or 7)
    horizon = max(1, min(horizon, 30))
    now = _now()
    channel = "wx_subscribe" if reminder_config()["configured"] else "inapp"

    rows = []
    for offset in range(horizon):
        day = now.date() + timedelta(days=offset)
        for slot in build_day_slots(plan, day):
            slot_dt = _slot_datetime(slot["plan_date"], slot["plan_time"])
            if slot_dt is None or slot_dt <= now:
                continue
            rows.append({
                "user_id": user_id,
                "plan_id": plan["id"],
                "plan_date": slot["plan_date"],
                "plan_time": slot["plan_time"],
                "scheduled_at": _fmt_dt(slot_dt),
                "channel": channel,
            })
    return repositories.ensure_medication_reminders(rows)


async def dispatch_due_reminders(limit: int = 50, user_id: int = None) -> dict:
    """处理到期的提醒任务(供后台调度器与手动接口共用)。

    user_id 为 None 时处理全部用户(调度器用);给定则只处理该用户
    (前端「立即刷新提醒」用,避免普通账号触发他人的发送逻辑)。

    判定顺序:
      1) 已打卡 → 直接标记 sent(不再打扰);
      2) 方案已非 active / 已删除 → 标记 cancelled;
      3) 站内通道 → 标记 sent(前端通过待办看到,无需外发);
      4) 微信订阅通道 → 实际发送,失败记录原因。
    """
    now = _now()
    due = repositories.list_due_medication_reminders(_fmt_dt(now), limit=limit, user_id=user_id)
    stats = {"due": len(due), "sent": 0, "skipped": 0, "failed": 0, "cancelled": 0}

    for r in due:
        try:
            # 1) 已打卡
            if repositories.find_medication_log(
                r["user_id"], r["plan_id"], r["plan_date"], r["plan_time"]
            ):
                repositories.mark_medication_reminder_sent(r["id"], channel="inapp")
                stats["skipped"] += 1
                continue

            plan = repositories.get_medication_plan(r["plan_id"], r["user_id"])
            if not plan or (plan.get("status") or "") != "active":
                repositories.set_medication_reminder_status(
                    r["id"], "cancelled", reason="plan_inactive"
                )
                stats["cancelled"] += 1
                continue

            channel = r.get("channel") or "inapp"
            if channel != "wx_subscribe":
                repositories.mark_medication_reminder_sent(r["id"], channel="inapp")
                stats["sent"] += 1
                continue

            # 4) 微信订阅消息
            tpl = reminder_config()["template_id"]
            if not tpl:
                # 模板在任务生成后被移除:退回站内,不报失败
                repositories.mark_medication_reminder_sent(r["id"], channel="inapp")
                stats["sent"] += 1
                continue

            user = repositories.get_user(r["user_id"]) or {}
            openid = user.get("openid")
            if not openid:
                repositories.mark_medication_reminder_failed(r["id"], "missing_openid")
                stats["failed"] += 1
                continue

            data = _build_subscribe_data(user_id=r["user_id"], plan=plan,
                                         plan_date=r["plan_date"], plan_time=r["plan_time"])
            res = await subscribe_service.send_subscribe_to_openid(
                openid, tpl, data, page="pages/medication/index"
            )
            if res is None:
                repositories.mark_medication_reminder_failed(r["id"], "send_returned_none")
                stats["failed"] += 1
            else:
                repositories.mark_medication_reminder_sent(r["id"], channel="wx_subscribe")
                stats["sent"] += 1
        except Exception as e:  # 单条失败不影响同批其它任务
            logger.warning(f"[medication] 提醒 #{r.get('id')} 处理失败: {e}")
            try:
                repositories.mark_medication_reminder_failed(r["id"], str(e))
            except Exception:
                pass
            stats["failed"] += 1

    if stats["due"]:
        logger.info(f"[medication] 到期提醒处理: {stats}")
    return stats


def _build_subscribe_data(user_id: int, plan: dict, plan_date: str, plan_time: str) -> dict:
    """拼装订阅消息数据。

    字段名由 MEDICATION_SUBSCRIBE_FIELDS 决定(不同模板字段名不同)。
    值长度按微信限制保守截断:thing 类 20 字以内,time 类用「日期 时间」。
    """
    raw = getattr(config, "MEDICATION_SUBSCRIBE_FIELDS", None) or _DEFAULT_FIELD_MAP
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = _DEFAULT_FIELD_MAP
    if not isinstance(raw, dict):
        raw = _DEFAULT_FIELD_MAP

    drug = _drug_name(user_id, plan)[:20] or "用药提醒"
    tip = "请按时服药并记录"[:20]
    moment = f"{plan_date} {plan_time}"[:20]
    return {
        raw.get("drug", "thing1"): {"value": drug},
        raw.get("time", "time2"): {"value": moment},
        raw.get("tip", "thing3"): {"value": tip},
    }
