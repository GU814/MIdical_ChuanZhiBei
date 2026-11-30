"""
家庭成员服务 - 绑定 / 状态共享 / 紧急推送。

绑定流程(贴合微信生态):
  1) 主用户「添加成员」-> 生成 pending 邀请记录 + invite_token;
  2) 家庭成员在自己的微信里打开邀请落地页,点击「接受邀请」-> 其 openid 写入记录,
     状态置 bound。此后该成员即成为可推送 / 可查看的对象。

紧急推送:
  问诊中识别到紧急症状(_check_emergency)时,后台调用 notify_emergency,
  向所有「重大情况推送」开启的家庭成员发送订阅消息,并(按开关)附带用户常用地址。
"""

import logging
import secrets

from app.db import repositories
import config

logger = logging.getLogger(__name__)

# 订阅消息模板场景键(对应 config.WX_SUBSCRIBE_TEMPLATES["family_emergency"])。
# 实际字段 key(thing1/thing2/...)需与你小程序后台配置的模板一一对应,此处为通用示例。
FAMILY_EMERGENCY_SCENE = "family_emergency"


def create_invite(user_id: int, payload) -> dict:
    """主用户添加家庭成员:生成待绑定邀请记录。"""
    token = secrets.token_hex(8)
    mid = repositories.add_family_member(
        user_id,
        member_name=payload.member_name,
        relationship=payload.relationship,
        gender=payload.gender,
        birth_date=payload.birth_date,
        phone=payload.phone,
        emergency_contact=payload.emergency_contact,
        notify_on_emergency=payload.notify_on_emergency,
        address_shared=payload.address_shared,
        can_view_status=payload.can_view_status,
        invite_token=token,
        invite_status="pending",
    )
    member = repositories.get_family_member(mid, user_id)
    return _serialize(member)


def accept_invite(token: str, member_openid: str, member_user_id: int = None,
                  wx_nickname: str = None) -> dict | None:
    """家庭成员接受邀请,绑定其微信号/账号。"""
    member = repositories.bind_family_member(
        token, member_openid, member_user_id, wx_nickname
    )
    return _serialize(member) if member else None


def list_members(user_id: int) -> list:
    return [_serialize(m) for m in repositories.list_family_members(user_id)]


def update_member(member_id: int, user_id: int, payload) -> dict | None:
    fields = payload.dict(exclude_unset=True)
    ok = repositories.update_family_member(member_id, user_id, **fields)
    if not ok:
        return None
    member = repositories.get_family_member(member_id, user_id)
    return _serialize(member) if member else None


def delete_member(member_id: int, user_id: int):
    repositories.delete_family_member(member_id, user_id)


async def notify_emergency(
    user_id: int,
    emergency_text: str,
    latitude: float = None,
    longitude: float = None,
    address: str = None,
    symptom: str = None,
) -> list:
    """向已绑定家属发送紧急提醒(含实时位置)。

    ⚠️ 这里只是**薄包装**:真正的编排(订阅消息 → 短信双通道、幂等、限流、事件落库)
    在 app/services/emergency_service.py。保留本函数是为了让问诊链路的
    `consultation._notify_family_emergency` 一行都不用改。

    Returns: 每条推送的结果列表(旧调用方只关心这个形状)。
    """
    # 延迟导入:emergency_service 不再反向依赖本模块,但保持这里的导入开销为 0
    from app.services import emergency_service

    resp = await emergency_service.trigger(
        user_id,
        trigger_source="consult_keyword",
        emergency_text=emergency_text or "",
        symptom=symptom,
        latitude=latitude,
        longitude=longitude,
        address=address,
    )
    return resp.get("results") or []


def detect_emergency(text: str) -> str | None:
    """按关键词检测文本是否含紧急症状,返回命中的症状词;无则返回 None。

    供问诊/用户输入触发紧急求助时调用(需求②的『系统检测到异常』)。
    """
    if not text:
        return None
    hit = next((kw for kw in config.EMERGENCY_KEYWORDS if kw in text), None)
    return hit


def get_shared_status(user_id: int) -> dict:
    """供已绑定家庭成员查看的用户状态摘要。"""
    user = repositories.get_user(user_id) or {}
    rec = repositories.get_latest_record(user_id)
    locs = repositories.list_locations(user_id)
    default = next((l for l in locs if l.get("is_default")), None) or (locs[0] if locs else None)
    if rec:
        preview = rec.get("chief_complaint_preview") or "问诊记录"
        full = rec.get("full_report")
        summary = preview + ("（已生成报告）" if full else "（问诊中）")
    else:
        summary = "暂无问诊记录"
    return {
        "nickname": user.get("nickname") or "家人",
        "gender": user.get("profile_gender") or "",
        "age": user.get("profile_age") or "",
        "last_activity": (rec or {}).get("created_at") or user.get("created_at") or "",
        "status_summary": summary,
        "address": (default or {}).get("address") or "未设置常用地址",
    }


def get_status_by_token(token: str) -> dict | None:
    """家庭成员凭绑定令牌查看主用户状态(令牌即其接受邀请时持有的 invite_token)。"""
    member = repositories.get_family_member_by_token(token)
    if not member:
        return None
    if member.get("invite_status") != "bound":
        return None
    if not member.get("can_view_status"):
        return {"error": "该成员未被授权查看状态"}
    return get_shared_status(member.get("user_id"))


def _serialize(m: dict) -> dict:
    """统一布尔字段(0/1 -> bool)输出,并把手机号脱敏。

    为什么不返回明文 phone:
    家属手机号属于个人信息,前端展示只需要"138****8000"这种形态(与 /auth/me
    的 phone_masked 口径一致);短信通道在服务端内部直接读库,不经过这里。
    """
    if not m:
        return m
    for k in ("can_view_status", "emergency_contact", "notify_on_emergency", "address_shared"):
        if k in m:
            m[k] = bool(m[k])
    if m.get("phone"):
        from app.services.sms_service import mask_phone

        m["phone_masked"] = mask_phone(m["phone"])
        m.pop("phone", None)
    return m
