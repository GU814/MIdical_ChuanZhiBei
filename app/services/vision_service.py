"""
图片识别服务(Vision) - 图片输入 -> 文本

通过 OpenAI 兼容的多模态 chat 接口完成图片理解:消息中含 image_url(data URL),
由多模态模型返回对图片中信息的结构化文字描述(检查报告/化验单/处方/病历/症状照片等)。

- 本地 Ollama:需 `ollama pull llava`(或 qwen2.5vl),VISION_MODEL 设为对应模型名
- OpenAI:VISION_MODEL 设为 gpt-4o-mini 等多模态模型

设计要点:
- 未启用(VISION_ENABLED=false)时抛 NotImplementedError -> 路由转 501
- 图片以 base64 data URL 内联,避免临时落盘与额外存储
- 异常安全:底层异常向上抛出,由路由统一转 502
"""

import base64
import ipaddress
import logging
import mimetypes
import os
from pathlib import Path
from urllib.parse import urlparse

import config

logger = logging.getLogger(__name__)

# 懒加载的同步客户端(图片识别为一次性请求,放线程池即可)
_client = None

# 解析后的模型名缓存(避免每次识别都去探测 Ollama)
_resolved_model: str | None = None


class VisionModelUnavailable(RuntimeError):
    """视觉模型缺失/不可用。路由据此返回 503 + 可执行提示,而不是笼统的 502。"""


class VisionServiceUnavailable(VisionModelUnavailable):
    """
    本地 Ollama 视觉服务未启动/不可达(与"服务在但缺模型"区分开)。

    继承 VisionModelUnavailable 是为了让现有 `except VisionModelUnavailable -> 503`
    自动生效,同时调用方仍可按类型给出不同的修复指引。
    """


def _ollama_tags_url() -> str | None:
    """从 OpenAI 兼容 base_url 反推 Ollama 的 /api/tags 地址;非 Ollama 返回 None"""
    base = (config.VISION_API_BASE_URL or "").rstrip("/")
    if not base:
        return None
    # http://127.0.0.1:11434/v1 -> http://127.0.0.1:11434/api/tags
    if base.endswith("/v1"):
        base = base[:-3]
    if not _is_local_base(base) and "11434" not in base and "ollama" not in base.lower():
        # 明确不是 Ollama(如 OpenAI 云端),不做本地探测
        return None
    # 本机/内网地址一律按 Ollama 处理:端口可以自定义,不能只认 11434,
    # 否则 Ollama 换端口后「服务没启动」会被误判成「云端后端」而放行到 502。
    return base.rstrip("/") + "/api/tags"


def _is_local_base(base: str) -> bool:
    """判断 base_url 是否指向本机/内网(决定是否禁用环境代理、是否允许自动拉起 Ollama)"""
    host = (urlparse(base or "").hostname or "").lower()
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        addr = ipaddress.ip_address(host)
        return addr.is_private or addr.is_loopback
    except ValueError:
        # 域名形式:仅把显式带 ollama 字样的当作自建本地服务
        return "ollama" in host


def _no_proxy_client(base: str, timeout: float | None = None):
    """
    构造 httpx 客户端。

    ⚠️ `httpx.Client(proxy=None)` **不等于**禁用代理:trust_env 默认 True,仍会读
    HTTP_PROXY / HTTPS_PROXY,本地回环请求可能被转发到代理而报
    "upstream connect failed"(排查时极具误导性)。
    本地/内网后端显式 trust_env=False 直连;云端后端保留默认,不破坏需要代理出网的部署。
    """
    import httpx

    kw: dict = {}
    if timeout is not None:
        kw["timeout"] = timeout
    if _is_local_base(base):
        kw.update(proxy=None, trust_env=False)
    try:
        return httpx.Client(**kw)
    except TypeError:
        # 老版本 httpx 用 proxies 参数而非 proxy
        kw.pop("proxy", None)
        if _is_local_base(base):
            kw["proxies"] = None
        return httpx.Client(**kw)


