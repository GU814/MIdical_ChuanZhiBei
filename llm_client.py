"""
LLM 调用封装模块 - 医学问诊智能体
使用 OpenAI 兼容 API 格式，支持 DeepSeek / Ollama / 其他兼容 API
"""

import json
import logging
import re
import time
from typing import Optional

from openai import OpenAI, AsyncOpenAI

import config

logger = logging.getLogger(__name__)

# 全局 LLM 客户端（懒加载）
_client = None

# 全局异步 LLM 客户端（流式输出用，懒加载）
_async_client = None


def _get_client() -> OpenAI:
    """获取 OpenAI 兼容 API 客户端（懒加载单例）"""
    global _client
    if _client is not None:
        return _client

    try:
        import httpx
        try:
            http_client = httpx.Client(proxy=None)
        except TypeError:
            http_client = httpx.Client(proxies=None)

        _client = OpenAI(
            api_key=config.API_KEY if config.API_KEY else "not-needed",
            base_url=config.API_BASE_URL,
            timeout=config.LLM_TIMEOUT,
            http_client=http_client,
        )
        logger.info(f"LLM 客户端已初始化，地址: {config.API_BASE_URL}，模型: {config.MODEL_NAME}")
        return _client
    except Exception as e:
        logger.error(f"LLM 客户端初始化失败: {e}")
        try:
            _client = OpenAI(
                api_key=config.API_KEY if config.API_KEY else "not-needed",
                base_url=config.API_BASE_URL,
                timeout=config.LLM_TIMEOUT,
            )
            logger.info(f"LLM 客户端已初始化（无自定义HTTP），地址: {config.API_BASE_URL}")
            return _client
        except Exception as e2:
            logger.error(f"LLM 客户端初始化最终失败: {e2}")
            raise


def _get_async_client() -> AsyncOpenAI:
    """获取 OpenAI 兼容异步 API 客户端（懒加载单例，用于流式输出）"""
    global _async_client
    if _async_client is not None:
        return _async_client

    try:
        import httpx
        try:
            http_client = httpx.AsyncClient(proxy=None)
        except TypeError:
            http_client = httpx.AsyncClient(proxies=None)

        _async_client = AsyncOpenAI(
            api_key=config.API_KEY if config.API_KEY else "not-needed",
            base_url=config.API_BASE_URL,
            timeout=config.LLM_TIMEOUT,
            http_client=http_client,
        )
        logger.info(f"异步 LLM 客户端已初始化，地址: {config.API_BASE_URL}")
        return _async_client
    except Exception as e:
        logger.warning(f"异步 LLM 客户端（自定义HTTP）初始化失败，尝试默认: {e}")
        try:
            _async_client = AsyncOpenAI(
                api_key=config.API_KEY if config.API_KEY else "not-needed",
                base_url=config.API_BASE_URL,
                timeout=config.LLM_TIMEOUT,
            )
            logger.info(f"异步 LLM 客户端已初始化（无自定义HTTP），地址: {config.API_BASE_URL}")
            return _async_client
        except Exception as e2:
            logger.error(f"异步 LLM 客户端初始化最终失败: {e2}")
            raise


# ==================== 推理标记归一化（HuatuoGPT-o1 等）====================
# 部分医学推理模型（如 FreedomIntelligence/HuatuoGPT-o1）不使用 <think> 标签，
# 而是固定输出两段：
#     ## Thinking
#     [推理过程]
#
#     ## Final Response
#     [最终回答]
#
# 本项目的下游链路统一按 <think>...</think> 处理，共 4 处消费点：
#   - _strip_think_stream()     非 raw 流式
#   - _split_think_stream()     raw 流式（consultation 与 react 都调它）
#   - consultation._VisibleStreamFilter
#   - consultation._parse_llm_response（无条件正则剥离 <think>）
# 因此只需在 LLM 出口处做一次「协议归一化」，把上面的标记翻译成 <think>/</think>，
# 下游一行都不用改。无该标记时严格 no-op（回退 qwen2.5 等模型时行为完全不变）。

