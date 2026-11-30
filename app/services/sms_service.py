"""短信通道 - 紧急求助的兜底送达方式。

为什么需要它:
微信订阅消息是「一次授权、一次下发」。家属从未点过授权(或授权次数已用尽)时,
微信会返回 43101,消息根本发不出去;而中国用户几乎人人有手机号,
family_members.phone 一直是明文可读字段——用短信兜底是成本最低的补洞方式。

为什么手写 TC3 签名而不装 tencentcloud-sdk-python:
1) 本工程有 python_embed/ 离线打包链路(医学问诊智能体.spec),新增原生依赖要重新打包;
2) 只需要 SendSms 一个动作,SDK 其余能力用不上;
3) httpx 已是现有依赖(见 app/core/wx_api.py);
4) 签名算法固定,可用固定向量单测(见 tests/test_sms_service.py::test_tc3_signature_vector)。

三个 Provider:
  NullProvider     SMS_ENABLED=false / provider=null  → status=skipped(sms_disabled)
  MockProvider     provider=mock                     → status=mock(只打脱敏日志,不触网)
  TencentSmsProvider provider=tencent                → 真实调用,失败返回 failed + reason

铁律:任何分支都不抛异常、不打印完整手机号、不打印密钥。
紧急求助的主流程不能因为短信失败而崩掉——订阅消息那一路仍然有效。
"""

import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal, Protocol

import config

logger = logging.getLogger(__name__)

SmsStatus = Literal["sent", "mock", "skipped", "failed"]

# 腾讯云短信接口版本与域名(2021-01-11 是当前 GA 版本)
_TC_HOST = "sms.tencentcloudapi.com"
_TC_SERVICE = "sms"
_TC_VERSION = "2021-01-11"
_TC_ACTION = "SendSms"


@dataclass
class SmsResult:
    status: SmsStatus
    provider: str = "null"
    reason: str = ""
    request_id: str = ""
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "provider": self.provider,
            "reason": self.reason,
            "request_id": self.request_id,
        }


def mask_phone(phone: str) -> str:
    """手机号脱敏:13800138000 -> 138****8000。

    日志与审计里**只允许**出现脱敏值。非法/过短的号码一律返回 "***",
    避免把残缺号码当"已经脱敏"而泄漏。
    """
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) == 13 and digits.startswith("86"):
        digits = digits[2:]
    if len(digits) != 11:
        return "***"
    return f"{digits[:3]}****{digits[-4:]}"


def normalize_phone(phone: str) -> str:
    """转成腾讯云要求的 E.164 形式(中国大陆 +86)。无法识别返回空串。"""
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) == 13 and digits.startswith("86"):
        digits = digits[2:]
    if len(digits) != 11 or not digits.startswith("1"):
        return ""
    return f"+86{digits}"


