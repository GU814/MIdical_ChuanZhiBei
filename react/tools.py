"""ReAct 工具集(Planner 可调用的动作白名单)

全部工具均为同步实现,由 loop 层通过 asyncio.to_thread 投放执行 + wait_for 超时控制。

工具清单(全部启用):
- kb_search        : 知识库语义检索,返回带溯源标识的医学片段
- finish           : 信息足够,进入终答
- ask_user         : 信息不足,需要向用户追问(终止动作)

kb_search 的引用池 = 双路召回(精编 + 科普) + 药品说明书定向补召回。
后者仅在用户词面点名药品时启用(ENABLE_DRUG_RECALL),结果置顶且数量封顶,
关掉即完整回退到原有两路;详见 _drug_recall_items / _attach_drug_refs。

上下文记忆范围:严格限定在当前会话内(由 session_messages + history_window 提供),
不提供任何跨会话/跨对话的记忆检索工具。

约定:工具只能返回系统真实产生的内容,禁止模型自行编造 Observation。
"""

import json
import logging
import re
from dataclasses import dataclass, field, replace
from typing import List, Optional

import config
import dual_recall
import knowledge_base
import query_rewrite
from react.types import REF_KNOWLEDGE, Ref

logger = logging.getLogger("react")

TOOL_KB_SEARCH = "kb_search"
TOOL_FINISH = "finish"
TOOL_ASK_USER = "ask_user"

# Planner 可用工具白名单:不在名单内的 action 视为非法,直接降级
TOOL_WHITELIST = {
    TOOL_KB_SEARCH: "kb_search: 检索医学知识库(query:检索词, top_k:返回条数)",
    TOOL_FINISH: "finish: 信息已足够,直接作答(不再调用其他工具)",
    TOOL_ASK_USER: "ask_user: 信息不足,需要向患者追问(结束本轮)",
}


@dataclass
class ToolResult:
    """工具执行结果。text 供模型继续推理,sources 供前端溯源展示。"""

    ok: bool = True
    text: str = ""
    refs: List[Ref] = field(default_factory=list)
    error: Optional[str] = None
    finished: bool = False   # finish/ask_user 为终止动作
    asks_user: bool = False
    # skill.* 调用的固定信封(original SkillResult.to_dict()),由 loop 原样下发前端
    skill_result: Optional[dict] = field(default=None)


@dataclass
class ToolContext:
    """工具执行上下文(由 loop 注入,避免工具直接依赖 session 内部状态)"""

    user_id: int = 0
    chief_complaint: str = ""
    session_id: str = ""


def _ref_from_kb(item: dict, n: int) -> Ref:
    """知识库检索结果 -> Ref(保留稳定片段标识,供历史回放定位)"""
    text = item.get("text") or ""
    return Ref(
        n=n,
        doc_id=item.get("id") or "",
        source=item.get("source") or "未知来源",
        chunk_index=item.get("chunk_index"),
        score=float(item.get("relevance_score") or 0.0),
        quote=text[:200],
        kind=REF_KNOWLEDGE,
        strong_hit=bool(item.get("strong_hit")),
        term_hit=bool(item.get("term_hit")),
    )


def _wide_consultation_search(query: str, n_results: int) -> list:
    """
    绕过 Chroma 侧 relevance_threshold 的宽召回,结构对齐 search_for_consultation 的
    return_raw 列表,供上层统一重排。

    为什么不用 search_for_consultation:它在内部先按 RELEVANCE_THRESHOLD(0.6) 砍一刀、
    再截断到 top_k。实测问「发烧能不能吃对乙酰氨基酚」时,真正含该药名的片段语义分只有
    0.49,会在砍掉的那批里 —— 后续重排再怎么加分也救不回一个没进候选的片段。
    这里直接查 collection,只开窗口、不做阈值过滤,门槛由本模块自己的证据闸控制。
    """
    col = knowledge_base.get_collection()
    if col is None:
        return []
    count = col.count()
    if not count:
        return []
    try:
        res = col.query(
            query_texts=[query],
            n_results=min(n_results, count),
            include=["documents", "metadatas", "distances"],
        )
    except Exception as e:  # noqa: BLE001 —— 宽召回失败不应影响主流程
        logger.warning(f"[react] 宽召回异常: {e}")
        return []

    docs = (res or {}).get("documents") or [[]]
    if not docs or not docs[0]:
        return []
    out = []
    for text, meta, dist in zip(docs[0], res["metadatas"][0], res["distances"][0]):
        meta = meta or {}
        out.append({
            "text": text,
            "source": meta.get("source", "unknown"),
            "distance": dist,
            "relevance_score": round(1 - dist, 4),
            "id": knowledge_base._derive_doc_id(meta),
            "chunk_index": meta.get("chunk_index"),
            "metadata": meta,
        })
    return out


