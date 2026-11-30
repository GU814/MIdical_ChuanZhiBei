"""语音助手「小医」的 L2 意图解析(POST /api/assistant/command)。

为什么需要 L2:
前端 L1 是确定性规则(词典 + 正则 + 打分),覆盖「打开记录」「导出PDF」这类常见说法,
耗时 <5ms;但口语会说成「我这几天老睡不着想找人聊聊」「把上次那个单子发给医生」——
规则匹配不到,而把文本直接送进问诊又会答非所问。L2 用本地 7B 把这句话映射到同一份意图表。

三条约束(缺一就会出事):
1) **不信任模型返回的 route**。模型只被允许输出 intent/slots/confidence/reply,
   route 一律由服务端查 INTENT_CATALOG 补齐 —— 否则幻觉 intent 会被前端当命令执行(可能触发清数据);
2) **slots 白名单裁剪**。模型爱顺手多返回字段,只保留该 intent 声明过的槽位;
3) **统一 fallback**。超时 / 空 JSON / 幻觉 intent / 低置信度,全部落到 assistant.unknown,
   route=none:**不跳任何页面**,只提示"没听懂,再说一次"。历史实现把失败一律兜到
   consult.ask,用户说"查看咨询记录"结果被模型判失败时会被送进问诊页 —— 属于误跳转。
   症状描述仍由显式规则/提示词交给 consult.ask,不再由兜底隐式承担。

INTENT_CATALOG 必须与 miniapp/src/services/assistant/intents.ts 的 id 集合一致,
tests/test_assistant_command.py::test_catalog_parity 会解析那个文件双向比对。
"""

import asyncio
import logging
import re
import time
from collections import defaultdict, deque
from typing import Optional

import config
import llm_client

logger = logging.getLogger(__name__)

# 单次 L2 的瞬时并发上限:本地 7B 在 8G 显存上并发 4 个就会排队到超时
_semaphore = asyncio.Semaphore(4)

# 每用户调用时间戳(分钟级窗口),只需进程内,超限就降级
_rate: dict[int, deque] = defaultdict(deque)

FALLBACK_INTENT = "assistant.unknown"


def _act(action: str) -> dict:
    return {"type": "action", "action": action}


def _tab(url: str) -> dict:
    return {"type": "switchTab", "url": url}


def _nav(url: str) -> dict:
    return {"type": "navigateTo", "url": url}


def _none() -> dict:
    """刻意不跳页:失败兜底与"只播报不导航"的意图都用这个。"""
    return {"type": "none"}


