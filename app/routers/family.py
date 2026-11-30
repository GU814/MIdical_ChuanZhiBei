"""家庭成员路由 - 绑定 / 状态共享 / 紧急推送。

端点说明:
  GET    /api/family                  主用户查看已绑定的家庭成员列表
  POST   /api/family                  主用户添加成员(生成待绑定邀请)
  PUT    /api/family/{member_id}      主用户修改成员配置(开关/称呼等)
  DELETE /api/family/{member_id}      主用户移除成员
  POST   /api/family/accept           家庭成员接受邀请(绑定其微信号/账号)
  GET    /api/family/status/{token}   家庭成员凭邀请令牌查看主用户状态摘要
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.deps import get_current_user
from app.db import repositories
from app.models.schemas import (
    FamilyMemberAdd,
    FamilyMemberUpdate,
    FamilyAcceptInvite,
    EmergencyNotifyRequest,
)
from app.services import family_service
from app.services import emergency_service
import config

router = APIRouter(prefix="/api/family", tags=["家庭成员"])
logger = logging.getLogger(__name__)


@router.get("")
async def list_members(user_id: int = Depends(get_current_user)):
    return family_service.list_members(user_id)


@router.post("")
async def add_member(req: FamilyMemberAdd, user_id: int = Depends(get_current_user)):
    return family_service.create_invite(user_id, req)


@router.put("/{member_id}")
async def update_member(
    member_id: int, req: FamilyMemberUpdate, user_id: int = Depends(get_current_user)
):
    member = family_service.update_member(member_id, user_id, req)
    if not member:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="成员不存在")
    return member


@router.delete("/{member_id}")
async def delete_member(member_id: int, user_id: int = Depends(get_current_user)):
    family_service.delete_member(member_id, user_id)
    return {"ok": True}


@router.post("/accept")
async def accept_invite(req: FamilyAcceptInvite, user_id: int = Depends(get_current_user)):
    """
    家庭成员接受邀请。

    接受者即当前登录用户,优先采用其账号信息:
      - member_user_id 缺省取当前登录用户;
      - member_openid 缺省由当前用户反查(openid 是推送目标)。
    """
    member_user_id = req.member_user_id if req.member_user_id is not None else user_id
    member_openid = req.member_openid
    if not member_openid:
        u = repositories.get_user(member_user_id) or {}
        member_openid = u.get("openid") or ""
    member = family_service.accept_invite(
        req.token, member_openid, member_user_id, req.wx_nickname
    )
    if not member:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="邀请无效或已失效"
        )
    # 告诉客户端「紧急通知该授权哪个模板」。
    # 时序要求:requestSubscribeMessage 必须在用户点击的同步链路里调用,
    # 所以客户端要在发这个请求**之前**就拿到模板 ID(见 GET /api/subscribe/templates 的缓存),
    # 这里返回同一份信息作为兜底/校验。
    tpl = config.WX_SUBSCRIBE_TEMPLATES.get(emergency_service.FAMILY_EMERGENCY_SCENE)
    member["emergency_template_id"] = tpl or None
    member["emergency_subscribe_required"] = bool(tpl)
    return member


@router.get("/status/{token}")
async def member_view_status(token: str):
    """家庭成员凭邀请令牌查看主用户状态摘要(点击分享链接进入,无需重复登录)。"""
    status_data = family_service.get_status_by_token(token)
    if status_data is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="邀请无效或尚未绑定"
        )
    if "error" in status_data:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=status_data["error"])
    return status_data


@router.post("/emergency")
async def emergency_notify(
    req: EmergencyNotifyRequest, user_id: int = Depends(get_current_user)
):
    """
    触发紧急求助:向已绑定家属发送含实时位置的通知。

    通道顺序:微信订阅消息 → 短信(成员填了手机号时)→ 都不可用则 skipped。
    客户端在语音指令/长按浮球/问诊命中关键词时调用,先 wx.getLocation 取坐标再上报。

    返回逐联系人明细 + 汇总,前端据此渲染「已通知 2/3 位家人 · 1 位走短信」。
    ⚠️ mock(dev 环境)不计入 delivered —— 否则联调时会出现"已送达 3 位"的假象。
    """
    symptom = req.symptom
    if not symptom:
        symptom = family_service.detect_emergency(req.emergency_text)
    try:
        return await emergency_service.trigger(
            user_id,
            trigger_source=(req.trigger_source or "page")[:20],
            emergency_text=req.emergency_text,
            symptom=symptom,
            latitude=req.latitude,
            longitude=req.longitude,
            address=req.address,
            request_id=req.request_id,
        )
    except emergency_service.EmergencyRateLimited as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
        )


@router.get("/emergency/{event_id}")
async def emergency_detail(event_id: int, user_id: int = Depends(get_current_user)):
    """查看某次求助的明细(谁收到了、走的哪个通道、失败原因)。"""
    detail = emergency_service.get_event_detail(user_id, event_id)
    if not detail:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="事件不存在")
    return detail