# 大小写不敏感；顺序无关（_find_marker 取最靠前的命中）
_OPEN_MARKERS = ("## thinking", "### thinking", "#### thinking", "# thinking")
_CLOSE_MARKERS = ("## final response", "### final response",
                  "#### final response", "# final response")


def _find_marker(text: str, markers) -> tuple:
    """在 text 中找最靠前的标记（大小写不敏感）。

    Returns:
        (位置, 命中的标记原文)；未命中返回 (-1, "")
    """
    if not text or not markers:
        return -1, ""
    low = text.lower()
    best_pos, best_marker = -1, ""
    for m in markers:
        p = low.find(m)
        if p != -1 and (best_pos == -1 or p < best_pos):
            best_pos, best_marker = p, m
    return best_pos, best_marker


def _marker_hold_len(text: str, markers) -> int:
    """返回 text 末尾应扣留的长度：其末尾 k 个字符恰好是某标记的前缀。

    用于流式场景下标记被切分（如 "## Thi" + "nking"）时，
    暂存半个标记以避免提前透出。
    """
    if not text or not markers:
        return 0
    low = text.lower()
    max_len = max(len(m) for m in markers)
    for k in range(min(len(low), max_len - 1), 0, -1):
        tail = low[-k:]
        if any(m.startswith(tail) for m in markers):
            return k
    return 0


class _ReasoningMarkerNormalizer:
    """把 "## Thinking / ## Final Response" 两段式输出归一化为 <think>...</think>。

    设计要点：
    - 无标记时严格 no-op（回退其它模型时行为不变）；
    - 流式安全：跨 chunk 的半个标记会被扣留，不提前透出；
    - 收尾安全：只出现 Thinking 而没有 Final Response 时自动补 </think>。
      这一点是必须的——consultation._parse_llm_response 用的是**非贪婪**正则
      r'<think>.*?</think>'，缺闭合标签会导致匹配失败，思维链泄漏进正文与对话历史。
    """

    def __init__(self):
        self._buf = ""
        self._in_think = False   # 已输出 <think> 且尚未输出 </think>
        self._closed = False     # 已输出过 </think>（之后再出现的 Thinking 头按正文处理）
        self._skip_nl = False    # 吞掉标记后紧跟的一个换行，避免正文前多出空行

    def _actionable(self) -> tuple:
        """当前仍可能被识别的标记集合（决定流式扣留范围）。

        - 未进入 think 时，孤立的 "## Final Response" 头也要吃掉，避免泄漏；
        - 已闭合后不再识别 Thinking 头，避免把正文重新关进 think。
        """
        ms = list(_CLOSE_MARKERS)
        if not self._in_think and not self._closed:
            ms += list(_OPEN_MARKERS)
        return tuple(ms)

    def _emit(self, s: str) -> str:
        """输出前的收尾处理：标记刚被消费掉时，吞掉紧随其后的空行/换行。

        模型通常在 "## Final Response" 后空一行再写正文，若不吞掉，
        患者可见正文会以一个空行开头（流式下表现为首帧是一串换行）。
        """
        if not s:
            return ""
        if self._skip_nl:
            stripped = s.lstrip("\r\n")
            if stripped:
                self._skip_nl = False
                return stripped
            # 整段都是换行：继续处于"吞换行"状态
            return ""
        return s

    def feed(self, text: str) -> str:
        """喂入一段增量文本，返回归一化后的文本（标记已替换为 <think>/</think>）"""
        if not text:
            return ""
        self._buf += text
        out = []
        while True:
            markers = self._actionable()
            pos, matched = _find_marker(self._buf, markers)
            if pos == -1:
                hold = _marker_hold_len(self._buf, markers)
                keep = len(self._buf) - hold
                if keep > 0:
                    out.append(self._emit(self._buf[:keep]))
                    self._buf = self._buf[keep:]
                break

            out.append(self._emit(self._buf[:pos]))
            # 标记本身不输出：替换成 <think> / </think> 之外，还要吞掉紧随的空行
            self._buf = self._buf[pos + len(matched):]
            self._skip_nl = True

            if matched in _CLOSE_MARKERS:
                if self._in_think:
                    out.append("</think>")
                    self._in_think = False
                self._closed = True
            elif not self._closed:
                out.append("<think>")
                self._in_think = True
        return "".join(out)

    def flush(self) -> str:
        """流结束时的收尾：补 </think> 并吐出剩余文本"""
        tail = self._emit(self._buf)
        self._buf = ""
        if self._in_think and not self._closed:
            self._in_think = False
            self._closed = True
            return tail + "</think>"
        return tail


