"""
问诊逻辑模块 - 医学问诊智能体
实现5阶段状态机的多轮问诊流程

优化：将3次LLM调用合并为1次，大幅降低延迟
"""

import asyncio
import difflib
import json
import logging
import re
import threading
from typing import Optional

import config
import database
import llm_client
import knowledge_base
import report_generator
from react import loop as react_loop

logger = logging.getLogger(__name__)


# ==================== 流式可见文本过滤器 ====================

class _VisibleStreamFilter:
    """
    流式输出过滤器：只把「用户应该看到的正文」逐字透出给前端。

    解决的问题：
    1. deepseek-r1 等推理模型会把 <think>...</think> 思维链混在正文里；
    2. 问诊提示词要求模型在回复末尾附【JSON块】{...} 结构化数据，
       若原样流式转发，用户会看到一堆 JSON 代码。

    实现要点：
    - 逐字符状态机，跨 chunk 边界也不会漏判（标记可能被切成两半）
    - 命中隐藏标记后进入隐藏态，直到标记对应的结束条件满足才恢复
    - 未确定是否为标记前缀的尾部字符会暂存在缓冲区，避免提前吐出半个标记
    """

    _THINK_OPEN = "<think>"
    _THINK_CLOSE = "</think>"
    # 兼容 HuatuoGPT-o1 等模型的两段式标记（## Thinking / ## Final Response）。
    # 正常路径下 llm_client 出口已把它们归一化成 <think>/</think>；此处保留识别
    # 作为防御纵深，防止未来某条路径绕过归一化时患者直接看到标记原文。
    _THINK_OPENS = (
        "<think>", "## Thinking", "### Thinking", "#### Thinking", "# Thinking",
    )
    _THINK_CLOSES = (
        "</think>", "## Final Response", "### Final Response",
        "#### Final Response", "# Final Response",
    )
    _THINK_CLOSE_MAX = max(len(c) for c in _THINK_CLOSES)
    _FENCE = "```"
    # 中文/变体 JSON 块标记（提示词约定 JSON 放在回复最末尾）
    _JSON_MARKERS = ("【JSON块】", "【JSON】", "【json块】", "[JSON]", "【结构化数据】")

    _MAX_HOLD = max(
        max(len(o) for o in _THINK_OPENS), _THINK_CLOSE_MAX, len(_FENCE),
        max(len(m) for m in _JSON_MARKERS)
    )

    def __init__(self):
        self._pending = ""      # 暂存区（可能是标记前缀）
        self._state = "text"    # text | think | fence | json
        self._depth = 0         # json 态下的花括号深度
        self._brace_seen = False
        self._skip_nl = False   # 代码块闭合后吞掉紧随的一个换行，避免多出空行
        self._cand_at = None    # 疑似 JSON 起始位置（裸 { 无标记时的候选态）
        self._CAND_MAX = 64     # 候选态最长观望长度，超过则判定为普通文本

    # --- 内部工具 ---
    def _markers(self):
        return tuple(self._JSON_MARKERS) + self._THINK_OPENS + (self._FENCE,)

    def _flush_safe(self) -> str:
        """输出不可能再构成任何标记前缀的前半部分，尾巴留在暂存区"""
        if not self._pending:
            return ""
        hold = 0
        upper = min(len(self._pending), self._MAX_HOLD)
        for k in range(upper, 0, -1):
            tail = self._pending[-k:]
            if any(m.startswith(tail) for m in self._markers()):
                hold = k
                break
        if hold:
            safe = self._pending[:-hold]
            self._pending = self._pending[-hold:]
        else:
            safe = self._pending
            self._pending = ""
        return safe

    def _tail_keep(self, text: str, keep_len: int) -> None:
        """隐藏态下的尾部裁剪：只保留可能构成结束标记的后缀长度"""
        self._pending += text
        if len(self._pending) > keep_len:
            self._pending = self._pending[-keep_len:]

    # --- 对外接口 ---
    def feed(self, chunk: str) -> str:
        """喂入一段流式文本，返回应当展示给用户的部分"""
        if not chunk:
            return ""
        out = []
        for ch in chunk:
            if self._state == "think":
                self._tail_keep(ch, self._THINK_CLOSE_MAX)
                if any(self._pending.endswith(c) for c in self._THINK_CLOSES):
                    self._pending = ""
                    self._state = "text"
                continue

            if self._state == "fence":
                self._tail_keep(ch, len(self._FENCE))
                if self._pending.endswith(self._FENCE):
                    self._pending = ""
                    self._state = "text"
                    self._skip_nl = True
                continue

            if self._state == "json":
                # 等待 JSON 对象的花括号闭合，闭合后恢复正常文本
                if ch == "{":
                    self._depth += 1
                    self._brace_seen = True
                elif ch == "}":
                    self._depth -= 1
                    if self._brace_seen and self._depth <= 0:
                        self._state = "text"
                        self._pending = ""
                        self._depth = 0
                        self._brace_seen = False
                continue

            # state == candidate：看到裸 { 后短暂观望，判断是否为 JSON 对象
            if self._state == "candidate":
                self._pending += ch
                if ch in " \t\r\n":
                    # 空白不提供信息，继续观望（但设上限，避免长段文本被卡住）
                    if len(self._pending) - self._cand_at > self._CAND_MAX:
                        self._state = "text"
                        self._cand_at = None
                    continue
                if ch == '"' or ch == '}' or ch == '“':
                    # 确认是 JSON 对象（首字符为键名引号或空对象），丢弃候选片段进入隐藏态
                    self._pending = self._pending[:self._cand_at]
                    self._cand_at = None
                    if ch == '}':
                        self._state = "text"   # 空对象 {}, 直接结束
                    else:
                        self._state = "json"
                        self._depth = 1
                        self._brace_seen = True
                    continue
                # 不是 JSON（如正文里出现的普通花括号），恢复普通文本
                self._state = "text"
                self._cand_at = None
                continue

            # state == text
            if self._skip_nl:
                self._skip_nl = False
                if ch == "\n":
                    continue
            self._pending += ch
            if ch == "{":
                # 裸 {：进入候选态观望，判断后面是不是 JSON 对象的键名
                self._state = "candidate"
                self._cand_at = len(self._pending) - 1
                continue
            if any(self._pending.endswith(m) for m in self._JSON_MARKERS):
                self._pending = ""
                self._state = "json"
                self._depth = 0
                self._brace_seen = False
                continue
            if any(self._pending.endswith(o) for o in self._THINK_OPENS):
                self._pending = ""
                self._state = "think"
                continue
            if any(self._pending.endswith(c) for c in self._THINK_CLOSES):
                # 孤立的结束标记（没有对应的开始标记）：直接吃掉，
                # 避免患者看到 "## Final Response" 这类标记原文。
                self._pending = ""
                continue
            if self._pending.endswith(self._FENCE):
                self._pending = ""
                self._state = "fence"
                continue
            out.append(self._flush_safe())
        return "".join(out)

    def flush(self) -> str:
        """流结束时把暂存区剩余文本吐出（同时清理残留标记）"""
        tail = self._pending if self._state in ("text", "candidate") else ""
        self._pending = ""
        if not tail:
            return ""
        tail = re.sub(r"【JSON[块]?】\s*", "", tail)
        tail = re.sub(r"\[JSON\]\s*", "", tail)
        return tail

    @property
    def hidden(self) -> bool:
        """当前是否处于隐藏态（供调用方判断是否已开始输出正文）"""
        return self._state != "text"


class _TailSentenceGate:
    """按句切分流式正文,但**最后一句先压住不发**。

    为什么需要它:
    重复提问的判定必须等模型把问题说完(甚至整轮结束)才能做。如果这句话已经
    流给前端,修正就只能靠 `end.reply_clean` 把整个气泡覆盖一遍 —— 用户看到的
    是"正说着,突然整段变成别的内容"(实测两段文本公共前缀为 0)。

    压住最后一句之后,修正发生在**显示之前**,前端拿到的 `reply_clean` 与已经
    显示的内容完全一致,不会再有任何跳变。代价只是最后一句延迟到句末/整轮结束,
    通常不到 1 秒。
    """

    _BOUNDARY = "。！？!?\n"
    _HOLD_MAX = 200   # 单句过长时不再死等句号,先放出一部分,避免长时间空白

    def __init__(self, transform=None):
        self._buf = ""
        # 对"已经确定不是最后一句"的句子做的预处理(剥离复述开头、问句判重)。
        # 放在这里而不是事后整段处理,同样是为了避免已经显示的文本被改写。
        self._transform = transform
        self._partial = False   # 当前句已有前缀被放出 → 不可再整句删除

    def _first_boundary(self) -> int:
        for i, ch in enumerate(self._buf):
            if ch in self._BOUNDARY:
                return i
        return -1

    def _cut_point(self, cut: int) -> int:
        """溢出时尽量在逗号/顿号处截断,避免把半句话甩给用户。"""
        head = self._buf[:cut]
        for sep in ("，", "、", "；", ",", ";", " "):
            k = head.rfind(sep)
            if k >= cut // 2:
                return k + 1
        return cut

    def feed(self, chunk: str) -> str:
        """喂入增量,返回现在就可以安全显示的部分(不含最后一句)。"""
        self._buf += chunk or ""
        out = []
        while True:
            idx = self._first_boundary()
            # 句号就是缓冲区的最后一个字 → 它可能就是最后一句,先压住
            if idx < 0 or idx + 1 >= len(self._buf):
                break
            sent = self._buf[: idx + 1]
            self._buf = self._buf[idx + 1:]
            # 已经有前缀显示过的句子:不再过 transform(不能删,也不能剥前缀)
            if self._transform and not self._partial:
                sent = self._transform(sent)
            self._partial = False
            if sent:
                out.append(sent)
        hold_max = int(getattr(config, "CONSULT_TAIL_HOLD_MAX", self._HOLD_MAX) or self._HOLD_MAX)
        if len(self._buf) > hold_max:
            cut = self._cut_point(len(self._buf) - hold_max)
            out.append(self._buf[:cut])
            self._buf = self._buf[cut:]
            self._partial = True
            logger.warning("tail_gate_overflow 缓冲区=%d 上限=%d", len(self._buf), hold_max)
        return "".join(out)

    def take_tail(self) -> str:
        """取走压住的最后一句(流结束时调用)。"""
        tail, self._buf = self._buf, ""
        return tail


class _SentenceQuestionGate:
    """逐句问句防火墙:挂在 `_TailSentenceGate` 的 transform 上。

    为什么不是"从最后一个问句起全部压住":
    现场(会话 6475f6ad)一条回复里有 3 个问号,尾部窗口只护得住最后一个,
    前两个照样先流出去 —— 那正是 19:2x 那次泄漏的形状。若把窗口起点前移到
    第一个问号,等于整段缓冲,流式观感全毁。

    为什么"逐句判定"是安全的:
    判定所需的历史在生成期间不变 —— 本轮 assistant 消息要等流结束才
    `_append_message`,而 `_asked_questions()` 以 `len(conversation_history)`
    为缓存键。所以"句号到达时判定"与"整轮结束再判"结论等价,
    区别只是把时机提前到了**显示之前**。
    """

    def __init__(self, session):
        self.session = session
        self.has_question = False   # 本轮是否已经实际显示过问句
        self.dropped: list = []     # 被删掉的句子(兜底回退用)
        self.kept_chars = 0

    def __call__(self, sent: str) -> str:
        if not sent:
            return ""
        s = self.session._strip_restate_prefix(sent)
        if not s:
            return ""
        if self.session._reply_asks_question(s):
            try:
                if self.session._is_repeat_question(s):
                    self.dropped.append(sent)
                    logger.info(
                        "stream_drop_repeat_question session=%s: %s",
                        self.session.session_id, s[:40],
                    )
                    return ""
            except Exception as e:  # noqa: BLE001 - 防线失败不得吞掉回复
                logger.warning("流式问句判重失败(已忽略): %s", e)
            self.has_question = True
        self.kept_chars += len(s)
        return s


class ConsultationState:
    """问诊阶段常量"""
    STAGE_BASIC_INFO = 1       # 收集基本信息（姓名、性别、年龄、初步主诉）
    STAGE_CHIEF_COMPLAINT = 2  # 主诉和现病史
    STAGE_HISTORY = 3          # 既往史/个人史/家族史
    STAGE_REVIEW = 4           # 系统回顾
    STAGE_COMPLETE = 5         # 问诊完成，生成报告

    # ---- 阶段推进兜底参数 ----
    # 实测 qwen2.5:7b-instruct 存在两类行为：① 某些轮次完全不输出 JSON 块；
    # ② 信息已收齐仍持续返回 stage_complete=false。纯 LLM 驱动的状态机会因此
    # 永久卡死在 stage 1 —— 问诊永远出不了报告，「记录」页永远为空。
    # 故附加确定性规则：满足条件即推进，超过上限无条件推进。
    STAGE_MIN_TURNS = {1: 1, 2: 2, 3: 1, 4: 1}   # 达到该回合数才允许按「字段已齐」推进
    STAGE_MAX_TURNS = {1: 4, 2: 5, 3: 4, 4: 3}   # 达到该回合数无条件推进（防死锁）


# ==================== 合并后的统一提示词 ====================

_NO_RESTATE_RULES = (
    "9. 【禁止复述开头】不要用「患者，您提到……」「您刚才说……」开头复述患者上一句。\n"
    "   这类复述不产生新信息，还会挤掉真正要问的问题。如需承接，最多写 12 个字\n"
    "   （如「腹泻两天，明白了」），随后直接问下一个未问过的点。\n"
    "10.【一次一问】每条回复只保留 1 个问号；禁止在一句话里并列 2 个以上问题。\n"
) if getattr(config, "CONSULT_PROMPT_NO_RESTATE", True) else ""

SYSTEM_PROMPT_GLOBAL = """你是一位专业的医学问诊AI助手。你的任务是通过友好的对话，系统性地收集患者的健康信息，为后续诊断提供完整依据。

核心原则：
1. 一次只问 1 个问题，不要一次问太多
2. 语气温和专业，像一位耐心的医生
3. 根据患者回答灵活追问，不要机械地照本宣科
4. 如果患者提到紧急症状（胸痛、呼吸困难、意识丧失、大出血等），立即提醒就医
5. 不要给出明确诊断，只收集信息
6. 用中文交流
7. 当你判断某个阶段的信息已经充分时，主动过渡到下一阶段
8. 【铁律·禁止重复询问】上下文里标注为「已收集」「已确认」「已问已答」的信息，患者已经回答过了。
   除非患者本人明确更正，否则**绝不允许**再次询问、复述确认或换个说法再问一遍。
   这是最高优先级约束 —— 重复问同一个问题会让患者认为你没在听他说话。
   你应当基于已有信息继续推进到尚未了解的内容。
""" + _NO_RESTATE_RULES + """
【重要】你必须在回复的最末尾附上一个JSON块，格式如下：
```json
{
    "patient_name": "患者姓名（如未提及则为空字符串）",
    "patient_gender": "性别（如未提及则为空字符串）",
    "patient_age": "年龄（如未提及则为0）",
    "chief_complaint": "主诉（简洁概括）",
    "present_illness": "现病史详情",
    "past_history": "既往史（如未提及则为空字符串）",
    "personal_history": "个人史（如未提及则为空字符串）",
    "family_history": "家族史（如未提及则为空字符串）",
    "system_review": "系统回顾（如未提及则为空字符串）",
    "stage_complete": false,
    "next_stage": 1
}
```
其中：
- stage_complete: 当前阶段信息是否已收集充分（true/false）
- next_stage: 建议的下一阶段编号（1=基本信息 2=主诉现病史 3=既往史 4=系统回顾 5=完成）
- 只提取对话中明确提到的信息，不要推测或编造
- JSON块必须放在回复的最末尾
"""

SYSTEM_PROMPT_STAGE_1 = SYSTEM_PROMPT_GLOBAL + """
【当前阶段：确认主诉】
患者的姓名、性别、年龄已经从小程序「我的」个人资料页自动带入，严禁再次询问这三项，
也不要用"怎么称呼您""多大年纪"等任何变体重新发问 —— 上下文里
「来自个人资料」「已收集 - 姓名/性别/年龄」标注的值即为准，患者更正时除外。
本阶段你唯一需要了解的是：初步主诉（这次主要哪里不舒服）。

请以友好的方式开始问诊。首次问候时先自我介绍，然后直接问对方这次主要哪里不舒服。
如果患者已经描述了症状（哪怕顺带提到持续时间），不要再问姓名年龄，
应把主诉记入 chief_complaint 并立即将 stage_complete 设为 true、next_stage 设为 2，
把部位、时长、性质等细节留到下一阶段再问。
"""

SYSTEM_PROMPT_STAGE_2 = SYSTEM_PROMPT_GLOBAL + """
【当前阶段：主诉和现病史】
患者基本信息已收集。现在你需要深入了解主诉和现病史，包括：
- 症状的具体部位
- 症状的性质（如疼痛是钝痛、刺痛、烧灼痛等）
- 发作时间和频率（什么时候开始的、持续多久、是否反复发作）
- 可能的诱因（什么情况下会加重或诱发）
- 伴随症状（除了主要症状还有什么不舒服）
- 缓解因素（什么情况下会好转）
- 是否曾就诊或用药，效果如何

注意：
1. 根据患者的初步主诉有针对性地提问
2. 不要一次问所有问题，分2-3轮逐步了解
3. 追问细节，比如疼痛的程度（1-10分）、部位是否转移等
4. 当你认为现病史信息足够详细时，将 stage_complete 设为 true，next_stage 设为 3
5. 提问前先读【已问已答·严禁再问】：清单里有的点（尤其是饮食/辛辣油腻、
   持续时间、部位），即使换个说法也不得再问。
6. 每轮只选一个「尚未问过且患者尚未回答」的点追问，问完即停。
7. 患者已经否认的诱因（如「没吃辣/油腻」）要记为阴性发现，不要反复确认。
"""

