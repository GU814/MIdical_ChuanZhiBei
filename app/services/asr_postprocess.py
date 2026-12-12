"""
语音识别后处理 —— 面向方言口音的同音/近音纠错。

为什么需要它:
    方言口音(东北官话、川普、陕西方言等)造成的识别错误,绝大多数不是"听不出来",
    而是"听成了同音/近音的字"——血压 -> 血鸭、头疼 -> 头筒、恶心 -> 恶心/饿心。
    这类错误用"换更大的模型"代价极高(显存/耗时),而用**拼音等价类 + 医疗领域词表**
    做确定性纠正,几乎零成本、可解释、可回滚。

三级机制(逐级增强,每级都可单独开关):
    L1 热词偏置  : ASR_HOTWORDS 拼进 initial_prompt,让解码器倾向输出领域词(在 asr_service)
    L2 拼音纠错  : 本模块 —— 拼音等价类命中词表即替换(确定性,毫秒级)
    L3 LLM 纠错  : ASR_CORRECT_MODEL 非空时,让轻量模型结合医学上下文只改错别字(不改写)

约束:
    - 只做"同音/近音且命中领域词表"的替换,不做同义改写,不增删内容;
    - 每次替换都可追溯(correct_with_changes 返回明细),便于评估误纠率;
    - pypinyin 缺失时自动退化为"词表精确匹配"模式,不影响主流程可用性。
"""

from __future__ import annotations

import logging
import os
import re

import config

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 内置医疗领域词表(纠错目标词)。短词优先做"音近"容忍,长词更安全。
# ---------------------------------------------------------------------------
BUILTIN_TERMS = [
    # 症状 / 主诉
    "头疼", "头痛", "头晕", "眩晕", "恶心", "呕吐", "腹泻", "腹痛", "腹胀", "便秘",
    "胸闷", "胸痛", "心慌", "心悸", "气短", "咳嗽", "咳痰", "发热", "发烧", "乏力",
    "失眠", "盗汗", "水肿", "麻木", "皮疹", "瘙痒", "关节痛", "腰疼", "背痛", "喉咙痛",
    "流鼻涕", "打喷嚏", "耳鸣", "视力模糊", "食欲不振", "体重下降", "便血", "尿频",
    "尿急", "尿痛", "月经不调", "痛经",
    # 慢病 / 诊断
    "高血压", "低血压", "糖尿病", "高血脂", "冠心病", "脑梗", "脑卒中", "心梗",
    "胃炎", "胃溃疡", "胆囊炎", "脂肪肝", "肝硬化", "肾炎", "肾结石", "痛风",
    "甲状腺", "甲亢", "甲减", "贫血", "哮喘", "支气管炎", "肺炎", "肺结核",
    "过敏性鼻炎", "鼻炎", "咽炎", "颈椎病", "腰椎间盘突出", "骨质疏松", "关节炎",
    "癫痫", "抑郁症", "焦虑症",
    # 检查 / 检验
    "血常规", "尿常规", "便常规", "肝功能", "肾功能", "血脂", "血糖", "血压",
    "心电图", "动态心电图", "心脏彩超", "颈动脉彩超", "腹部彩超", "B超", "彩超",
    "胸片", "CT", "核磁共振", "磁共振", "胃镜", "肠镜", "喉镜", "支气管镜",
    "钡餐", "穿刺", "活检", "冠脉造影", "心肌酶", "肌酐", "尿酸", "转氨酶",
    "白细胞", "红细胞", "血小板", "血红蛋白", "中性粒细胞", "淋巴细胞", "血糖值",
    "糖化血红蛋白", "甲胎蛋白", "癌胚抗原", "肿瘤标志物", "C反应蛋白", "降钙素原",
    # 用药
    "降压药", "降糖药", "降脂药", "退烧药", "止痛药", "消炎药", "抗生素", "激素",
    "阿莫西林", "头孢", "阿司匹林", "布洛芬", "对乙酰氨基酚", "氯吡格雷",
    "二甲双胍", "格列美脲", "胰岛素", "氨氯地平", "硝苯地平", "缬沙坦", "氯沙坦",
    "美托洛尔", "辛伐他汀", "阿托伐他汀", "奥美拉唑", "蒙脱石散", "藿香正气水",
    "连花清瘟", "云南白药", "硝酸甘油", "速效救心丸", "葡萄糖", "生理盐水",
    # 科室 / 就诊
    "门诊", "急诊", "挂号", "复诊", "住院", "手术", "输液", "打点滴", "打针",
    "内科", "外科", "骨科", "儿科", "妇科", "皮肤科", "口腔科", "眼科",
    "耳鼻喉科", "神经内科", "心内科", "消化科", "呼吸科", "内分泌科",
    # 时间 / 剂量(高频口述)
    "三天", "五天", "半个月", "一个月", "一年多", "两个小时",
]

