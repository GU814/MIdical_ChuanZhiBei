"""双路召回(Dual Recall):精编知识库 + MedlinePlus 科普库 并行召回 + RRF 融合

为什么需要它
------------
单路检索只有一个 `medical_knowledge` 集合(12 篇中文精编 / 92 片段)。它的价值在于
「问诊导向」——按 `##` 病种切分,每块都带 概述 / 临床表现 / 鉴别诊断 / 处理原则,
正好对得上问诊的推理路径;代价是覆盖面极窄:只覆盖 30 来个病种,患者问「痛风」
「甲状腺功能减退」「带状疱疹」基本零命中,模型只能凭常识作答(等于没有依据)。

`data/knowledge/zh/` 是 MedlinePlus 1017 个健康主题的全量中译(1341 块),覆盖面够了,
但它是面向公众的科普:有病因/检查/预后,缺鉴别诊断与剂量,且文体与精编文不同。
两者**不是替代关系**,合在一个集合里会互相抢名次,近重复块还会把精编块挤出 Top-K。
故采用**双路并行召回 + 排名融合**,两路各自保留自己的集合与分块口径。

两路来源与匹配方式(一一对应)
--------------------------
A 路 core    : `data/knowledge/*.md` -> `medical_knowledge` (92 块)
               向量化 = 片段原文(带 ## 标题与正文),余弦距离,宽召回不设阈值
B 路 medline : `data/knowledge/zh/rag_chunks/chunks_all.jsonl` -> `medical_knowledge_medline` (1341 块)
               向量化 = `主题名｜正文`(前缀只进向量),检索返回纯正文;
               同一 bge-m3 空间,故两路分数可比,但分布不同 -> 各自用各自的证据门槛

融合方式
--------
RRF(Reciprocal Rank Fusion):`score(d) = Σ_r w_r / (k + rank_r(d))`,k=60。
选它而不是「加权平均余弦分」的原因:两路的相似度分布不同(B 路片段短、主题纯,
分数整体偏高),直接平均会让 B 路系统性压过 A 路;RRF 只看名次不看分数尺度,
天然免疫这种偏移。权重 `w_core=1.0 > w_medline=0.7` 明确表达「精编优先」。

短语加成放在**融合之前、每路内部**:药名/症状名精确命中会改变该路自己的名次,
从而通过 RRF 传导到最终排序 —— 这样「对乙酰氨基酚只有 0.48 分」这类片段在 A 路
内部就能被提到前面,而不是等融合完再靠加分硬拽(那时它可能压根没进候选)。

对外接口只有 `dual_search`,失败一律降级为单路(不影响主流程)。
"""

import logging
import time
from typing import Callable, Dict, List, Optional, Tuple

import config
import knowledge_base

logger = logging.getLogger("dual_recall")

ROUTE_CORE = "core"
ROUTE_MEDLINE = "medline"

# 懒加载的 B 路分片集合列表;失败时置标记避免每轮重复尝试(下次重启或 reset_cache 再试)
_medline_shards = None
_medline_unavailable_logged = False


def reset_cache() -> None:
    """清空 B 路集合缓存(重建索引 / 单测替换语料后调用)。"""
    global _medline_shards, _medline_unavailable_logged
    _medline_shards = None
    _medline_unavailable_logged = False


def shard_name(index: int) -> str:
    """B 路第 index 片(从 1 开始)的集合名。"""
    return f"{config.MEDLINE_COLLECTION}_{int(index)}"


def list_shard_names(client=None) -> List[str]:
    """
    列出已存在的 B 路分片集合名(升序)。

    为什么按名字扫描而不是写死片数:分片数是写入侧算出来的
    (`ceil(总块数 / MEDLINE_SHARD_SIZE)`),检索侧不该重复推导——
    语料变更后只要集合还在就能查到,少一片也能降级工作。
    """
    client = client or knowledge_base.get_chroma_client()
    base = config.MEDLINE_COLLECTION
    names = []
    for col in client.list_collections():
        n = col.name if hasattr(col, "name") else str(col)
        if n == base or n.startswith(base + "_"):
            names.append(n)
    return sorted(names, key=lambda s: (len(s), s))