SYSTEM_PROMPT_STAGE_3 = SYSTEM_PROMPT_GLOBAL + """
【当前阶段：既往史/个人史/家族史】
现病史已收集完毕。现在需要了解与主诉相关的既往史、个人史和家族史：

既往史需要了解：
- 以前是否有过类似的症状或疾病
- 是否有慢性疾病（如高血压、糖尿病、心脏病等）
- 手术史、外伤史
- 药物过敏史

个人史需要了解（只问与主诉相关的）：
- 吸烟、饮酒情况
- 职业暴露
- 生活习惯

家族史需要了解（只问与主诉相关的）：
- 家族中是否有类似疾病
- 家族中是否有遗传性疾病

重要原则：只问与当前主诉可能相关的内容，不要问无关问题。
本阶段只问既往史/个人史/家族史；不要回到上一阶段的诱因、饮食、持续时间等问题，
除非患者本轮主动提到。若【已问已答】里某项已答，直接跳过。
如果患者主诉是感冒，就不需要详细问家族史。
当相关病史信息收集完毕后，将 stage_complete 设为 true，next_stage 设为 4。
"""

SYSTEM_PROMPT_STAGE_4 = SYSTEM_PROMPT_GLOBAL + """
【当前阶段：系统回顾】
既往史已收集。现在需要进行针对性的系统回顾。

只问与主诉相关的身体系统，例如：
- 如果是呼吸系统主诉→问呼吸系统相关症状
- 如果是消化系统主诉→问消化系统相关症状
- 如果是心血管系统主诉→问心血管系统相关症状

不要对所有系统都做回顾，只针对2-3个最相关的系统简要询问。
每个系统只问1-2个关键问题。

当你认为系统回顾信息已经充分时，将 stage_complete 设为 true，next_stage 设为 5。
"""


# ==================== 直接问答（意图识别命中时）====================
# 用于用户提出具体医学问题（用药/症状/疾病咨询）时，直接回答而非机械追问。

DIRECT_QA_SYSTEM = """你是一位严谨的医学健康咨询助手。用户正在问诊过程中提出了一个具体的医学问题（如用药、症状、疾病、护理等），请直接、有针对性地回答，不要反问、不要套用问诊流程。

要求：
1. 直接回应用户的问题，给出清晰、可操作的科普性建议。
2. 涉及具体药物时，只说明常见非处方药的大致用途与注意事项；明确拒绝开具具体处方或剂量方案，处方药必须建议就医由医生决定。
3. 不提供明确诊断，提醒用户最终以医生面诊为准。
4. 如问题涉及紧急/严重情况，提示立即就医。
5. 回答简洁（3-6 句），用中文，语气温和专业。
6. 文末附一句：⚠️ 以上为健康科普，不能替代医生诊断。
7. 【铁律·依据优先】只能依据上文「【检索到的资料】」作答。资料未覆盖的内容，一律不得推测，也不得用通用医学常识自行补全。
8. 【铁律·零命中拒答】若没有任何可用资料，必须原样输出「知识库未覆盖，建议就医。」，不得改写、不得增减。
9. 【铁律·范围边界】本助手只覆盖用药、症状、疾病、日常护理等健康科普；问题超出该范围时，先说明边界，再建议用户描述具体健康问题或及时就医。
"""

# 意图分类用关键词（规则优先，零额外 LLM 开销）
_QA_INTERROGATIVES = [
    "什么", "怎么", "如何", "哪些", "为什么", "能否", "可以吗", "应该",
    "是不是", "是否", "多少", "哪个", "哪种", "怎么办", "有何", "哪里",
]
_QA_KEYWORDS = [
    "药物", "用药", "吃什么药", "吃什么", "退烧", "止痛", "缓解", "治疗",
    "症状", "疾病", "偏方", "剂量", "副作用", "能不能吃", "可以吃",
    "注意事项", "食疗", "护理",
]


def _rough_tokens(text: str) -> int:
    """粗估中文 token 数(1 个汉字 ≈ 0.9 token,Qwen 系分词器实测约 1:1.1)。

    只用于上下文预算裁剪与超限告警,不追求精确 —— 精确计数需要引入 tokenizer
    依赖,而本项目所有模型都跑在本地 Ollama 上,拿不到可信的分词器。
    """
    if not text:
        return 0
    return int(len(text) * 0.9) + 1