_PINYIN_STYLE = "normal"
_terms: list[str] | None = None
_index: dict[str, str] | None = None
_max_term_len = 1

# 只对中日韩文字做拼音等价替换,避免动到数字/英文/标点
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _has_pypinyin() -> bool:
    try:
        import pypinyin  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        return False


def load_terms() -> list[str]:
    """加载纠错词表:优先 ASR_TERMS_FILE,否则用内置词表"""
    global _terms
    if _terms is not None:
        return _terms

    terms = list(BUILTIN_TERMS)
    path = getattr(config, "ASR_TERMS_FILE", "") or ""
    if path and os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    w = line.strip()
                    if not w or w.startswith("#"):
                        continue
                    terms.append(w)
            logger.info("已从 %s 追加纠错词表", path)
        except Exception as e:  # noqa: BLE001
            logger.warning("读取纠错词表失败(%s): %s", path, e)

    # 去重并保序
    seen = set()
    out = []
    for t in terms:
        t = t.strip()
        if len(t) >= 2 and t not in seen:
            seen.add(t)
            out.append(t)
    _terms = out
    return _terms


def _py(text: str) -> str:
    """转无声调拼音串;无 pypinyin 时返回空串(调用方自动退化为精确匹配)"""
    from pypinyin import Style, lazy_pinyin

    return "".join(lazy_pinyin(text, style=Style.NORMAL, errors="ignore"))


def _build_index() -> dict[str, str]:
    """构造 无声调拼音 -> 词表词 的索引(同音词只保留词表里更长的那个)"""
    global _index, _max_term_len
    if _index is not None:
        return _index

    idx: dict[str, str] = {}
    if not _has_pypinyin():
        logger.warning("pypinyin 未安装,方言同音纠错退化为「词表精确匹配」模式")
        _index = idx
        return idx

    for term in load_terms():
        try:
            key = _py(term)
        except Exception:  # noqa: BLE001
            continue
        if not key:
            continue
        prev = idx.get(key)
        if prev is None or len(term) > len(prev):
            idx[key] = term
    _max_term_len = max((len(t) for t in load_terms()), default=1)
    _index = idx
    logger.info("方言同音纠错索引构建完成: %d 个拼音等价类", len(idx))
    return idx


def correct_with_changes(text: str) -> tuple[str, list[dict]]:
    """
    对识别文本做确定性同音纠错。

    Returns:
        (纠错后的文本, 变更明细 [{from, to, at}])
    """
    if not text or not getattr(config, "ASR_CORRECTION_ENABLED", False):
        return text, []

    terms = set(load_terms())
    index = _build_index()
    if not index:
        # 无拼音能力时的最小兜底:不做任何改动(宁可不纠,不可错纠)
        return text, []

    changes: list[dict] = []
    n = len(text)
    i = 0
    out: list[str] = []
    # 长词优先,避免 "高血压" 被拆成 "血压" 处理
    max_len = min(_max_term_len, 8)

    while i < n:
        hit: tuple[int, str] | None = None
        upper = min(max_len, n - i)
        for ln in range(upper, 1, -1):
            sub = text[i : i + ln]
            if not _CJK_RE.fullmatch(sub[0]) or not all(_CJK_RE.match(c) for c in sub):
                continue
            if sub in terms:
                # 本身就是词表里的正确写法,按最长匹配直接采纳,不再替换
                hit = (ln, sub)
                break
            target = index.get(_py(sub))
            if target and target != sub:
                hit = (ln, target)
                break
        if hit:
            ln, target = hit
            sub = text[i : i + ln]
            if sub != target:
                changes.append({"from": sub, "to": target, "at": i})
            out.append(target)
            i += ln
        else:
            out.append(text[i])
            i += 1

    fixed = "".join(out)
    if changes:
        logger.info("方言同音纠错命中 %d 处: %s", len(changes), changes)
    return fixed, changes