def get_medline_collections(recreate: bool = False) -> List:
    """
    获取(或按需重建)B 路全部分片集合。

    与 A 路共用同一 Chroma 客户端,避免同路径多客户端锁冲突;
    分片是硬要求:单集合 ≥1000 条会在重开时索引回填失败(见 config.MEDLINE_SHARD_SIZE)。
    """
    global _medline_shards

    if _medline_shards is not None and not recreate:
        return _medline_shards

    client = knowledge_base.get_chroma_client()
    names = list_shard_names(client)
    if recreate:
        for n in names:
            try:
                client.delete_collection(n)
            except Exception:  # noqa: BLE001
                pass
        names = []

    ef = knowledge_base.get_embedding_function()
    cols = [client.get_collection(n, embedding_function=ef) for n in names]
    _medline_shards = cols
    if not cols and not _medline_unavailable_logged:
        logger.warning(
            f"[dual] 未找到 B 路分片({config.MEDLINE_COLLECTION}_*),"
            f"请先运行 scripts/ingest_medline_zh.py;当前仅 A 路召回"
        )
    return cols


def open_shard(index: int, recreate: bool = False):
    """写入侧用:打开(或重建)指定序号的分片,不存在则创建。"""
    client = knowledge_base.get_chroma_client()
    name = shard_name(index)
    if recreate:
        try:
            client.delete_collection(name)
        except Exception:  # noqa: BLE001
            pass
    return client.get_or_create_collection(
        name=name,
        embedding_function=knowledge_base.get_embedding_function(),
        metadata={"hnsw:space": "cosine"},
    )


def medline_count() -> int:
    """B 路总片段数(各分片求和)。"""
    return sum(c.count() for c in get_medline_collections())


def warmup(query: str = "发热咳嗽怎么处理") -> dict:
    """
    预热 B 路:把分片索引读进内存并跑通一次查询。

    为什么需要:实测首次检索要 3.8s(两片 HNSW 索引冷加载 + 首帧嵌入),
    之后稳定在 ~450ms(单路 ~150ms)。而 `REACT_TOOL_TIMEOUT_MS=4000` ——
    服务刚起来时的第一个 kb_search 有被超时降级的风险,故启动时后台预热一次。

    返回统计字典而不是抛异常:预热失败只应降级为"首查慢",不该影响启动。
    """
    t0 = time.time()
    try:
        shards = get_medline_collections()
        if not shards:
            return {"ok": False, "reason": "no_shards", "shards": 0}
        hits = search_medline(query, 3)
        return {
            "ok": bool(hits),
            "shards": len(shards),
            "hits": len(hits),
            "ms": int((time.time() - t0) * 1000),
        }
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": str(e)[:160], "shards": 0}



def _query_collection(col, query: str, n_results: int, route: str) -> List[dict]:
    """
    在指定集合上做一次宽召回(不做相似度阈值过滤),返回与 search() 对齐的结构。

    阈值一律交给上层 `_filter_by_route`,因为两路的门槛不同(见 config);
    这里只负责"把候选窗口打开"——重排救不回一个没进候选的片段。
    """
    if col is None:
        return []
    try:
        count = col.count()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[dual] {route} 路集合不可用: {e}")
        return []
    if not count:
        return []

    try:
        res = col.query(
            query_texts=[query],
            n_results=min(max(int(n_results), 1), count),
            # include 不能加 "ids"(ChromaDB 会抛),主键靠元数据反推
            include=["documents", "metadatas", "distances"],
        )
    except Exception as e:  # noqa: BLE001 —— 单路异常不得拖垮整轮
        logger.warning(f"[dual] {route} 路检索异常: {e}")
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
            "route": route,
        })
    return out


def search_core(query: str, n_results: int) -> List[dict]:
    """A 路:精编知识库宽召回。"""
    return _query_collection(knowledge_base.get_collection(), query, n_results, ROUTE_CORE)