def probe_vision_backend(timeout: float = 3.0) -> dict:
    """
    一次探测说清「视觉后端现在到底能不能用」。

    返回 {local, ok, models, error, base_url}:
      local  = 是否本地 Ollama 后端(云端 OpenAI 兼容后端为 False,不做本地探测)
      ok     = 服务是否可达;非本地后端恒为 True
      models = 已安装模型名;error = 不可达原因

    把「服务没启动」与「服务在但缺模型」分开是本次修复的关键:旧逻辑把
    /api/tags 失败折叠成空列表,于是 resolve_model() 反而"信任配置"放行、
    health 误报 ok=true,真正报错要等到请求模型时才变成一句笼统的 502。
    """
    base = config.VISION_API_BASE_URL or ""
    tags_url = _ollama_tags_url()
    result = {
        "local": tags_url is not None,
        "ok": True,
        "models": [],
        "error": "",
        "base_url": base,
    }
    if not tags_url:
        return result
    try:
        with _no_proxy_client(base, timeout=timeout) as c:
            r = c.get(tags_url)
        if r.status_code != 200:
            if r.status_code in (404, 405):
                # 端口通、但没有 /api/tags => 本地跑的是 LM Studio / vLLM 之类
                # 非 Ollama 的 OpenAI 兼容服务,不该被判成"服务没启动",交回配置直连。
                result["local"] = False
                return result
            result["ok"] = False
            result["error"] = f"/api/tags 返回 HTTP {r.status_code}"
            return result
        result["models"] = [str(m.get("name") or "") for m in (r.json().get("models") or [])]
        return result
    except Exception as e:  # noqa: BLE001 - 探测失败只作状态,不抛给调用方
        result["ok"] = False
        result["error"] = str(e) or type(e).__name__
        return result


def list_ollama_models(timeout: float = 3.0) -> list[str]:
    """列出 Ollama 已拉取的模型名;不可达/非 Ollama 后端返回空列表(保持旧签名)"""
    status = probe_vision_backend(timeout)
    if status["local"] and not status["ok"]:
        logger.warning("读取 Ollama 模型列表失败: %s", status["error"])
    return status["models"]


OLLAMA_START_HINT = (
    "图片识别模型服务未启动:无法连接 {base}。\n"
    "请启动 Ollama 后重新上传图片:双击桌面 Ollama 应用,或执行 `ollama serve`;"
    "也可运行项目根目录的 start-all.bat(会自动拉起并体检)。"
)


def service_unavailable_message(status: dict | None = None) -> str:
    """统一的「服务没起来」提示,路由 503 / 启动日志 / health 共用一份文案"""
    base = (status or {}).get("base_url") or config.VISION_API_BASE_URL
    return OLLAMA_START_HINT.format(base=base)


