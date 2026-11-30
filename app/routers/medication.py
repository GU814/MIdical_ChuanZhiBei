"""用药管理路由 - 方案 CRUD / 状态变更 / 今日待办 / 打卡记录 / 概览

端点一览:
  GET    /api/medication/plans              方案列表(状态筛选 + 关键词 + 分页)
  POST   /api/medication/plans              创建方案(自动排程提醒)
  GET    /api/medication/plans/{id}         方案详情(含近 7 日统计与最近记录)
  PUT    /api/medication/plans/{id}         编辑方案(部分更新,重排未来提醒)
  DELETE /api/medication/plans/{id}         删除方案(软删,历史记录保留)
  POST   /api/medication/plans/{id}/status  暂停 / 恢复 / 结束
  GET    /api/medication/today              某日待办(默认今天)
  POST   /api/medication/logs               打卡(已服 / 跳过,同一时点幂等)
  GET    /api/medication/logs               记录查询(按方案/日期/分页)
  DELETE /api/medication/logs/{id}          撤销一条记录
  GET    /api/medication/summary            概览(方案数 / 今日进度 / 近 7 日依从性)
  GET    /api/medication/reminder-config    提醒通道可用性(模板是否已配置)

设计说明:
- 所有端点都经 get_current_user 取 user_id,service 与 DAO 再各强制过滤一次,
  形成「路由层取身份 → 服务层作用域 → SQL 层 WHERE user_id」三道防线。
- 返回结构不含 *_enc 字段;解密统一在 service 层完成。
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.deps import get_current_user
from app.models.schemas import (
    MedicationLogCreate,
    MedicationPlanCreate,
    MedicationPlanStatusUpdate,
    MedicationPlanUpdate,
)
from app.services import medication_scheduler, medication_service
from app.services.medication_service import MedicationValidationError

router = APIRouter(prefix="/api/medication", tags=["用药管理"])
logger = logging.getLogger(__name__)


def _raise_http(exc: Exception):
    """把服务层异常翻译成 HTTP 语义。

    MedicationValidationError(入参/规则不合法) → 400
    LookupError(方案或记录不存在/不属于当前用户) → 404
    「不属于当前用户」统一按 404 处理,不返回 403 —— 后者等于告诉调用方
    「这个 id 是存在的,只是不是你的」,属于不必要的信息泄露。
    """
    if isinstance(exc, MedicationValidationError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if isinstance(exc, LookupError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    raise exc


# ==================== 方案 ====================

@router.get("/plans")
async def list_plans(
    status_filter: str = Query(None, alias="status", max_length=20),
    keyword: str = Query(None, max_length=60),
    page: int = Query(1, ge=1, le=1000),
    size: int = Query(20, ge=1, le=100),
    user_id: int = Depends(get_current_user),
):
    """方案列表。status 支持 all/active/paused/finished,缺省为全部(不含已删除)。"""
    try:
        return medication_service.list_plans(
            user_id, status=status_filter, keyword=keyword, page=page, size=size
        )
    except (MedicationValidationError, LookupError) as e:
        _raise_http(e)


@router.post("/plans", status_code=status.HTTP_201_CREATED)
async def create_plan(req: MedicationPlanCreate, user_id: int = Depends(get_current_user)):
    try:
        return medication_service.create_plan(user_id, req)
    except (MedicationValidationError, LookupError) as e:
        _raise_http(e)


@router.get("/plans/{plan_id}")
async def get_plan(
    plan_id: int,
    log_limit: int = Query(20, ge=0, le=100),
    user_id: int = Depends(get_current_user),
):
    try:
        return medication_service.get_plan_detail(user_id, plan_id, log_limit=log_limit)
    except (MedicationValidationError, LookupError) as e:
        _raise_http(e)


@router.put("/plans/{plan_id}")
async def update_plan(
    plan_id: int, req: MedicationPlanUpdate, user_id: int = Depends(get_current_user)
):
    """部分更新:仅更新请求体中显式出现的字段。"""
    try:
        return medication_service.update_plan(user_id, plan_id, req)
    except (MedicationValidationError, LookupError) as e:
        _raise_http(e)


@router.delete("/plans/{plan_id}")
async def delete_plan(plan_id: int, user_id: int = Depends(get_current_user)):
    """软删除:停止待办与提醒,历史服药记录保留。"""
    try:
        return medication_service.delete_plan(user_id, plan_id)
    except (MedicationValidationError, LookupError) as e:
        _raise_http(e)


@router.post("/plans/{plan_id}/status")
async def set_plan_status(
    plan_id: int, req: MedicationPlanStatusUpdate, user_id: int = Depends(get_current_user)
):
    """暂停 / 恢复 / 结束。暂停与结束会取消未来未发送的提醒。"""
    try:
        return medication_service.set_plan_status(user_id, plan_id, req.status)
    except (MedicationValidationError, LookupError) as e:
        _raise_http(e)


# ==================== 待办 ====================

@router.get("/today")
async def today_todos(
    date_str: str = Query(None, alias="date", max_length=10),
    user_id: int = Depends(get_current_user),
):
    """某日服药待办;date 缺省为今天(YYYY-MM-DD)。"""
    day = None
    if date_str:
        try:
            day = medication_service.parse_date(date_str, "查询日期")
        except MedicationValidationError as e:
            _raise_http(e)
    return medication_service.get_day_todos(user_id, day)


# ==================== 记录 ====================

@router.post("/logs", status_code=status.HTTP_201_CREATED)
async def create_log(req: MedicationLogCreate, user_id: int = Depends(get_current_user)):
    """打卡。同一方案+日期+时点重复提交是覆盖,不会产生重复记录。"""
    try:
        return medication_service.record_log(user_id, req)
    except (MedicationValidationError, LookupError) as e:
        _raise_http(e)


@router.get("/logs")
async def list_logs(
    plan_id: int = Query(None, ge=1),
    start: str = Query(None, max_length=10),
    end: str = Query(None, max_length=10),
    page: int = Query(1, ge=1, le=1000),
    size: int = Query(20, ge=1, le=100),
    user_id: int = Depends(get_current_user),
):
    try:
        return medication_service.list_logs(
            user_id, plan_id=plan_id, start=start, end=end, page=page, size=size
        )
    except (MedicationValidationError, LookupError) as e:
        _raise_http(e)


@router.delete("/logs/{log_id}")
async def delete_log(log_id: int, user_id: int = Depends(get_current_user)):
    try:
        return medication_service.delete_log(user_id, log_id)
    except (MedicationValidationError, LookupError) as e:
        _raise_http(e)


# ==================== 概览与提醒 ====================

@router.get("/summary")
async def get_summary(user_id: int = Depends(get_current_user)):
    return medication_service.summary(user_id)


@router.get("/reminder-config")
async def get_reminder_config(user_id: int = Depends(get_current_user)):
    """提醒通道可用性:前端据此决定是否弹订阅授权、以及文案口径。"""
    return medication_service.reminder_config()


@router.post("/reminders/dispatch")
async def dispatch_reminders(user_id: int = Depends(get_current_user)):
    """立即处理**我的**到期提醒(联调/补发用)。

    只处理当前用户的任务,不会触发他人发送;后台调度线程未启用时,
    这是唯一的推进入口,因此保留为显式端点。
    """
    return {
        "scheduler_running": medication_scheduler.is_running(),
        "result": await medication_service.dispatch_due_reminders(user_id=user_id),
    }
