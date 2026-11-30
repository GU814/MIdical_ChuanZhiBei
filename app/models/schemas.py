"""pydantic 请求/响应模型"""

from typing import Optional

from pydantic import BaseModel, Field


# ==================== 认证 ====================
class WxLoginRequest(BaseModel):
    code: str = Field(..., description="wx.login 获取的 code")


class WxLoginResponse(BaseModel):
    token: str
    expires_in: int
    user_id: int
    is_new: bool


class ProfileUpdate(BaseModel):
    nickname: Optional[str] = None
    avatar_url: Optional[str] = None
    phone: Optional[str] = None
    # 登录资料:新会话创建时预填,避免跨会话重复询问(年龄/性别)
    age: Optional[int] = Field(None, ge=0, le=150, description="年龄")
    gender: Optional[str] = Field(None, max_length=10, description="性别")


# ==================== 问诊会话 ====================
class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000, description="用户输入")
    session_id: Optional[str] = Field(None, description="会话 ID,缺省则新建/恢复最近")


# ==================== 记录 ====================
class ShareCreateRequest(BaseModel):
    record_id: int
    ttl_hours: int = Field(72, ge=1, le=168)


# ==================== 反馈 ====================
class FeedbackCreate(BaseModel):
    session_id: Optional[str] = None
    rating: int = Field(..., ge=1, le=5)
    content: Optional[str] = None


# ==================== 地理位置 ====================
class LocationAdd(BaseModel):
    name: str = Field(..., min_length=1, max_length=50, description="地点名称")
    address: Optional[str] = Field(None, max_length=200, description="详细地址")
    latitude: Optional[float] = Field(None, ge=-90, le=90, description="纬度")
    longitude: Optional[float] = Field(None, ge=-180, le=180, description="经度")
    is_default: bool = False


class LocationItem(BaseModel):
    id: int
    name: str
    address: Optional[str] = None


# ==================== 家庭成员 ====================
class FamilyMemberAdd(BaseModel):
    member_name: str = Field(..., min_length=1, max_length=30, description="家庭成员称呼/姓名")
    relationship: Optional[str] = Field(None, max_length=20, description="关系(父母/配偶/子女…)")
    gender: Optional[str] = Field(None, max_length=10, description="性别")
    birth_date: Optional[str] = Field(None, max_length=20, description="出生日期")
    phone: Optional[str] = Field(None, max_length=20, description="联系电话")
    emergency_contact: bool = False
    notify_on_emergency: bool = True
    address_shared: bool = True
    can_view_status: bool = True


class FamilyMemberUpdate(BaseModel):
    member_name: Optional[str] = Field(None, max_length=30)
    relationship: Optional[str] = Field(None, max_length=20)
    gender: Optional[str] = Field(None, max_length=10)
    birth_date: Optional[str] = Field(None, max_length=20)
    phone: Optional[str] = Field(None, max_length=20)
    emergency_contact: Optional[bool] = None
    notify_on_emergency: Optional[bool] = None
    address_shared: Optional[bool] = None
    can_view_status: Optional[bool] = None


class FamilyAcceptInvite(BaseModel):
    token: str = Field(..., min_length=1, description="绑定邀请令牌")
    member_openid: Optional[str] = Field(None, description="家庭成员微信号(openid);缺省取当前登录用户")
    wx_nickname: Optional[str] = Field(None, max_length=50, description="家庭成员微信昵称(绑定后用于前端展示『已绑定微信』)")
    member_user_id: Optional[int] = Field(None, description="若成员也是本 App 用户,关联其 user_id;缺省取当前登录用户")


# ==================== 紧急求助(实时位置推送) ====================
class EmergencyNotifyRequest(BaseModel):
    """触发紧急求助:向已开启推送的家庭成员发送含实时位置的通知。

    位置可由客户端通过 wx.getLocation 获取后上报(实时 GPS),
    也可缺省(此时后端回退到用户常用地址)。
    """

    emergency_text: str = Field(..., min_length=1, max_length=200, description="紧急摘要/症状描述")
    latitude: Optional[float] = Field(None, ge=-90, le=90, description="实时纬度(gcj02)")
    longitude: Optional[float] = Field(None, ge=-180, le=180, description="实时经度(gcj02)")
    address: Optional[str] = Field(None, max_length=200, description="实时位置可读地址(逆地理或人工补全)")
    symptom: Optional[str] = Field(None, max_length=100, description="触发检测的症状关键词(便于家属侧展示)")
    request_id: Optional[str] = Field(
        None, max_length=64,
        description="客户端幂等键。同一次求助的重复上报(重试/双击)会命中同一事件,不重复发短信。",
    )
    trigger_source: Optional[str] = Field(
        None, max_length=20,
        description="触发来源: voice(语音) / longpress(长按浮球) / page(页面按钮) / consult_keyword(问诊关键词)",
    )