# ==================== 意图目录(唯一真值) ====================
# 结构: id -> {title, slots, route}
#   slots: 该 intent 允许模型输出的槽位(白名单);空列表 = 不接受任何槽位
INTENT_CATALOG: dict[str, dict] = {
    # ---- 全局导航 ----
    "nav.home": {"title": "打开首页", "slots": [], "route": _tab("/pages/index/index")},
    "nav.consult": {"title": "打开在线问诊", "slots": [], "route": _tab("/pages/consult/index")},
    "nav.records": {"title": "打开就诊记录列表", "slots": [], "route": _tab("/pages/records/index")},
    # 「咨询记录」与「发起咨询」是两个完全不同的目的地。历史实现只有 nav.consult,
    # 千问看到"咨询"二字就容易判成打开问诊页,用户要看记录却被送进问诊。
    # 这里显式给出独立意图,并由 _consult_records_guard 做确定性纠偏。
    "nav.consultRecords": {
        "title": "打开我的咨询记录(历史问诊/就诊记录)", "slots": [],
        "route": _tab("/pages/records/index"),
    },
    "nav.profile": {"title": "打开个人中心", "slots": [], "route": _tab("/pages/profile/index")},
    "nav.family": {"title": "打开家庭成员页", "slots": [], "route": _nav("/pages/family/index")},
    "nav.privacy": {"title": "打开隐私与数据安全页", "slots": [], "route": _nav("/pages/privacy/index")},
    "nav.location": {"title": "打开我的地点页", "slots": [], "route": _nav("/pages/location/index")},

    # ---- 首页 ----
    "index.continue": {"title": "继续上次未完成的问诊", "slots": [], "route": _tab("/pages/consult/index")},
    "index.unfinished": {"title": "查看是否有未完成的问诊", "slots": [], "route": _tab("/pages/records/index")},

    # ---- 问诊 ----
    "consult.ask": {
        "title": "把用户描述的症状直接发给医生(问诊)",
        "slots": ["text"], "route": _act("consult_ask"),
    },
    "consult.new": {"title": "新建对话/重新开始问诊", "slots": [], "route": _act("consult_new")},
    "consult.history": {"title": "查看历史会话", "slots": [], "route": _act("consult_history")},
    "consult.voice": {"title": "用语音输入", "slots": [], "route": _act("consult_voice")},
    "consult.image": {"title": "上传或拍摄检查单图片", "slots": [], "route": _act("consult_image")},
    "consult.report": {"title": "查看本次问诊报告", "slots": [], "route": _act("consult_report")},
    "consult.stop": {"title": "停止正在生成的回复", "slots": [], "route": _act("consult_stop")},

    # ---- 就诊记录 ----
    "records.latest": {"title": "打开最近一条就诊记录", "slots": [], "route": _act("records_open_latest")},
    "records.open_index": {
        "title": "打开第 N 条就诊记录", "slots": ["index"], "route": _act("records_open_index"),
    },
    "records.refresh": {"title": "刷新记录列表", "slots": [], "route": _act("records_refresh")},
    "records.load_more": {"title": "加载更多更早的记录", "slots": [], "route": _act("records_load_more")},

    # ---- 记录详情 ----
    "record.export": {"title": "把报告导出为 PDF", "slots": [], "route": _act("record_export")},
    "record.share": {"title": "生成报告分享链接", "slots": [], "route": _act("record_share")},

    # ---- 我的 ----
    "profile.edit": {"title": "编辑个人资料", "slots": ["field"], "route": _act("profile_edit")},
    "profile.avatar": {"title": "更换头像", "slots": [], "route": _act("profile_avatar")},
    "profile.subscribe": {"title": "订阅复诊提醒/打开通知", "slots": [], "route": _act("profile_subscribe")},
    "profile.logout": {"title": "退出登录", "slots": [], "route": _act("profile_logout")},

    # ---- 隐私 ----
    "privacy.share_off": {"title": "关闭报告分享", "slots": [], "route": _act("privacy_share_off")},
    "privacy.cache_off": {"title": "关闭本地缓存", "slots": [], "route": _act("privacy_cache_off")},
    "privacy.clear": {"title": "清除本机数据", "slots": [], "route": _act("privacy_clear")},

    # ---- 地点 ----
    "location.pick": {"title": "添加常用地点(选点)", "slots": [], "route": _act("location_pick")},
    "location.current": {"title": "定位并保存当前位置", "slots": [], "route": _act("location_locate")},
    "location.set_default": {"title": "把某个地点设为默认", "slots": ["name", "index"], "route": _act("location_set_default")},
    "location.delete": {"title": "删除某个常用地点", "slots": ["name", "index"], "route": _act("location_delete")},

    # ---- 家庭成员 ----
    "family.add": {"title": "打开添加家庭成员弹层", "slots": [], "route": _act("family_add")},
    "family.invite": {"title": "为某位家人生成邀请二维码", "slots": ["name"], "route": _act("family_invite")},
    "family.accept": {"title": "接受家人的绑定邀请", "slots": [], "route": _act("family_accept")},
    "family.list": {"title": "查看已绑定家庭成员", "slots": [], "route": _act("family_list")},
    "family.toggle": {
        "title": "开关某位家人的推送/地址共享/状态查看",
        "slots": ["name", "key", "value"], "route": _act("family_toggle"),
    },

    # ---- 紧急求助 ----
    "emergency.start": {
        "title": "紧急求助:通知家人并发送当前位置", "slots": ["symptom"],
        "route": _act("emergency_start"),
    },
    "emergency.call120": {"title": "拨打 120 急救电话", "slots": [], "route": _act("emergency_call120")},
    "emergency.notify": {
        "title": "只把当前位置发给家人,不拨 120", "slots": ["name", "symptom"],
        "route": _act("emergency_start"),
    },
    "emergency.status": {"title": "查询上次求助是否送达", "slots": [], "route": _act("emergency_status")},

    # ---- 助手自控 ----
    "assistant.wake": {"title": "唤醒应答(你好小医)", "slots": [], "route": _act("assistant_help")},
    "assistant.cancel": {"title": "取消当前操作", "slots": [], "route": _act("assistant_cancel")},
    "assistant.repeat": {"title": "重复上一句回复", "slots": [], "route": _act("assistant_repeat")},
    "assistant.close": {"title": "关闭语音精灵", "slots": [], "route": _act("assistant_close")},
    "assistant.help": {"title": "介绍能做什么", "slots": [], "route": _act("assistant_help")},
    # 无法识别/匹配失败时只回话不跳页,避免"说记录进咨询"。slots.text 保留用户原话供前端展示。
    "assistant.unknown": {
        "title": "没听懂,请再说一次", "slots": ["text"], "route": _none(),
    },
}