def normalize_reasoning_markers(text: str) -> str:
    """非流式版本：把整段文本中的两段式标记归一化为 <think>...</think>。

    无标记时原样返回（no-op）。与流式版本共用同一状态机，语义完全一致。
    """
    if not text:
        return text
    normalizer = _ReasoningMarkerNormalizer()
    return normalizer.feed(text) + normalizer.flush()


def chat(
    system_prompt: str,
    user_prompt: str,
    history: list = None,
    temperature: float = None,
    model: str = None,
    max_tokens: int = None,
) -> str:
    """
    调用 LLM 进行对话，返回回复文本
    Args:
        system_prompt: 系统提示词
        user_prompt: 用户消息
        history: 对话历史（可选），格式: [{"role": "user/assistant", "content": "..."}]
        temperature: 温度参数（可选）
        model: 模型名（可选，默认 config.MODEL_NAME）。
               报告生成等场景需显式指定 REPORT_MODEL_NAME，否则会回退到默认的推理模型，
               思维链会把耗时放大十倍以上。
        max_tokens: 输出预算（可选，默认 config.MAX_TOKENS）
    Returns:
        LLM 回复的文本内容
    """
    temperature = temperature if temperature is not None else config.DEFAULT_TEMPERATURE
    model = model or config.MODEL_NAME
    max_tokens = max_tokens if max_tokens is not None else config.MAX_TOKENS
    client = _get_client()

    # 构建消息列表
    messages = [{"role": "system", "content": system_prompt}]

    # 添加对话历史
    if history:
        messages.extend(history)

    # 添加当前用户消息
    messages.append({"role": "user", "content": user_prompt})

    # 重试逻辑
    for attempt in range(1, config.LLM_MAX_RETRIES + 1):
        try:
            response = client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            result = response.choices[0].message.content.strip()
            # 归一化 HuatuoGPT-o1 等推理模型的两段式输出（## Thinking / ## Final Response）
            # 为 <think>...</think>，供下游统一处理；无标记时原样返回。
            result = normalize_reasoning_markers(result)
            logger.debug(f"LLM 调用成功（第 {attempt} 次），回复长度: {len(result)}")
            return result

        except Exception as e:
            logger.warning(f"LLM 调用失败（第 {attempt}/{config.LLM_MAX_RETRIES} 次）: {e}")
            if attempt < config.LLM_MAX_RETRIES:
                wait_time = attempt * 2  # 递增等待时间
                logger.info(f"等待 {wait_time} 秒后重试...")
                time.sleep(wait_time)
            else:
                logger.error(f"LLM 调用最终失败，已重试 {config.LLM_MAX_RETRIES} 次")
                if "connection" in str(e).lower() or "timeout" in str(e).lower():
                    return "抱歉，无法连接到 AI 服务。请检查 Ollama 是否已安装并运行，或运行 setup_offline.py 设置离线环境。"
                else:
                    return "抱歉，AI 服务暂时不可用，请稍后再试。"