def correct(text: str) -> str:
    """只返回纠错后的文本"""
    fixed, _ = correct_with_changes(text)
    return fixed


# ---------------------------------------------------------------------------
# 静音/噪声诱发的自回归重复幻觉过滤(确定性、零 LLM 开销)
# ---------------------------------------------------------------------------
# 为什么需要它:
#   Whisper 在纯静音短窗口上没有声学约束,解码器会进入自回归循环,吐出
#   「肩膀肩膀肩膀…」「3,2,1,2,1…」「体肤肤肤肤…」这类重复串。
#   这不是同音错字 —— 拼音纠错与 LLM 纠错永远修不回来,反而会把几百字垃圾
#   喂给 LLM 再浪费一次调用。必须在进入 UI 与问诊上下文**之前**直接判定无效。
#
# 被三处共用,规则必须完全一致:
#   · asr_service._transcribe_local()      -> 解码后立刻清洗(含增量 /api/asr/chunk)
#   · asr_postprocess.postprocess()        -> 定稿链路(含讯飞/OpenAI 后端)
#   · app/routers/consultation.py /api/chat -> 兜底闸门:非法输入不进问诊状态机
# 前端 miniapp/src/services/asrStream.ts 的 isGarbageAsrText() 是同一套判据的 JS 版。
# ---------------------------------------------------------------------------

# 连续重复单元(1~3 个实义字符)重复 >= 4 次 = 循环幻觉
_REPEAT_UNIT_RE = re.compile(r"(.{1,3}?)\1{3,}")
# 实义字符(汉字/数字/字母),用于字符多样性判定
_MEANINGFUL_RE = re.compile(r"[\u4e00-\u9fff0-9a-zA-Z]")
# 含汉字或字母 = 有语义内容
_HAS_WORD_RE = re.compile(r"[\u4e00-\u9fff A-Za-z]")

# 保守优先:宁可放过一段可疑文本,也不误杀用户真实口述
HALLUCINATION_MIN_LEN = 6            # 太短不做重复/多样性判定(「好好好好」是真实口语)
HALLUCINATION_UNIQUE_RATIO = 0.18   # 实义字符种类 / 实义字符总数 低于此值
# 多样性判定只对短分片有效:中文常用字有限,几百字以上的正常长文本
# 种类占比天然偏低,继续用这个判据会误杀用户粘贴的完整病历/描述。
# 长文本里的循环幻觉由 ① repeat_unit 承担。
HALLUCINATION_VARIETY_MAX_LEN = 200
# 与 ChatRequest.message 的 max_length 对齐:超长由 schema 拦截,
# 这里不额外收紧,避免误拦用户粘贴的长病历/长描述。
HALLUCINATION_MAX_INPUT_LEN = 2000


def hallucination_reason(text: str) -> str:
    """
    判定一段识别文本是否为「静音/噪声重复幻觉」。

    Returns:
        ""    -> 文本有效
        非空  -> 判定为幻觉的原因(用于日志),调用方应丢弃该文本
    """
    if not text:
        return "empty"
    s = text.strip()
    if not s:
        return "empty"
    if len(s) > HALLUCINATION_MAX_INPUT_LEN:
        return f"too_long({len(s)})"

    # ① 连续/交替重复单元。先去标点空白,覆盖「3,2,1,2,1,2,1…」这类带分隔符的循环串。
    #    设长度下限:「好好好好」「哈哈哈哈」是真实口语,不该被当成幻觉。
    compact = re.sub(r"[\s,，、。.！!？?;；:：\-—…]+", "", s)
    if len(compact) >= HALLUCINATION_MIN_LEN and _REPEAT_UNIT_RE.search(compact):
        return "repeat_unit"

    meaningful = _MEANINGFUL_RE.findall(s)
    if not meaningful:
        return "no_meaningful_char"
    # ② 纯数字/标点长串,例如「3,2,1,2,1,2,1…」
    if len(compact) >= HALLUCINATION_MIN_LEN and not _HAS_WORD_RE.search(s):
        return "numeric_only"
    # ③ 字符种类极少:整屏只有一个「肤」字(只判短分片,见常量注释)
    if HALLUCINATION_MIN_LEN <= len(meaningful) <= HALLUCINATION_VARIETY_MAX_LEN:
        unique = len(set(meaningful))
        if unique / len(meaningful) < HALLUCINATION_UNIQUE_RATIO:
            return f"low_variety({unique}/{len(meaningful)})"
    return ""