def _sha256_hex(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def build_tc3_authorization(
    *,
    secret_id: str,
    secret_key: str,
    payload: str,
    timestamp: int,
    host: str = _TC_HOST,
    service: str = _TC_SERVICE,
) -> str:
    """生成腾讯云 TC3-HMAC-SHA256 Authorization 头。

    抽成纯函数是为了能用固定向量单测 —— 签名错一位就是 AuthFailure,
    而真实调用只在生产才会走到,不能靠联调发现。
    """
    date = datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d")
    content_type = "application/json; charset=utf-8"

    # 1) 规范请求串
    canonical_headers = f"content-type:{content_type}\nhost:{host}\n"
    signed_headers = "content-type;host"
    canonical_request = "\n".join(
        ["POST", "/", "", canonical_headers, signed_headers, _sha256_hex(payload)]
    )

    # 2) 待签名串
    credential_scope = f"{date}/{service}/tc3_request"
    string_to_sign = "\n".join(
        ["TC3-HMAC-SHA256", str(timestamp), credential_scope, _sha256_hex(canonical_request)]
    )

    # 3) 逐级派生签名密钥
    secret_date = _hmac_sha256(f"TC3{secret_key}".encode("utf-8"), date)
    secret_service = _hmac_sha256(secret_date, service)
    secret_signing = _hmac_sha256(secret_service, "tc3_request")
    signature = hmac.new(
        secret_signing, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    return (
        f"TC3-HMAC-SHA256 Credential={secret_id}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )


class SmsProvider(Protocol):
    name: str

    async def send(self, phone: str, template_id: str, params: list[str]) -> SmsResult:
        ...


class NullProvider:
    """未启用 / provider=null:明确返回 skipped,让上层能区分「没发」和「发失败」。"""

    name = "null"

    async def send(self, phone: str, template_id: str, params: list[str]) -> SmsResult:
        return SmsResult(status="skipped", provider=self.name, reason="sms_disabled")


class MockProvider:
    """联调用:只打脱敏日志。status=mock **不计入送达数**(与订阅消息的 mock 语义一致)。"""

    name = "mock"

    async def send(self, phone: str, template_id: str, params: list[str]) -> SmsResult:
        logger.info(
            "[sms] mock 发送 to=%s template=%s params=%s",
            mask_phone(phone), template_id, params,
        )
        return SmsResult(status="mock", provider=self.name, reason="mock_provider")


class TencentSmsProvider:
    """腾讯云短信(单条发送)。

    配置缺失时自动退化为 NullProvider 语义(skipped),而不是抛异常 ——
    紧急求助不能被一条未配置的短信通道拖垮。
    """

    name = "tencent"

    def __init__(self):
        self.secret_id = config.SMS_SECRET_ID
        self.secret_key = config.SMS_SECRET_KEY
        self.sdk_app_id = config.SMS_SDK_APP_ID
        self.sign_name = config.SMS_SIGN_NAME

    def _missing(self) -> str:
        need = {
            "SMS_SECRET_ID": self.secret_id,
            "SMS_SECRET_KEY": self.secret_key,
            "SMS_SDK_APP_ID": self.sdk_app_id,
            "SMS_SIGN_NAME": self.sign_name,
        }
        lacking = [k for k, v in need.items() if not v]
        return ",".join(lacking)

    async def send(self, phone: str, template_id: str, params: list[str]) -> SmsResult:
        missing = self._missing()
        if not template_id:
            missing = f"{missing},SMS_TEMPLATE_EMERGENCY" if missing else "SMS_TEMPLATE_EMERGENCY"
        if missing:
            logger.warning("[sms] 配置不完整,跳过发送: 缺 %s", missing)
            return SmsResult(status="skipped", provider=self.name, reason=f"config_missing:{missing}")

        target = normalize_phone(phone)
        if not target:
            return SmsResult(status="skipped", provider=self.name, reason="invalid_phone")

        payload = json.dumps(
            {
                "PhoneNumberSet": [target],
                "SmsSdkAppId": self.sdk_app_id,
                "SignName": self.sign_name,
                "TemplateId": template_id,
                "TemplateParamSet": params,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        timestamp = int(time.time())
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Host": _TC_HOST,
            "X-TC-Action": _TC_ACTION,
            "X-TC-Version": _TC_VERSION,
            "X-TC-Timestamp": str(timestamp),
            "X-TC-Region": config.SMS_REGION,
            "Authorization": build_tc3_authorization(
                secret_id=self.secret_id,
                secret_key=self.secret_key,
                payload=payload,
                timestamp=timestamp,
            ),
        }

        try:
            import httpx

            async with httpx.AsyncClient(timeout=config.SMS_TIMEOUT) as client:
                resp = await client.post(
                    f"https://{_TC_HOST}", content=payload.encode("utf-8"), headers=headers
                )
            body = resp.json() if resp.content else {}
        except Exception as exc:  # 网络/解析异常一律降级为 failed,不外抛
            logger.warning("[sms] 请求异常 to=%s err=%s", mask_phone(phone), type(exc).__name__)
            return SmsResult(status="failed", provider=self.name, reason=f"network:{type(exc).__name__}")

        response = (body or {}).get("Response") or {}
        err = response.get("Error") or {}
        if err:
            code = str(err.get("Code") or "UnknownError")
            logger.warning("[sms] 发送失败 to=%s code=%s", mask_phone(phone), code)
            return SmsResult(status="failed", provider=self.name, reason=f"SendSms:{code}")

        statuses = response.get("SendStatusSet") or []
        item = statuses[0] if statuses else {}
        code = str(item.get("Code") or "")
        if code == "Ok":
            return SmsResult(
                status="sent",
                provider=self.name,
                request_id=str(response.get("RequestId") or ""),
                extra={"serial_no": item.get("SerialNo") or ""},
            )
        return SmsResult(
            status="failed",
            provider=self.name,
            reason=f"SendSms:{code or 'EmptyStatus'}",
            request_id=str(response.get("RequestId") or ""),
        )


def _build_provider() -> SmsProvider:
    if not config.SMS_ENABLED:
        return NullProvider()
    provider = (config.SMS_PROVIDER or "null").lower()
    if provider == "mock":
        return MockProvider()
    if provider == "tencent":
        return TencentSmsProvider()
    return NullProvider()


# 每次调用重新取(而非模块级常量),便于单测 patch config 后立即生效
def get_provider() -> SmsProvider:
    return _build_provider()


def template_params(
    who: str,
    symptom: str,
    address: str,
    when: datetime | None = None,
) -> list[str]:
    """按 SMS_TEMPLATE_PARAM_LAYOUT 组装模板变量。

    与订阅消息一样受长度限制(运营侧通常 20~30 字),这里按 30 字截断,
    顺序由配置决定 —— 审核通过的模板变量个数/顺序可能和默认不同。
    """
    when = when or datetime.now()
    values = {
        "who": (who or "您的家人")[:30],
        "symptom": (symptom or "紧急求助")[:30],
        "address": (address or "位置未提供")[:30],
        "time": when.strftime("%Y-%m-%d %H:%M"),
    }
    order = [x.strip() for x in (config.SMS_TEMPLATE_PARAM_LAYOUT or "").split(",") if x.strip()]
    if not order:
        order = ["who", "symptom", "address", "time"]
    return [values.get(k, "") for k in order]


async def send_emergency(phone: str, who: str, symptom: str, address: str) -> SmsResult:
    """紧急求助短信的唯一出口。"""
    return await get_provider().send(
        phone,
        config.SMS_TEMPLATE_EMERGENCY,
        template_params(who, symptom, address),
    )