def search_medline(query: str, n_results: int) -> List[dict]:
    """
    B 路:MedlinePlus 中译科普库宽召回(各分片并行查 -> 合并去重 -> 按相似度排序)。

    每片取 `ceil(n/片数) + 余量` 条:分片是物理切分(按写入顺序),
    相关性分布与分片无关,故按片数均摊窗口即可,不需要每片都取满 n。
    分片缺失时返回空,自动降级为单路。
    """
    global _medline_unavailable_logged
    n = max(int(n_results), 1)
    try:
        shards = get_medline_collections()
        if not shards:
            return []
        per_shard = -(-n // len(shards)) + 10  # 向上取整 + 余量,抵消分片间抖动
        merged: Dict[str, dict] = {}
        for col in shards:
            for it in _query_collection(col, query, per_shard, ROUTE_MEDLINE):
                did = it.get("id") or ""
                old = merged.get(did)
                if old is None or float(it["relevance_score"]) > float(old["relevance_score"]):
                    merged[did] = it
        out = sorted(merged.values(), key=lambda x: -float(x["relevance_score"]))
        return out[:n]
    except Exception as e:  # noqa: BLE001
        if not _medline_unavailable_logged:
            logger.warning(f"[dual] B 路检索失败,降级单路: {e}")
            _medline_unavailable_logged = True
        return []


def _gate_in_route(items: List[dict], floor: float,
                   term_exact: Optional[set] = None) -> List[dict]:
    """
    路内证据门槛:**融合之前**先砍掉本路不合格的候选。

    为什么门槛必须在融合之前:两路都是"宽召回",不管相关与否都会返回满窗口
    (A 路 92 块全量、B 路 100 块)。若把 100 条 0.45 分的弱候选也送进 RRF,
    它们会实打实占据名次位,把另一路真正对症的第 1 名挤下去
    ——实测 A 组 Hit@1 会从 100% 掉到 90.9%,正是这个原因。

    门槛按路取(两路分布不同),强命中(片段里确实写着用户问的实体)豁免:
    这类片段语义分天然偏低,却恰恰是最该进引用的。

    term_exact: 查询改写产出的标准术语。片段正文含这些术语时同样豁免门槛,
    且只豁免不置顶(置顶权仍归原话 strong_hit)。专治短口语症状(肚子痛/发烧/头痛)
    抽不出 4/5 字短语、拿不到 strong_hit、对症片段却因语义分偏低被砍的问题。
    """
    if not items:
        return []
    kept = []
    for it in items:
        if it.get("strong_hit"):
            kept.append(it)
            continue
        if term_exact:
            body = it.get("text") or ""
            if any(t in body for t in term_exact):
                try:
                    _s = float(it.get("relevance_score") or 0.0)
                except (TypeError, ValueError):
                    _s = 0.0
                # 术语豁免也要过地板分,挡住正文顺带提到术语的低分擦边片段
                if _s >= float(getattr(config, "TERM_HIT_MIN_SCORE", 0.35)):
                    it["term_hit"] = True
                    kept.append(it)
                    continue
        try:
            score = float(it.get("relevance_score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        if score >= floor:
            kept.append(it)
    return kept


def _reorder_in_route(items: List[dict],
                      rerank: Optional[Callable[[str], Tuple[float, bool]]]) -> List[dict]:
    """
    路内重排:先按「是否精确命中实体」置顶,再按(相似度 + 短语加成)降序。

    只改自己这一路的顺序,不动分数尺度 —— 分数仍用于跨路证据门槛,
    名次用于 RRF。两者分工明确,避免"改排序顺手把门槛也改了"。
    """
    if not items:
        return []
    if rerank is None:
        return list(items)

    scored = []
    for it in items:
        bonus, strong = rerank(it.get("text") or "")
        it["phrase_bonus"] = round(float(bonus), 4)
        it["strong_hit"] = bool(strong)
        total = float(it.get("relevance_score") or 0.0) + float(bonus)
        scored.append((0 if strong else 1, -total, it))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [it for _, _, it in scored]


def rrf_fuse(ranked_routes: Dict[str, List[dict]],
             k: Optional[int] = None,
             weights: Optional[Dict[str, float]] = None,
             effect: Optional[float] = None) -> List[dict]:
    """
    融合排序:校准相似度为主 + 加权 RRF 名次先验为辅。

        final(d) = relevance_score(d) + effect * Σ_r w_r / (k + rank_r(d))

    为什么不是纯 RRF(只用名次):
      两路的相似度来自**同一个 bge-m3 空间**,量纲天然可比;纯 RRF 会把这个信息扔掉,
      于是"A 路里勉强过门槛的 0.552 片段"和"B 路对症的 0.605 片段"被当成同等名次,
      再被静态权重(精编 1.0 > 科普 0.7)一压,精编的弱片段反而排第一 ——
      实测问「最近睡不着」时,急症处理片段压过「失眠」主题,这就是纯 RRF 的病灶。

    为什么还要保留 RRF:名次信息在**近分**时有用(0.605 vs 0.606 这种差 0.001 的情况,
    单看分数是噪声,而"在本路里排第 1 还是第 5"是稳定信号)。
    RRF 项按 k=60 折算后最大只有 1/61≈0.016,相当于给"本路排名"一个约 1.6 个相似度点的
    先验,只够掰动近分,不足以翻盘真实差距。effect 可整体调节这个先验的力度,置 0 即退化为纯按分数排。

    同一 doc_id 在两路都命中时累计(而不是取较大值)——"两路都认为相关"是强信号,
    合并成一个条目也避免同一片段占两个引用位。
    """
    k = int(k if k is not None else config.DUAL_RECALL_RRF_K)
    weights = weights or {
        ROUTE_CORE: config.DUAL_RECALL_CORE_WEIGHT,
        ROUTE_MEDLINE: config.DUAL_RECALL_MEDLINE_WEIGHT,
    }
    effect = float(effect if effect is not None else config.DUAL_RECALL_RRF_EFFECT)

    agg: Dict[str, dict] = {}
    for route, items in ranked_routes.items():
        w = float(weights.get(route, 1.0))
        for rank, it in enumerate(items, 1):
            did = it.get("id") or f"{route}#{rank}"
            node = agg.get(did)
            if node is None:
                node = {
                    "item": dict(it),
                    "rrf": 0.0,
                    "routes": [],
                    "best_rank": {},
                }
                agg[did] = node
            node["rrf"] += w / (k + rank)
            node["routes"].append(route)
            node["best_rank"][route] = rank
            # 同一条目出现两次时保留更高的真实相似度(证据门槛按它判)
            node["item"]["relevance_score"] = max(
                float(node["item"].get("relevance_score") or 0.0),
                float(it.get("relevance_score") or 0.0),
            )
            if len(it.get("text") or "") > len(node["item"].get("text") or ""):
                node["item"]["text"] = it["text"]

    fused = []
    for node in agg.values():
        item = node["item"]
        rel = float(item.get("relevance_score") or 0.0)
        item["rrf_score"] = round(node["rrf"], 8)
        item["final_score"] = round(rel + effect * node["rrf"], 6)
        item["routes"] = list(node["routes"])
        item["route"] = "+".join(node["routes"])
        item["recall_rank"] = dict(node["best_rank"])
        fused.append(item)

    # 强命中(片段里确实写着用户问的实体)是确定性事实,压过一切分数与名次;
    # 其余按 final 降序,再以相似度兜底,保证排序完全确定(便于回归比对)。
    fused.sort(key=lambda x: (
        not x.get("strong_hit"),
        -x["final_score"],
        -float(x.get("relevance_score") or 0.0),
    ))
    for i, item in enumerate(fused, 1):
        item["fusion_rank"] = i
    return fused


def dual_search(query: str,
                per_route_n: Optional[int] = None,
                core_search: Optional[Callable[[str, int], List[dict]]] = None,
                rerank: Optional[Callable[[str], Tuple[float, bool]]] = None,
                top_k: int = 3,
                supplement_only: Optional[bool] = None,
                gate: bool = True,
                medline_query: Optional[str] = None,
                term_exact: Optional[set] = None) -> Tuple[List[dict], dict]:
    """
    双路召回主入口。返回 (融合后的候选列表, 统计信息)。

    query:         A 路用的查询(通常是「原句 + 标准术语」的 expanded,保留口语语境)
    medline_query: B 路用的查询(通常是纯术语 canonical;缺省沿用 query)。
        两路吃不同的查询形式,是查询改写的关键收益:B 路是百科文本,按标准病名检索
        命中率明显高于口语原句(实测「小便刺痛、老想上厕所」→ 加「尿路感染 尿痛 尿频」后
        才能进 Top-3)。
    core_search: 注入 A 路检索函数(缺省用本模块的 search_core)。
        存在的意义是可测试性:`react/tools._wide_consultation_search` 被打桩时,
        双路召回必须也走那个桩,否则单测会穿透到真实向量库(既有坑,见 MEMORY)。
    rerank: 注入路内重排函数 `text -> (bonus, strong_hit)`。
    supplement_only: True 时仅在 A 路不足 top_k 才启用 B 路(保守模式)。
    gate: True(默认)时两路先各自过证据门槛再融合,避免满窗口的弱候选占名次位。
    term_exact: 查询改写产出的标准术语集合,片段正文命中时豁免门槛(只豁免不置顶)。

    任何异常都收敛为空列表,由调用方回退单路 —— 召回失败不该让整轮问答失去引用。
    """
    n = int(per_route_n or config.DUAL_RECALL_PER_ROUTE)
    medline_query = (medline_query or query or "").strip() or query
    supplement_only = (config.DUAL_RECALL_SUPPLEMENT_ONLY
                       if supplement_only is None else supplement_only)
    t0 = time.time()

    try:
        core_items = (core_search or search_core)(query, n) or []
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[dual] A 路召回失败,本轮降级: {e}")
        core_items = []

    core_raw = len(core_items)
    core_items = _reorder_in_route(core_items, rerank)
    if gate:
        core_items = _gate_in_route(core_items, float(config.REACT_MIN_SCORE),
                                    term_exact=term_exact)

    medline_items: List[dict] = []
    medline_skipped = False
    medline_raw = 0
    if supplement_only and len(core_items) >= int(top_k):
        medline_skipped = True
    else:
        try:
            medline_items = search_medline(medline_query, n) or []
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[dual] B 路召回失败,本轮仅 A 路: {e}")
            medline_items = []
        medline_raw = len(medline_items)
        medline_items = _reorder_in_route(medline_items, rerank)
        if gate:
            medline_items = _gate_in_route(
                medline_items, float(config.DUAL_RECALL_MEDLINE_MIN_SCORE),
                term_exact=term_exact)

    fused = rrf_fuse({ROUTE_CORE: core_items, ROUTE_MEDLINE: medline_items})

    stats = {
        "core": len(core_items),
        "medline": len(medline_items),
        "core_raw": core_raw,
        "medline_raw": medline_raw,
        "medline_skipped": medline_skipped,
        "gated": bool(gate),
        "fused": len(fused),
        "supplement_only": bool(supplement_only),
        "medline_query": medline_query,
        "elapsed_ms": int((time.time() - t0) * 1000),
        "route_counts": {
            ROUTE_CORE: sum(1 for x in fused if ROUTE_CORE in x.get("routes", [])),
            ROUTE_MEDLINE: sum(1 for x in fused if ROUTE_MEDLINE in x.get("routes", [])),
        },
    }
    logger.info(
        f"[dual] '{query[:24]}' | B路查询 '{medline_query[:24]}' "
        f"core={stats['core']}/{core_raw} medline={stats['medline']}/{medline_raw} "
        f"fused={stats['fused']} {stats['elapsed_ms']}ms"
    )
    return fused, stats
