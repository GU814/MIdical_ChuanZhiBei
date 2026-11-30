"""紧急求助编排 - 双通道送达(微信订阅消息 → 短信) + 幂等 + 限流 + 审计。

为什么单独抽一层,而不是继续堆在 family_service.notify_emergency 里:
1) 原来的实现只有一个通道,失败即「skipped」,家属什么也收不到;
   现在要按「订阅消息 → 短信」逐级降级,外加幂等/限流/事件落库,逻辑已有 5 个分支;
2) 「mock 也算推送成功」这类判断错误,只有在独立可测的编排层里才容易写用例锁死;
3) family_service 保留同名函数做薄包装,问诊链路(consultation.py::_fire_family_emergency)零改动。

送达判定(全项目统一口径):
  sent    = 微信明确回执成功,或短信 Code=="Ok"     → 计入 delivered
  mock    = dev 环境(未配 appid/secret 或 provider=mock) → **不计入** delivered
  failed  = 通道通了但对方侧失败(43101 / 余额不足 / 网络异常)
  skipped = 根本没有可用通道(未绑定 / 无 openid 无手机号 / 通道关闭)
"""

import asyncio
import json
import logging
import time
import urllib.parse as urlparse
from datetime import datetime, timedelta
from typing import Optional

from app.core import crypto
from app.db import repositories
from app.db.connection import get_conn
from app.services import sms_service, subscribe_service
import config

logger = logging.getLogger(__name__)

# 订阅消息模板场景键(对应 config.WX_SUBSCRIBE_TEMPLATES["family_emergency"])
FAMILY_EMERGENCY_SCENE = "family_emergency"

# 每个用户的串行锁:防双击/双端同时触发时同一事件被发两遍
_user_locks: dict[int, asyncio.Lock] = {}


class EmergencyRateLimited(Exception):
    """一小时内触发次数超限。路由层转 429。"""

    def __init__(self, limit: int):
        self.limit = limit
        super().__init__(f"一小时内求助次数已达上限({limit} 次)")


def _lock_of(user_id: int) -> asyncio.Lock:
    lock = _user_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _user_locks[user_id] = lock
    return lock