def is_hallucination(text: str) -> bool:
    """是否是静音/噪声重复幻觉(布尔版)"""
    return bool(hallucination_reason(text))


def clean_hallucination(text: str) -> str:
    """
    整段幻觉 -> 返回 "";有效文本 -> 原样返回。

    刻意**不做局部删改**:口述里偶尔的重复(「我我我想问」)是真实语言现象,
    局部改写反而会篡改用户原话;宁可整段判空让前端提示「没听清」。
    """
    reason = hallucination_reason(text)
    if not reason:
        return text
    logger.info("ASR 幻觉文本已丢弃: reason=%s len=%d preview=%r", reason, len(text), text[:30])
    return ""


def is_valid_user_input(text: str) -> bool:
    """/api/chat 的输入闸门:空 / 幻觉 / 超长一律不接受,不推进问诊阶段。"""
    if not text or not text.strip():
        return False
    return hallucination_reason(text) == ""


# ---------------------------------------------------------------------------
# L3: LLM 语义纠错(可选,要求 ASR_CORRECT_MODEL 非空)
# ---------------------------------------------------------------------------
_CORRECT_SYSTEM = """你是医疗问诊语音转写的校对助手。输入是语音识别结果,可能带有方言口音导致的同音错别字。

要求:
1. 只修正明显的同音/近音错别字(如「血鸭」→「血压」、「头筒」→「头疼」),使其符合医学语境;
2. 严禁改写、扩写、缩写、润色;严禁增删任何信息;严禁改变用户原意;
3. 保留原有的口语化表达和语序,数字保持原样;
4. 直接输出校对后的整句,不要解释、不要加引号、不要输出任何多余内容。"""


def correct_with_llm(text: str) -> str:
    """
    用轻量 LLM 结合医学上下文纠错。失败/超时/返回异常时**原样返回**,不打断问诊。
    """
    model = (getattr(config, "ASR_CORRECT_MODEL", "") or "").strip()
    if not model or not text or len(text) < 2:
        return text
    try:
        import llm_client

        result = llm_client.chat(
            system_prompt=_CORRECT_SYSTEM,
            user_prompt=text,
            temperature=0,
            model=model,
            max_tokens=min(1024, max(128, len(text) * 4)),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("LLM 纠错失败,跳过: %s", e)
        return text

    result = (result or "").strip()
    # llm_client 失败时会返回中文兜底文案;用它做"是否真的拿到结果"的判据
    if not result or result.startswith("抱歉") or "无法连接" in result or "暂时不可用" in result:
        logger.warning("LLM 纠错未取得有效结果,跳过")
        return text
    # 长度异常(模型改写了内容)则不信
    if len(result) > max(20, len(text) * 2) or len(result) < max(1, len(text) // 3):
        logger.warning("LLM 纠错结果长度异常(len=%d vs %d),丢弃", len(result), len(text))
        return text
    if result != text:
        logger.info("LLM 纠错: %r -> %r", text, result)
    return result


def postprocess(text: str, *, use_llm: bool | None = None) -> str:
    """
    完整后处理链:L0 幻觉过滤 -> L2 拼音纠错 -> (可选)L3 LLM 纠错。

    L0 必须排在最前:重复串不是同音错字,后续两级既修不回来,又会把几百字
    垃圾喂给 LLM。定稿链路(含讯飞/OpenAI 后端)在这里统一兜住。

    Args:
        use_llm: 是否启用 L3。None 表示按方言档位自动决定
                 (ASR_DIALECT_MODE=strong 且 ASR_CORRECT_MODEL 非空时才启用)。
    """
    if not text:
        return text
    if getattr(config, "ASR_HALLUCINATION_FILTER", True):
        text = clean_hallucination(text)
        if not text:
            return ""
    fixed = correct(text)
    if use_llm is None:
        use_llm = (
            getattr(config, "ASR_DIALECT_MODE", "light") == "strong"
            and bool((getattr(config, "ASR_CORRECT_MODEL", "") or "").strip())
        )
    if use_llm:
        fixed = correct_with_llm(fixed)
    return fixed