def chat_json(
    system_prompt: str,
    user_prompt: str,
    temperature: float = None,
    model: str = None,
    max_tokens: int = None,
    timeout: float = None,
    max_retries: int = None,
) -> dict:
    """
    调用 LLM 并要求返回 JSON 格式结果
    Args:
        system_prompt: 系统提示词
        user_prompt: 用户消息
        temperature: 温度参数（可选）
        model: 模型名（可选，默认 CONSULT_MODEL_NAME）。
            ⚠️ 铁律：换模型必须显式传，否则静默回退到问诊模型。
        max_tokens: 输出上限（可选，默认 config.MAX_TOKENS）。
            意图解析这类短 JSON 传 256 能把首字延迟压下来。
        timeout: 单次请求超时秒数（可选）。语音助手要 2s 级别，不能吃默认的 60s。
        max_retries: 最大尝试次数（可选，默认 config.LLM_MAX_RETRIES=3）。
            对延迟敏感的场景传 1，避免超时后后台线程还在重试。
    Returns:
        解析后的 JSON 字典；解析失败返回空字典
    """
    temperature = temperature if temperature is not None else 0.1  # JSON 输出用低温度
    model = model or config.CONSULT_MODEL_NAME
    max_tokens = max_tokens or config.MAX_TOKENS
    attempts = max(1, max_retries or config.LLM_MAX_RETRIES)

    # 在系统提示词中追加 JSON 格式要求
    json_system_prompt = system_prompt + "\n\n请严格按照 JSON 格式输出，不要输出任何其他内容。"

    client = _get_client()
    if timeout:
        # with_options 返回新 client，不污染模块级单例
        client = client.with_options(timeout=timeout)

    messages = [
        {"role": "system", "content": json_system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    # 重试逻辑
    for attempt in range(1, attempts + 1):
        raw_content = ""
        try:
            response = client.chat.completions.create(
                # 原为硬编码 config.MODEL_NAME（默认推理模型，慢且 JSON 质量差）。
                # 统一改用问诊模型，与主链路保持一致。
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            raw_content = response.choices[0].message.content.strip()
            # 同 chat()：先归一化推理标记，避免思维链混入 JSON 提取
            raw_content = normalize_reasoning_markers(raw_content)

            # 尝试从 markdown 代码块中提取 JSON
            if "```json" in raw_content:
                json_str = raw_content.split("```json")[1].split("```")[0].strip()
            elif "```" in raw_content:
                json_str = raw_content.split("```")[1].split("```")[0].strip()
            else:
                json_str = raw_content

            result = json.loads(json_str)
            logger.debug(f"LLM JSON 调用成功（第 {attempt} 次）")
            return result

        except json.JSONDecodeError as e:
            logger.warning(f"LLM JSON 解析失败（第 {attempt} 次）: {e}")
            logger.debug(f"原始返回内容: {raw_content[:500]}")
            if attempt < attempts:
                time.sleep(attempt * 2)
            else:
                logger.error("LLM JSON 输出解析最终失败")
                return {}

        except Exception as e:
            logger.warning(f"LLM JSON 调用失败（第 {attempt} 次）: {e}")
            if attempt < attempts:
                time.sleep(attempt * 2)
            else:
                logger.error(f"LLM JSON 调用最终失败: {e}")
                return {}


def _strip_think_stream(delta: str, state: dict) -> str:
    """
    增量剥离 deepseek-r1 等推理模型的 <think>...</think> 思维链。
    支持标签被分片（跨多次 delta）的情况，仅在闭合标签之后才输出正文。
    Args:
        delta: 本次新增的文本片段
        state: 调用方需在多次调用间复用的状态字典，初始为 {"in_think": False, "buf": ""}
    Returns:
        应当对外输出的文本片段（已剔除思维链）
    """
    out = ""
    text = state["buf"] + delta
    i = 0
    while i < len(text):
        if state["in_think"]:
            end = text.find("</think>", i)
            if end == -1:
                # 思维链尚未闭合，缓存剩余内容等待后续
                state["buf"] = text[i:]
                break
            i = end + len("</think>")
            state["in_think"] = False
        else:
            start = text.find("<think>", i)
            if start == -1:
                # 剩余无思维链起始标签，全部输出
                out += text[i:]
                state["buf"] = ""
                break
            # 输出思维链之前的正文，进入思维链状态
            out += text[i:start]
            i = start + len("<think>")
            state["in_think"] = True
    return out


def _tail_keep_len(suffix: str, tag: str) -> int:
    """返回 suffix 末尾应扣留的长度:其末尾 k 个字符恰好是 tag 的前缀(0<=k<=len(tag))。
    用于在标签被分片时,暂存可能是标签开头/结尾的一部分,避免提前透出半个标签。"""
    max_hold = min(len(suffix), len(tag))
    for k in range(max_hold, 0, -1):
        if tag.startswith(suffix[-k:]):
            return k
    return 0


def _split_think_stream(delta: str, state: dict) -> list:
    """
    把增量文本切分为 (kind, text) 片段,kind in {"think","content"}。
    自动处理 <think>...</think> 标签被分片(跨多次 delta)的情况,标签本身不输出,
    仅输出标签内的「思考正文」作为 think 片段、标签外的作为 content 片段。
    跨 delta 的部分标签(如 "先<" 或 "...</think" 被切断)会暂存在 state["buf"],不提前透出。
    state: 调用方需在多次调用间复用的 {"in_think": False, "buf": ""}
    Returns:
        片段列表,如 [("content", "你好"), ("think", "让我先判断…")]
    """
    segs: list = []
    text = state["buf"] + delta
    n = len(text)
    i = 0
    out = ""  # 累积的可见正文(相邻正文合并为一段)
    while i < n:
        if state["in_think"]:
            end = text.find("</think>", i)
            if end == -1:
                # 思维链未闭合:扣留可能是 </think> 前缀的尾部,其余作为 think 透出
                hold = _tail_keep_len(text[i:], "</think>")
                emit = text[i:n - hold]
                if emit:
                    segs.append(("think", emit))
                state["buf"] = text[n - hold:]
                break
            think_text = text[i:end]
            if think_text:
                segs.append(("think", think_text))
            i = end + len("</think>")
            state["in_think"] = False
        else:
            start = text.find("<think>", i)
            if start == -1:
                # 无新的思维链起点:扣留可能是 <think> 前缀的尾部,其余作为正文透出
                hold = _tail_keep_len(text[i:], "<think>")
                emit = text[i:n - hold]
                if emit:
                    out += emit
                state["buf"] = text[n - hold:]
                break
            out += text[i:start]
            i = start + len("<think>")
            state["in_think"] = True
    if out:
        segs.append(("content", out))
    return segs


def _estimate_text_tokens(text: str) -> int:
    """粗估中文 token 数(1 字 ≈ 0.9 token)。只用于告警,不做精确裁剪。"""
    return int(len(text or "") * 0.9) + (1 if text else 0)


def _warn_if_prompt_too_long(system_prompt, history, user_prompt, model, max_tokens):
    """输入超过预算时告警,让「Ollama 静默截断」第一次可观测。

    背景:本项目不设置 num_ctx(由 Modelfile 决定,当前 huatuo-o1:7b 为 8192),
    而 OpenAI 兼容接口的 max_tokens 只限制输出,不限制输入。一旦
    「输入 token + max_tokens」超过 num_ctx,Ollama 会从**提示词开头**裁掉内容,
    最先丢失的正是系统提示词里的阶段规则与「禁止重复询问」约束 ——
    症状就是模型开始答非所问、反复问同一件事。日志里出现这条告警即可确认。
    """
    try:
        sys_t = _estimate_text_tokens(system_prompt)
        user_t = _estimate_text_tokens(user_prompt)
        hist_t = _estimate_text_tokens("".join(
            (m.get("content") or "") for m in (history or [])
        ))
        total = sys_t + hist_t + user_t
        limit = int(getattr(config, "CONSULT_CONTEXT_WARN_TOKENS", 6000))
        if total < limit:
            return
        logger.warning(
            "[context] 输入约 %s token(system=%s / history=%s 条=%s / user=%s),"
            " 输出预算=%s, 合计=%s; model=%s 若 num_ctx 小于该合计值,"
            "服务端会从提示词开头截断(系统规则最先丢失)",
            total, sys_t, len(history or []), hist_t, user_t,
            max_tokens, total + int(max_tokens or 0), model,
        )
    except Exception:  # noqa: BLE001 - 纯观测代码,绝不影响主流程
        pass


async def chat_stream(
    system_prompt: str,
    user_prompt: str,
    history: list = None,
    temperature: float = None,
    model: str = None,
    max_tokens: int = None,
    return_raw: bool = False,
) -> str:
    """
    异步流式调用 LLM，作为异步生成器逐段 yield 文本片段。
    默认自动剥离 <think> 思维链（推理模型），对外部只暴露最终回答正文。
    Args:
        system_prompt: 系统提示词
        user_prompt: 用户消息
        history: 对话历史（可选）
        temperature: 温度参数（可选）
        model: 指定模型名（可选，默认用 config.CONSULT_MODEL_NAME）
        max_tokens: 单次生成上限（可选，默认用 config.CONSULT_MAX_TOKENS）
        return_raw: 为 True 时原样透出(含 <think> 标签),交由调用方拆分 thinking/正文
            （用于向后端实时转发「思考过程」）。默认 False 保持历史行为。
    Yields:
        文本片段（str）
    """
    temperature = temperature if temperature is not None else config.DEFAULT_TEMPERATURE
    model = model or config.CONSULT_MODEL_NAME
    max_tokens = max_tokens or config.CONSULT_MAX_TOKENS
    client = _get_async_client()

    messages = [{"role": "system", "content": system_prompt}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": user_prompt})

    _warn_if_prompt_too_long(system_prompt, history, user_prompt, model, max_tokens)

    think_state = {"in_think": False, "buf": ""}
    # 归一化 HuatuoGPT-o1 等模型的 "## Thinking / ## Final Response" 两段式输出，
    # 翻译成 <think>/</think> 后再交给下面的 _strip_think_stream / 调用方拆分。
    # 无标记时严格 no-op（回退 qwen2.5 等模型时行为完全不变）。
    marker_normalizer = _ReasoningMarkerNormalizer()
    emitted_any = False

    for attempt in range(1, config.LLM_MAX_RETRIES + 1):
        try:
            stream = await client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                stream=True,
            )
            async for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                content = getattr(delta, "content", None) or ""
                # 新版 Ollama(0.11+)不再把思维链拼进 content,而是放在独立的
                # reasoning 字段。这里统一包装成 <think> 片段再交给上层拆分,
                # 这样「思考过程」能在推理阶段就实时透出,而不是等推理结束才见正文。
                reasoning = getattr(delta, "reasoning", None) or ""
                # 先做标记归一化，把 ## Thinking / ## Final Response 变成 <think>/</think>
                content = marker_normalizer.feed(content)
                if return_raw:
                    # 原样透出(可能含 <think> 思维链标签),由调用方负责拆分 thinking/正文
                    if reasoning:
                        yield f"<think>{reasoning}</think>"
                    if content:
                        emitted_any = True
                        yield content
                else:
                    out = _strip_think_stream(content, think_state)
                    if out:
                        emitted_any = True
                        yield out

            # 收尾：吐出归一化器暂存区，并在「只开不出关」时补 </think>。
            # 不补的话，模型漏输出 ## Final Response 时思维链会作为正文泄漏出去
            # （consultation._parse_llm_response 的非贪婪正则无法匹配未闭合的 <think>）。
            trailing = marker_normalizer.flush()
            if trailing:
                if return_raw:
                    emitted_any = True
                    yield trailing
                else:
                    out = _strip_think_stream(trailing, think_state)
                    if out:
                        emitted_any = True
                        yield out

            # 若整段都在思维链中（无正文），给出一个兜底提示
            if not emitted_any:
                yield "（模型未返回可见内容，请稍后重试或调整模型配置。）"
            return

        except Exception as e:
            logger.warning(f"流式 LLM 调用失败（第 {attempt}/{config.LLM_MAX_RETRIES} 次）: {e}")
            if attempt < config.LLM_MAX_RETRIES:
                wait_time = attempt * 2
                logger.info(f"等待 {wait_time} 秒后重试...")
                time.sleep(wait_time)
            else:
                logger.error(f"流式 LLM 调用最终失败，已重试 {config.LLM_MAX_RETRIES} 次")
                if "connection" in str(e).lower() or "timeout" in str(e).lower():
                    yield "抱歉，无法连接到 AI 服务。请检查 Ollama 是否已安装并运行，或运行 setup_offline.py 设置离线环境。"
                else:
                    yield "抱歉，AI 服务暂时不可用，请稍后再试。"