# 高频精确说法:命中直接返回,不占 GPU。key 必须是**归一化后**的文本
# (前端 normalize.ts 会去标点/全角/同音;这里只放最稳定的短句)
FAST_PATH: dict[str, str] = {
    "回首页": "nav.home",
    "首页": "nav.home",
    "打开记录": "nav.records",
    "看记录": "nav.records",
    "我的记录": "nav.records",
    "打开病历": "nav.records",
    "咨询记录": "nav.consultRecords",
    "我的咨询记录": "nav.consultRecords",
    "查看咨询记录": "nav.consultRecords",
    "个人咨询记录": "nav.consultRecords",
    "问诊记录": "nav.consultRecords",
    "咨询历史": "nav.consultRecords",
    "个人中心": "nav.profile",
    "打开我的": "nav.profile",
    "开始问诊": "nav.consult",
    "我要咨询": "nav.consult",
    "定位": "location.current",
    "定位一下": "location.current",
    "定位当前位置": "location.current",
    "定位我现在的位置": "location.current",
    "帮我定位我现在的位置": "location.current",
    "我的位置": "location.current",
    "我现在的位置": "location.current",
    "当前位置": "location.current",
    "我在哪": "location.current",
    "我在哪儿": "location.current",
    "把位置发给家人": "emergency.notify",
    "把我的位置发给家人": "emergency.notify",
    "位置发给家人": "emergency.notify",
    "家庭成员": "nav.family",
    "紧急求助": "emergency.start",
    "救命": "emergency.start",
    "叫救护车": "emergency.call120",
    "打120": "emergency.call120",
    "取消": "assistant.cancel",
    "关闭精灵": "assistant.close",
    "帮助": "assistant.help",
}


# 自查位置的确定性护栏（与前端 matcher.ts::isCurrentLocationRequest 保持同一口径）。
# 历史上"帮我定位我现在的位置"被 L1 漏掉后，L2/兜底都返回 consult.ask，
# 用户说定位却进了咨询界面。这里在快通道之前再拦一次，且完全不占 GPU。
_SELF_LOCATION_RE = re.compile(
    r"定位|当前位置|现在的位置|我现在位置|我的位置|所在位置|我在哪|我在哪儿"
)
_LOCATION_SHARE_RE = re.compile(
    r"位置发给|把.{0,4}位置发给|发给.{0,6}(家人|家属|儿子|女儿|爸爸|妈妈|亲友)"
    r"|通知.{0,6}(家人|家属|儿子|女儿|爸爸|妈妈)"
    r"|告诉.{0,6}(家人|家属|儿子|女儿|爸爸|妈妈)|求助|救护车|120|急救"
)


def _is_self_location_request(text: str) -> bool:
    """只查自己的位置；明确要把位置发给别人或求助的交给 emergency.notify。"""
    return bool(_SELF_LOCATION_RE.search(text or "") and not _LOCATION_SHARE_RE.search(text or ""))