def ensure_ollama_running(wait_seconds: float = 8.0) -> bool:
    """
    后端启动时兜底拉起本地 Ollama(仅本地地址 + 开关开启时生效)。

    现场常直接 `python -m uvicorn app.main:create_app` 起后端,绕过 start-all.bat
    的 check_env.py --fix,于是 Ollama 不会被自动启动,文本/图片链路一起失效
    且日志毫无线索。只在探测确实不可达时尝试,失败仅警告,绝不阻断后端启动。
    """
    if not config.VISION_ENABLED or not getattr(config, "VISION_AUTO_START_OLLAMA", True):
        return False
    status = probe_vision_backend(timeout=1.5)
    if status["ok"] or not status["local"] or not _is_local_base(status["base_url"]):
        return bool(status["ok"])

    import shutil
    import subprocess
    import time

    exe = shutil.which("ollama")
    if not exe:
        for p in (
            Path.home() / "AppData" / "Local" / "Programs" / "Ollama" / "ollama.exe",
            Path("C:/Program Files/Ollama/ollama.exe"),
        ):
            if p.exists():
                exe = str(p)
                break
    if not exe:
        logger.warning("未找到 ollama 可执行文件,无法自动拉起模型服务")
        return False
    try:
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        subprocess.Popen(
            [exe, "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        logger.warning("检测到 Ollama 未运行,已尝试自动拉起(%s)", exe)
    except Exception as e:
        logger.warning("自动拉起 Ollama 失败: %s", e)
        return False

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if probe_vision_backend(timeout=1.0)["ok"]:
            logger.info("Ollama 已就绪")
            return True
        time.sleep(0.5)
    return False


def is_vision_model(name: str) -> bool:
    """按已知多模态模型前缀判断该模型是否可用于图片识别"""
    n = (name or "").lower()
    return any(n.startswith(p) or p in n for p in config.VISION_KNOWN_MODELS)


def resolve_model(force: bool = False) -> str:
    """
    确定本次调用实际使用的视觉模型。

    优先级:
      1. 本地 Ollama 不可达 -> 抛 VisionServiceUnavailable(路由 503 + 可执行指引),
         不再"信任配置"硬闯到一次注定失败的 502;
      2. 云端 OpenAI 兼容后端 -> 不做本地探测,信任 VISION_MODEL 配置;
      3. .env 显式配置且该模型确实已安装 -> 直接用;
      4. 自动 fallback(VISION_MODEL_AUTO_FALLBACK=true) -> 挑第一个已装多模态模型;
      5. 都拿不到 -> 抛 VisionModelUnavailable,附上 `ollama pull` 命令。
    """
    global _resolved_model
    if _resolved_model and not force:
        return _resolved_model

    configured = (config.VISION_MODEL or "").strip()
    status = probe_vision_backend()
    installed = status["models"]

    # 「服务没起来」必须先于一切配置判断:以前这里拿到 installed=[] 就信任配置,
    # 于是 health 误报 ok=true、请求最终 502,现场完全看不出是 Ollama 没开。
    if status["local"] and not status["ok"]:
        _resolved_model = None
        raise VisionServiceUnavailable(service_unavailable_message(status))

    if not status["local"]:
        # 云端后端无从探测,只能信任配置
        if configured and configured.lower() not in ("auto", "default"):
            _resolved_model = configured
            return configured
        _resolved_model = None
        raise VisionModelUnavailable(
            "使用云端视觉服务时请在 .env 显式配置 VISION_MODEL(如 gpt-4o-mini)。"
        )

    if configured and configured.lower() not in ("auto", "default"):
        if configured in installed or f"{configured}:latest" in installed:
            _resolved_model = configured
            return configured
        if not installed:
            _resolved_model = None
            raise VisionModelUnavailable(
                f"视觉模型服务已运行,但尚未拉取任何模型。请执行：ollama pull {configured}"
            )
        if not config.VISION_MODEL_AUTO_FALLBACK:
            _resolved_model = None
            raise VisionModelUnavailable(
                f"图片识别模型 \"{configured}\" 未安装。请执行：ollama pull {configured}"
            )
        logger.warning("配置的视觉模型 %s 未安装,尝试自动改用已安装的多模态模型", configured)

    known = [m for m in installed if is_vision_model(m)]
    if not installed:
        _resolved_model = None
        raise VisionModelUnavailable(
            "视觉模型服务已运行,但尚未拉取任何模型。"
            "请执行：ollama pull qwen2.5vl:3b（推荐，中文/化验单识别更准）"
        )
    if not known:
        _resolved_model = None
        raise VisionModelUnavailable(
            "当前未安装任何多模态(视觉)模型,图片识别不可用。"
            "请任选其一拉取：ollama pull qwen2.5vl:3b（推荐）或 ollama pull llava:7b。"
            f"已安装模型：{', '.join(installed)}"
        )

    _resolved_model = known[0]
    logger.info("图片识别自动选用多模态模型: %s", _resolved_model)
    return _resolved_model


# 识别系统提示词:聚焦医学场景,客观提取、不编造
#
# ⚠️ 这里的**图片类型枚举必须包含"药品包装/药板/说明书"**:
# 3B 级视觉模型对系统提示词里的枚举非常敏感,之前只列了"检查报告/化验单/处方/病历/皮肤照片",
# 结果药品包装不在枚举内时,模型会直接走"与医学无关"的保守分支,输出一句
# "图片中未看到明确的医学信息" —— 表现就是"上传药品照片后模型什么都不认"(已实测复现)。
VISION_SYSTEM_PROMPT = """你是一位医学辅助信息识别助手。用户会上传一张图片,可能是检查报告、化验单、处方、病历、皮肤/伤口照片,也可能是药品包装盒、药板(铝塑板)、药品说明书。

请遵守:
1. 先判断图片属于哪一类,再按该类别提取关键信息,不要一上来就下"与医学无关"的结论;
2. 用中文、结构化地输出(患者信息、检查/检验项目与数值、诊断、用药、药品名称与规格、可见的症状或体征描述等);
3. 绝不编造图中不存在的信息;看不清或无法确定的内容明确标注"不确定/看不清";
4. 只有在图片确实与医学、药品都无关时,才说明"图片中未看到明确的医学信息";
5. 输出简洁、客观,便于后续问诊助手据此继续提问与采集信息。"""


# 非医疗建议免责声明。模型经常"忘记"输出,这里在服务端做一次兜底补齐,
# 保证任何一条图片识别结果都带着它 —— 医疗场景下这行字不能指望模型自觉。
DISCLAIMER = "⚠️ 以上为图片识别结果的整理,不构成医疗建议;用药与诊疗请遵医嘱或咨询医师/药师。"

# 场景化任务提示词。
#
# 为什么要它:「只上传图片 + 一句通用提问」时,3B 视觉模型没有任务约束,
# 要么答非所问,要么保守地说"没看到医学信息"。场景提示词把"要输出什么、按什么结构"
# 钉死,是让小模型稳定产出可用结果的最低成本手段。
VISION_SCENE_PROMPTS: dict[str, str] = {
    # 自动:先判类型再按类型给结构,覆盖绝大多数"随手拍一张"的场景
    "auto": (
        "先判断这张图属于哪一类(药品包装/药板/说明书、检查或化验报告、处方、病历、症状照片、其他),然后按类别输出:\n"
        "· 药品类:先给出药品名称(通用名,有商品名一并给出)与剂型规格,再按三块输出 —— "
        "① 适应症与用途 ② 用法用量 ③ 禁忌与注意事项;\n"
        "· 报告/处方/病历类:提取患者信息、检查或检验项目与数值、诊断、用药;\n"
        "· 症状照片类:客观描述可见表现,不做诊断;\n"
        "· 其他:如实说明图中内容。\n"
        "图中没有或看不清的项目写「图中未提供」,不要猜测。"
    ),
    # 药品:强制三段式结构
    "drug": (
        "这是一张药品相关图片(药盒/药板/说明书)。请完成:\n"
        "1) 药品名称:通用名(商品名),剂型与规格;\n"
        "2) ① 适应症与用途;\n"
        "3) ② 用法用量;\n"
        "4) ③ 禁忌与注意事项。\n"
        "图中没有或看不清的项目写「图中未提供」,不要猜测、不要编造。"
    ),
    # 报告:检查单/化验单/病历的数值化提取
    "report": (
        "这是一张检查报告、化验单或病历图片。请提取:患者基本信息、检查/检验项目及数值"
        "(注明参考范围与升高/降低箭头)、诊断结论、医嘱用药。\n"
        "看不清或图中没有的项目写「图中未提供」,不要猜测、不要编造。"
    ),
}

# 允许的场景值(路由层与提示词共用,避免前端传错值静默退化)
VISION_SCENES = tuple(VISION_SCENE_PROMPTS.keys())


def scene_prompt(scene: str | None) -> str:
    """把场景名翻译成任务提示词;未知/缺省一律回落到 auto"""
    return VISION_SCENE_PROMPTS.get((scene or "").strip().lower(), VISION_SCENE_PROMPTS["auto"])


def _extract_drug_name(ocr_text: str) -> str:
    """从 OCR 文本中提取药品名称(通用名优先)"""
    lines = ocr_text.strip().split("\n")
    for line in lines[:5]:
        line = line.strip()
        if not line or len(line) < 2:
            continue
        # 跳过标题性文字
        if line in ("药品类", "药品名称", "通用名", "商品名"):
            continue
        # 常见格式: "药品名称:xxx" 或 "1) 药品名称:xxx"
        if ":" in line or "：" in line:
            parts = line.replace("：", ":").split(":", 1)
            if len(parts) == 2:
                name = parts[1].strip()
                # 去除括号内容和剂型
                name = name.split("(")[0].split("（")[0].split(",")[0].split("，")[0].strip()
                if name and len(name) >= 2:
                    return name
        # 纯药名行(去除剂型描述)
        clean = line.split("(")[0].split("（")[0].split(",")[0].split("，")[0].strip()
        if clean and 2 <= len(clean) <= 20 and not any(k in clean for k in ["适应症", "用法", "禁忌", "注意", "规格"]):
            return clean
    return ""


def _verify_drug_knowledge(ocr_text: str) -> str:
    """验证药品识别结果并补充知识库信息"""
    try:
        from app.services import drug_kb
    except ImportError:
        logger.warning("药品知识库模块不可用,跳过验证")
        return ocr_text
    
    # 提取药名
    drug_name = _extract_drug_name(ocr_text)
    if not drug_name:
        return f"💭 思考过程:\n• 图片识别完成,但未能提取到明确的药品名称\n• 建议:请上传更清晰的药品说明书或药盒照片\n\n{ocr_text}"
    
    # 查询知识库
    matched_drug, score = drug_kb.resolve_drug(drug_name, min_score=0.45)
    
    # 构建思考过程
    thinking = ["💭 思考过程:"]
    thinking.append(f"• 图片识别到药品名称: {drug_name}")
    
    if not matched_drug:
        thinking.append(f"• 知识库匹配: 未找到该药物(相似度 {score:.2f})")
        thinking.append("• 结论: 知识库中暂无该药物的说明信息")
        result = "\n".join(thinking)
        result += f"\n\n抱歉,我的知识库中暂时没有\"{drug_name}\"的详细说明信息。为了您的用药安全,请:\n"
        result += "1. 仔细阅读药品说明书的完整内容\n"
        result += "2. 咨询医师或药师获取专业用药指导\n"
        result += "3. 如有疑问请及时就医\n\n"
        result += f"以下是图片识别的原始内容(仅供参考):\n{ocr_text}"
        return result
    
    thinking.append(f"• 知识库匹配: 找到\"{matched_drug}\"(相似度 {score:.2f})")
    thinking.append("• 正在提取知识库中的药品信息...")
    
    # 获取知识库完整信息
    sections = drug_kb.section_map(matched_drug)
    if not sections:
        thinking.append("• 警告: 知识库数据异常,无法获取详细信息")
        return "\n".join(thinking) + f"\n\n{ocr_text}"
    
    thinking.append(f"• 已找到 {len(sections)} 个章节的详细信息")
    
    # 构建最终输出
    output = ["\n".join(thinking), "", "=" * 40, f"【{matched_drug}】药品说明", "=" * 40, ""]
    
    # 优先展示关键章节
    priority_sections = ["通用名与常见商品名", "适应症", "用法与用量", "禁忌", "注意事项", "不良反应", "药物相互作用"]
    displayed = set()
    
    for sec_name in priority_sections:
        if sec_name in sections:
            content = sections[sec_name].replace(f"【{matched_drug}】\n", "").strip()
            output.append(f"## {sec_name}")
            output.append(content)
            output.append("")
            displayed.add(sec_name)
    
    # 补充其他章节
    for sec_name, content in sections.items():
        if sec_name not in displayed:
            content = content.replace(f"【{matched_drug}】\n", "").strip()
            output.append(f"## {sec_name}")
            output.append(content)
            output.append("")
    
    return "\n".join(output)


def _ensure_disclaimer(text: str) -> str:
    """补齐免责声明(模型没写就服务端补,保证每条结果都有)"""
    if not text:
        return text
    # 模型已经表达过类似意思就不再重复
    if ("医疗建议" in text) or ("遵医嘱" in text):
        return text
    # "没看到医学信息"这类无实质内容的回复,补免责声明反而像答非所问
    if "未看到明确的医学信息" in text:
        return text
    return f"{text}\n\n{DISCLAIMER}"


def _get_client():
    """获取 Vision 专用 OpenAI 兼容客户端(懒加载单例)"""
    global _client
    if _client is not None:
        return _client
    from openai import OpenAI

    try:
        # 本地后端禁用环境代理(proxy=None 单独用不生效,详见 _no_proxy_client 注释)
        http_client = _no_proxy_client(config.VISION_API_BASE_URL)
        _client = OpenAI(
            api_key=config.VISION_API_KEY if config.VISION_API_KEY else "not-needed",
            base_url=config.VISION_API_BASE_URL,
            timeout=config.LLM_TIMEOUT,
            http_client=http_client,
        )
    except Exception as e:
        logger.error(f"Vision 客户端初始化失败: {e}")
        raise
    return _client


def _guess_mime(filename: str | None) -> str:
    """根据文件名推断 MIME,未知回退为 png"""
    if filename:
        mime, _ = mimetypes.guess_type(filename)
        if mime:
            return mime
    return "image/png"


def _looks_like_connection_error(msg: str) -> bool:
    """粗判连接类错误(兼顾代理返回的英文与 Windows 中文「积极拒绝」提示)"""
    m = (msg or "").lower()
    return any(k in m for k in (
        "connect", "refused", "拒绝", "timed out", "timeout", "10061",
        "name or service not known", "temporarily unavailable",
    ))


def recognize(
    image_bytes: bytes,
    filename: str | None = None,
    prompt: str | None = None,
    scene: str | None = None,
) -> str:
    """
    识别图片内容,返回文字描述。

    Args:
        image_bytes: 完整图片文件的二进制内容
        filename: 原始文件名(用于推断 MIME)
        prompt: 可选的识别指令;给了它就不套用场景模板(便于调试与特殊诉求)
        scene: 识别场景(auto/drug/report),决定任务约束与输出结构
    Returns:
        模型返回的文字描述(已 strip,并兜底补齐免责声明)
    Raises:
        NotImplementedError: 图片识别未启用
        VisionServiceUnavailable: 本地模型服务未启动
        VisionModelUnavailable: 模型缺失
        Exception: 识别失败
    """
    global _resolved_model
    if not config.VISION_ENABLED:
        raise NotImplementedError(
            "图片识别未启用:请在 .env 设置 VISION_ENABLED=true 并配置 VISION_MODEL"
            "(需多模态模型,本地 Ollama 可 `ollama pull llava` 或 qwen2.5vl)。"
        )

    if not image_bytes:
        raise ValueError("图片内容为空")

    mime = _guess_mime(filename)
    b64 = base64.b64encode(image_bytes).decode("ascii")
    data_url = f"data:{mime};base64,{b64}"

    user_text = prompt or scene_prompt(scene)
    client = _get_client()
    model = resolve_model()
    try:
        resp = _call(client, model, user_text, data_url)
    except Exception as e:  # noqa: BLE001 - 统一做一次"模型名失效"的兜底重试
        name = type(e).__name__
        msg = str(e)
        if "not found" in msg.lower() or "NotFound" in name:
            # 缓存的模型名已失效/未安装:强制重新解析一次再试
            _resolved_model = None
            try:
                model = resolve_model(force=True)
            except VisionModelUnavailable:
                raise
            if model and model != getattr(e, "model", None):
                logger.warning("视觉模型 %s 调用 404,自动改用 %s 重试", config.VISION_MODEL, model)
                resp = _call(client, model, user_text, data_url)
            else:
                raise VisionModelUnavailable(
                    f"图片识别模型 \"{config.VISION_MODEL}\" 未安装。请执行：ollama pull {config.VISION_MODEL}"
                ) from e
        else:
            # Ollama 中途掉线 / 缓存命中后服务已停:转 503 + 可执行指引,
            # 而不是让用户只看到一句"图片识别失败: connection refused"。
            if _looks_like_connection_error(msg):
                status = probe_vision_backend(timeout=2.0)
                if status["local"] and not status["ok"]:
                    _resolved_model = None
                    raise VisionServiceUnavailable(service_unavailable_message(status)) from e
            logger.error(f"图片识别调用失败: {e}")
            raise

    text = (resp.choices[0].message.content or "").strip()
    
    # 药品场景:验证知识库并补充完整信息
    if scene and scene.strip().lower() == "drug":
        text = _verify_drug_knowledge(text)
    
    return _ensure_disclaimer(text)


def _call(client, model: str, user_text: str, data_url: str):
    """单次多模态 chat 调用(便于在上层做模型名兜底重试)"""
    return client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": VISION_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            },
        ],
        max_tokens=config.VISION_MAX_TOKENS,
        temperature=0,
    )