def _kb_search_resilient(query: str, top_k: int, ctx: ToolContext, wide_n: int = 0) -> list:
    """
    kb_search 的降级重试包装。

    ChromaDB 持久化客户端在多进程(后端服务 + 脚本/测试)共用同一 data/chroma_db 时,
    偶发抛 "Could not connect to tenant default_tenant"。这类异常属于 Verbindungs状态
    问题而非知识库没数据,直接放弃会让整轮失去引用、句子级溯源全空 —— 与可解释性目标相悖。
    这里做一次「重建客户端后重试」,仍失败才返回空。

    wide_n>0 时改走 _wide_consultation_search(不受阈值影响的宽召回),用于需要
    把含关键实体(药名等)的低分片段也捞进候选的场景。
    """
    def _once() -> list:
        if wide_n:
            return _wide_consultation_search(query, wide_n)
        return knowledge_base.search_for_consultation(
            symptoms=query, chief_complaint=ctx.chief_complaint,
            top_k=top_k, return_raw=True,
        ) or []

    try:
        return _once()
    except Exception as e:
        logger.warning(f"[react] kb_search 首次检索异常,尝试重建检索客户端: {e}")
        try:
            knowledge_base.init_knowledge_base()
            return _once()
        except Exception as e2:
            logger.warning(f"[react] kb_search 重建后仍失败,本轮放弃引用: {e2}")
            return []


_CJK_SEG = re.compile(r"[\u4e00-\u9fff]+")


def _query_phrases(query: str, min_len: int) -> set:
    """
    从查询里抽出「较长的中文短语」(药名、症状名、检查项目名)。

    实测缺陷:纯向量检索在中文药名上会漏召 —— 问「发烧能不能吃对乙酰氨基酚」,
    《常用药物与用药安全》里明明写着该药名,语义排序却把它排到 top-10 之外,
    结果引用池里只剩普通感冒与痛风片段,模型只能凭常识作答。
    这里把查询中较长的中文连续片段抽出来,供检索后做精确短语加成。
    """
    phrases = set()
    for seg in _CJK_SEG.findall(query or ""):
        for i in range(len(seg) - min_len + 1):
            p = seg[i:i + min_len]
            # 滤掉「提问结构」产生的碎片:不含这些虚词的 5 字片段,
            # 大概率是药名/症状名/检查项,才配得上「精确命中」的待遇。
            if any(bad in p for bad in _PHRASE_STOPWORDS):
                continue
            phrases.add(p)
    return phrases


# 提问里高频出现、但不能作为实体依据的虚词/疑问成分
_PHRASE_STOPWORDS = (
    "可以", "什么", "怎么", "怎样", "多少", "为什么", "是否", "能否", "会不会",
    "吗", "呢", "吧", "啊", "了", "的", "是", "有", "在", "和", "与", "或", "等",
    "请问", "麻烦", "谢谢", "一下", "比较", "比较", "还是", "以及",
)


def _phrase_bonus(text: str, pid4: set, pid5: set) -> tuple:
    """
    片段文本里命中查询短语时返回 (排序加分, 是否强命中)。

    强命中 = 命中 pid5,即片段里真的写着用户问的那个实体(药名、症状名)。
    这类片段的语义分常常偏低(实测含「对乙酰氨基酚」的那条只有 0.48),
    若死守语义门槛,就会「精确的那条被拦下、沾边的那条反而入选」。
    故强命中在排序加分的同时豁免语义门槛(见 _filter_by_score 的 exact 参数)。

    pid4(4 字)命中只给小加成,不豁免 —— 实测查询里的虚词碎片(如「可以吃对」)
    也会命中不相干片段,若一并豁免,等于把门槛拱手让出。
    """
    body = text or ""
    if len(pid5) and any(p in body for p in pid5):
        return 0.20, True
    if len(pid4) and any(p in body for p in pid4):
        return 0.12, False
    return 0.0, False