# 「查看咨询记录」的确定性护栏。
#
# 为什么必须独立于 LLM:千问看到"咨询"会判 nav.consult(问诊页),看到"记录"又可能
# 判 nav.records(就诊记录)。用户原话"我想查看一下个人的咨询记录"两个词都有,
# 属于典型的高混淆句式。既然后果是"跳错页面",就不能只靠提示词赌模型理解。
_CONSULT_RECORDS_RE = re.compile(
    r"咨询记录|问诊记录|咨询历史|历史咨询|咨询过的记录|我的咨询|看过的咨询"
)
# 「发起一次新咨询」的明确说法,防止被上面的"咨询"关键词误伤
_NEW_CONSULT_RE = re.compile(r"我要咨询|开始问诊|开始咨询|重新问诊|新建问诊|找医生看病")


def is_consult_records_request(text: str) -> bool:
    """是否明确要查看自己的咨询记录(而不是发起新问诊)。"""
    t = text or ""
    return bool(_CONSULT_RECORDS_RE.search(t) and not _NEW_CONSULT_RE.search(t))


def enforce_page_rules(text: str, intent_id: str) -> tuple[str, str]:
    """对模型返回的意图做**页面级纠偏**:返回 (最终 intent, 纠偏原因)。

    只纠正"会跳到错误页面"的高置信场景,其余完全信任模型。纠偏结果在响应里
    记为 source='rule',便于前端与日志区分这是护栏而不是模型判断。
    """
    if is_consult_records_request(text) and intent_id != "nav.consultRecords":
        return "nav.consultRecords", "consult_records_guard"
    if _is_self_location_request(text) and intent_id != "location.current":
        return "location.current", "self_location_guard"
    if intent_id == "location.current" and _LOCATION_SHARE_RE.search(text or ""):
        return "emergency.notify", "location_share_guard"
    return intent_id, ""


SYSTEM_PROMPT = """你是微信小程序「小医」的语音助手指令解析器。你的唯一任务是把用户的一句话映射到下面列表里的一个意图。

只输出 JSON,不要解释,不要 markdown。

## 可用意图(id | 说明 | 可用槽位)
{catalog}

## 当前页面
{page}

## 最近用过的意图(用于理解"它/那个/上次")
{recent}

## 规则
1. intent 只能取上面列表里的 id;完全无法判断时输出 {fallback}。
2. 不要输出 route,由服务端决定。
3. confidence 是 0~1 的小数。低于 0.5 请直接给 {fallback}。
4. reply 是一句 15 字以内的中文口语,用于语音播报,不要带标点以外的修饰。
5. 症状描述(如"我头疼三天了")用 consult.ask,把原话放进 slots.text;非症状请求禁止用 consult.ask 兜底。
6. "救命""快叫家人""我不行了"用 emergency.start,不要用 emergency.call120。
7. "定位/我在哪/我的位置/查当前位置"是 location.current;只有明确"把位置发给家人"才用 emergency.notify。
8. "咨询记录/问诊记录/咨询历史/我的咨询"一律用 nav.consultRecords(打开记录页),**绝不能用 nav.consult**;nav.consult 只用于"我要咨询/开始问诊"这类发起新问诊的说法。
9. 完全无法判断或置信度<0.5时输出 {fallback},不要猜一个导航意图 —— 猜错会跳错页面。
10. 指代("上次那个""它")结合当前页面与最近意图判断。

## 输出格式(严格遵守)
{{"intent":"...","slots":{{}},"confidence":0.0,"reply":"..."}}"""


def _fallback(text: str, reason: str = "", latency_ms: int = 0) -> dict:
    """所有失败路径的统一出口:**不跳页**。

    历史实现兜到 consult.ask:任何模型失败都会把用户送进问诊页。用户说"查看咨询记录"
    而模型超时,结果就是跳进咨询 —— 与需求"匹配失败不得误跳转"直接冲突。
    现在统一返回 assistant.unknown(route=none),只把听到的原话回传,由前端用气泡提示。

    置信度写 1.0 是刻意的:unknown 不是"不确定的意图",而是**确定的失败结论**,
    前端不会因此弹确认框,也不会把它当成可执行导航。
    """
    out = _build(
        FALLBACK_INTENT,
        {"text": text},
        1.0,
        "fallback",
        "没听懂,请再说一次",
        latency_ms,
    )
    out["reason"] = reason
    return out


def _catalog_lines() -> str:
    lines = []
    for iid, meta in INTENT_CATALOG.items():
        slots = "/".join(meta["slots"]) if meta["slots"] else "-"
        lines.append(f"{iid} | {meta['title']} | {slots}")
    return "\n".join(lines)