# ==================== 语音助手「小医」意图解析 ====================
class AssistantCommandRequest(BaseModel):
    """L2 意图解析请求。

    只有前端 L1 规则置信度不足时才会调到这里;text 已剥离唤醒词("你好小医")。
    """

    text: str = Field(..., min_length=1, max_length=200, description="用户原始话语(已剥离唤醒词)")
    context: Optional[dict] = Field(
        None,
        description="上下文:{page:'pages/records/index', recent_intents:['nav.records']}",
    )


# ==================== 订阅消息 ====================
class SubscribeAuthorize(BaseModel):
    template_id: str = Field(..., description="订阅模板 ID")
    scene: Optional[str] = Field(None, description="授权场景,如 consult_done")


class ReminderCreate(BaseModel):
    template_id: str = Field(..., description="订阅模板 ID")
    data: dict = Field(..., description="模板填充数据,如 {'thing1':{'value':'复诊提醒'}}")
    scheduled_at: Optional[str] = Field(None, description="计划发送时间,留空立即发送")


class ReminderItem(BaseModel):
    id: int
    template_id: str
    data: dict
    status: str
    scheduled_at: str
    sent_at: Optional[str] = None
    fail_reason: Optional[str] = None


# ==================== 小程序码 ====================
class WxacodeRequest(BaseModel):
    scene: str = Field(..., min_length=1, max_length=32, description="场景值,最长32字符,仅ASCII")
    page: Optional[str] = Field(None, description="落地页路径,默认 WXACODE_DEFAULT_PAGE")
    width: int = Field(430, ge=280, le=1280, description="二维码宽度px")


class WxacodeResponse(BaseModel):
    image_base64: Optional[str] = None
    content_type: str = "image/png"
    mock: bool = False  # True = 非微信官方码(本地兜底或完全降级)
    # 图片来源:wxacode(微信官方小程序码) / local(本地 segno 兜底) / none(无任何图)
    source: str = "wxacode"
    # 降级或失败原因,便于前端提示与线上排查(如「未配置 WX_APPID」)
    hint: Optional[str] = None


# ==================== 用药管理 ====================
# 说明:frequency_type / times / meal_relation / action 的合法取值与格式
# 统一由 services/medication_service.py 校验(集中一处,便于与前端文案对齐),
# 这里只做长度与数值范围约束。

class MedicationPlanCreate(BaseModel):
    drug_name: str = Field(..., min_length=1, max_length=60, description="药品名称")
    dosage_value: Optional[float] = Field(None, ge=0, le=100000, description="单次剂量数值")
    dosage_unit: Optional[str] = Field(None, max_length=10, description="剂量单位:片/粒/ml/mg…")
    frequency_type: str = Field("daily", max_length=20, description="daily/every_n_days/weekly/as_needed")
    times: list[str] = Field(default_factory=list, description="每日服药时点,如 ['08:00','20:00']")
    weekdays: list[int] = Field(default_factory=list, description="weekly 时生效,1=周一 … 7=周日")
    interval_days: int = Field(1, ge=1, le=90, description="every_n_days 时的间隔天数")
    meal_relation: str = Field("none", max_length=10, description="before/after/with/none")
    start_date: Optional[str] = Field(None, max_length=10, description="开始日期 YYYY-MM-DD,缺省今天")
    end_date: Optional[str] = Field(None, max_length=10, description="结束日期 YYYY-MM-DD,留空=长期")
    instructions: Optional[str] = Field(None, max_length=200, description="用法备注")
    reminder_enabled: bool = Field(True, description="是否生成服药提醒")


class MedicationPlanUpdate(BaseModel):
    """部分更新:仅更新显式传入的字段(以 model_dump(exclude_unset=True) 判断)。"""

    drug_name: Optional[str] = Field(None, min_length=1, max_length=60)
    dosage_value: Optional[float] = Field(None, ge=0, le=100000)
    dosage_unit: Optional[str] = Field(None, max_length=10)
    frequency_type: Optional[str] = Field(None, max_length=20)
    times: Optional[list[str]] = None
    weekdays: Optional[list[int]] = None
    interval_days: Optional[int] = Field(None, ge=1, le=90)
    meal_relation: Optional[str] = Field(None, max_length=10)
    start_date: Optional[str] = Field(None, max_length=10)
    end_date: Optional[str] = Field(None, max_length=10)
    instructions: Optional[str] = Field(None, max_length=200)
    reminder_enabled: Optional[bool] = None


class MedicationPlanStatusUpdate(BaseModel):
    status: str = Field(..., max_length=20, description="active(恢复)/paused(暂停)/finished(结束)")


class MedicationLogCreate(BaseModel):
    plan_id: int = Field(..., ge=1)
    plan_date: str = Field(..., max_length=10, description="计划日期 YYYY-MM-DD")
    plan_time: str = Field(..., max_length=5, description="计划时点 HH:MM")
    action: str = Field(..., max_length=10, description="taken(已服)/skipped(跳过)")
    dosage_value: Optional[float] = Field(None, ge=0, le=100000, description="实际服用剂量(缺省取方案值)")
    dosage_unit: Optional[str] = Field(None, max_length=10)
    note: Optional[str] = Field(None, max_length=200, description="备注")