def _term_phrases(rw) -> set:
    """
    从查询改写结果里取出「标准术语」(症状名/病名),作为术语级豁免的凭据。

    为什么要单独做:短口语症状(肚子痛/发烧/头痛)只有 2~3 字,_query_phrases 抽不出
    4/5 字短语,拿不到 strong_hit 豁免;但改写词典明明把它们规范成了「腹痛/发热/头痛」
    这些标准词,且这些词就写在知识片段的正文里(实测 ## 腹痛 片段 0.499 < 0.55 被砍)。
    标准术语来自改写而非用户原话,故只用于豁免门槛、不参与置顶,与 strong_hit 分工。
    """
    if not rw or not getattr(rw, "has_terms", False):
        return set()
    terms = set(getattr(rw, "symptoms", None) or ()) | set(
        getattr(rw, "diseases", None) or ())
    # 过短的术语(单字)区分度太低,不放行;长度 >=2 才作凭据
    return {t for t in terms if isinstance(t, str) and len(t) >= 2}


def _mark_term_hit(items: list, term_phrases: set) -> set:
    """
    给候选片段打 term_hit 标记(文本含任一标准术语),返回命中片段的 id 集合。

    就地写回 item["term_hit"],供下游 _ref_from_kb 透传到 Ref;返回的 id 集合供
    _filter_by_score / _filter_by_route 把它们并入 exact 豁免名单。
    """
    hit_ids = set()
    if not term_phrases:
        return hit_ids
    floor = float(getattr(config, "TERM_HIT_MIN_SCORE", 0.35))
    for r in items:
        body = r.get("text") or ""
        try:
            score = float(r.get("relevance_score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        # 术语命中 + 过地板分才豁免;与 dual_recall._gate_in_route 同一把尺子
        hit = score >= floor and any(t in body for t in term_phrases)
        r["term_hit"] = bool(hit)
        if hit:
            hit_ids.add(r.get("id"))
    return hit_ids


def _filter_by_score(results: list, exact: set = None) -> tuple:
    """
    按相关度门槛过滤片段,返回 (达标列表, 被过滤条数)。

    防幻觉的一道闸:Chroma 侧 threshold=0.6 只挡掉了明显无关的结果,
    剩下的往往是「沾边」片段(实测最高分约 0.70),让模型拿这些当证据等于开门揖盗。

    exact: 命中查询关键词的片段 id 集合。这些片段是「精确命中」而非「语义接近」,
    实测它们的语义分反而偏低(含「对乙酰氨基酚」那条只有 0.48),
    若与沾边片段用同一把尺子量,就会出现「精确的那条被拦、沾边的那条入选」。
    故对精确命中豁免语义门槛。
    """
    if not results:
        return [], 0
    floor = getattr(config, "REACT_MIN_SCORE", 0.0)
    # 一律转成 set 再判定:生成器被第一次 in 消费完就空了,会导致后续判断全部失真。
    exact = set(exact) if exact else set()
    kept = []
    for r in results:
        if r.get("id") in exact:
            kept.append(r)
            continue
        try:
            score = float(r.get("relevance_score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        if score >= floor:
            kept.append(r)
    return kept, len(results) - len(kept)


def _render_refs(refs: List[Ref], weak: int = 0) -> str:
    """统一的 Observation 文本渲染：编号、来源、相关度、摘录，附低相关过滤提示。"""
    lines = []
    for r in refs:
        loc = f"#{r.chunk_index}" if r.chunk_index is not None else ""
        lines.append(
            f"[{r.n}] (来源: {r.source}{loc}, 相关度: {r.score})\n{r.quote}"
        )
    if weak:
        lines.append(f"（另有 {weak} 条低相关片段已按证据门槛过滤，未纳入依据。）")
    return "\n\n".join(lines)


# 药品问题的「焦点章节词」。整句口语与说明书文体差异太大，直接拿整句做向量查询
# 实测只有 0.10~0.38(「芬必得吃多了头晕」仅 0.103)，全部卡在证据门槛之下；
# 而 where 已限定药物身份，剩下的问题只是「该看哪一节」，用问题意图映射章节名
# 构造短查询，实测 0.47~0.70，且能把「资料来源」这类擦边块压在下面。
# 这是改查询构造，不是降阈值 —— 11-29 已证明继续降门槛只会放进沾边片段。
_DRUG_INTENT_RULES = (
    (("一起吃", "同时吃", "合用", "能不能和", "相互作用", "同服"),
     ("药物相互作用", "注意事项", "禁忌")),
    (("怎么吃", "一天几次", "吃几次", "剂量", "用量", "饭前", "饭后", "漏服", "忘吃", "多久吃一次"),
     ("用法用量", "注意事项")),
    (("治什么", "管用", "适应症", "有什么用", "能治"),
     ("适应症", "用法用量")),
    (("怎么保存", "存放", "保存"),
     ("贮藏",)),
    (("副作用", "不良反应", "不舒服", "难受", "还能吃", "能不能吃", "要不要紧",
      "吃多了", "过敏", "头晕", "恶心", "胃", "皮疹", "水肿", "出血"),
     ("常见不良反应", "禁忌", "注意事项")),
)
_DRUG_DEFAULT_FOCUS = ("适应症", "用法用量", "常见不良反应", "禁忌")


def _drug_focus_query(q: str, drugs: list, terms: list = None) -> str:
    """把「药名 + 问题意图对应的章节词」拼成短查询，供药品路定向检索。

    多条规则同时命中时合并去重再截断，避免「过期了还能吃吗」只被判成贮藏问题。
    """
    focus, seen = [], set()
    for kws, sections in _DRUG_INTENT_RULES:
        if any(k in q for k in kws):
            for s in sections:
                if s not in seen:
                    seen.add(s)
                    focus.append(s)
    if not focus:
        focus = list(_DRUG_DEFAULT_FOCUS)
    parts = list(drugs) + focus[:4]
    # 改写出的标准术语补进去帮助聚焦具体症状，最多 2 个，避免稀释短查询
    for t in (terms or [])[:2]:
        if t and t not in parts:
            parts.append(t)
    return " ".join(parts)


def _drug_recall_items(q: str) -> list:
    """
    电话咨询 P0-1：用户点名药品时，从 drug_labels 定向补召回说明书章节。

    为什么单独一路而不是塞进 dual_recall：主路两集合(精编/科普)是按病种组织的，
    药品说明书是按单品章节组织的，混进同一 RRF 会让「贮藏」「资料来源」这类
    通用短块占名次位。这里只在**词面确有点名药品**时启用，且用 where 限定该药，
    结果置顶、数量封顶，既补上零命中又不污染正常问答。
    """
    if not getattr(config, "ENABLE_DRUG_RECALL", True):
        return []
    try:
        from app.services import drug_kb
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[react] 药品库模块不可用,跳过药品路: {e}")
        return []

    try:
        max_drugs = int(getattr(config, "DRUG_RECALL_MAX_DRUGS", 2))
        hits = drug_kb.match_drugs_in_text(q, limit=max_drugs)
        if not hits:
            return []
        drugs = [d for d, _ in hits]
        max_refs = int(getattr(config, "DRUG_RECALL_TOP_K", 2))
        # 不用整句口语查说明书：文体差异会把分数压到门槛以下(实测 0.10~0.38)。
        # where 已锁定药物身份，这里只需按问题意图构造「药名 + 焦点章节」短查询。
        try:
            _rw = query_rewrite.rewrite(q)
            terms = (_rw.symptoms + _rw.diseases)[:2]
        except Exception:  # noqa: BLE001
            terms = []
        drug_query = _drug_focus_query(q, drugs, terms)
        items = drug_kb.search_for_query(
            drug_query, drugs,
            top_k=max(max_refs * 2, 4),
            distance_threshold=float(getattr(config, "DRUG_RECALL_MAX_DISTANCE", 0.65)),
        )
    except Exception as e:  # noqa: BLE001 —— 药品路是补充,任何失败都不该拖垮主问答
        logger.warning(f"[react] 药品定向召回失败,跳过: {e}")
        return []

    floor = float(getattr(config, "DRUG_RECALL_MIN_SCORE", 0.40))
    kept, seen = [], set()
    for it in items:
        if float(it.get("relevance_score") or 0.0) < floor:
            continue
        key = (it.get("drug"), it.get("chunk_index"))
        if key in seen:
            continue
        seen.add(key)
        kept.append(it)
    max_refs = int(getattr(config, "DRUG_RECALL_TOP_K", 2))
    if kept:
        logger.info(
            f"[react] 药品路命中 {','.join(drugs)} -> {len(kept[:max_refs])} 条说明书章节"
        )
    return kept[:max_refs]


def _attach_drug_refs(q: str, main: ToolResult, top_k: int) -> ToolResult:
    """
    把药品路结果并进 kb_search 的引用池。

    - 药品片段置顶：词面点名 + where 限定该药 = 确定性精确命中，与既有
      strong_hit 语义一致（片段正文里真的写着用户点名的实体），因此豁免证据门槛，
      loop._strong_kb_refs 也能认同同一把尺子，不会二次砍掉刚救回的引用。
    - 主路引用顺延、总数封顶 top_k：说明书只补位，不霸屏。
    - 重新编号并重建 Observation 文本，保证 [n] 与 refs 严格一一对应
      （终答的句子级溯源按编号绑定，编号错位会造成错误归因）。
    """
    items = _drug_recall_items(q)
    if not items:
        return main

    drug_refs = []
    for it in items:
        r = _ref_from_kb(it, 0)
        r.strong_hit = True
        r.term_hit = False
        drug_refs.append(r)

    merged = drug_refs + [replace(r) for r in (main.refs or [])]
    merged = merged[:max(int(top_k), len(drug_refs))]
    for i, r in enumerate(merged, 1):
        r.n = i

    text = _render_refs(merged)
    tail = re.search(
        r"（另有 \d+ 条低相关片段已按证据门槛过滤，未纳入依据。）", main.text or "")
    if tail:
        text += "\n\n" + tail.group(0)
    return ToolResult(ok=True, text=text, refs=merged)


def _kb_search(query: str, top_k: int, ctx: ToolContext) -> ToolResult:
    """
    知识库检索入口。

    第一步先做**查询改写**(口语 → 标准症状名/病名):
    - A 路(精编)吃 `expanded` = 原句 + 标准术语,保留口语语境的同时补上术语;
    - B 路(科普)吃 `canonical` = 纯术语,百科文本按标准病名更容易命中。
    改写失败时两者都等于原句,检索行为与改造前一致。

    第二步按 `ENABLE_DUAL_RECALL` 分派双路/单路 —— 两条路径代码隔离,关开关即彻底回退。
    """
    q = (query or "").strip() or ctx.chief_complaint
    if not q:
        return ToolResult(ok=False, text="", error="empty_query")

    core_q, medline_q, rw = query_rewrite.rewrite_for_search(q)
    # 短语(strong_hit)只从**用户原话**里抽:改写追加的术语不能反过来当成"用户点名的实体",
    # 否则任何含该术语的片段都会被硬置顶(实测「太阳穴跳疼」追加"偏头痛/搏动性头痛"后,
    # 三叉神经痛的片段因含该词被顶到第 1)。术语的作用是提升相似度,不是抢置顶权。
    pid5 = _query_phrases(q, 5)
    pid4 = _query_phrases(q, 4)
    term_phrases = _term_phrases(rw)
    probe_n = max(top_k * 6, 100)

    if getattr(config, "ENABLE_DUAL_RECALL", False):
        main = _kb_search_dual(core_q, top_k, ctx, pid4, pid5, probe_n,
                               medline_query=medline_q, rewrite=rw,
                               term_phrases=term_phrases)
    else:
        if rw.has_terms:
            logger.info(f"[react] 查询改写 '{q[:16]}' -> '{core_q[:40]}'")
        main = _kb_search_single(core_q, top_k, ctx, pid4, pid5, probe_n,
                                 term_phrases=term_phrases)
    # 药品说明书补召回用**用户原话**判断药名（改写串会追加术语，可能引入原句没有的词）
    return _attach_drug_refs(q, main, top_k)


def _kb_search_dual(q: str, top_k: int, ctx: ToolContext,
                    pid4: set, pid5: set, probe_n: int,
                    medline_query: Optional[str] = None,
                    rewrite=None, term_phrases: set = None) -> ToolResult:
    """
    双路召回分支。

    与单路的差别只有三点,其余(证据门槛、引用编号、文案格式)完全复用:
    1. 候选来自两路融合(见 dual_recall),排序已由融合打分 + 路内短语加成决定,不再二次重排;
    2. 证据门槛按路取:精编库用 REACT_MIN_SCORE,科普库用 DUAL_RECALL_MEDLINE_MIN_SCORE;
    3. 先过滤再截断(窗口 top_k*3),避免"前 3 条都不过门槛就整体零命中"。
    """
    try:
        fused, stats = dual_recall.dual_search(
            q,
            per_route_n=probe_n,
            # A 路注入既有宽召回:它自带"重建客户端后重试"的容错,且被打桩时单测能生效
            core_search=lambda qq, n: _kb_search_resilient(qq, n, ctx, wide_n=n),
            rerank=lambda text: _phrase_bonus(text, pid4, pid5),
            top_k=top_k,
            medline_query=medline_query,
            term_exact=term_phrases,
        )
    except Exception as e:  # noqa: BLE001 —— 双路失败一律回退单路,不中断整轮
        logger.warning(f"[react] 双路召回异常,回退单路: {e}")
        return _kb_search_single(q, top_k, ctx, pid4, pid5, probe_n,
                                 term_phrases=term_phrases)

    if not fused:
        return ToolResult(ok=True, text="未命中相关医学知识片段。", refs=[])

    logger.info(
        f"[react] 双路召回 core={stats['core']} medline={stats['medline']} "
        f"fused={stats['fused']} {stats['elapsed_ms']}ms"
        + (f" | 改写->{getattr(rewrite, 'canonical', '')[:30]}" if rewrite and rewrite.has_terms else "")
    )

    window = fused[:max(top_k * 3, top_k)]
    # 融合后二次打标:dual_recall 的 gate 只在各路原始候选上生效,融合截断后需重打一次,
    # 让术语命中的片段在 tools 这层门槛也拿到豁免(否则刚救回的会被二次砍掉)。
    term_ids = _mark_term_hit(window, term_phrases)
    exact_ids = {r.get("id") for r in window if r.get("strong_hit")} | term_ids
    kept, weak = _filter_by_route(window, exact=exact_ids)
    kept = kept[:top_k]
    if not kept:
        return ToolResult(
            ok=True,
            text=(f"命中 {len(window)} 条片段，但相关度均低于证据门槛"
                  f"（精编库 {getattr(config, 'REACT_MIN_SCORE', 0.0)} / "
                  f"科普库 {getattr(config, 'DUAL_RECALL_MEDLINE_MIN_SCORE', 0.0)}），"
                  f"均不作为作答依据。"),
            refs=[],
        )

    refs = [_ref_from_kb(r, i) for i, r in enumerate(kept, 1)]
    return ToolResult(ok=True, text=_render_refs(refs, weak), refs=refs)


def _filter_by_route(results: list, exact: set = None) -> tuple:
    """
    按路取门槛过滤片段,返回 (达标列表, 被过滤条数)。

    为什么不能共用一个门槛:两路的相似度分布不同 —— A 路片段长(数百字、跨多个小节),
    分数被"平均"掉;B 路片段短且主题单一,余弦分整体偏高。用同一把尺子会出现
    「B 路大片 0.65 的擦边科普挤掉 A 路 0.58 的对症精编」。故两路各自标定。

    exact: 命中查询关键实体的片段 id。这类片段是"精确命中"而非"语义接近",
    语义分常偏低(实测含「对乙酰氨基酚」的片段只有 0.48),豁免双路门槛。
    """
    if not results:
        return [], 0
    floor_core = float(getattr(config, "REACT_MIN_SCORE", 0.0))
    floor_med = float(getattr(config, "DUAL_RECALL_MEDLINE_MIN_SCORE", floor_core))
    exact = set(exact) if exact else set()

    kept = []
    for r in results:
        if r.get("id") in exact:
            kept.append(r)
            continue
        routes = r.get("routes") or [r.get("route") or "core"]
        # 两路都命中(A 路也有同一片段)时按精编库门槛算,从严
        floor = floor_med if ("medline" in routes and "core" not in routes) else floor_core
        try:
            score = float(r.get("relevance_score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        if score >= floor:
            kept.append(r)
    return kept, len(results) - len(kept)


def _kb_search_single(q: str, top_k: int, ctx: ToolContext,
                      pid4: set, pid5: set, probe_n: int,
                      term_phrases: set = None) -> ToolResult:
    """单路(精编知识库)检索。逻辑与原实现逐行一致,保留以便随时关开关回退。"""
    # 取更宽的候选集再做重排:纯向量检索会漏掉含药名/症状名的片段
    # (实测 top_k=3 时《常用药物与用药安全》排不进结果),宽召回 + 短语加成即可捞回。
    # 实测:117 片段的库里,命中「对乙酰氨基酚」的那条语义分只有 0.49,
    # 会被 search() 的 0.6 阈值挡在候选之外 —— 重排救不回没进候选的片段。
    # 所以这里走宽召回窗口,门槛仍交给下面的 _filter_by_score 决定。
    # 窗口大小按「库有多大」而不是「要几条」来定:重排只能重排已进候选的片段,
    # 实测 104 片段的库里含药名的片段排在 top-40 之外,窗口开 40 等于没捞。
    # 小体量库(本项目百级)直接全量取,成本只是一次查询,换来确定性召回。
    candidates = _kb_search_resilient(q, probe_n, ctx, wide_n=probe_n) or []
    if not candidates:
        return ToolResult(ok=True, text="未命中相关医学知识片段。", refs=[])

    scored = []
    for r in candidates:
        bonus, strong_hit = _phrase_bonus(r.get("text") or "", pid4, pid5)
        r["strong_hit"] = strong_hit
        scored.append((float(r.get("relevance_score") or 0.0) + bonus, r))
    # 强命中(片段里真的写着用户问的实体)直接置顶,再按综合分排 ——
    # 「精确命中」是确定性事实,不该被一个 0.75 的语义分压过去。
    scored.sort(key=lambda pair: (not pair[1].get("strong_hit"), -pair[0]))
    results = [r for _, r in scored[:top_k]]

    # 必须传 set 而不是生成器:生成器被第一次 `in` 消费到末尾后即耗尽,
    # 后续判定会全部落到「不在集合里」的分支(实测只有第 3 条通过过滤)。
    term_ids = _mark_term_hit(results, term_phrases)
    exact_ids = {r.get("id") for r in results if r.get("strong_hit")} | term_ids
    kept, weak = _filter_by_score(results, exact=exact_ids)
    if not kept:
        # 命中了但全都太弱:必须如实告知模型「没有可用依据」,否则它会拿片段当证据
        return ToolResult(
            ok=True,
            text=(f"命中 {len(results)} 条片段，但相关度均低于证据门槛 "
                  f"{getattr(config, 'REACT_MIN_SCORE', 0.0)}，均不作为作答依据。"),
            refs=[],
        )

    refs = [_ref_from_kb(r, i) for i, r in enumerate(kept, 1)]
    return ToolResult(ok=True, text=_render_refs(refs, weak), refs=refs)


# ==================== 统一入口 ====================

def execute_tool(name: str, args: dict, ctx: ToolContext) -> ToolResult:
    """
    执行工具。白名单外的工具名一律拒绝(防止 Planner 臆造动作)。
    任何异常都收敛为 ToolResult(ok=False),由 loop 层降级处理。
    """
    args = args or {}
    try:
        if name == TOOL_KB_SEARCH:
            return _kb_search(args.get("query", ""), int(args.get("top_k", 3) or 3), ctx)
        if name == TOOL_FINISH:
            return ToolResult(finished=True, text="信息已收集完毕,准备作答。")
        if name == TOOL_ASK_USER:
            return ToolResult(finished=True, asks_user=True, text="需要向患者追问更多信息。")
        if str(name).startswith("skill.") and is_tool_allowed(name):
            # 模式 B：转发给 .skill 声明式工具；不执行任何下载代码。
            from skilltools import bridge as skill_bridge

            sr = skill_bridge.invoke_name(name, args)
            text = sr.display or "工具未返回结果。"
            if sr.error:
                text += f"（工具错误码：{sr.error}）"
            return ToolResult(
                ok=sr.ok, text=text, refs=[], error=sr.error,
                skill_result=sr.to_dict(),
            )
    except Exception as e:
        logger.warning(f"[react] 工具 {name} 执行异常: {e}")
        return ToolResult(ok=False, text="", error=str(e)[:200])
    return ToolResult(ok=False, text="", error=f"unknown_tool:{name}")


def is_tool_allowed(name: str) -> bool:
    """静态内置动作 + 运行时已启用的 skill.* 工具名，二者共用一张动态白名单。"""
    if name in TOOL_WHITELIST:
        return True
    try:
        from skilltools import bridge as skill_bridge

        return str(name) in skill_bridge.available_names()
    except Exception:
        return False


def describe_tools() -> str:
    """给 Planner 的工具清单描述(供提示词使用)。"""
    lines = [f"- {v}" for v in TOOL_WHITELIST.values()]
    try:
        from skilltools import bridge as skill_bridge

        lines.extend(skill_bridge.describe_skills())
    except Exception as e:  # skill 发现失败不应拖垮 ReAct
        logger.warning(f"[react] skill 工具描述加载失败: {e}")
    return "\n".join(lines)