# 启动自检:FALLBACK_INTENT 必须是一个真实存在的意图。
# 历史 bug:它曾被设为不在目录里的 "consult_free_text",导致所有兜底路径
# 返回一个前端无法识别的 intent —— 且这类错误只在运行时才暴露。
if FALLBACK_INTENT not in INTENT_CATALOG:  # pragma: no cover
    raise RuntimeError(
        f"FALLBACK_INTENT={FALLBACK_INTENT!r} 不在 INTENT_CATALOG 中,"
        f"可用:{sorted(INTENT_CATALOG)}"
    )


def _rate_limited(user_id: int) -> bool:
    now = time.time()
    window = _rate[user_id]
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= config.ASSISTANT_RATE_PER_MIN:
        return True
    window.append(now)
    return False


def _build(intent_id: str, slots: dict, confidence: float, source: str,
           reply: str, latency_ms: int) -> dict:
    meta = INTENT_CATALOG[intent_id]
    allowed = set(meta["slots"])
    clean = {k: v for k, v in (slots or {}).items() if k in allowed}
    return {
        "intent": intent_id,
        "slots": clean,
        "confidence": round(max(0.0, min(1.0, confidence)), 3),
        "route": meta["route"],
        "reply": (reply or meta["title"])[:30],
        "source": source,
        "latency_ms": latency_ms,
    }


async def _call_llm(text: str, page: str, recent: list) -> dict:
    prompt = SYSTEM_PROMPT.format(
        catalog=_catalog_lines(),
        page=page or "unknown",
        recent="、".join(recent[:5]) if recent else "无",
        fallback=FALLBACK_INTENT,
    )
    timeout_s = max(0.5, config.ASSISTANT_LLM_TIMEOUT_MS / 1000.0)
    async with _semaphore:
        return await asyncio.wait_for(
            asyncio.to_thread(
                llm_client.chat_json,
                prompt,
                text,
                # ⚠️ 必须显式传 model:llm_client 的默认模型是问诊模型(huatuo-o1:7b,
                # 带思维链),在 3s 超时下几乎必然 fallback —— 等于 L2 常年失效。
                model=config.ASSISTANT_LLM_MODEL,
                temperature=0.0,
                max_tokens=config.ASSISTANT_LLM_MAX_TOKENS,
                # 给 client 的超时略小于外层 wait_for,让 SDK 自己先失败,
                # 避免 wait_for 取消后后台线程还挂着 60s 默认超时
                timeout=max(0.5, timeout_s - 0.3),
                max_retries=1,
            ),
            timeout=timeout_s,
        )


def warmup_l2_model(timeout_s: float = 60.0) -> bool:
    """把 L2 模型拉进显存/常驻进程,避免"当天第一句话必然超时"。

    Ollama 首次推理要加载模型(3B 约 3s),恰好超过 ASSISTANT_LLM_TIMEOUT_MS,
    结果第一轮必走 fallback —— 而这种失败只在服务重启后复现一次,极难定位。
    由 main.py 在后台线程调用;失败一律吞掉(预热是优化,不是依赖)。
    """
    if not config.ASSISTANT_L2_ENABLED:
        return False
    started = time.time()
    try:
        _call_llm_sync("你好", "", [], timeout_s=timeout_s)
        logger.info("[assistant] L2 模型预热完成 %.0fms", (time.time() - started) * 1000)
        return True
    except Exception as exc:
        logger.warning("[assistant] L2 模型预热失败: %s", type(exc).__name__)
        return False


def _call_llm_sync(text: str, page: str, recent: list, timeout_s: float = 60.0) -> dict:
    """_call_llm 的同步版本(预热用,不参与 asyncio 超时控制)。"""
    prompt = SYSTEM_PROMPT.format(
        catalog=_catalog_lines(),
        page=page or "unknown",
        recent="、".join(recent[:5]) if recent else "无",
        fallback=FALLBACK_INTENT,
    )
    return llm_client.chat_json(
        prompt,
        text,
        model=config.ASSISTANT_LLM_MODEL,
        temperature=0.0,
        max_tokens=config.ASSISTANT_LLM_MAX_TOKENS,
        timeout=timeout_s,
        max_retries=1,
    )