def _dedupe_key(user_id: int, request_id: Optional[str]) -> str:
    """幂等键。

    客户端传了 request_id 就用它(最精确,用户主动重试同一次求助应被吞掉);
    否则退化为「用户 + 时间桶」—— 桶宽 = EMERGENCY_DEDUPE_SECONDS。
    两者都落库,所以进程重启后依然有效(这是相对于旧内存实现的实质改进)。
    """
    if request_id:
        return f"u{user_id}:r{request_id}"
    bucket = int(time.time() // max(1, config.EMERGENCY_DEDUPE_SECONDS))
    return f"u{user_id}:t{bucket}"


def _who_of(user: dict) -> str:
    name = (user or {}).get("nickname") or "您的家人"
    gender = (user or {}).get("profile_gender") or ""
    age = (user or {}).get("profile_age") or ""
    return name + (f"（{gender}{age}岁）" if (gender or age) else "")


def _loc_label(user_id: int, latitude, longitude, address) -> tuple[bool, str]:
    """返回 (是否实时位置, 用于消息体的短地址)。"""
    if latitude is not None and longitude is not None:
        return True, (address or f"实时位置({latitude:.4f},{longitude:.4f})")[:20]
    locs = repositories.list_locations(user_id)
    default = next((l for l in locs if l.get("is_default")), None) or (locs[0] if locs else None)
    return False, ((default or {}).get("address") or "")


def _landing_page(latitude, longitude, address, symptom) -> Optional[str]:
    """订阅消息落地页:正文放不下完整坐标,靠 query 传给 familyEmergency 页。"""
    if latitude is None or longitude is None:
        return None
    return (
        "pages/familyEmergency/index"
        f"?lat={latitude}&lng={longitude}"
        f"&addr={urlparse.quote(address or '')}"
        f"&ts={int(datetime.now().timestamp())}"
        f"&symptom={urlparse.quote(symptom or '')}"
    )


def _subscribe_data(who: str, emergency_text: str, shown_loc: str) -> dict:
    """订阅消息 data。字段 key(thing1/thing2/...)必须与微信后台模板一致。"""
    return {
        "thing1": {"value": f"{who}紧急求助"[:20]},
        "thing2": {"value": (emergency_text or "请尽快确认其安全")[:20]},
        "thing3": {"value": shown_loc[:20]},
        "time4": {"value": datetime.now().strftime("%Y-%m-%d %H:%M")},
    }


def _audit(user_id: int, event_id: int, ok: bool):
    """紧急求助不在审计中间件的敏感前缀里,这里直接补一条留痕。"""
    try:
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO audit_logs(user_id, action, resource_type, resource_id, ip, ua, status, timestamp) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    user_id, "emergency_trigger", "emergency_event", str(event_id),
                    None, "server", "success" if ok else "denied",
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            conn.commit()
    except Exception as exc:  # 审计失败不能影响求助
        logger.error("[emergency] 审计写入失败: %s", exc)


def _serialize_event(event: dict) -> dict:
    """把落库行还原成对外结构(deduped 响应复用同一形状)。"""
    summary = {}
    try:
        summary = json.loads(event.get("channel_summary") or "{}")
    except Exception:
        summary = {}
    return {
        "event_id": event.get("id"),
        "trigger_source": event.get("trigger_source"),
        "is_realtime": event.get("latitude") is not None,
        "summary": summary.get("summary") or {
            "total": event.get("target_count") or 0,
            "delivered": event.get("delivered_count") or 0,
            "failed": event.get("failed_count") or 0,
            "skipped": event.get("skipped_count") or 0,
            "mock": 0,
        },
        "results": summary.get("results") or [],
        "created_at": event.get("created_at"),
    }


async def trigger(
    user_id: int,
    *,
    trigger_source: str = "page",
    emergency_text: str = "",
    symptom: Optional[str] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    address: Optional[str] = None,
    request_id: Optional[str] = None,
) -> dict:
    """触发一次紧急求助。

    Returns: {ok, event_id, deduped, is_realtime, pushed_count, summary{...}, results[...]}
    Raises:  EmergencyRateLimited(超小时配额)
    """
    dedupe_key = _dedupe_key(user_id, request_id)

    # 快路径:已存在同键事件 → 直接返回(不加锁,减少热点等待)
    existed = repositories.get_emergency_event_by_dedupe(dedupe_key)
    if existed:
        logger.info("[emergency] 命中幂等键 user=%s key=%s", user_id, dedupe_key)
        return {**(_serialize_event(existed)), "ok": True, "deduped": True,
                "pushed_count": (existed.get("delivered_count") or 0)}

    async with _lock_of(user_id):
        # 二次检查:并发下另一请求可能刚写完
        existed = repositories.get_emergency_event_by_dedupe(dedupe_key)
        if existed:
            return {**(_serialize_event(existed)), "ok": True, "deduped": True,
                    "pushed_count": (existed.get("delivered_count") or 0)}

        hour_ago = (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        if repositories.count_emergency_events_since(user_id, hour_ago) >= config.EMERGENCY_MAX_PER_HOUR:
            _audit(user_id, 0, ok=False)
            raise EmergencyRateLimited(config.EMERGENCY_MAX_PER_HOUR)

        user = repositories.get_user(user_id) or {}
        who = _who_of(user)
        is_realtime, loc_label = _loc_label(user_id, latitude, longitude, address)
        page = _landing_page(latitude, longitude, address, symptom)

        template_id = config.WX_SUBSCRIBE_TEMPLATES.get(FAMILY_EMERGENCY_SCENE)
        contacts = repositories.list_emergency_contacts(user_id)

        # 短信小时配额:订阅消息走不通时才用,所以要预留余量判断
        sms_used = repositories.sum_sms_count_since(user_id, hour_ago)
        sms_left = max(0, config.SMS_RATE_LIMIT_PER_HOUR - sms_used)
        sms_attempts = 0

        results: list[dict] = []
        for c in contacts:
            name = c.get("member_name") or "家人"
            openid = c.get("member_openid")
            target_user_id = c.get("member_user_id")
            phone = c.get("phone") or ""
            shown_loc = loc_label if (bool(c.get("address_shared")) and loc_label) else "位置未提供"

            # ---- 通道 1:微信订阅消息 ----
            sub_reason = ""
            if not template_id:
                sub_reason = "no_template"
            elif not (openid or target_user_id):
                sub_reason = "no_openid"
            else:
                data = _subscribe_data(who, emergency_text, shown_loc)
                try:
                    if openid:
                        res = await subscribe_service.send_subscribe_to_openid(
                            openid, template_id, data, page=page
                        )
                    else:
                        res = await subscribe_service.send_subscribe(
                            target_user_id, template_id, data, page=page
                        )
                except Exception as exc:
                    logger.warning("[emergency] 订阅消息异常 member=%s err=%s", name, type(exc).__name__)
                    res = None

                if res is not None and res.get("mock"):
                    # dev 环境:明确标 mock 并**停止**,不再走短信。否则联调会被短信刷屏,
                    # 而且 mock 语义就是「链路通但没真发」,不应计入送达。
                    results.append({
                        "member_id": c.get("id"), "member": name, "name": name,
                        "channel": "subscribe", "status": "mock", "reason": "dev_mock",
                    })
                    continue
                if res is not None:
                    results.append({
                        "member_id": c.get("id"), "member": name, "name": name,
                        "channel": "subscribe", "status": "sent", "reason": "",
                    })
                    continue
                sub_reason = "subscribe_failed"

            # ---- 通道 2:短信(仅当有手机号 + 通道开启 + 还有配额) ----
            if not phone:
                results.append({
                    "member_id": c.get("id"), "member": name, "name": name,
                    "channel": "none", "status": "skipped", "reason": f"{sub_reason},no_phone",
                })
                continue
            if not config.SMS_ENABLED:
                results.append({
                    "member_id": c.get("id"), "member": name, "name": name,
                    "channel": "none", "status": "skipped", "reason": f"{sub_reason},sms_disabled",
                })
                continue
            if sms_left <= 0:
                results.append({
                    "member_id": c.get("id"), "member": name, "name": name,
                    "channel": "sms", "status": "skipped", "reason": "sms_rate_limited",
                })
                continue

            sms_left -= 1
            sms_attempts += 1
            try:
                sms_res = await sms_service.send_emergency(
                    phone, who, symptom or emergency_text, loc_label or "位置未提供"
                )
            except Exception as exc:
                logger.warning("[emergency] 短信异常 member=%s err=%s", name, type(exc).__name__)
                sms_res = sms_service.SmsResult(
                    status="failed", provider="unknown", reason=f"exception:{type(exc).__name__}"
                )
            reason = f"{sub_reason},{sms_res.reason}" if sub_reason else sms_res.reason
            results.append({
                "member_id": c.get("id"), "member": name, "name": name,
                "channel": "sms", "status": sms_res.status, "reason": reason or "",
            })

        delivered = sum(1 for r in results if r["status"] == "sent")
        failed = sum(1 for r in results if r["status"] == "failed")
        skipped = sum(1 for r in results if r["status"] == "skipped")
        mocked = sum(1 for r in results if r["status"] == "mock")
        summary = {
            "total": len(contacts),
            "delivered": delivered,
            "failed": failed,
            "skipped": skipped,
            "mock": mocked,
        }

        try:
            event_id = repositories.add_emergency_event(
                user_id,
                trigger_source=trigger_source,
                symptom_enc=crypto.encrypt_field(user_id, symptom) if symptom else None,
                emergency_text_enc=crypto.encrypt_field(user_id, emergency_text) if emergency_text else None,
                latitude=latitude,
                longitude=longitude,
                address=(address or "")[:200] or None,
                target_count=len(contacts),
                delivered_count=delivered,
                failed_count=failed,
                skipped_count=skipped,
                sms_count=sms_attempts,
                channel_summary=json.dumps(
                    {"summary": summary, "results": results}, ensure_ascii=False
                ),
                dedupe_key=dedupe_key,
            )
        except Exception as exc:
            # 唯一索引冲突 = 并发下的另一次触发已经写进去了,读回来当幂等处理
            logger.warning("[emergency] 事件写入冲突(视作幂等) key=%s err=%s", dedupe_key, type(exc).__name__)
            existed = repositories.get_emergency_event_by_dedupe(dedupe_key)
            if existed:
                return {**(_serialize_event(existed)), "ok": True, "deduped": True,
                        "pushed_count": (existed.get("delivered_count") or 0)}
            raise

        _audit(user_id, event_id, ok=True)
        logger.info(
            "[emergency] user=%s event=%s source=%s total=%s delivered=%s failed=%s skipped=%s mock=%s sms=%s",
            user_id, event_id, trigger_source, len(contacts), delivered, failed, skipped, mocked, sms_attempts,
        )
        return {
            "ok": True,
            "event_id": event_id,
            "deduped": False,
            "is_realtime": is_realtime,
            "pushed_count": delivered,
            "summary": summary,
            "results": results,
        }


def get_event_detail(user_id: int, event_id: int) -> Optional[dict]:
    """「查看详情」用:返回事件摘要 + 解密后的症状/原文。"""
    event = repositories.get_emergency_event(event_id, user_id)
    if not event:
        return None
    detail = _serialize_event(event)
    detail["symptom"] = crypto.decrypt_field(user_id, event.get("symptom_enc")) if event.get("symptom_enc") else ""
    detail["emergency_text"] = (
        crypto.decrypt_field(user_id, event.get("emergency_text_enc"))
        if event.get("emergency_text_enc") else ""
    )
    detail["address"] = event.get("address") or ""
    detail["latitude"] = event.get("latitude")
    detail["longitude"] = event.get("longitude")
    return detail