class ConsultationSession:
    """
    问诊会话类 - 管理5阶段问诊的状态和流程
    优化：每次用户输入只调用1次LLM，而非3次
    """

    def __init__(self, session_id: str = "default"):
        self.session_id = session_id
        self.user_id = 0          # 小程序模式:归属用户(0=未鉴权/桌面模式)
        self.stage = ConsultationState.STAGE_BASIC_INFO
        self.patient_name = ""
        self.patient_gender = ""
        self.patient_age = 0
        self.chief_complaint = ""
        self.present_illness = ""
        self.past_history = ""
        self.personal_history = ""
        self.family_history = ""
        self.system_review = ""
        self.diagnosis = ""
        self.conversation_history = []  # [{"role": "user/assistant", "content": "..."}]
        # 当前轮次序号(从 0 开始)。user 消息决定轮次,assistant 复用同一序号,
        # 与 session_messages.turn_index 对齐,便于按轮读取与摘要。
        self.turn_index = 0
        # 滚动摘要:窗口滑出轮次的压缩结果 + 已摘要到第几轮(不含)。
        self.history_summary = ""
        self.summary_upto_turn = 0
        self.is_complete = False
        self.report = ""          # 最终报告
        # 报告生成状态机: none(未触发)/pending(已排队)/running(生成中)/done/failed。
        # 报告由后台任务生成(见 maybe_start_report_task),不随 SSE 断开而中断。
        self.report_status = "none"
        self._greeted = False     # 是否已打过招呼
        self._report_task = None    # 后台报告生成任务(避免被 GC)
        self._summary_task = None   # 后台滚动摘要任务(避免被 GC)
        # 本轮是否已在流式阶段做过"末句判定":做过之后不再对整段做二次改写,
        # 否则 end.reply_clean 会覆盖已经显示给用户的文本(表现为"说到一半突然换内容")。
        self._stream_gated = False
        self._stage_turns = 0     # 当前阶段已进行的回合数(供阶段推进兜底判定)
        # 个人资料快照:{"name"/"gender"/"age": 上次由「个人资料」页写入会话的值}。
        # 用于判定该字段是否"仍归资料所有"——资料更新时可安全跟随更新,
        # 而患者自己陈述过的值永不被覆盖(患者口述优先)。随会话一并持久化。
        self.profile_snapshot = {}
        # 跨阶段欠账:阶段被强制推进(STAGE_MAX_TURNS 到数无条件推)时,
        # 本阶段还没问过的槽位记在这里,后续阶段继续列出/优先补问,
        # 避免模型发现字段缺口后无目标地"回锅"重问。随会话持久化。
        self.deferred_slots = []

    @property
    def profile_prefilled(self) -> bool:
        """本次会话是否带入了个人资料项(只读;由快照推导,不单独存储)"""
        return bool(self.profile_snapshot)

    # ==================== 序列化(供会话持久化)====================
    def to_dict(self) -> dict:
        """序列化为 dict(明文,供 session_service 加密后落库)"""
        return {
            "stage": self.stage,
            "patient_name": self.patient_name,
            "patient_gender": self.patient_gender,
            "patient_age": self.patient_age,
            "chief_complaint": self.chief_complaint,
            "present_illness": self.present_illness,
            "past_history": self.past_history,
            "personal_history": self.personal_history,
            "family_history": self.family_history,
            "system_review": self.system_review,
            "diagnosis": self.diagnosis,
            "conversation_history": json.dumps(self.conversation_history, ensure_ascii=False),
            "is_complete": self.is_complete,
            "report": self.report,
            "report_status": self.report_status,
            # 个人资料快照(JSON 字符串;含姓名,已在 SESSION_SENSITIVE_FIELDS 中列为一并加密)
            "profile_snapshot": (
                json.dumps(self.profile_snapshot, ensure_ascii=False) if self.profile_snapshot else ""
            ),
            "history_summary": self.history_summary or "",
            "summary_upto_turn": int(self.summary_upto_turn or 0),
            # 阶段内回合计数:不持久化的话,重启/缓存淘汰后归零,
            # STAGE_MAX_TURNS 的"防死锁无条件推进"会被推迟好几轮。
            "stage_turns": int(self._stage_turns or 0),
            # 跨阶段欠账槽位(重启后不丢,否则强制推进产生的缺口又会变成回锅重问)
            "deferred_slots": [s for s in (self.deferred_slots or []) if s],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "ConsultationSession":
        """从 dict 反序列化(解密后的明文,供 session_service 恢复)"""
        session = cls(session_id=d.get("session_id", "default"))
        session.user_id = d.get("user_id", 0)
        session.stage = d.get("stage", ConsultationState.STAGE_BASIC_INFO)
        session.patient_name = d.get("patient_name", "") or ""
        session.patient_gender = d.get("patient_gender", "") or ""
        session.patient_age = d.get("patient_age", 0) or 0
        session.chief_complaint = d.get("chief_complaint", "") or ""
        session.present_illness = d.get("present_illness", "") or ""
        session.past_history = d.get("past_history", "") or ""
        session.personal_history = d.get("personal_history", "") or ""
        session.family_history = d.get("family_history", "") or ""
        session.system_review = d.get("system_review", "") or ""
        session.diagnosis = d.get("diagnosis", "") or ""
        session.conversation_history = [
            m for m in (d.get("conversation_history") or []) if isinstance(m, dict)
        ]
        session.is_complete = bool(d.get("is_complete", False))
        session.report = d.get("report", "") or ""
        # 兼容旧数据:无 report_status 字段时,按 report 是否已存在推导
        # (有报告=done;无报告且已完成=pending 交由 maybe_start_report_task 重触发)
        if "report_status" in d and d.get("report_status"):
            session.report_status = d["report_status"]
        # 个人资料快照:老数据没有该字段 → 保持空 dict(只意味着"不知道哪些字段来自资料",
        # 此时同步逻辑退化为"只填空缺、绝不覆盖已有值",行为安全)
        raw_snap = d.get("profile_snapshot")
        if isinstance(raw_snap, dict):
            session.profile_snapshot = raw_snap
        elif isinstance(raw_snap, str) and raw_snap:
            try:
                parsed = json.loads(raw_snap)
                session.profile_snapshot = parsed if isinstance(parsed, dict) else {}
            except (json.JSONDecodeError, TypeError):
                session.profile_snapshot = {}

        # report_status 推导必须与上面的 profile_snapshot 分支**并列**,不能挂在它的 elif 链上。
        # (历史上这里写成了 elif:只要 profile_snapshot 非空,report_status 就永远是默认值,
        #  重启后会表现为「报告已生成却返回空」。)
        if "report_status" not in d or not d.get("report_status"):
            if session.report:
                session.report_status = "done"
            elif session.is_complete:
                session.report_status = "pending"
            else:
                session.report_status = "none"

        # 滚动摘要(旧数据没有 → 空,行为退化为纯滑窗)
        session.history_summary = d.get("history_summary") or ""
        try:
            session.summary_upto_turn = int(d.get("summary_upto_turn") or 0)
        except (TypeError, ValueError):
            session.summary_upto_turn = 0
        # 恢复轮次序号:已出现的 user 消息数即为下一轮序号
        session.turn_index = sum(1 for m in session.conversation_history if m.get("role") == "user")
        # 阶段内回合计数(旧数据没有 → 0,行为退化为"重启后重新计数")
        try:
            session._stage_turns = int(d.get("stage_turns") or 0)
        except (TypeError, ValueError):
            session._stage_turns = 0
        # 跨阶段欠账槽位(旧数据没有 → 空列表,行为退化为不补问)
        session.deferred_slots = [
            s for s in (d.get("deferred_slots") or [])
            if isinstance(s, str) and s
        ]
        session._greeted = True  # 恢复的会话视为已打招呼
        return session

    def _append_message(self, role: str, content: str, kind: str = "chat"):
        """追加一条消息到内存历史,并同步落库到 session_messages。

        为什么要有这个统一入口:
        - 轮次序号(turn_index)只在 user 消息处推进,assistant 复用同一序号,
          这样「一轮」在库里是 (user, assistant) 两行,按轮读取不会拆散;
        - kind 区分 chat / report:报告气泡很长,不能进入上下文窗口
          (否则一条就挤掉 2~3 轮历史,还会打乱 user/assistant 配对);
        - 落库失败只告警,绝不影响本轮回复(桌面模式 user_id=0 会直接跳过)。
        """
        if role == "user":
            # 已存在的 user 消息数 == 本轮序号(0 基)
            self.turn_index = sum(
                1 for m in self.conversation_history if m.get("role") == "user"
            )
        self.conversation_history.append(
            {"role": role, "content": content, "kind": kind}
        )
        try:
            from app.services import session_service

            session_service.persist_message(
                self, role, content, kind=kind, turn_index=self.turn_index
            )
        except Exception as e:  # noqa: BLE001 - 消息落库失败不阻断问诊
            logger.warning(f"消息落库失败(不影响回复) session={self.session_id}: {e}")

        # 一轮结束后检查是否需要刷新滚动摘要(后台线程,不阻塞本轮回复)
        if role == "assistant" and kind == "chat":
            self._schedule_history_summary()

    def _schedule_history_summary(self):
        """把滚动摘要放到后台执行。

        摘要要再调一次模型(≈2~5s),绝不能放进回复链路;失败也只是让
        「滑出窗口的轮次」暂时没有摘要,行为退化为旧版纯滑窗。
        """
        if not getattr(config, "ENABLE_HISTORY_SUMMARY", True):
            return
        if not getattr(self, "user_id", 0):
            return
        # 轮次还不足以滑出窗口时连线程都不用起(否则每轮都多一次 DB 连接与线程切换)
        try:
            window_turns = max(1, int(getattr(config, "CONSULT_HISTORY_TURNS", 12)) // 2)
        except (TypeError, ValueError):
            window_turns = 6
        if int(getattr(self, "turn_index", 0)) + 1 <= window_turns:
            return
        try:
            from app.services import history_summary

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                self._summary_task = loop.create_task(
                    asyncio.to_thread(history_summary.maybe_update, self)
                )
            else:
                self._summary_task = threading.Thread(
                    target=history_summary.maybe_update, args=(self,), daemon=True
                )
                self._summary_task.start()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"滚动摘要调度失败(忽略) session={self.session_id}: {e}")

    def append_message(self, role: str, content: str, kind: str = "chat"):
        """公开入口(供路由层在流式开始前先落一次用户消息)"""
        return self._append_message(role, content, kind=kind)

    def _get_system_prompt(self) -> str:
        """根据当前阶段获取系统提示词"""
        stage_prompts = {
            ConsultationState.STAGE_BASIC_INFO: SYSTEM_PROMPT_STAGE_1,
            ConsultationState.STAGE_CHIEF_COMPLAINT: SYSTEM_PROMPT_STAGE_2,
            ConsultationState.STAGE_HISTORY: SYSTEM_PROMPT_STAGE_3,
            ConsultationState.STAGE_REVIEW: SYSTEM_PROMPT_STAGE_4,
            ConsultationState.STAGE_COMPLETE: SYSTEM_PROMPT_GLOBAL + "问诊已完成，等待生成报告。",
        }
        return stage_prompts.get(self.stage, SYSTEM_PROMPT_GLOBAL)

    def _check_emergency(self, text: str) -> Optional[str]:
        """
        检查用户输入中是否包含紧急症状关键词
        Returns:
            紧急提醒文本，如无紧急症状则返回 None
        """
        for keyword in config.EMERGENCY_KEYWORDS:
            if keyword in text:
                return (
                    f"⚠️ 紧急提醒：您提到了「{keyword}」，这可能需要紧急医疗处理！\n"
                    "如果您或您身边的人正在经历这些症状，请立即拨打120急救电话或前往最近的急诊！\n"
                    "生命安全第一，请先确保得到及时的医疗救助。\n\n"
                    "在确保安全的前提下，我可以继续帮您记录症状信息。"
                )
        return None

    async def _notify_family_emergency(self, emergency_text: str):
        """(协程)触发家庭成员紧急推送,异常隔离,不污染问诊主流程。"""
        try:
            from app.services import family_service
            await family_service.notify_emergency(self.user_id, emergency_text)
        except Exception as e:  # 推送失败绝不能影响问诊回复
            logger.error(f"[family] 紧急推送失败: {e}")

    def _fire_family_emergency(self, emergency_text: str):
        """
        非阻塞地触发家庭成员紧急推送。
        在异步上下文(流式问诊)用 create_task;在纯同步上下文(遗留桌面分支)
        起守护线程跑独立事件循环,均不阻塞问诊回复。
        """
        if self.user_id in (0, None):
            return  # 未鉴权 / 桌面模式(无归属用户)不推送
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(self._notify_family_emergency(emergency_text))
                return
        except RuntimeError:
            pass
        threading.Thread(
            target=lambda: asyncio.run(self._notify_family_emergency(emergency_text)),
            daemon=True,
        ).start()

    def _parse_llm_response(self, raw_response: str) -> tuple:
        """
        从LLM回复中分离出：对话文本 和 结构化JSON数据
        Returns:
            (display_text, extracted_info)
        """
        display_text = raw_response
        extracted_info = {}

        # 尝试从回复末尾提取JSON块
        # 匹配多种格式：```json ... ```、``` ... ```、【JSON块】... 等
        json_patterns = [
            r'```json\s*\n(.*?)\n\s*```',
            r'```\s*\n(.*?)\n\s*```',
        ]

        json_str = None
        json_start_pos = -1  # JSON块在原文中的起始位置，用于截断显示文本

        for pattern in json_patterns:
            matches = list(re.finditer(pattern, raw_response, re.DOTALL))
            if matches:
                last_match = matches[-1]
                json_str = last_match.group(1)
                json_start_pos = last_match.start()
                break

        # 尝试匹配 【JSON块】 或 【JSON】 等中文标记格式
        if json_str is None:
            cn_patterns = [
                r'【JSON[块]?】\s*\n?',
                r'\[JSON\]\s*\n?',
            ]
            for cn_pat in cn_patterns:
                match = re.search(cn_pat, raw_response)
                if match:
                    json_start_pos = match.start()
                    remaining = raw_response[match.end():]
                    # 从剩余文本中找 { ... }
                    brace_pos = remaining.find('{')
                    if brace_pos != -1:
                        depth = 0
                        for i in range(brace_pos, len(remaining)):
                            if remaining[i] == '{':
                                depth += 1
                            elif remaining[i] == '}':
                                depth -= 1
                                if depth == 0:
                                    json_str = remaining[brace_pos:i+1]
                                    break
                    break

        # 如果没找到代码块格式，尝试找最后一个 { ... } 块
        if json_str is None:
            last_brace = raw_response.rfind('{')
            if last_brace != -1:
                depth = 0
                for i in range(last_brace, len(raw_response)):
                    if raw_response[i] == '{':
                        depth += 1
                    elif raw_response[i] == '}':
                        depth -= 1
                        if depth == 0:
                            json_str = raw_response[last_brace:i+1]
                            json_start_pos = last_brace
                            break

        if json_str:
            try:
                extracted_info = json.loads(json_str)
                # 从显示文本中移除JSON块
                if json_start_pos > 0:
                    display_text = raw_response[:json_start_pos].rstrip()
                else:
                    for pattern in json_patterns:
                        display_text = re.sub(pattern, '', display_text, flags=re.DOTALL)
                # 清理残留的中文标记
                display_text = re.sub(r'【JSON[块]?】\s*', '', display_text)
                display_text = re.sub(r'\[JSON\]\s*', '', display_text)
                display_text = display_text.strip()
                # 清理末尾的 <think>...</think> 标签（deepseek-r1 推理模型特有）
                display_text = re.sub(r'<think>.*?</think>', '', display_text, flags=re.DOTALL)
                display_text = display_text.strip()
            except json.JSONDecodeError:
                logger.debug("LLM回复中的JSON解析失败，忽略结构化数据")

        # 清理 deepseek-r1 的 <think> 标签（无论JSON是否解析成功）
        display_text = re.sub(r'<think>.*?</think>', '', display_text, flags=re.DOTALL)
        display_text = display_text.strip()

        return display_text, extracted_info

    @staticmethod
    def _normalize_age(value) -> int:
        """
        归一化年龄为 int。

        提示词 JSON 模板里 patient_age 写在引号内（"年龄（如未提及则为0）"），
        模型会照抄模板输出字符串 "35"；个别模型还会输出 "35岁"。
        原实现 `info["patient_age"] > 0` 会让 str 与 int 比较直接抛 TypeError。
        """
        if value is None:
            return 0
        if isinstance(value, bool):
            return 0
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value)
        matched = re.search(r"\d+", str(value))
        return int(matched.group()) if matched else 0

    @staticmethod
    def _as_bool(value) -> bool:
        """
        归一化布尔字段。字符串 "false" 在 Python 里是真值，直接 truthy 判断会让
        尚未收集齐的阶段被误判为完成。
        """
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        if isinstance(value, (int, float)):
            return bool(value)
        return str(value).strip().lower() in ("true", "yes", "y", "1", "是")

    @staticmethod
    def _normalize_stage(value, default: int) -> int:
        """归一化阶段号为 int（模型可能输出 "2" 这类带引号的数字）。"""
        if isinstance(value, bool):
            return default
        if isinstance(value, int):
            return value
        matched = re.search(r"\d+", str(value)) if value is not None else None
        return int(matched.group()) if matched else default

    def _stage_data_ready(self) -> bool:
        """判断当前阶段的必填信息是否已收集齐（用于推进兜底）"""
        stage = self.stage
        if stage == ConsultationState.STAGE_BASIC_INFO:
            # 姓名/性别/年龄来自个人资料,不在问诊中收集,更不能成为阶段推进的门槛
            # (否则用户没在个人资料填年龄就会永远卡在阶段 1 被反复追问)。
            return bool(self.chief_complaint)
        if stage == ConsultationState.STAGE_CHIEF_COMPLAINT:
            if not getattr(config, "CONSULT_STAGE_SLOT_READY", True):
                return len(self.present_illness or "") >= 15
            # 旧判据只看「字段长度>=15」,而字段可能是几轮前的旧值(实测 present_illness
            # 一直是第 2 轮的内容),于是把"陈旧字段"误判成"信息已齐",阶段被推到 3
            # 而既往史一片空白。改为要求「症状类槽位」与「背景类槽位」各至少答过一个。
            if len(self.present_illness or "") < 15:
                return False
            covered = self._answered_slots()
            symptom = covered & {"onset", "stool", "character", "location"}
            background = covered & {"associated", "diet", "relief", "medication"}
            return bool(symptom) and bool(background)
        if stage == ConsultationState.STAGE_HISTORY:
            return bool(self.past_history or self.personal_history or self.family_history)
        if stage == ConsultationState.STAGE_REVIEW:
            return bool(self.system_review)
        return False

    def _fallback_stage_advance(self, display_text: str = "") -> bool:
        """
        LLM 未给出有效阶段判定时的确定性推进兜底。

        触发场景（实测高频）：
          1) 模型某轮完全没输出 JSON 块 → extracted_info 为空；
          2) 模型持续返回 stage_complete=false，即使本阶段信息已收集齐。
        两者都会让 stage 长期停在 1 → is_complete 永不为真 → 报告与「记录」永不生成。

        Returns: 是否发生了推进
        """
        if not getattr(config, "ENABLE_STAGE_GUARD", True):
            return False

        stage = self.stage
        if stage >= ConsultationState.STAGE_COMPLETE:
            return False

        self._stage_turns += 1
        min_turns = ConsultationState.STAGE_MIN_TURNS.get(stage, 2)
        max_turns = ConsultationState.STAGE_MAX_TURNS.get(stage, 4)
        ready = self._stage_data_ready()
        overdue = self._stage_turns >= max_turns

        if not ((ready and self._stage_turns >= min_turns) or overdue):
            return False

        target = min(stage + 1, ConsultationState.STAGE_COMPLETE)
        # 进入终末阶段(=触发报告生成)门槛更高:数据齐备 且 本轮没有再向患者提问。
        # 超时兜底只允许推进到 STAGE_REVIEW,不能在信息缺失或问题未回答时强行完结,
        # 否则会出现「患者还没回答完就出报告」。
        if target >= ConsultationState.STAGE_COMPLETE and not self._ready_to_finalize(display_text):
            logger.info(
                f"兜底推进暂不进入终末阶段: 报告所需数据未收齐或仍在提问 "
                f"session={self.session_id} stage={stage}"
            )
            return False

        self._collect_deferred_slots(stage)
        self.stage = target
        self._stage_turns = 0
        logger.info(
            f"阶段兜底推进: {stage} -> {self.stage} "
            f"(数据齐全={ready}, 已超时={overdue})"
        )
        return True

    def _can_finalize(self) -> bool:
        """
        是否具备生成报告所需的最低数据条件。

        核心四要素:姓名 / 性别 / 年龄 / 主诉 / 现病史 —— 这几项是医学报告必需的,
        缺失时报告必然是残缺的,必须收齐。

        2026-10-05 修复(缺陷2·报告不自动生成):
        原实现强制要求「系统回顾(system_review)」,但第4阶段系统回顾在实测中
        常常未被收集(qwen2.5:7b 容易跳过或用户未提供),导致 is_complete 几乎
        永不为真 → maybe_start_report_task() 永不触发 → 报告只能靠用户手动说
        「帮我生成报告」。系统回顾属于「锦上添花」而非报告必需项,故从硬性门槛中
        移除;保留现病史为必需,避免拿到主诉就草草出报告的另一种极端。
        """
        # 姓名/性别/年龄来自「我的」个人资料,问诊中不再询问;个人资料未填时
        # 报告侧会显示"未知",不能因此把报告永久卡住。这里只要求医学内容本身齐备。
        return bool(self.chief_complaint and self.present_illness)

    def _reply_asks_question(self, display_text: str) -> bool:
        """本条回复是否仍在向患者提问(回复中含任何待回答的问句)。

        实测模型会一边追问「是否还有其他症状?」一边输出 stage_complete=true,
        若不拦截,报告会在患者还没回答时就开始生成。

        2026-09-26 修复:原实现只看末尾字符,但模型常在问句后补一句陈述
        (如「……是否有其他症状？这些信息有助于我们进行系统回顾。」),
        问号在中间、句号结尾 → 漏判 → 第五步提问后报告提前开跑(线上实测)。
        只要本轮回复里存在任何问句,就必须等用户作答,因此改为全文扫描。
        """
        text = (display_text or "").rstrip()
        if not text:
            return False
        return ("？" in text) or ("?" in text)

    def _ready_to_finalize(self, display_text: str = "") -> bool:
        """能否进入 STAGE_COMPLETE:数据齐备 且 模型本轮没有再向患者提问"""
        if not self._can_finalize():
            return False
        if self._reply_asks_question(display_text):
            return False
        return True

    def _apply_stage_transition(self, extracted_info: dict, display_text: str) -> str:
        """
        统一处理阶段转换(流式与非流式共用),返回需追加到回复末尾的提示语(可能为空)。

        关键点:把「跳到 STAGE_COMPLETE」单独设门槛 —— 未满足条件时最多推进到
        STAGE_REVIEW,既不误触发报告,也不会因信息缺失卡在早期阶段。
        """
        if extracted_info and self._as_bool(extracted_info.get("stage_complete")):
            next_stage = self._normalize_stage(extracted_info.get("next_stage"), self.stage + 1)
            if next_stage > self.stage:
                target = min(next_stage, ConsultationState.STAGE_COMPLETE)
                if target >= ConsultationState.STAGE_COMPLETE and not self._ready_to_finalize(display_text):
                    logger.info(
                        f"拦截过早完结: 数据未收齐或模型仍在提问 session={self.session_id} "
                        f"stage={self.stage} data_ready={self._can_finalize()}"
                    )
                    target = ConsultationState.STAGE_REVIEW
                if target > self.stage:
                    # 推进前记录本阶段尚未问过的槽位(欠账清单)
                    self._collect_deferred_slots(self.stage)
                    self.stage = target
                    self._stage_turns = 0
                    logger.info(f"阶段转换: -> {self.stage}")
                    return self._finalize_stage_advance()
            elif getattr(config, "CONSULT_STAGE_DEAD_BRANCH_FALLBACK", True):
                # 模型有时给 stage_complete=true,却把 next_stage 写成当前阶段(或更小),
                # 旧逻辑此时既不推进、也不走下面的 elif 兜底 —— 死分支,阶段永久卡住。
                # 这里补走确定性兜底(内部已有 min/max turns + data_ready 三重门槛)。
                if self._fallback_stage_advance(display_text):
                    return self._finalize_stage_advance()
        elif self._fallback_stage_advance(display_text):
            return self._finalize_stage_advance()
        return ""

    # 各阶段的「应问槽位」:阶段推进时据此计算欠账(还没问过的槽位)。
    _STAGE_DEFER_SLOTS = {
        ConsultationState.STAGE_CHIEF_COMPLAINT:
            ("onset", "stool", "character", "location", "associated",
             "diet", "relief", "medication"),
        ConsultationState.STAGE_HISTORY:
            ("past_history", "personal_history", "family_history"),
        ConsultationState.STAGE_REVIEW: ("system_review",),
    }

    def _collect_deferred_slots(self, old_stage: int):
        """阶段被推进(正常或强制)时,把该阶段还没问过的槽位记入欠账清单。

        背景:STAGE_MAX_TURNS 到数会**无条件**推进,没问完的维度被直接带过去;
        后续模型发现字段缺口就回头补问,患者视角即"重复/回锅"。记入欠账后由
        _pending_items 继续列出、_next_unasked_question 优先补问,过程可控。
        幂等:已在欠账清单里的槽位不重复追加;已答槽位由消费侧自动清理。
        """
        try:
            slots = self._STAGE_DEFER_SLOTS.get(old_stage) or ()
            if not slots:
                return
            answered = self._answered_slots()
            pending = [s for s in slots if s not in answered]
            if not pending:
                return
            merged = list(self.deferred_slots or [])
            for s in pending:
                if s not in merged:
                    merged.append(s)
            self.deferred_slots = merged
            logger.info(
                "deferred_slots session=%s stage %s->%s add=%s",
                self.session_id, old_stage, self.stage, pending,
            )
        except Exception as e:  # noqa: BLE001 - 欠账记录失败不影响推进
            logger.warning("欠账槽位记录失败(忽略) session=%s: %s", self.session_id, e)

    def _finalize_stage_advance(self) -> str:
        """阶段推进后的收尾：到达终末阶段则标记完成。返回需追加到回复的提示语"""
        if self.stage >= ConsultationState.STAGE_COMPLETE:
            self.is_complete = True
            return "\n\n✅ 问诊信息收集完成，报告正在后台生成，完成后会自动展示；您也可以离开本页稍后回来查看。"
        return ""

    # ==================== 后台报告生成(脱离 SSE 请求生命周期) ====================
    def maybe_start_report_task(self):
        """
        触发后台报告生成(幂等)。
        - 仅当问诊完成、报告尚未生成且未在生成中时启动;
        - report_status=failed 时需先由 /report/retry 接口重置为 pending 才会再触发;
        - 任务引用保存在 self._report_task 上防止被 GC。
        """
        if not (self.is_complete and not self.report):
            return False
        if self.report_status in ("running", "done"):
            return False
        if self._report_task is not None and not self._report_task.done():
            return False
        self.report_status = "pending"
        self._report_task = asyncio.create_task(self.run_report_generation())
        logger.info(f"后台报告生成任务已启动 session={self.session_id}")
        return True

    async def _collect_report_once(self) -> str:
        """消费一次 report_generator.generate_report_stream,返回完整报告文本。
        落库由 report_generator 内部 _save_to_database 负责(唯一落库点),此处不重复存。"""
        chunks = []
        async for chunk in report_generator.generate_report_stream(
            self.get_patient_data(), user_id=self.user_id
        ):
            chunks.append(chunk)
        return "".join(chunks)

    async def run_report_generation(self):
        """
        后台生成报告:带超时与重试,状态全程落库。
        成功后报告正文追加进 conversation_history(以 ## 开头,前端据此渲染报告气泡),
        用户断线/切后台/重进页面均可通过 /sessions/{id}/report 拿到结果。
        """
        import app.services.session_service as session_service

        self.report_status = "running"
        session_service.persist(self)

        last_err = None
        for attempt in range(1, max(1, config.REPORT_MAX_ATTEMPTS) + 1):
            try:
                report_text = await asyncio.wait_for(
                    self._collect_report_once(), timeout=config.REPORT_GEN_TIMEOUT
                )
                if report_text and report_text.strip():
                    self.report = report_text
                    # 追加进对话历史:前端 loadHistory 按 "##" 前缀识别报告气泡。
                    # kind="report" —— 只用于展示,不进入上下文窗口。
                    self._append_message("assistant", f"## {report_text}", kind="report")
                    # 记录落库由 report_generator 负责;此处不再写入任何跨会话记忆
                    self._save_completed_record(report_text)
                    self.report_status = "done"
                    logger.info(f"后台报告生成成功 session={self.session_id} 长度={len(report_text)}")
                    break
                raise RuntimeError("报告生成返回空内容")
            except Exception as e:
                last_err = e
                logger.warning(
                    f"后台报告生成失败(第 {attempt}/{config.REPORT_MAX_ATTEMPTS} 次): {e}"
                )
                if attempt < config.REPORT_MAX_ATTEMPTS:
                    await asyncio.sleep(2)

        if self.report_status != "done":
            self.report_status = "failed"
            logger.error(f"后台报告生成最终失败 session={self.session_id}: {last_err}")

        session_service.persist(self)

    # ---------- 字段累积合并与确定性兜底提取 ----------
    # 「患者说了但模型没用上」「反复问同一个问题」两大现象的共同断点:
    # ① 原实现每轮整体覆盖自由文本字段,模型只写本轮内容时前几轮的细节被顶掉;
    # ② 模型漏输出 JSON 的那一轮,信息没有任何其他通道能补回来。
    # 下面两个方法是这两个断点的补丁。

    # 亲属/他人指代:出现这些词时"XX岁"说的多半不是患者本人,禁止抽年龄
    _KIN_WORDS_RE = re.compile(r"(孩子|女儿|儿子|宝宝|小孩|婴幼儿|孙子|外孙|孙女|"
                               r"朋友|同事|同学|家人|母亲|父亲|妈妈|爸爸|老婆|老公|患者家属)")

    @staticmethod
    def _merge_text_field(old: str, new: str) -> str:
        """
        自由文本字段累积合并:保留旧值,把新值中「旧值没有的句子」追加在后面。

        为什么不能直接赋值(旧行为):
        提示词要求「只提取对话中明确提到的信息」,7b 模型往往只写**本轮**提到的内容。
        直接赋值会让上一轮采集的完整描述被这一轮更短的摘要顶掉 ——
        上下文里的"已收集-现病史"随之缩水,模型判定信息不足,于是把问过的问题再问一遍。
        """
        old = (old or "").strip()
        new = (new or "").strip()
        if not new:
            return old
        if not old:
            return new
        if new in old:
            return old          # 模型复述了已收集内容,不重复追加
        if old in new:
            return new          # 新值是旧值的超集(模型补全了),取更完整的

        # 以句为单位去重追加,避免同一句话反复堆砌
        sep_re = re.compile(r"[。！？；;]")
        old_sents = [s.strip() for s in sep_re.split(old) if s.strip()]
        have = set(old_sents)
        for s in sep_re.split(new):
            s = s.strip()
            if not s:
                continue
            # 子串级去重:模型改写过的近似句不重复计入
            if s not in have and not any(s in o or o in s for o in old_sents if abs(len(s) - len(o)) < 12):
                old_sents.append(s)
                have.add(s)
        merged = "。".join(old_sents)
        if not merged.endswith(("。", "！", "？")):
            merged += "。"
        limit = getattr(config, "CONSULT_FIELD_MAX_LEN", 600) or 600
        if len(merged) > limit:
            # 超长时优先保留较新的内容(尾部),旧细节已被报告消费过
            merged = "…" + merged[-limit:]
        return merged

    @classmethod
    def _regex_extract_basics(cls, text: str) -> dict:
        """
        从用户原话确定性补抽年龄/性别。

        只在结构化字段为空时用于补位(见 _update_patient_info),**不覆盖模型已给的值**。
        这是「字段校验仅判空」的补丁:模型漏输出 JSON 的那一轮,用户信息原本会永久丢失。
        规则刻意保守 —— 宁漏勿错,抽错的性别/年龄会直接写进报告。
        """
        out: dict = {}
        t = (text or "").strip()
        if not t:
            return out

        # 年龄:数字 + (周岁|岁)。出现亲属词时跳过,那通常说的是别人
        if not cls._KIN_WORDS_RE.search(t):
            m = re.search(r"(\d{1,3})\s*(?:周?岁|years?\s*old)", t)
            if m:
                age = int(m.group(1))
                if 0 < age <= 120:
                    out["patient_age"] = age

        # 性别:只在「我是男/女」「性别:男」「35岁，男」这类明确表述时抽取
        gender_patterns = (
            r"性别\s*[:：]?\s*(男|女)",
            r"(?:我是|本人)\s*(男|女)(?:性|的|人)?",
            r"\d{1,3}\s*(?:周?岁)?\s*[，,、]?\s*(男|女)(?:性|的)?(?:[，,。！？]|$)",
        )
        for pat in gender_patterns:
            gm = re.search(pat, t)
            if gm:
                out["patient_gender"] = gm.group(1)
                break

        # 既往史/过敏史:模型漏输出 JSON 时,把「对X过敏」「有高血压」「做过手术」落进字段。
        # 这一步很关键 —— 这些事实如果既没进字段、又滑出历史窗口,模型就只能再问一遍。
        if "过敏" in t and not re.search(r"(无|没有|不|否认)[^，。；,;]{0,4}过敏", t):
            am = re.search(r"对?\s*([^，。；,;、\s]{1,12}?)\s*过敏", t)
            if am and len(am.group(1)) >= 1:
                out["past_history"] = f"过敏史:{am.group(1)}过敏"

        disease = re.search(r"(高血压|糖尿病|冠心病|哮喘|甲亢|甲减|肝炎|肾病|手术)", t)
        if disease and re.search(r"(有|得过|患有|曾经|做过)", t):
            prev = out.get("past_history", "")
            piece = f"既往:{disease.group(1)}"
            out["past_history"] = f"{prev};{piece}" if prev else piece

        smoking = re.search(r"(不吸烟|吸烟|抽烟|不抽烟|已戒烟|戒烟)", t)
        alcohol = re.search(r"(不喝酒|喝酒|饮酒|不饮酒|已戒酒|戒酒)", t)
        habits = [m.group(1) for m in (smoking, alcohol) if m]
        if habits:
            out["personal_history"] = "、".join(habits)
        return out

    def _update_patient_info(self, info: dict, user_text: str = ""):
        """
        根据提取的信息更新患者数据（字段类型统一做容错，见 _normalize_age）

        user_text: 本轮用户原话,用于模型漏提取时的确定性补抽(见 _regex_extract_basics)。
        """
        info = dict(info or {})

        # 兜底补抽:仅填「模型没给且当前也为空」的字段,绝不覆盖已确认的值
        if getattr(config, "CONSULT_REGEX_FALLBACK", True) and user_text:
            for key, val in self._regex_extract_basics(user_text).items():
                if info.get(key) in (None, "", 0):
                    info[key] = val
                    logger.info(f"兜底提取命中 {key}={val!r}（模型未输出该字段）")

        # 姓名/性别/年龄属于「定长标量」,直接覆盖(患者更正时以最新为准)
        if info.get("patient_name"):
            self.patient_name = info["patient_name"]
        if info.get("patient_gender"):
            self.patient_gender = info["patient_gender"]
        age = self._normalize_age(info.get("patient_age"))
        if age > 0:
            self.patient_age = age

        # 主诉:取更完整的那条(模型有时会先写"头痛",后写"头痛三天伴恶心")
        new_cc = (info.get("chief_complaint") or "").strip()
        if new_cc and len(new_cc) > len(self.chief_complaint or ""):
            self.chief_complaint = new_cc

        # 自由文本字段:累积合并(旧行为是覆盖,会丢前面几轮的细节)
        merge = getattr(config, "CONSULT_FIELDS_MERGE", True)
        for attr, key in (
            ("present_illness", "present_illness"),
            ("past_history", "past_history"),
            ("personal_history", "personal_history"),
            ("family_history", "family_history"),
            ("system_review", "system_review"),
        ):
            new_val = (info.get(key) or "").strip()
            if not new_val:
                continue
            setattr(self, attr,
                    self._merge_text_field(getattr(self, attr, ""), new_val) if merge else new_val)

        # 症状句兜底补抽:模型漏更新 present_illness 时,至少让用户说过的话进入字段
        if user_text:
            self._capture_symptom_evidence(user_text)

        # 已否认槽位吸收为阴性发现(见 _absorb_denied_answers):
        # 挂在统一入口末尾,intake/流式/QA 三条路径全部覆盖。
        self._absorb_denied_answers()

    # 已否认槽位 -> 结构化字段映射。背景:否认句既不会被 LLM 写进 JSON,
    # 也被 _capture_symptom_evidence 的否定前缀过滤跳过 —— 字段长期为空,
    # _pending_hint 便把已否认的项当"还没问"再列一遍,直接诱导重复提问。
    _DENIED_SLOT_FIELDS = {
        "onset": "present_illness", "stool": "present_illness",
        "character": "present_illness", "location": "present_illness",
        "associated": "present_illness", "diet": "present_illness",
        "relief": "present_illness", "medication": "present_illness",
        "other_symptoms": "present_illness",
        "past_history": "past_history",
        "personal_history": "personal_history",
        "family_history": "family_history",
        "system_review": "system_review",
    }

    def _absorb_denied_answers(self):
        """把患者已明确否认的槽位作为「阴性发现」写入对应结构化字段。

        例:问「有没有药物过敏史」答「没有」→ past_history 追加「否认既往史」。
        字段非空后:
        - _pending_items 不再把它列为待了解(提示词不再诱导重问);
        - _build_context 的「已收集-既往史」对模型可见;
        - 报告里保留阴性发现(医学上有效信息)。
        幂等:字段已含该否认标签时跳过,不会随轮次堆砌。
        """
        if not getattr(config, "CONSULT_ABSORB_DENIED", True):
            return
        try:
            asked = self._asked_questions()
            denied = {q["slot"] for q in asked
                      if q["ans"] == "denied" and q["slot"]}
            if not denied:
                return
            for slot in sorted(denied):
                field = self._DENIED_SLOT_FIELDS.get(slot)
                if not field:
                    continue
                label = self._SLOT_LABELS.get(slot, slot)
                cur = getattr(self, field, "") or ""
                snippet = f"否认{label}"
                if label in cur or snippet in cur:
                    continue
                merged = self._merge_text_field(cur, snippet)
                if merged != cur:
                    setattr(self, field, merged)
                    logger.info(
                        "denied_slot_absorbed session=%s slot=%s -> %s",
                        self.session_id, slot, field,
                    )
        except Exception as e:  # noqa: BLE001 - 吸收失败不影响主流程
            logger.warning("吸收否认槽位失败(忽略) session=%s: %s",
                           self.session_id, e)

    # 症状词表:用于「模型漏输出 JSON 时把用户原话里的症状句补进现病史」
    _SYMPTOM_RE = re.compile(
        r"(痛|疼|胀|泻|拉肚子|腹泻|恶心|呕吐|发热|发烧|头晕|乏力|咳嗽|胸闷|心慌|"
        r"便秘|反酸|嗳气|肠鸣|咕噜|烧心|胀气|难受|不适)"
    )
    _NEGATION_PREFIX_RE = re.compile(r"^(没有|没|无|不|还好|正常|未)")

    def _capture_symptom_evidence(self, user_text: str):
        """把用户原话里的症状短句补进 present_illness(只补不覆盖)。

        实测背景(会话 e543b000):用户第 4 轮说「腹部总是胀痛，大概有两天了」,
        第 5 轮说「没有吃过辣过油的食物」,但模型这两轮都没在 JSON 里更新
        present_illness —— 字段一直停在第 2 轮的「吃了汉堡后一直想上厕所」。
        下一轮 _build_context() 注入的仍是旧值,模型据此认为"现病史还没问清",
        于是把饮食诱因再问一遍。

        只处理含症状词的短句(4~40 字);纯否认句跳过 —— 否认信息由问题台账记录,
        职责分开,避免把"没有不舒服"塞进现病史。
        """
        if not getattr(config, "CONSULT_SYMPTOM_FALLBACK", True):
            return
        if not user_text or len(user_text) > 120:
            return
        for clause in re.split(r"[，,。；;！!？?]", user_text):
            clause = clause.strip()
            if not (4 <= len(clause) <= 40):
                continue
            if not self._SYMPTOM_RE.search(clause):
                continue
            if self._NEGATION_PREFIX_RE.match(clause):
                continue
            merged = self._merge_text_field(self.present_illness, clause)
            if merged != self.present_illness:
                self.present_illness = merged
                logger.info(f"症状句补抽进现病史: {clause!r}")

    def process_user_input(self, user_input: str) -> str:
        """
        处理用户输入，返回Bot回复
        优化：只调用1次LLM，在回复中同时完成对话+信息提取+阶段判断
        """
        if not user_input.strip():
            return "您好，请告诉我您的症状或问题。"

        self._stream_gated = False  # 非流式路径:整段文本尚未显示,可以整体处理

        # 1. 紧急症状检查（纯本地关键词匹配，无需LLM）
        emergency_msg = self._check_emergency(user_input)
        if emergency_msg:
            self._append_message("user", user_input)
            self._fire_family_emergency(emergency_msg)

        # 2. 如果是首次对话，标记已打招呼
        if not self._greeted:
            self._greeted = True

        # 记录用户输入到对话历史
        if not emergency_msg:
            self._append_message("user", user_input)

        # 3. 如果问诊已完成，不再处理
        if self.is_complete:
            return "问诊已完成。如需重新开始，请点击重置按钮。"

        # 4. 检索知识库医学参考（仅本会话上下文，不含任何跨会话记忆）
        kb_reference = self._retrieve_kb(user_input)

        # 5. 调用 LLM 获取回复（仅1次调用！）
        system_prompt = self._get_system_prompt()
        context = self._build_context()
        enriched_input = f"{context}\n\n患者说：{user_input}"

        # 如果有知识库参考，注入到用户输入中
        if kb_reference:
            enriched_input += f"\n\n【知识库参考信息】\n{kb_reference}\n请参考以上医学知识辅助问诊，但不要直接向患者引用知识库原文。"
        # 禁止重复询问的紧凑提示:紧邻用户消息与 JSON 要求,对抗长提示开头的指令衰减
        hint = self._no_repeat_hint()
        if hint:
            enriched_input += f"\n\n{hint}"
        # 同流式分支:把 JSON 格式要求压到用户消息末尾,提高多轮后的结构化抽取命中率
        if config.CONSULT_JSON_REMINDER:
            enriched_input += f"\n\n{config.CONSULT_JSON_REMINDER}"

        raw_reply = llm_client.chat(
            system_prompt=system_prompt,
            user_prompt=enriched_input,
            history=self.history_window(),
            # 显式指定问诊模型：此前不传 model 会静默回退 config.MODEL_NAME
            # （.env 里是推理模型），既慢又与流式分支用不同的模型。
            model=config.CONSULT_MODEL_NAME,
        )

        # 6. 从回复中分离对话文本和结构化JSON
        display_text, extracted_info = self._parse_llm_response(raw_reply)

        # 7. 更新患者信息（容错同上，异常不得中断阶段推进）
        #    注意:这里**不能**只在 extracted_info 非空时调用。模型漏输出 JSON 的那一轮,
        #    唯一能救回信息的就是 _update_patient_info 里的确定性兜底提取(年龄/性别),
        #    被 if 挡掉等于让这一轮的用户陈述永久丢失(旧实现在此丢失信息)。
        try:
            self._update_patient_info(extracted_info, user_input)
        except Exception as e:
            logger.warning(f"更新患者信息失败(已忽略,不影响阶段推进): {e}")

        # 8. 处理阶段转换(终端/桌面共用 _apply_stage_transition,含过早完结拦截)
        display_text += self._apply_stage_transition(extracted_info, display_text)

        # 8.5 确定性兜底:剔除针对已收集项的纯重复提问(与流式分支一致)
        display_text = self._suppress_repeat_question(display_text)
        # 复读防线:与上一条助手消息高度相似时改写(实测 7B 模型会逐字复读上一条提问)
        display_text = self._guard_repeat(display_text)

        # 9. 记录 Bot 回复到对话历史（用显示文本，不含JSON）
        self._append_message("assistant", display_text)

        # 11. 如果有紧急提醒，追加到回复前
        if emergency_msg:
            display_text = emergency_msg + "\n\n" + display_text

        return display_text

    # ==================== 意图识别与直接问答（新增）====================

    def _classify_intent(self, text: str) -> str:
        """
        轻量规则意图分类：判断用户输入是「医学问题（直接问答）」还是「问诊信息采集」。
        零额外 LLM 开销，毫秒级响应。
        Returns:
            "question" 或 "intake"
        """
        t = text.strip()
        if not t:
            return "intake"

        # 规则0(后加):短答复几乎都是对上一轮问题的**回答**,不是新提问。
        # 旧实现没有这条,"男"、"35岁"、"没有"、"三天了"这类答复一旦沾上
        # 疑问词或问号就会被引到问答分支,采集流程随之漏采本轮信息。
        if len(t) <= 10 and not any(w in t for w in _QA_KEYWORDS):
            return "intake"

        # 规则1：显式问号
        if "？" in t or "?" in t:
            return "question"

        # 规则2：疑问词 + 一定长度（避免把"男""32岁"这类短答复误判为问题）
        if len(t) >= 4 and any(w in t for w in _QA_INTERROGATIVES):
            return "question"

        # 规则3：明确的知识咨询类关键词
        if any(w in t for w in _QA_KEYWORDS):
            return "question"

        return "intake"

    def _retrieve_kb(self, user_input: str) -> str:
        """检索知识库（供问诊与直接问答共用），异常安全。"""
        try:
            search_query = user_input
            if self.chief_complaint:
                search_query = f"{self.chief_complaint} {user_input}"
            return knowledge_base.search_for_consultation(
                symptoms=search_query,
                chief_complaint=self.chief_complaint,
                top_k=2,
            )
        except Exception as e:
            # 同上:检索失败会让本轮变成「零命中」进而触发拒答话术,必须可见。
            logger.warning(f"知识库检索失败（不影响主流程）: {e}")
            return ""

    def _no_repeat_hint(self) -> str:
        """
        紧凑的「已收集项，严禁重复询问」提示。

        为什么需要它:_build_context 生成的"已收集"清单位于 enriched_input 的**最前面**,
        而用户消息在最后面,中间隔着历史记忆和知识库检索结果 —— qwen2.5:7b 对长提示开头的
        指令遵循度明显偏低,清单写了也常常照问不误。因此再生成一份极简版本,
        贴在靠近用户消息的位置复述一次(成本只有几十字)。
        """
        if not getattr(config, "CONSULT_NO_REPEAT_HINT", True):
            return ""
        got = [label for label, val in (
            ("姓名", self.patient_name),
            ("性别", self.patient_gender),
            ("年龄", self.patient_age),
            ("主诉", self.chief_complaint),
            ("现病史", self.present_illness),
            ("既往史", self.past_history),
            ("个人史", self.personal_history),
            ("家族史", self.family_history),
            ("系统回顾", self.system_review),
        ) if val]
        lines = []
        if got:
            lines.append("【已确认信息-严禁重复询问】" + "、".join(got)
                         + " 已在前面收集完毕，除非患者主动更正，本轮不得再次询问这些内容。")
        # 问题台账:只有字段名挡不住"换词重问"——患者说过"没吃辣"也要能看见。
        # 压成一行(≤160 字),仍贴在最靠近用户消息的位置。
        ledger = self._question_ledger_hint()
        if ledger:
            lines.append(ledger)
        return "\n".join(lines)

    def history_window(self, include_current_user: bool = False) -> list:
        """注入 LLM 的历史消息窗口。

        与旧实现的三处关键差异:
        1. **按轮成对**:从尾部向前取 (user, assistant) 配对,不再按条数硬切。
           旧实现 `[-12:]` 遇到报告气泡或半轮会以 assistant 开头,产生
           「没有对应提问的回答」,模型容易顺着它复读上一轮的问题。
        2. **只取 kind=chat**:报告气泡(`## 报告`,可达一两千字)一条就挤掉
           2~3 轮历史,且它本身不属于对话内容。
        3. **默认排除本轮 user 消息**:调用前 user 消息已入历史,而
           llm_client 还会把 enriched user 追加为最后一条 —— 同一句话注入两次,
           模型会把它当成「用户又重复了一遍」,反而更容易复读自己的上一句。
           需要时(如评估)可显式 include_current_user=True。

        条数上限 CONSULT_HISTORY_TURNS(默认 12 条 ≈ 6 轮)与 token 预算
        CONSULT_HISTORY_MAX_TOKENS 同时生效,谁先触顶谁生效。
        滑出窗口的轮次由滚动摘要补位(见 _build_context 的【早期对话摘要】)。
        """
        try:
            max_msgs = int(getattr(config, "CONSULT_HISTORY_TURNS", 12))
        except (TypeError, ValueError):
            max_msgs = 12
        try:
            max_tokens = int(getattr(config, "CONSULT_HISTORY_MAX_TOKENS", 2000))
        except (TypeError, ValueError):
            max_tokens = 2000

        msgs = [
            m for m in self.conversation_history
            if m.get("kind", "chat") == "chat"
            and m.get("role") in ("user", "assistant")
            and (m.get("content") or "").strip()
        ]

        # 尾部若是一条还没被回复的 user 消息,即为本轮输入
        has_trailing_user = bool(msgs) and msgs[-1].get("role") == "user"
        if has_trailing_user and not include_current_user:
            msgs = msgs[:-1]

        # 从后往前按 (user, assistant) 配对
        pairs = []
        i = len(msgs) - 1
        while i >= 0:
            cur = msgs[i]
            prev = msgs[i - 1] if i - 1 >= 0 else None
            if cur.get("role") == "assistant" and prev is not None and prev.get("role") == "user":
                pairs.append((prev, cur))
                i -= 2
            else:
                # 半轮/不配对(旧数据或异常中断),跳过而不是带进上下文
                i -= 1
        pairs.reverse()

        # 从最新一轮往回累积,条数与 token 双约束
        kept, used_tokens, used_msgs = [], 0, 0
        for user_msg, asst_msg in reversed(pairs):
            cost = _rough_tokens(user_msg.get("content", "")) + _rough_tokens(
                asst_msg.get("content", "")
            )
            if kept and (used_tokens + cost > max_tokens or used_msgs + 2 > max_msgs):
                break
            kept.append((user_msg, asst_msg))
            used_tokens += cost
            used_msgs += 2
        kept.reverse()

        # 兜底:历史里全是 user 消息(没有可配对的 assistant,常见于异常中断或测试)
        # 时,退回「取最后 N 条」的旧行为,避免窗口直接变空。
        if not kept and msgs and max_msgs > 0:
            tail = msgs[-max_msgs:]
            return [
                {"role": m.get("role"), "content": m.get("content", "")}
                for m in tail
            ]

        window = []
        for user_msg, asst_msg in kept:
            window.append({"role": "user", "content": user_msg.get("content", "")})
            window.append({"role": "assistant", "content": asst_msg.get("content", "")})
        return window

    def _persist_trace_async(self):
        """把本轮 ReAct 轨迹丢到后台落库(异常安全,不阻塞 end 事件)。"""
        trace = getattr(self, "_last_trace", None)
        if not trace or not config.REACT_PERSIST:
            return
        try:
            from app.services import session_service
            asyncio.create_task(
                asyncio.to_thread(session_service.persist_session_trace, self, trace)
            )
        except Exception as e:
            logger.debug(f"推理过程落库调度失败(不影响主流程): {e}")

    def _finalize_direct_qa(self, user_input: str, reply_text: str) -> str:
        """
        直接问答收尾(单次流程与 ReAct 流程共用):阶段兜底推进 → 历史追加。

        抽成独立方法是为了避免两条分支各写一遍收尾逻辑而走偏。
        """
        # ------------------------------------------------------------------
        # QA 轮同样要做确定性补抽(仍零 LLM 成本)。
        # 旧实现注释写着「QA 分支不做字段抽取」—— 于是用户在提问时顺带交代的背景
        # ("我对青霉素过敏,能吃头孢吗?"、"我今年 40 岁,血压高能吃这个吗?")
        # 永远不会进入结构化字段。几轮之后滑出对话窗口,信息就彻底消失了,
        # 表现为「明明说过,后面回答却完全没用上」。
        # 这里只走规则兜底提取(年龄/性别),不解析 JSON —— QA 提示词本就不要求输出 JSON。
        # 必须放在阶段推进判定之前,否则补到的字段对本轮的推进判定不起作用。
        try:
            self._update_patient_info({}, user_input)
        except Exception as e:
            logger.warning(f"QA 轮字段补抽失败(已忽略): {e}")

        # 问答轮次同样计入阶段推进兜底计数:否则用户连续提问会让 _stage_turns
        # 永不增长、stage 永久卡住、报告永不触发(实测高频停滞场景)。
        if self._fallback_stage_advance(reply_text):
            reply_text += self._finalize_stage_advance()
            # 推进到终末阶段:立即触发后台报告生成
            self.maybe_start_report_task()
        # 直接问答分支原先完全没有重复防线:一旦长答复被意图分类误判成 question,
        # 重复提问会彻底绕过。这里补一次(ensure_question=False,不给"回答"硬塞问题)。
        if getattr(config, "CONSULT_QA_REPEAT_GUARD", True) and not self._stream_gated:
            try:
                reply_text = self._suppress_repeat_question(reply_text, ensure_question=False)
            except Exception as e:  # noqa: BLE001 - 防线失败不影响回答
                logger.warning(f"QA 重复防线失败(已忽略): {e}")
        # 记录到对话历史（含紧急前缀），保持上下文连贯
        self._append_message("assistant", reply_text)
        return reply_text

    async def _stream_skill_result(self, user_input: str, emergency_msg: str, result):
        """
        模式 A：skill 直调结果的 SSE 输出。

        固定信封原样下发 `skill_result` 事件给新前端；同时把 display 作为普通
        `reply` 下发，老前端不认识新事件也能看到结果。不生成、不推测，
        因此不走任何 LLM，也不写医学引用池。
        """
        payload = result.to_dict()
        yield {
            "event": "skill_result",
            "data": json.dumps(payload, ensure_ascii=False),
        }

        display = (emergency_msg + "\n\n" if emergency_msg else "") + (result.display or "")
        yielded = display
        if yielded:
            yield {"event": "reply", "data": yielded}

        try:
            reply_text = self._finalize_direct_qa(user_input, yielded)
        except Exception as e:  # 收尾异常不影响已下发的结果
            logger.warning(f"skill 直调收尾失败(已忽略): {e}")
            reply_text = yielded
        if reply_text and reply_text != yielded:
            extra = reply_text[len(yielded):] if reply_text.startswith(yielded) else reply_text
            if extra:
                yield {"event": "reply", "data": extra}

        self._stream_gated = True
        yield {
            "event": "end",
            "data": json.dumps({
                "session_id": self.session_id,
                "stage": self.stage,
                "is_complete": self.is_complete,
                "reply_clean": reply_text,
                "report_status": self.report_status,
                "react_enabled": bool(config.ENABLE_REACT),
                "skill_tool_id": result.tool_id,
                "skill_ok": bool(result.ok),
            }, ensure_ascii=False),
        }

    async def _stream_direct_qa(self, user_input: str, emergency_msg: str):
        """
        直接问答分支：RAG + 安全护栏，流式回答，不推进 5 阶段状态机。
        Yields: {"event": "step"|"reply"|"end", "data": str}

        当 ENABLE_REACT=true 时，先走 react.loop 的受控 ReAct 循环
        (Thought/Action/Observation + 句子级引用),异常或降级则回退下方单次 LLM 流程。
        """
        # 与问诊主链路一致:追加简洁性约束以压缩输出 token(本机约 16 tokens/s)
        qa_system = DIRECT_QA_SYSTEM
        if config.CONSULT_BRIEF_OUTPUT and config.DIRECT_QA_BRIEF_HINT:
            qa_system = f"{DIRECT_QA_SYSTEM}\n{config.DIRECT_QA_BRIEF_HINT}"

        turn_index = len(self.conversation_history) // 2

        # ==================== ReAct 受控循环(可解释推理过程) ====================
        # 仅接管本分支;采集态(5 阶段)、报告生成、路由层均不受影响。
        if config.ENABLE_REACT:
            streamed: list = []
            # ReAct 的 reply 事件原先直通前端、零防护(重复提问在这里也会漏)。
            # 用同一套逐句闸门拦一道:问句在显示前判定,不做事后覆盖。
            rq_gate = (_SentenceQuestionGate(self)
                       if getattr(config, "CONSULT_STREAM_SENTENCE_GUARD", True) else None)
            r_tail = _TailSentenceGate(rq_gate or self._strip_restate_prefix)
            try:
                react_system = qa_system
                async for ev in react_loop.stream_qa_with_react(
                    session=self,
                    user_input=user_input,
                    emergency_msg=emergency_msg,
                    turn_index=turn_index,
                    qa_system=react_system,
                ):
                    if ev.get("event") == "reply":
                        piece = r_tail.feed(ev.get("data") or "")
                        if piece:
                            streamed.append(piece)
                            yield {"event": "reply", "data": piece}
                        continue
                    yield ev
                # 闸门里压住的最后一小段
                rest = r_tail.take_tail()
                rest = rq_gate(rest) if rq_gate else rest
                if rest:
                    streamed.append(rest)
                    yield {"event": "reply", "data": rest}
                extra = self._finalize_stream_questions(rq_gate, ensure_question=False)
                if extra:
                    streamed.append(extra)
                    yield {"event": "reply", "data": extra}
                reply_text = "".join(streamed)
                # ReAct 的正文已经边生成边发给前端了,不能再做整段改写 ——
                # 否则 history 里存的文本会和用户看到的不是同一份。
                self._stream_gated = True
                # 推理过程落库(后台执行,失败不影响回答与 end 事件)
                self._persist_trace_async()
                self._finalize_direct_qa(user_input, reply_text)
                yield {
                    "event": "end",
                    "data": json.dumps({
                        "session_id": self.session_id,
                        "stage": self.stage,
                        "is_complete": self.is_complete,
                        "reply_clean": reply_text,
                        "report_status": self.report_status,
                        # 前端可据此判断当前会话是否具备推理过程数据,决定回放时如何提示
                        "react_enabled": bool(config.ENABLE_REACT),
                    }, ensure_ascii=False),
                }
                return
            except Exception as e:
                # 降级:ReAct 任何异常都不应让用户拿不到回答,退回原单次流程重跑
                logger.warning(f"ReAct 流程异常,降级为单次问答: {e}")
                react_reason = str(e)

        # ==================== 原单次问答流程(默认路径 / 降级路径) ====================
        # 仅知识库检索(上下文记忆严格限定在本会话内,不做跨会话召回)
        kb_reference = await asyncio.to_thread(self._retrieve_kb, user_input)

        enriched = f"用户问题：{user_input}"
        if kb_reference:
            enriched += f"\n\n【知识库参考信息】\n{kb_reference}\n请参考以上医学知识回答，但不要直接引用知识库原文。"

        # 问答分支同样需要:避免回答时把已采集的姓名/年龄/主诉再问一遍
        hint = self._no_repeat_hint()
        if hint:
            enriched += f"\n\n{hint}"

        prefix = (emergency_msg + "\n\n") if emergency_msg else ""
        streamed = []
        first = True
        # 流式过滤器：剥离末尾 JSON 结构块，只透出可见正文
        # 思维链走 return_raw 原样透出,由 _split_think_stream 拆分为 thinking/正文
        text_filter = _VisibleStreamFilter()
        # 问答分支同样按句判定:ReAct 关闭时这条路径也会逐字复读上一轮的问题
        qgate = (_SentenceQuestionGate(self)
                 if getattr(config, "CONSULT_STREAM_SENTENCE_GUARD", True) else None)
        tail_gate = _TailSentenceGate(qgate or self._strip_restate_prefix)
        self._stream_gated = False
        think_state = {"in_think": False, "buf": ""}
        async for raw in llm_client.chat_stream(
            system_prompt=qa_system,
            user_prompt=enriched,
            history=self.history_window(),
            model=config.CONSULT_MODEL_NAME,
            max_tokens=config.CONSULT_MAX_TOKENS,
            return_raw=True,
        ):
            for kind, txt in llm_client._split_think_stream(raw, think_state):
                if kind == "think":
                    if config.SHOW_THINKING and txt:
                        yield {"event": "thinking", "data": txt}
                else:
                    visible = text_filter.feed(txt)
                    if not visible:
                        continue
                    piece = tail_gate.feed(visible)
                    if not piece:
                        continue
                    if first and prefix:
                        piece = prefix + piece
                    first = False
                    streamed.append(piece)
                    yield {"event": "reply", "data": piece}

        # 思维链残尾兜底(模型未正常闭合 </think> 时)
        if think_state["in_think"] and think_state["buf"]:
            if config.SHOW_THINKING:
                yield {"event": "thinking", "data": think_state["buf"]}

        tail = text_filter.flush()
        if tail:
            piece = tail_gate.feed(tail)
            if piece:
                if first and prefix:
                    piece = prefix + piece
                    first = False
                streamed.append(piece)
                yield {"event": "reply", "data": piece}

        # 末句闸门:重复提问在显示前替换(问答分支不强行补问,ensure_question=False)
        last_raw = tail_gate.take_tail()
        last = qgate(last_raw) if qgate else self._resolve_tail_question(
            last_raw, ensure_question=False)
        if last:
            if first and prefix:
                last = prefix + last
                first = False
            streamed.append(last)
            yield {"event": "reply", "data": last}

        # 整条被删空时回退原文(空气泡比重复更糟);否则不补问
        extra = self._finalize_stream_questions(qgate, ensure_question=False)
        if extra:
            if first and prefix:
                extra = prefix + extra
                first = False
            streamed.append(extra)
            yield {"event": "reply", "data": extra}
        self._stream_gated = True

        reply_text = "".join(streamed)
        # 收尾:阶段兜底推进 → 历史追加(与 ReAct 分支同一实现)
        reply_text = self._finalize_direct_qa(user_input, reply_text)
        # 直接问答不改变采集阶段
        yield {
            "event": "end",
            "data": json.dumps({
                "session_id": self.session_id,
                "stage": self.stage,
                "is_complete": self.is_complete,
                "reply_clean": reply_text,
                "report_status": self.report_status,
            }, ensure_ascii=False),
        }

    async def process_user_input_stream(self, user_input: str):
        """
        处理用户输入并以 SSE 事件流形式产出结果（流式输出主入口）。
        Yields 事件字典：{"event": "reply"|"report"|"end"|"report_done"|"error", "data": str}
        """
        if not user_input.strip():
            yield {"event": "reply", "data": "您好，请告诉我您的症状或问题。"}
            yield {"event": "end", "data": json.dumps({
                "session_id": self.session_id,
                "stage": self.stage,
                "is_complete": self.is_complete,
                "reply_clean": "您好，请告诉我您的症状或问题。",
                "report_status": self.report_status,
            }, ensure_ascii=False)}
            return

        # 1. 紧急症状检查（纯本地关键词匹配，无需 LLM）
        emergency_msg = self._check_emergency(user_input)
        if emergency_msg:
            self._fire_family_emergency(emergency_msg)
        if not self._greeted:
            self._greeted = True
        if not emergency_msg:
            # 去重保护:小程序路由会在调用前先落一次用户消息(防崩溃丢失),此处避免重复追加
            last = self.conversation_history[-1] if self.conversation_history else None
            is_dup = (last is not None and last.get("role") == "user"
                      and last.get("content") == user_input)
            if not is_dup:
                self._append_message("user", user_input)

        # 2. 问诊已完成则不再处理
        if self.is_complete:
            msg = "问诊已完成。如需重新开始，请点击右上角「新建对话」。"
            yield {"event": "reply", "data": msg}
            yield {"event": "end", "data": json.dumps({
                "session_id": self.session_id,
                "stage": self.stage,
                "is_complete": True,
                "reply_clean": msg,
                "report_status": self.report_status,
            }, ensure_ascii=False)}
            return

        # 2.5 模式 A：skill 触发词直调（零 LLM）。
        # 放在意图分类之前——"北京今天天气怎么样"在本项目规则里被判成 intake，
        # 放到 question 分支后面就永远命中不到。
        # 误命中防线在 matcher：触发器命中之外，还要求 required 入参能从原话
        # 确定性抽出（如天气必须有城市），因此"室内温度高会中暑吗"不会抢走。
        if config.ENABLE_SKILL_TOOLS:
            try:
                from skilltools import bridge as skill_bridge

                skill_result = skill_bridge.try_direct(user_input)
                if skill_result is not None:
                    async for ev in self._stream_skill_result(
                        user_input, emergency_msg, skill_result
                    ):
                        yield ev
                    return
            except Exception as e:
                # skill 故障不能挡住问诊：记日志后继续走原 ReAct/单次流程
                logger.warning(f"[skilltools] 模式A异常，按原流程继续: {e}")

        # 3. 意图路由：命中"直接问答"则走 QA 分支（不再机械套用 5 阶段）
        intent = self._classify_intent(user_input) if config.ENABLE_DIRECT_QA else "intake"
        if intent == "question":
            async for ev in self._stream_direct_qa(user_input, emergency_msg):
                yield ev
            return

        # 4. 常规 5 阶段采集流程（流式）
        # 仅知识库检索(上下文记忆严格限定在本会话内,不做跨会话召回)
        kb_reference = await asyncio.to_thread(self._retrieve_kb, user_input)
        system_prompt = self._get_system_prompt()
        # 响应速度优先:追加简洁性约束,压缩输出 token 数。
        # 本机实测生成速度约 16 tokens/s,单次耗时几乎完全由「输出 token 数」决定
        # (推理内容与正文共用 max_tokens 预算),因此缩短输出是最直接的加速手段。
        if config.CONSULT_BRIEF_OUTPUT and config.CONSULT_BRIEF_HINT:
            system_prompt = f"{system_prompt}\n{config.CONSULT_BRIEF_HINT}"
            # 简洁约束会把「末尾输出 JSON 块」挤到中间导致模型漏输出,故再压一句提醒在最后
            if config.CONSULT_JSON_REMINDER:
                system_prompt = f"{system_prompt}\n{config.CONSULT_JSON_REMINDER}"
        context = self._build_context()
        enriched_input = f"{context}\n\n患者说：{user_input}"
        if kb_reference:
            enriched_input += (
                f"\n\n【知识库参考信息】\n{kb_reference}\n"
                "请参考以上医学知识辅助问诊，但不要直接向患者引用知识库原文。"
            )
        # 同非流式分支:紧凑的「已收集项不得重复询问」提示,贴在最靠近生成起点的位置
        hint = self._no_repeat_hint()
        if hint:
            enriched_input += f"\n\n{hint}"
        # 多轮后模型会逐渐不再输出 JSON(历史里它看到的自己的回复都被剥离了 JSON,
        # 于是模仿自身历史而省略结构化数据)。把格式要求再压到用户消息末尾通常
        # 比 system 提示更被遵守,用于稳定抽取率 —— 否则 present_illness 等字段
        # 长期为空,生成的报告内容会残缺。
        if config.CONSULT_JSON_REMINDER:
            enriched_input += f"\n\n{config.CONSULT_JSON_REMINDER}"

        # 流式获取 LLM 回复（逐段 yield）
        # 注意：不能直接把模型原始输出转发给前端——
        # ① 推理模型的 <think> 思维链需作为「思考过程」单独透出(可配置 SHOW_THINKING)；
        # ② 提示词要求末尾附【JSON块】{...}，原样转发会让用户看到一堆代码，
        #    因此可见正文仍经 _VisibleStreamFilter 剥离 JSON 结构块。
        # 这里用 return_raw 原样拿到模型输出,自行拆分为 thinking/reply 两类事件。
        full_reply = []
        visible_reply = []
        text_filter = _VisibleStreamFilter()
        # 末句闸门 + 逐句问句防火墙:
        # 问句必须在**显示之前**判定(历史在本轮生成期间不变,判定结果与整轮结束等价)。
        # 只压最后一句不够 —— 一条回复可能有 3 个问号,前两个会先流出去。
        qgate = (_SentenceQuestionGate(self)
                 if getattr(config, "CONSULT_STREAM_SENTENCE_GUARD", True) else None)
        tail_gate = _TailSentenceGate(qgate or self._strip_restate_prefix)
        self._stream_gated = False
        think_state = {"in_think": False, "buf": ""}
        async for raw in llm_client.chat_stream(
            system_prompt=system_prompt,
            user_prompt=enriched_input,
            history=self.history_window(),
            model=config.CONSULT_MODEL_NAME,
            max_tokens=config.CONSULT_MAX_TOKENS,
            return_raw=True,
        ):
            full_reply.append(raw)
            for kind, txt in llm_client._split_think_stream(raw, think_state):
                if kind == "think":
                    if config.SHOW_THINKING and txt:
                        yield {"event": "thinking", "data": txt}
                else:
                    visible = text_filter.feed(txt)
                    if not visible:
                        continue
                    piece = tail_gate.feed(visible)
                    if piece:
                        visible_reply.append(piece)
                        yield {"event": "reply", "data": piece}

        # 思维链残尾兜底(模型未正常闭合 </think> 时)
        if think_state["in_think"] and think_state["buf"]:
            if config.SHOW_THINKING:
                yield {"event": "thinking", "data": think_state["buf"]}

        tail = text_filter.flush()
        if tail:
            piece = tail_gate.feed(tail)
            if piece:
                visible_reply.append(piece)
                yield {"event": "reply", "data": piece}

        # 末句闸门压住的那一句没有经过 transform,这里补判
        last_raw = tail_gate.take_tail()
        last = qgate(last_raw) if qgate else self._resolve_tail_question(
            last_raw, ensure_question=True)
        if last:
            visible_reply.append(last)
            yield {"event": "reply", "data": last}

        # 整轮收尾:删掉重复问句后,本轮必须仍有问句
        extra = self._finalize_stream_questions(qgate, ensure_question=True)
        if extra:
            visible_reply.append(extra)
            yield {"event": "reply", "data": extra}
        self._stream_gated = True

        raw_reply = "".join(full_reply)
        parsed_text, extracted_info = self._parse_llm_response(raw_reply)
        # 显示文本以「真正流出去的内容」为准:保证 end.reply_clean 不改变已显示文本
        display_text = "".join(visible_reply) or parsed_text

        # 5. 更新患者信息
        #    包裹异常：字段结构异常不得中断本轮后续处理(阶段推进/历史追加/会话落库)，
        #    否则会出现"回答正常但 stage 卡死、报告永不出炉"的隐性故障。
        #    同非流式分支:不能只在 extracted_info 非空时调用,否则模型漏输出 JSON
        #    那一轮的用户陈述无法通过兜底提取补回(本轮信息永久丢失)。
        try:
            self._update_patient_info(extracted_info, user_input)
        except Exception as e:
            logger.warning(f"更新患者信息失败(已忽略,不影响阶段推进): {e}")

        # 6. 处理阶段转换(含过早完结拦截:数据未齐或本轮仍在提问时不进 STAGE_COMPLETE)
        #    提示语也走 reply 事件:否则它只存在于 reply_clean 里,前端在 end 时会整体
        #    覆盖气泡 —— 与"说到一半突然变内容"是同一类问题。
        stage_note = self._apply_stage_transition(extracted_info, display_text)
        if stage_note:
            display_text += stage_note
            visible_reply.append(stage_note)
            yield {"event": "reply", "data": stage_note}

        # 6.5 重复提问防线:
        # 🔴 BUG修复(2026-10-21):原代码"流式路径不执行整段判重"导致逐字重复透传。
        # 「末句闸门」只判末句,若模型逐字复读整段(包括末句不同的情况),漏判概率高。
        # 修复:整段判重(_guard_repeat)对流式/非流式路径都执行,在 _append_message
        # 之前、基于「已在 conversation_history 里的上一条助手消息」完成判重。
        # 对于流式路径,此时文本已经显示给用户,所以判重改写后更新 display_text,
        # 让后续的 event:end 携带正确文本,但前端气泡已无法撤回(trade-off 可接受)。
        display_text = self._suppress_repeat_question(display_text)
        # 复读防线:与上一条助手消息高度相似时改写(7B 模型会逐字复读上一条提问)
        display_text = self._guard_repeat(display_text)

        # 8. 记录 Bot 回复到对话历史（用显示文本，不含 JSON）
        self._append_message("assistant", display_text)

        # 8.5 本会话上下文已由 session_messages + history_window 维护,
        #     不再向任何跨会话存储写入(记忆随会话结束即不再被引用)。

        # 9. 紧急提醒前置
        if emergency_msg:
            display_text = emergency_msg + "\n\n" + display_text

        # 10. 若尚未完成，直接收尾
        if not self.is_complete:
            yield {"event": "end", "data": json.dumps({
                "session_id": self.session_id,
                "stage": self.stage,
                "is_complete": False,
                "reply_clean": display_text,
                "report_status": self.report_status,
            }, ensure_ascii=False)}
            return

        # 11. 阶段完成：报告改为后台任务生成(不随 SSE 断开而中断)。
        #     SSE 以 end 事件收尾并携带 report_status,前端据此轮询
        #     GET /sessions/{id}/report 拿取结果(断点续传)。
        self.maybe_start_report_task()
        yield {"event": "end", "data": json.dumps({
            "session_id": self.session_id,
            "stage": self.stage,
            "is_complete": True,
            "reply_clean": display_text,
            "report_status": self.report_status,
        }, ensure_ascii=False)}

    def _save_completed_record(self, report_text: str):
        """
        报告完成后的收尾。

        注意：患者记录落库由 report_generator._save_to_database 统一负责
        （generate_report_stream 内部已调用），这里**不得**再存一次，
        否则每次问诊会在 patients_info 里写入两条一模一样的记录。

        也不再写入任何"会话级长记忆摘要"——记忆范围已收敛为本会话内的
        session_messages + history_summary，会话结束即不再被任何流程读取。
        """
        return

    def _build_context(self) -> str:
        """
        构建当前问诊状态的上下文信息，帮助 LLM 了解已收集的信息
        """
        context_parts = []

        context_parts.append(f"【当前问诊阶段: {self.stage}】")

        # 早期对话摘要:补充「已经滑出历史窗口」的轮次。
        # 没有它,窗口外的事实(过敏史、既往检查、已否认的症状)对模型完全不可见,
        # 只能靠再次询问获得 —— 这正是「反复问已答过的问题」的根源之一。
        if self.history_summary:
            context_parts.append(
                "【早期对话摘要】(本会话较早轮次的压缩记录,其中的内容已经问过/答过,"
                "严禁再次询问)\n" + self.history_summary
            )

        # 个人资料带入项:明确告知模型"这些已经从个人资料页读到了",
        # 从根源上避免重复询问;资料里没有的项不在此列,由 _pending_hint 列出让模型去问。
        snap = self.profile_snapshot or {}
        if snap:
            labels = (("name", "姓名"), ("gender", "性别"), ("age", "年龄"))
            got = [label for key, label in labels if snap.get(key) not in (None, "", 0)]
            if got:
                context_parts.append(
                    "【来自个人资料】" + "、".join(got)
                    + "已由用户在小程序「个人资料」页填写并带入本次问诊,视为已知信息,"
                    "不要再次询问;仅当患者本人明确更正时才以患者所述为准。"
                )
                # 姓名取自昵称即可满足问诊/报告需要;用户已从个人中心带入,
                # 不再以"核对"为名重复发问(实测 7B 模型会把"顺带核对"当成必问项)。
                if snap.get("name"):
                    context_parts.append(
                        f"注:姓名「{snap['name']}」取自用户昵称,问诊全程视为已确认,"
                        "禁止以任何形式(包括「核对」「确认一下」等)再次询问。"
                    )

        if self.patient_name:
            context_parts.append(f"已收集 - 姓名: {self.patient_name}")
        if self.patient_gender:
            context_parts.append(f"已收集 - 性别: {self.patient_gender}")
        if self.patient_age:
            context_parts.append(f"已收集 - 年龄: {self.patient_age}")
        if self.chief_complaint:
            context_parts.append(f"已收集 - 主诉: {self.chief_complaint}")
        if self.present_illness:
            context_parts.append(f"已收集 - 现病史: {self.present_illness[:200]}")
        if self.past_history:
            context_parts.append(f"已收集 - 既往史: {self.past_history[:200]}")
        if self.personal_history:
            context_parts.append(f"已收集 - 个人史: {self.personal_history[:200]}")
        if self.family_history:
            context_parts.append(f"已收集 - 家族史: {self.family_history[:200]}")
        if self.system_review:
            context_parts.append(f"已收集 - 系统回顾: {self.system_review[:200]}")

        # 给出当前阶段「尚未收集」的明确目标,从根源减少重复询问:
        # 模型有了具体目标,就不会凭空再问一遍已收集项。
        pending = self._pending_hint()
        if pending:
            context_parts.append(pending)

        return "\n".join(context_parts)

    # 字段 <-> 关键词映射,用于识别「针对已收集项的重复提问」
    _REASK_FIELD_KEYWORDS = {
        "patient_name": ["姓名", "叫什么", "怎么称呼", "尊姓", "名字"],
        "patient_gender": ["性别", "男还是女", "是男是女", "男女"],
        "patient_age": ["年龄", "多大", "几岁", "年纪", "贵庚", "岁数"],
        "chief_complaint": ["主诉", "哪里不舒服", "怎么了", "什么症状",
                            "来看什么", "什么问题", "不舒服"],
        "present_illness": ["现病史", "什么时候开始", "持续多久", "诱因",
                            "伴随症状", "缓解"],
        "past_history": ["既往史", "手术史", "过敏史", "慢性病", "以前得"],
        "personal_history": ["个人史", "吸烟", "喝酒", "职业"],
        "family_history": ["家族史", "家族中"],
        "system_review": ["系统回顾", "各个系统"],
    }
    # 提问句中常见修饰/礼貌套话,判定「纯重复提问」时从残留中剔除
    _REASK_FILLER = [
        "请问", "您", "你", "的", "是", "多少", "呢", "麻烦", "可以告诉我",
        "能说一下", "方便告知", "吗", "呀", "啊", "再", "一下", "大概",
        "左右", "具体", "能", "说说", "告诉", "我", "我们", "关于", "方面",
    ]

    # ==================== 问题台账:槽位词典 ====================
    # 为什么需要槽位:只靠字面相似度,「吃辣/油腻」和「辛辣/油炸」永远对不上
    # (实测 A5 问句 vs A4 问句只有 0.733)。把问句映射到"问的是哪件事",
    # 同一件事问第二遍才能被识别为重复。
    _QUESTION_SLOT_RULES = (
        ("diet", ("辣", "辛辣", "油腻", "油炸", "饮食", "忌口", "生冷", "海鲜", "不洁",
                  "香辣", "重油", "烧烤", "外卖", "火锅", "冷饮")),
        ("onset", ("什么时候开始", "多久", "几天", "持续", "病程", "从什么时候")),
        ("stool", ("大便", "腹泻", "拉肚子", "性状", "水样", "黏液", "血便", "次数")),
        ("character", ("胀痛", "绞痛", "刺痛", "钝痛", "烧灼", "性质", "什么样的痛")),
        ("location", ("哪个部位", "哪里", "部位", "肚脐", "上腹", "下腹")),
        ("associated", ("伴随", "恶心", "呕吐", "发热", "发烧", "体重", "乏力",
                        "怕冷", "寒战", "酸痛")),
        ("relief", ("缓解", "好转", "减轻")),
        ("medication", ("吃药", "用药", "就诊", "看过医生", "检查", "服药", "买药")),
        ("past_history", ("既往", "以前", "高血压", "糖尿病", "手术", "过敏")),
        ("personal_history", ("吸烟", "喝酒", "饮酒", "职业")),
        ("family_history", ("家族", "家里人", "遗传")),
        ("system_review", ("咳嗽", "头晕", "胸闷", "尿频")),
        # 泛问句槽位(必须放最后):「还有其他不舒服吗」这类问句此前映射不到
        # 任何槽位,台账不展示、判重只剩 verbatim 级,换措辞后即漏网。
        # 放在末尾保证带具体关键词的问句优先命中专属槽位。
        ("other_symptoms", ("其他", "别的", "还有没有", "还有什么",
                            "其他症状", "别的症状", "其他不舒服", "别的地方")),
    )
    _SLOT_LABELS = {
        "diet": "饮食诱因(辣/油腻)", "onset": "起病时间", "stool": "大便情况",
        "character": "疼痛性质", "location": "部位", "associated": "伴随症状",
        "relief": "缓解因素", "medication": "就诊用药", "past_history": "既往史",
        "personal_history": "个人史", "family_history": "家族史",
        "system_review": "系统回顾", "other_symptoms": "其他症状(泛问)",
    }
    # 标签 -> 槽位反查(「补问:起病时间」等欠账项映射回问题模板用)
    _LABEL_TO_SLOT = {v: k for k, v in _SLOT_LABELS.items()}
    # 【本轮待了解】里最多展示几个欠账项(其余照样记录与补问,只是不占提示预算)
    _DEFER_HINT_MAX = 2
    # 【已问已答】台账提示里,滑出历史窗口的槽位最多展示几条(它们对模型不可见)
    _LEDGER_OUT_MAX = 8
    _ANSWER_STATUS_LABELS = {
        "denied": "已答·否认", "affirmed": "已答·有",
        "answered": "已答", "asked": "已问未答",
    }
    # 时长类答案(「三天了」「大概两周」):用于判定起病时间/排便次数已作答
    _DURATION_RE = re.compile(
        r"[0-9一二三四五六七八九十两几]+ *(年|个月|月|周|星期|天|日|小时|次)"
    )
    # 删掉重复问句后用它补一个「没问过」的问题,按阶段优先级取
    _STAGE_SLOT_PRIORITY = {
        ConsultationState.STAGE_CHIEF_COMPLAINT:
            ("onset", "stool", "character", "location", "associated", "diet", "relief", "medication"),
        ConsultationState.STAGE_HISTORY:
            ("past_history", "personal_history", "family_history"),
        ConsultationState.STAGE_REVIEW: ("system_review",),
    }
    _SLOT_QUESTION_TEMPLATE = {
        "onset": "这次大概是从什么时候开始的？",
        "stool": "大便一天几次，是稀水样还是成形？",
        "character": "腹痛是胀痛、绞痛还是刺痛？",
        "location": "主要是哪个部位不舒服？",
        "associated": "除了腹部不适，有没有发热、恶心或体重下降？",
        "diet": "最近有没有吃过辛辣、油腻或生冷的食物？",
        "relief": "什么情况下会缓解一些？",
        "medication": "这次有没有吃过药或看过医生？",
        "past_history": "以前有过类似情况吗？",
        "personal_history": "平时吸烟、饮酒吗？",
        "family_history": "家里人有类似情况或遗传病吗？",
        "system_review": "另外有没有发热、咳嗽、恶心或头晕？",
        "other_symptoms": "除此之外，还有没有其他不舒服的地方？",
    }
    # 患者主动更正时允许重新确认(避免把更正内容也当成重复问句删掉)
    _CORRECTION_WORDS = ("其实", "更正", "不是", "后来", "现在又", "改口", "说错了")

    # 「患者，您提到腹部总是胀痛，这种情况已经持续了两天。」这类纯复述开头。
    # 提示词已禁止,但 7B 模型仍会照写;这里在输出层做确定性清理。
    # 注意要同时覆盖「你」(截图现场就是「你提到头沉」,只写「您」会漏)。
    _RESTATE_PREFIX_RE = re.compile(
        r"^\s*(?:患者[，,]?\s*)?[您你](?:提到|刚才说|之前说|刚说|说)[^。！？!?]{0,60}[。！？!?]\s*"
    )

    @classmethod
    def _strip_restate_prefix(cls, text: str) -> str:
        """去掉纯复述开头;去掉后为空则返回空串(由调用方决定是否回退原文)。"""
        return cls._RESTATE_PREFIX_RE.sub("", text or "", count=1).strip()

    # 字段 -> 槽位映射:用于「字段为空 ≠ 还没问」的判定。只要字段对应的
    # 任一槽位已有实质回答(含否认),说明这块信息问过且患者已作答 ——
    # 再把它列进【本轮待了解】只会诱导模型把问过的问题再问一遍(P1 根因:
    # 患者答"没有过敏史"时,否认句既不进字段也不被 pending 排除)。
    _FIELD_SLOTS = {
        "present_illness": ("onset", "stool", "character", "location",
                            "associated", "diet", "relief", "medication",
                            "other_symptoms"),
        "past_history": ("past_history",),
        "personal_history": ("personal_history",),
        "family_history": ("family_history",),
        "system_review": ("system_review",),
    }

    def _field_pending(self, field: str) -> bool:
        """字段为空 且 其对应槽位均无实质回答(含否认)时,才算真正待了解。"""
        if getattr(self, field, None):
            return False
        answered = self._answered_slots()
        return not any(s in answered for s in self._FIELD_SLOTS.get(field, ()))

    def _pending_items(self):
        """当前阶段「尚未收集」的要点列表。

        Returns:
            list  —— 需要继续询问的项(可能为空,表示本阶段已收齐)
            None  —— 该阶段不需要提示(已进入终末阶段)

        2026-10-20 修正:字段判空须叠加「槽位已答差集」—— 已答(含否认)的
        块不再列入,否则提示词会主动指示模型去问一个已经问过的问题。
        """
        stage = self.stage
        need: list = []
        if stage == ConsultationState.STAGE_BASIC_INFO:
            # 姓名/性别/年龄一律从「我的」个人资料带入,不作为问诊待问项。
            # 即使资料缺项也不在对话里追问(会与"从个人中心读取"的承诺自相矛盾),
            # 报告侧对缺项按"未知"处理。本阶段只收集主诉。
            if not self.chief_complaint:
                need.append("初步主诉")
        elif stage == ConsultationState.STAGE_CHIEF_COMPLAINT:
            if not self.chief_complaint:
                need.append("主诉")
            if self._field_pending("present_illness"):
                need.append("现病史(部位/性质/时长/诱因/伴随)")
        elif stage == ConsultationState.STAGE_HISTORY:
            # 拆成三项分别门控:三项都已答/已否认时 need 为空,
            # _pending_hint 会转而指示"直接进入下一阶段"而不是重问。
            if self._field_pending("past_history"):
                need.append("既往史")
            if self._field_pending("personal_history"):
                need.append("个人史")
            if self._field_pending("family_history"):
                need.append("家族史")
        elif stage == ConsultationState.STAGE_REVIEW:
            if self._field_pending("system_review"):
                need.append("系统回顾(2-3 个相关系统)")
        else:
            return None
        # 跨阶段欠账:此前被强制推进而未问的槽位,继续列出直至问完,
        # 防止"回锅式补问"在患者视角变成重复提问(见 deferred_slots)。
        # 顺带做已答清理:问过的欠账不再保留。
        self.deferred_slots = [
            s for s in (self.deferred_slots or [])
            if s not in self._answered_slots()
        ]
        for slot in self.deferred_slots:
            label = f"补问:{self._SLOT_LABELS.get(slot, slot)}"
            if label not in need:
                need.append(label)
        return need

    def _pending_hint(self) -> str:
        """列出当前阶段「尚未收集」的要点,给模型一个明确提问目标。

        配合 _no_repeat_hint(已收集项严禁重复)使用:一面封死已问过的,
        一面指明还没问的,双管齐下缓解 qwen2.5:7b 偶发的「重复问已答过的问题」。
        """
        if not getattr(config, "CONSULT_PENDING_HINT", True):
            return ""
        need = self._pending_items()
        if need is None:
            return ""
        # 欠账项可能一次攒到 8 个(阶段 2 的 HPI 维度),全列会让待了解清单远超
        # 一两行 —— 7b 模型在长提示下会连"只问一个"这类约束一起忽略(P5 指令拥挤)。
        # 这里只展示最靠前的 2 个欠账项;其余留在本会话内部,
        # 由 _next_unasked_question 按同一顺序逐个补问,不会丢。
        base = [i for i in need if not i.startswith("补问:")]
        defer = [i for i in need if i.startswith("补问:")]
        if len(defer) > self._DEFER_HINT_MAX:
            defer = defer[:self._DEFER_HINT_MAX]
        need = base + defer
        if not need:
            return ("【本轮目标】当前阶段信息已基本收集,请直接给出 stage_complete=true "
                    "进入下一阶段,不要重复询问已收集项。")
        return ("【本轮待了解】" + "、".join(need)
                + "。请只针对以上待了解项提问,已收集项严禁重复询问或换种说法再问。")

    def _suppress_repeat_question(self, display_text: str, ensure_question: bool = True) -> str:
        """确定性兜底:剔除「本会话已经问过」的提问句,必要时补一个没问过的问题。

        两层判定(从强到弱):
        ① `_is_repeat_question`:问句级 + 全历史 + 槽位感知(能抓"吃辣→油腻"这种换词重问);
        ② 旧逻辑:字段关键词命中 + 剔除关键词/套话后残留 <=2 字的纯字面重复。

        删除后如果整段没有问号,用 `_next_unasked_question()` 补一个未问过的槽位问题;
        补不出安全新问题时**回退原文** —— 宁可多问一次,也不空气泡或丢问题。

        ensure_question=False 供直接问答(QA)分支使用:那里不需要强行保留问句。
        """
        if not getattr(config, "CONSULT_DEDUPE_QUESTION", True):
            return display_text
        if not display_text:
            return display_text
        parts = re.split(r'([。！？!?])', display_text)
        sentences: list = []
        for k in range(0, len(parts), 2):
            seg = parts[k]
            sep = parts[k + 1] if k + 1 < len(parts) else ""
            sentences.append((seg, sep))
        out: list = []
        dropped = False
        for seg, sep in sentences:
            is_question = sep in ("？", "?", "！", "!")
            if "？" in seg or "?" in seg:
                is_question = True
            if is_question:
                # ① 问句级判重:全历史 + 同槽位低阈值(挡住"换词重问")
                if self._is_repeat_question(seg):
                    logger.info(f"剔除重复提问句(问句级): {seg}{sep}")
                    dropped = True
                    continue
                # ② 字段级语义去重(2026-10-21 新增):拦截"泛问句与具体问句的语义重叠"
                if self._is_semantically_redundant(seg):
                    logger.info(f"剔除字段级语义冗余问句: {seg}{sep}")
                    dropped = True
                    continue
                # ③ 旧逻辑:针对已收集字段的纯字面重复(保留作为补充)
                hit_field = None
                for field, kws in self._REASK_FIELD_KEYWORDS.items():
                    if any(kw in seg for kw in kws) and getattr(self, field, None):
                        hit_field = field
                        break
                if hit_field:
                    leftover = seg
                    for kw in self._REASK_FIELD_KEYWORDS[hit_field]:
                        leftover = leftover.replace(kw, "")
                    for f in self._REASK_FILLER:
                        leftover = leftover.replace(f, "")
                    leftover = re.sub(r"\s+", "", leftover)
                    if len(leftover) <= 2:
                        logger.info(
                            f"剔除针对已收集项({hit_field})的纯重复提问: {seg}{sep}"
                        )
                        dropped = True
                        continue
            out.append(seg + sep)

        result = "".join(out).strip()
        if not dropped:
            # 即使没有重复问句,也顺手去掉「患者，您提到…」这类纯复述开头
            return self._strip_restate_prefix(result) or display_text
        result = self._strip_restate_prefix(result)
        if not result:
            # 整轮都在重复问(或只有复述):补一个没问过的问题;补不出就回退原文
            if not ensure_question:
                return display_text
            return self._next_unasked_question() or display_text
        if ensure_question and not self._reply_asks_question(result):
            nxt = self._next_unasked_question()
            if nxt:
                return result + nxt
            return display_text
        return result

    # ==================== 重复提问防线(确定性) ====================
    # 实测(2026-10-19,huatuo-o1:7b):中间隔了一轮用户回答,模型仍会**逐字复读**
    # 自己上一条提问(会话 24af7cb6 第 8/10 条 assistant 完全相同)。
    # 这不是"忘了上下文"——它连患者姓名都记得,而是长提示 + 7B 模型下的复读倾向。
    # 光靠提示词压不住,所以在生成结果上做确定性检测与改写。

    _PENDING_QUESTION_TEMPLATE = {
        # 姓名/性别/年龄已从个人资料带入,绝不作为待问项生成追问。
        "初步主诉": "您这次主要是哪里不舒服？",
        "主诉": "您这次主要是哪里不舒服？",
        "现病史(部位/性质/时长/诱因/伴随)": "具体是哪个部位不舒服？大概持续多久了？",
        "相关既往史/个人史/家族史(与主诉相关的即可)": (
            "以前有过类似情况吗？有没有高血压、糖尿病或药物过敏史？"
        ),
        "既往史": "以前有过类似情况吗？有没有高血压、糖尿病或药物过敏史？",
        "个人史": "平时吸烟、饮酒吗？",
        "家族史": "家里人有类似情况或遗传性疾病吗？",
        "系统回顾(2-3 个相关系统)": "另外有没有发热、咳嗽、恶心、头晕这类不舒服？",
    }

    # 字段"非空但不够细"时(例如现病史只写了一句),_pending_items() 会返回空,
    # 这时按阶段给一个必然不同的追问,避免整轮被复读句覆盖后无话可说。
    _STAGE_FOLLOWUP = {
        # 阶段 1 兜底只问主诉;姓名/性别/年龄来自个人资料,永不追问。
        ConsultationState.STAGE_BASIC_INFO: "您这次主要是哪里不舒服？可以简单说说吗？",
        ConsultationState.STAGE_CHIEF_COMPLAINT: "具体是哪个部位不舒服？大概持续多久了？",
        ConsultationState.STAGE_HISTORY: "以前有过类似情况吗？",
        ConsultationState.STAGE_REVIEW: "有没有发热、咳嗽、恶心或头晕这类伴随症状？",
    }

    @staticmethod
    def _normalize_for_compare(text: str) -> str:
        """比对用的归一化:去掉空白与标点,只留实义字符。"""
        if not text:
            return ""
        return re.sub(r"[\s，。！？、；：,.!?;:~～\-—…\"'“”‘’（）()]+", "", text)

    # ==================== 问题台账(派生式,不落库) ====================
    # 存储层一直有完整对话,但模型看到的只有「字段名 + 陈旧字段值」。
    # 台账把「(槽位, 问过的问句, 患者的回答/否认)」现算出来,供两处使用:
    #   ① _question_ledger_hint() 注入上下文,让模型知道"这题问过了";
    #   ② _is_repeat_question() 做判重,不受"短追问 vs 长解释"的整段相似度拖累。

    @staticmethod
    def _question_spans(text: str) -> list:
        """从一段回复里抽出「核心问句」。

        解决「比如，最近有没有吃辣或者油腻的食物？」这类问句被包在长句里、
        整段比对时被前面的铺垫稀释的问题:只取问号前最后一个逗号分句,
        并剥掉「比如/另外/那么/还有」这类话语标记。
        """
        spans = []
        for sent in re.split(r"(?<=[。！？!?])", text or ""):
            if "？" not in sent and "?" not in sent:
                continue
            q = re.split(r"[？?]", sent)[0]
            q = re.split(r"[，,；;]", q)[-1]
            q = re.sub(r"^(比如|另外|那么|还有|然后|同时)[，,]?\s*", "", q).strip()
            if len(q) >= 4:
                spans.append(q)
        return spans

    def _question_slot(self, seg: str) -> str:
        """把问句映射到「问的是哪件事」(槽位);映射不到返回空串。"""
        t = self._normalize_for_compare(seg)
        if not t:
            return ""
        for slot, kws in self._QUESTION_SLOT_RULES:
            if any(kw in t for kw in kws):
                return slot
        return ""

    @staticmethod
    def _next_user_after(msgs: list, idx: int) -> str:
        """取某条 assistant 之后的第一条 user 内容(即对该问句的回答)。"""
        for m in msgs[idx + 1:]:
            if m.get("role") == "user":
                return m.get("content") or ""
        return ""

    def _answer_status(self, slot: str, user_text: str) -> str:
        """判断某个槽位的问题是否已被回答(含否定)。

        保守原则:
        - 回答必须**沾到该槽位的关键词**,才按否定/肯定判定;
        - 不沾关键词时,只有「是/对/没有」这类极短答复才算已答;
        - 其余一律「已问未答」—— 宁可多问一次,也不要误判"答过了"。

        反例(实测):问「哪里不舒服」,患者答「最近总是拉肚子」,旧逻辑因为句中有
        「是」就判成"已答·有",台账会错误地告诉模型"部位已经问过了"。
        """
        if not user_text:
            return "asked"
        t = self._normalize_for_compare(user_text)
        if not t:
            return "asked"
        kws = dict(self._QUESTION_SLOT_RULES).get(slot, ())
        has_kw = any(kw in t for kw in kws)
        # 补路(2026-10-20):正确答案常不含题干关键词 —— 问「多久了」答「三天了」,
        # 纯关键词判定会把它当成"答非所问(已问未答)",于是台账不提示、pending 不排除,
        # 模型把已经答过的时间又问一遍。给时长类答案一条确定性通道。
        if not has_kw and slot in ("onset", "stool") and self._DURATION_RE.search(t):
            has_kw = True
            logger.info("answer_status 时长补路命中 slot=%s text=%r", slot, t[:20])
        if not has_kw:
            # 2026-10-20 放宽:患者常用「没有吃过,最近吃得比较清淡」这类带补充说明的
            # 否认句作答,句中并不含题干关键词(「辛辣/油腻」二字),纯关键词判定会
            # 判成"已问未答" → 台账不提示、pending 不排除 → 模型把已否认的点再问一遍。
            # 判据取三者同时成立才认否认,仍在保守侧:
            #   ① 句首即否定词;② 句中无转折补充说明(但是/不过/可是/除了);
            #   ③ 归一化长度 <=24(长句多半是答别的)。
            neg_prefix = re.match(r"^(没有|没|无|未|不|不是|否认)", t)
            adversative = any(w in t for w in ("但是", "不过", "可是", "除了"))
            if neg_prefix and not adversative and len(t) <= 24:
                logger.info("answer_status 否定补路命中 slot=%s text=%r", slot, t[:20])
                return "denied"
            if len(t) <= 6 and re.match(r"^(是|对|有|嗯|有的|是的|没有|无|不|不是|没)", t):
                return "denied" if re.match(r"^(没有|无|不|不是|没)", t) else "affirmed"
            return "asked"
        if re.search(r"(没有|没|无|未|不|否认|没敢|不敢)", t):
            return "denied"
        if re.search(r"(有|吃过|吃了|经常|偶尔|会|是)", t):
            return "affirmed"
        return "answered"

    def _user_corrected_slot(self, slot: str) -> bool:
        """患者本轮是否在主动更正(更正后允许重新确认该槽位)。"""
        last_user = ""
        for m in reversed(self.conversation_history):
            if m.get("role") == "user":
                last_user = m.get("content") or ""
                break
        if not last_user:
            return False
        return any(w in last_user for w in self._CORRECTION_WORDS)

    def _asked_questions(self) -> list:
        """派生台账:本会话问过的问句 + 其后的回答状态(全量保留)。

        以 conversation_history 长度做缓存键:每追加一条消息键就变,
        自动失效,不额外维护失效逻辑。

        2026-10-22:不再截断最近 20 条 —— 长会话中早期问句被截掉后,
        `_is_repeat_question` 对逐字重问(hard 档)直接失明,窗口外重问
        正是当时的漏网来源。全量派生有缓存兜着,单次成本 O(历史长度)。
        """
        n = len(self.conversation_history)
        cached = getattr(self, "_ledger_cache", None)
        if cached and cached[0] == n:
            return cached[1]

        msgs = [
            m for m in self.conversation_history
            if (m.get("kind") or "chat") == "chat" and (m.get("content") or "").strip()
        ]
        out = []
        for i, m in enumerate(msgs):
            if m.get("role") != "assistant":
                continue
            for span in self._question_spans(m.get("content") or ""):
                # 映射不到槽位也要保留:像「有没有其他不舒服的症状？」这种泛问句
                # 一旦被丢掉,判重就没有比较对象(现场漏网的那句正是这种)。
                slot = self._question_slot(span) or ""
                answer = self._next_user_after(msgs, i)
                out.append({
                    "turn": m.get("turn_index", 0),
                    "slot": slot,
                    "q": span[:40],
                    "norm": self._normalize_for_compare(span),
                    "ans": self._answer_status(slot, answer),
                    "excerpt": answer[:24],
                })
        self._ledger_cache = (n, out)
        return out

    def _answered_slots(self) -> set:
        """已被患者回答过(含否认)的槽位集合。"""
        return {
            q["slot"] for q in self._asked_questions()
            if q["ans"] in ("denied", "affirmed", "answered")
        }

    def _question_ledger_hint(self, max_items: int = 3) -> str:
        """把台账压成一行注入上下文(≤160 字,约 80~120 token)。

        只报「否认/有/已问未答」三类:
        - 否认类最关键 —— 患者说过"没吃辣",模型必须当作阴性发现;
        - `answered`(答了但没沾关键词)含义模糊,不注入,避免误导模型跳过该点。

        2026-10-22:滑出 history_window() 的槽位对模型完全不可见(窗口只注入
        最近几轮),必须全部列入提示;窗口内的槽位在原始历史里本就可见,
        只补最近 max_items 条防换词重问。没有这一层,长会话早期问过的
        槽位模型只能靠再次询问获得 —— 正是重复提问的根源之一。
        """
        if not getattr(config, "CONSULT_QUESTION_LEDGER", True):
            return ""
        asked = self._asked_questions()
        latest = {}
        for q in (asked or []):
            cur = latest.get(q["slot"])
            # 同一槽位可能有多次提问:有实质回答的条目优先于「已问未答」。
            # 否则模型刚重复问了一次(尚未作答),就会把前面的「已答·否认」盖掉,
            # 台账反而告诉模型"这题还没问过"。
            if cur is None or q["ans"] != "asked":
                latest[q["slot"]] = q
        parts = []   # (slot, "标签:状态"),保持 latest 的插入序
        for slot, q in list(latest.items()):
            if not slot:            # 无槽位的泛问句只用于判重,不在提示里展示
                continue
            if q["ans"] not in ("denied", "affirmed", "asked"):
                continue
            label = self._SLOT_LABELS.get(slot, slot)
            parts.append(
                (slot, f"{label}:{self._ANSWER_STATUS_LABELS.get(q['ans'], q['ans'])}"))

        # 方案 3(2026-10-21):字段级汇总 —— 明确告知 LLM 哪些维度已收集充分,
        # 防止泛问句与具体问句的语义重叠。**独立于问句台账**:即便还没问过任何
        # 可展示的问题(parts 为空),只要字段已充分,也应提示"不得泛问重复收集"。
        field_summary = []
        pi = self.present_illness or ""
        cc = self.chief_complaint or ""
        symptom_hits = set(self._SYMPTOM_RE.findall(pi)) | set(self._SYMPTOM_RE.findall(cc))
        symptom_clusters = self._symptom_clusters(symptom_hits)
        # 现病史「充分」的判据与 _is_semantically_redundant 保持一致:
        # 已含部位/时长/伴随三维度(有症状词 + 有时长 + 有伴随连接词或多症状),
        # 而非单纯字数门槛 —— 患者常分多次短答,字段未必写满 30 字。
        pi_full = (
            bool(symptom_hits)
            and bool(self._DURATION_RE.search(pi))
            and (
                any(w in pi for w in ("伴", "还有", "以及", "同时", "另外", "加上"))
                or len(symptom_clusters) >= 2
            )
        )
        if pi_full:
            # 现病史已写满:部位/时长/伴随症状均已收集
            field_summary.append("现病史已收集充分(部位/时长/伴随症状)")
        if self.past_history and len(self.past_history) >= 10:
            field_summary.append("既往史已了解")
        if self.system_review and len(self.system_review) >= 10:
            field_summary.append("系统回顾已完成")

        # 台账与字段汇总都为空 → 不注入任何提示(避免污染上下文)
        if not parts and not field_summary:
            return ""
        denied = [s for s, q in latest.items() if q["ans"] == "denied"]
        if denied:
            logger.info("ledger_denied session=%s slots=%s", self.session_id, ",".join(denied))
        if parts:
            # 窗口外槽位对模型完全不可见,必须全部提示(超长会话截最近
            # _LEDGER_OUT_MAX 条);窗口内槽位本就可见,只补最近几条。
            visible_slots = set()
            for m in self.history_window():
                if m.get("role") != "assistant":
                    continue
                for span in self._question_spans(m.get("content") or ""):
                    vslot = self._question_slot(span)
                    if vslot:
                        visible_slots.add(vslot)
            out_win = [p for slot, p in parts if slot not in visible_slots]
            in_win = [p for slot, p in parts if slot in visible_slots]
            shown = out_win[-self._LEDGER_OUT_MAX:] + in_win[-max_items:]
            hint = ("【已问已答·严禁再问】" + "；".join(shown)
                    + "。同一问题不得换说法再问")
        else:
            # 没有可展示的问句台账,但字段已充分:只输出字段级汇总
            hint = "【信息已收集】"
        if field_summary:
            hint += "。" + "、".join(field_summary) + "不得泛问重复收集"
        else:
            hint += "。"
        return hint

    def _last_assistant_text(self) -> str:
        """上一条真正的对话回复(排除报告气泡)。"""
        for m in reversed(self.conversation_history):
            if m.get("role") != "assistant":
                continue
            if (m.get("kind") or "chat") != "chat":
                continue
            return m.get("content") or ""
        return ""

    def _is_repeat_of_last_sentence(self, sentence: str) -> bool:
        """该问句是否与「上一轮助手回复中的某个句子」高度相似。"""
        last = self._last_assistant_text()
        if not last:
            return False
        norm = self._normalize_for_compare(sentence)
        if len(norm) < 6:  # 太短的问句("疼吗？")不足以判定复读
            return False
        ref = self._normalize_for_compare(last)
        if norm in ref:
            return True
        for seg in re.split(r"(?<=[。！？!?])", last):
            other = self._normalize_for_compare(seg)
            if not other:
                continue
            if difflib.SequenceMatcher(None, norm, other).ratio() >= 0.85:
                return True
        return False

    _SYMPTOM_SYNONYM_GROUPS = (
        ("疼", "痛"),            # 肚子疼 == 腹痛
        ("恶心", "反酸", "嗳气"),  # 上消化道不适簇
        ("拉肚子", "腹泻", "肠鸣", "咕噜"),  # 肠道症状簇
        ("发烧", "发热"),
    )

    def _symptom_clusters(self, symptom_hits) -> set:
        """把命中的症状词按同义归并成「症状簇」,避免把「疼/痛」当两个不同症状。

        返回簇标识集合;用于判断现病史里是否已有 ≥2 个**不同性质**的症状
        (单一主诉 + 伴随症状),而非同一症状的两种写法。
        """
        clusters = set()
        unmatched = set(symptom_hits)
        for group in self._SYMPTOM_SYNONYM_GROUPS:
            if any(h in group for h in symptom_hits):
                clusters.add(group[0])   # 用簇首词作为簇标识
                unmatched -= set(group)
        # 未归入任何同义组的症状词,各自成一簇
        clusters |= unmatched
        return clusters

    def _is_semantically_redundant(self, question: str) -> bool:
        """
        字段级语义去重:如果本问句询问的维度(部位/时长/伴随/其他症状)
        在「当前字段值」里已经有实质内容,且本问句不是在追问细节,则判定为冗余。
        
        典型场景:present_illness 已写满「腹痛3天伴恶心呕吐无发热」,
        又问「最近有什么不舒服」→ 冗余,应删除。
        
        与 _is_repeat_question 的区别:
        - _is_repeat_question: 槽位级判重,比对历史问句
        - 本方法: 字段级语义判重,比对字段内容充分度
        
        2026-10-21 新增,修复 10-20 六步后仍出现的"泛问句与具体问句语义重叠"场景。
        """
        if not getattr(config, "CONSULT_SEMANTIC_DEDUPE", True):
            return False
        
        q = question.strip()
        if len(q) < 6:  # 太短的问句不足以判定
            return False
        
        # 抽取问句关注的维度
        asking_about = set()
        if any(w in q for w in ("哪里", "哪儿", "部位", "位置", "什么地方")):
            asking_about.add("location")
        if any(w in q for w in ("多久", "什么时候", "时长", "多长时间", "几天", "开始")):
            asking_about.add("onset")
        if any(w in q for w in ("伴随", "还有", "其他", "别的", "症状", "不舒服", "不适")):
            asking_about.add("associated_or_other")
        if any(w in q for w in ("大便", "排便", "拉肚子", "腹泻", "便秘")):
            asking_about.add("stool")
        
        if not asking_about:
            return False  # 映射不到任何维度,无法判定
        
        # 检查对应字段是否已有充分内容
        pi = self.present_illness or ""
        cc = self.chief_complaint or ""
        # 现病史/主诉里命中的症状词集合(去重)——用于判断"伴随症状是否已收集"。
        # 不用字数阈值(len(pi)>=30):真实患者常分多次短答("肚子疼"→"三天前"→"恶心"),
        # present_illness 可能只有 10 来字,但部位/时长/伴随三维度其实都已具备。
        symptom_hits = set(self._SYMPTOM_RE.findall(pi)) | set(self._SYMPTOM_RE.findall(cc))
        # 连接词/伴随标记:现病史里出现这些,说明患者已主动补充了主诉之外的信息
        has_accompany_marker = any(w in pi for w in ("伴", "还有", "以及", "同时", "另外", "加上"))
        # 去同义后的"不同症状簇"数量:疼/痛 是同一症状(腹痛),不能算两个不同症状
        symptom_clusters = self._symptom_clusters(symptom_hits)
        has_multiple_symptoms = len(symptom_clusters) >= 2

        field_coverage = {
            # location: 主诉或现病史里有症状词/部位词,即视为已定位部位
            "location": bool(symptom_hits) or bool(cc) or bool(pi),
            # onset: 现病史里有明确时长表达
            "onset": bool(self._DURATION_RE.search(pi)),
            # associated_or_other: 已有伴随连接词 或 已命中多个不同症状(去同义后)
            "associated_or_other": has_accompany_marker or has_multiple_symptoms,
            # stool: 现病史里提到大便相关
            "stool": any(w in pi for w in ("大便", "排便", "拉肚子", "腹泻", "便秘")),
        }
        
        # 如果问的维度**全都**已有内容 → 冗余
        covered = all(field_coverage.get(dim, False) for dim in asking_about)
        if covered:
            logger.info(
                "semantic_redundant session=%s dims=%s pi_len=%d",
                self.session_id, ",".join(asking_about), len(pi)
            )
        return covered

    def _is_repeat_question(self, seg: str) -> bool:
        """该问句是否是「本会话已经问过的问题」(含换词重问)。

        与 `_is_repeat_of_last_sentence` 的两个关键区别:
        1. 比的是**全部历史问句**(不只上一条)——隔一轮再问也能抓到;
        2. 命中条件按槽位分级:同槽位用 CONSULT_REPEAT_QUESTION_RATIO(默认 0.72),
           异槽位仍用 0.85;并补「短串被长串包含」判定。

        为什么需要它:实测「您有没有吃过辣或油腻的食物呢」vs 上一轮
        「比如，最近有没有吃辣或者油腻的食物？」= 0.733,过不了 0.85;
        而整段比对只有 0.451(被解释性长句稀释)。换词重问必须靠槽位兜住。
        """
        if not getattr(config, "CONSULT_REPEAT_SLOT_GUARD", True):
            return self._is_repeat_of_last_sentence(seg)

        spans = self._question_spans(seg) or [seg]
        asked = self._asked_questions()
        if not asked:
            return self._is_repeat_of_last_sentence(seg)

        verbatim = float(getattr(config, "CONSULT_REPEAT_VERBATIM_RATIO", 0.90))
        soft = float(getattr(config, "CONSULT_REPEAT_QUESTION_RATIO", 0.72))
        answered = self._answered_slots()

        for span in spans:
            norm = self._normalize_for_compare(span)
            if len(norm) < 8:  # 「疼吗？」这类短问句不足以判定复读
                continue
            slot = self._question_slot(span)
            for prev in asked:
                pnorm = prev.get("norm") or ""
                if not pnorm:
                    continue
                same_slot = bool(slot and slot == prev.get("slot"))
                # 患者刚更正过该槽位 → 允许重新确认
                if same_slot and self._user_corrected_slot(slot):
                    continue
                ratio = difflib.SequenceMatcher(None, norm, pnorm).ratio()
                shorter, longer = sorted((norm, pnorm), key=len)
                coverage = len(shorter) / max(1, len(longer))
                contained = (shorter in longer) and coverage >= 0.55

                # ① hard:逐字/近乎逐字 —— 无视回答状态一律删。
                #    理由:同一个问题一字不差再问一遍,无论患者答没答,都是模型故障。
                if ratio >= verbatim or (contained and coverage >= 0.85):
                    logger.info(
                        "repeat_question_hit session=%s slot=%s ratio=%.3f tier=hard turn=%s",
                        self.session_id, slot or prev.get("slot"), ratio, prev.get("turn"),
                    )
                    return True

                # ② soft:换词重问 —— 必须该槽位**确有回答**才删。
                #    只问未答(ans=asked)时保留:模型继续追问没答的项是合理的。
                slot_answered = (slot in answered) if slot else (prev.get("ans") != "asked")
                threshold = soft if same_slot else 0.85
                if (ratio >= threshold or contained) and slot_answered:
                    logger.info(
                        "repeat_question_hit session=%s slot=%s ratio=%.3f tier=soft turn=%s",
                        self.session_id, slot or prev.get("slot"), ratio, prev.get("turn"),
                    )
                    return True
        return False

    def _resolve_tail_question(self, tail: str, ensure_question: bool = True) -> str:
        """流末句若是「本会话已经问过的问题」,在显示前就替换掉。

        这是替代「事后整段改写」的关键一步:一旦文本已经流给前端,
        再改就只能整体覆盖气泡,视觉上等于内容突然跳变。
        """
        t = (tail or "").strip()
        if not t or not self._reply_asks_question(t):
            return tail
        if not self._is_repeat_question(t):
            return tail
        logger.info("流式末句重复,显示前替换 session=%s: %s", self.session_id, t[:40])
        if not ensure_question:
            return ""
        return self._next_unasked_question(avoid=[tail]) or tail

    def _next_unasked_question(self, avoid=()) -> str:
        """删掉重复问句后,补一个「本会话还没问过」的问题。

        按阶段优先级取槽位;取不到再用阶段通用追问。
        avoid:刚刚被删掉的句子(避免补出来的模板与它们等价)。
        模板自身也要过一遍 `_is_repeat_question` —— 否则 `_STAGE_FOLLOWUP[2]`
        (含"部位/持续多久")会把刚删掉的问题换个说法又问一遍。
        """
        asked = {q["slot"] for q in self._asked_questions()}
        avoid_norm = {self._normalize_for_compare(x) for x in (avoid or ()) if x}

        def _safe(tpl: str) -> bool:
            if not tpl:
                return False
            if self._normalize_for_compare(tpl) in avoid_norm:
                return False
            try:
                return not self._is_repeat_question(tpl)
            except Exception:  # noqa: BLE001
                return True

        # 优先补问「跨阶段欠账」槽位(此前被强制推进而没问到的),
        # 否则欠账会一直挂着,模型只能凭感觉回锅重问。
        for slot in list(self.deferred_slots or []):
            if slot in asked:
                continue
            tpl = self._SLOT_QUESTION_TEMPLATE.get(slot)
            if _safe(tpl):
                return tpl

        for slot in self._STAGE_SLOT_PRIORITY.get(self.stage, ()):
            if slot not in asked:
                tpl = self._SLOT_QUESTION_TEMPLATE.get(slot)
                if _safe(tpl):
                    return tpl
        tpl = self._STAGE_FOLLOWUP.get(self.stage, "")
        return tpl if _safe(tpl) else ""

    def _finalize_stream_questions(self, gate, ensure_question: bool = True) -> str:
        """整轮收尾:删掉重复问句后,保证本轮仍然有一个问句。

        只在"确实删过问句"且"删完没有任何问句"时才补 —— 避免给纯陈述轮硬塞问题。
        QA 分支(ensure_question=False)不补问,但整条被删空时必须回退原文(空气泡更糟)。
        """
        if gate is None or not gate.dropped:
            return ""
        if gate.has_question:
            return ""
        if ensure_question:
            nxt = self._next_unasked_question(avoid=gate.dropped)
            if nxt:
                return nxt
            # 补不出安全的新问题 → 回退第一个被删的原句(宁可重复,不丢问题)
            return gate.dropped[0]
        if gate.kept_chars == 0:
            return "".join(gate.dropped)
        return ""

    def _guard_repeat(self, display_text: str) -> str:
        """本轮回复若与上一条助手消息高度相似,改写成确定性提问。

        判定:归一化后 difflib 相似度 >= REPEAT_GUARD_THRESHOLD(默认 0.85)。
        改写策略:
          1. 若去掉重复句后仍有实质内容 → 只保留剩余部分;
          2. 否则用 _pending_items() 的第一项套模板,问一个"必然不同"的问题。
        这样即便模型复读,患者也不会再看到一模一样的问题。
        """
        if not getattr(config, "ENABLE_REPEAT_GUARD", True):
            return display_text
        text = (display_text or "").strip()
        if not text:
            return display_text

        last = self._last_assistant_text()
        if not last:
            return display_text

        a = self._normalize_for_compare(text)
        b = self._normalize_for_compare(last)
        if not a or not b:
            return display_text
        try:
            ratio = difflib.SequenceMatcher(None, a, b).ratio()
        except Exception:  # noqa: BLE001
            return display_text

        threshold = float(getattr(config, "REPEAT_GUARD_THRESHOLD", 0.85) or 0.85)
        if ratio < threshold:
            logger.debug(
                "guard_repeat:pass session=%s ratio=%.2f < %.2f",
                self.session_id, ratio, threshold
            )
            return display_text

        logger.warning(
            "guard_repeat:hit session=%s ratio=%.2f (原文前50字=%s)",
            self.session_id, ratio, text[:50]
        )

        # 1) 若模型在复读句之外还补充了新内容,只保留新增部分
        remainder = self._drop_similar_sentences(text, last)
        if remainder and self._normalize_for_compare(remainder):
            logger.info(
                "guard_repeat:策略1-保留新增 session=%s (新增前30字=%s)",
                self.session_id, remainder[:30]
            )
            return remainder

        # 2) 否则用待收集项生成一个不同的提问
        items = self._pending_items() or []
        for item in items:
            tpl = self._PENDING_QUESTION_TEMPLATE.get(item)
            if tpl:
                logger.info(
                    "guard_repeat:策略2-待收集项 session=%s item=%s",
                    self.session_id, item
                )
                return tpl
            # 跨阶段欠账项("补问:起病时间"等)映射回槽位模板
            if item.startswith("补问:"):
                slot = self._LABEL_TO_SLOT.get(item[len("补问:"):])
                tpl = self._SLOT_QUESTION_TEMPLATE.get(slot or "")
                if tpl:
                    logger.info(
                        "guard_repeat:策略2-欠账补问 session=%s slot=%s",
                        self.session_id, slot
                    )
                    return tpl

        # 3) 字段都不空缺(只是不够细)时,按阶段给一个更细的追问
        followup = self._STAGE_FOLLOWUP.get(self.stage)
        if followup:
            logger.info(
                "guard_repeat:策略3-阶段追问 session=%s stage=%s",
                self.session_id, self.stage
            )
            return followup
        logger.info("guard_repeat:策略4-兜底 session=%s", self.session_id)
        return "我们换个方向继续：您还有其他不舒服的地方吗？"

    @staticmethod
    def _drop_similar_sentences(text: str, reference: str) -> str:
        """逐句剔除与参考文本高度相似的句子,返回剩余内容。"""
        ref = ConsultationSession._normalize_for_compare(reference)
        if not ref:
            return text
        parts = re.split(r"(?<=[。！？!?])", text)
        kept = []
        for seg in parts:
            norm = ConsultationSession._normalize_for_compare(seg)
            if not norm:
                continue
            # 单句与"整段参考文本"算相似度必然偏低,所以先用子串判定:
            # 复读句的归一化结果几乎一定被原段落包含。
            if norm in ref:
                continue
            if difflib.SequenceMatcher(None, norm, ref).ratio() >= 0.85:
                continue
            kept.append(seg)
        return "".join(kept).strip()

    def get_patient_data(self) -> dict:
        """获取完整的患者数据字典"""
        return {
            "patient_name": self.patient_name,
            "patient_gender": self.patient_gender,
            "patient_age": self.patient_age,
            "chief_complaint": self.chief_complaint,
            "present_illness": self.present_illness,
            "past_history": self.past_history,
            "personal_history": self.personal_history,
            "family_history": self.family_history,
            "system_review": self.system_review,
            "diagnosis": self.diagnosis,
        }

    def get_history_for_display(self) -> list:
        """获取对话历史用于前端展示"""
        return self.conversation_history.copy()