async def handle_command(user_id: int, text: str, context: Optional[dict] = None) -> dict:
    """把一句话解析成意图。永不抛异常。"""
    started = time.time()
    raw_text = (text or "").strip()[:200]
    ctx = context or {}
    page = str(ctx.get("page") or "")
    recent = ctx.get("recent_intents") or []

    def elapsed() -> int:
        return int((time.time() - started) * 1000)

    if not raw_text:
        return _fallback("", "empty_text", elapsed())

    # 1) 快速通道:精确说法直接返回,不占 GPU。
    #    只去空格不够——用户打字/ASR 常带"。""啊",先把非文字字符剥掉再查表。
    fast_key = re.sub(r"[^\w\u4e00-\u9fff]", "", raw_text.replace(" ", ""))
    fast = FAST_PATH.get(fast_key)
    if fast:
        return _build(fast, {}, 1.0, "rule", INTENT_CATALOG[fast]["title"], elapsed())

    # 1.5) 自查位置的确定性护栏：先于 L2 与兜底,避免被改写成 consult.ask。
    if _is_self_location_request(fast_key):
        return _build(
            "location.current", {}, 1.0, "rule",
            INTENT_CATALOG["location.current"]["title"], elapsed(),
        )

    # 1.6) 咨询记录护栏:不依赖模型。"我想查看一下个人的咨询记录"同时含"咨询/记录",
    #      是 nav.consult 与 nav.records 的高混淆句式,直接锁定记录页。
    if is_consult_records_request(fast_key):
        return _build(
            "nav.consultRecords", {}, 1.0, "rule",
            INTENT_CATALOG["nav.consultRecords"]["title"], elapsed(),
        )

    # 2) L2 关闭 → 直接降级(前端已有一整套 L1 规则,关掉 L2 系统仍可用)
    if not config.ASSISTANT_L2_ENABLED:
        return _fallback(raw_text, "l2_disabled", elapsed())

    # 3) 限流 → 降级而不是报错(语音场景弹 429 体验更差)
    if _rate_limited(user_id):
        logger.info("[assistant] 触发分钟级限流 user=%s", user_id)
        return _fallback(raw_text, "rate_limited", elapsed())

    # 4) 调模型
    try:
        data = await _call_llm(raw_text, page, list(recent))
    except asyncio.TimeoutError:
        logger.info("[assistant] L2 超时 %sms", config.ASSISTANT_LLM_TIMEOUT_MS)
        return _fallback(raw_text, "timeout", elapsed())
    except Exception as exc:
        logger.warning("[assistant] L2 调用异常: %s", type(exc).__name__)
        return _fallback(raw_text, f"error:{type(exc).__name__}", elapsed())

    if not isinstance(data, dict) or not data:
        return _fallback(raw_text, "empty_json", elapsed())

    intent_id = data.get("intent")
    try:
        confidence = float(data.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0

    # 页面级纠偏:千问已经调用了,但结果若与确定性规则冲突,以规则为准。
    # 这样既满足"唤醒后接入千问识别",又保证"咨询记录绝不跳到咨询页"。
    intent_id, guard_reason = enforce_page_rules(
        raw_text, intent_id if isinstance(intent_id, str) else ""
    )
    source = "llm"
    if guard_reason:
        logger.info("[assistant] 页面规则纠偏 intent=%s reason=%s", intent_id, guard_reason)
        source = "rule"
        confidence = max(confidence, 0.9)

    if intent_id not in INTENT_CATALOG:
        # 幻觉 intent(模型有时会编 "delete_all_records")——一律不执行
        logger.info("[assistant] 幻觉 intent=%s,已降级", intent_id)
        return _fallback(raw_text, "unknown_intent", elapsed())

    if confidence < 0.5:
        return _fallback(raw_text, "low_confidence", elapsed())

    slots = data.get("slots") if isinstance(data.get("slots"), dict) else {}
    out = _build(intent_id, slots, confidence, source, str(data.get("reply") or ""), elapsed())
    if guard_reason:
        out["reason"] = guard_reason
    return out
