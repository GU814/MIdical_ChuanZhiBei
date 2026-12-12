"""药品说明书知识库（独立 collection：drug_labels）。

为什么不复用 medical_knowledge：
- 归属不同：通用科普语料 vs 单品说明书，检索策略与阈值应各自标定；
- 互不污染：药品库变脏不应影响 5 阶段问诊的检索结果。

分块口径与主库的差异（重要）：
- 主库用 `indexable_chunks` 过滤 < 40 字的块，因为短文本余弦虚高会挤掉有效片段。
- 药品库**不按长度过滤，而是要求块必须属于某个 `##` 章节**（section 非空）。
  原因：说明书里的「禁忌」「贮藏」天然很短，但恰恰是患者最需要的信息；
  而首个 `##` 之前的标题块 section 为空，正好被这条规则排除，避免噪声块。

用法：
    # 重建（读 data/knowledge_drugs）
    .venv\\Scripts\\python.exe -m app.services.drug_kb
    # 指定目录重建
    .venv\\Scripts\\python.exe -m app.services.drug_kb --dir data/knowledge_drugs

    # 问答链路（react/tools.py 调用）：先识别整句里点名的药，再只在该药章节内检索
    match_drugs_in_text(text) -> [(通用名, 命中词), ...]
    search_for_query(短查询, [通用名], top_k) -> 带 id/route/section 的同构结果

两条入口互不影响：vision 用 resolve_drug / get_sections（输入是纯药名、判断是哪味药）；
问答用 match_drugs_in_text / search_for_query（输入是整句口语、判断提到了哪味药）。
"""

import argparse
import logging
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import config  # noqa: E402
import knowledge_base  # noqa: E402

logger = logging.getLogger(__name__)

COLLECTION_NAME = "drug_labels"

# 检索侧默认阈值：cosine distance，大于此值丢弃（越小越相似）。
# 换取药名做查询时相似度通常很高（>0.7），0.6 相当于相似度 ≥0.40，足够宽松。
DEFAULT_DISTANCE = 0.6


def get_collection():
    """获取（或创建）药品库集合。"""
    client = knowledge_base.get_chroma_client()
    return client.get_or_create_collection(
        name=COLLECTION_NAME,
        embedding_function=knowledge_base.get_embedding_function(),
        metadata={"hnsw:space": "cosine"},
    )


def count() -> int:
    try:
        return get_collection().count()
    except Exception as e:  # noqa: BLE001
        logger.warning("读取药品库计数失败: %s", e)
        return 0


def is_ready() -> bool:
    """药品库是否已有内容（供健康检查与降级判断）。"""
    return count() > 0


def build_chunks(text: str, drug: str = "") -> list:
    """把一篇说明书切成 [{chunk_index, text, section, part, total_parts}]。

    规则：
    1. 只保留**有章节名**的块（`##` 之后的内容），长度不限；
    2. **每个块的正文前置药名**（`【药名】`）。

    第 2 条是必需的：说明书的「贮藏」「禁忌」各药几乎雷同
    （如"遮光、密封，在干燥处保存"），若块内不含药名，向量检索会把
    "阿司匹林怎么保存"匹配到"沙丁胺醇/贮藏"。前置药名后每个块都有药品身份，
    既修正药名匹配，也让引用展示更清楚。
    """
    annotated = knowledge_base._split_text_annotated(text)
    out = []
    prefix = f"【{drug}】\n" if drug else ""
    for i, c in enumerate(annotated):
        body = (c.get("text") or "").strip()
        section = (c.get("section") or "").strip()
        if not body or not section:
            # 空块，或首个 ## 之前的标题/前言块 → 不入库
            continue
        out.append({
            "chunk_index": i,
            "text": prefix + body,
            "section": section,
            "part": c.get("part", 1),
            "total_parts": c.get("total_parts", 1),
        })
    return out


def rebuild(directory: str) -> dict:
    """从目录重建药品库（先删后建，保证与磁盘严格一致）。

    Returns: {"files": n, "chunks": n, "skipped": [..]}
    """
    if not os.path.isdir(directory):
        raise FileNotFoundError(f"目录不存在: {directory}")

    client = knowledge_base.get_chroma_client()
    try:
        client.delete_collection(COLLECTION_NAME)
    except Exception:  # noqa: BLE001 - 不存在时忽略
        pass
    col = get_collection()

    files = 0
    total = 0
    skipped = []

    for name in sorted(os.listdir(directory)):
        path = os.path.join(directory, name)
        if not os.path.isfile(path) or not name.lower().endswith(".md"):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except Exception as e:  # noqa: BLE001
            skipped.append(f"{name}: 读取失败 {e}")
            continue

        drug = os.path.splitext(name)[0]
        chunks = build_chunks(text, drug)
        if not chunks:
            skipped.append(f"{name}: 无可入库章节")
            continue

        drug = os.path.splitext(name)[0]
        ids = [f"{name}_chunk_{c['chunk_index']}" for c in chunks]
        docs = [c["text"] for c in chunks]
        metas = [{
            "source": name,
            "drug": drug,
            "chunk_index": c["chunk_index"],
            "section": c["section"],
            "part": c["part"],
            "total_parts": c["total_parts"],
            "doc_id": f"{name}_chunk_{c['chunk_index']}",
            "file_type": "md",
        } for c in chunks]

        col.add(ids=ids, documents=docs, metadatas=metas)
        files += 1
        total += len(chunks)

    logger.info("药品库重建完成：%d 个文件，%d 个章节块", files, total)
    invalidate_cache()
    return {"files": files, "chunks": total, "skipped": skipped, "count": col.count()}


def search(query: str, top_k: int = 3, distance_threshold: float = None) -> list:
    """在药品库中检索，返回与 knowledge_base.search 同构的结构。"""
    top_k = top_k or 3
    threshold = DEFAULT_DISTANCE if distance_threshold is None else distance_threshold
    col = get_collection()

    try:
        n = col.count()
        if n == 0:
            return []
        res = col.query(
            query_texts=[query],
            n_results=min(top_k * 2, n),
            include=["documents", "metadatas", "distances"],
        )
        if not res or not res["documents"] or not res["documents"][0]:
            return []

        out = []
        for i, doc in enumerate(res["documents"][0]):
            meta = res["metadatas"][0][i] if res["metadatas"] else {}
            dist = res["distances"][0][i] if res["distances"] else 1.0
            if dist > threshold:
                continue
            out.append({
                "text": doc,
                "source": meta.get("source", "unknown"),
                "drug": meta.get("drug", ""),
                "section": meta.get("section", ""),
                "distance": dist,
                "relevance_score": round(1 - dist, 4),
                "chunk_index": meta.get("chunk_index"),
                "metadata": meta,
            })
        out.sort(key=lambda x: x["relevance_score"], reverse=True)
        return out[:top_k]
    except Exception as e:  # noqa: BLE001
        logger.error("药品库检索失败: %s", e)
        return []


def drug_matches(name: str, top_k: int = 5) -> list:
    """按药名精确/近似匹配药品条目，返回命中的 drug 名列表（去重）。

    用于「OCR 得到药名后，先确认库里有没有这味药」。
    """
    hits = search(name, top_k=top_k, distance_threshold=0.45)
    seen, out = set(), []
    for h in hits:
        d = h.get("drug") or ""
        if d and d not in seen:
            seen.add(d)
            out.append(d)
    return out


_ALIAS_CACHE = None


def all_drugs() -> list:
    """库内全部药名（去重、排序）。"""
    try:
        got = get_collection().get(include=["metadatas"])
    except Exception as e:  # noqa: BLE001
        logger.warning("读取药品清单失败: %s", e)
        return []
    return sorted({(m or {}).get("drug") for m in (got.get("metadatas") or []) if (m or {}).get("drug")})


def _alias_texts() -> dict:
    """{药名: 「通用名与常见商品名」章节正文}，用于词面匹配商品名/别名。"""
    global _ALIAS_CACHE
    if _ALIAS_CACHE is not None:
        return _ALIAS_CACHE
    out = {}
    try:
        got = get_collection().get(include=["documents", "metadatas"])
        for i, doc in enumerate(got.get("documents") or []):
            md = (got.get("metadatas") or [{}] * (i + 1))[i] or {}
            if (md.get("section") or "") == "通用名与常见商品名":
                out[md.get("drug", "")] = doc or ""
    except Exception as e:  # noqa: BLE001
        logger.warning("构建别名索引失败: %s", e)
    _ALIAS_CACHE = out
    return out


def resolve_drug(name: str, min_score: float = 0.45) -> tuple:
    """把 OCR 得到的药名解析成库内条目。

    Returns: (drug, score)；未匹配返回 ("", score)。

    三级策略（确定性优先，向量兜底）：
      1. 词面命中：通用名出现在查询里（"布洛芬缓释胶囊" → 布洛芬），分数记 1.0；
      2. 别名命中：商品名/别名出现在「通用名与常见商品名」章节（"优甲乐" → 左甲状腺素），记 0.95；
      3. 向量兜底：按 drug 聚合取最高分，低于 min_score 视为未匹配。

    为什么不能只用向量：短查询（如三字商品名）与片段相似度常低于阈值，
    但它其实是**确定性事实**，用词面匹配既准又稳。
    """
    q = (name or "").strip()
    if not q:
        return "", 0.0

    drugs = all_drugs()
    for d in drugs:
        if d and (q == d or d in q):
            return d, 1.0

    aliases = _alias_texts()
    for d, head in aliases.items():
        if d and q and q in head:
            return d, 0.95

    hits = search(q, top_k=8, distance_threshold=0.5)
    best, best_score = "", 0.0
    for h in hits:
        d = h.get("drug") or ""
        s = float(h.get("relevance_score") or 0)
        if d and s > best_score:
            best, best_score = d, s
    if best_score < min_score:
        return "", best_score
    return best, best_score


# ==================== 问答链路：药名词面识别 + 定向检索 ====================
# 起因：drug_labels 原先只被拍照识别(vision_service)调用，问答的 kb_search 完全不查它。
# 电话咨询里「吃了那个布洛芬以后胃不舒服，还能不能吃」是高频问法，双路召回只去
# medical_knowledge / medline 两个集合找，零命中即拒答「知识库未覆盖」——
# 数据在，只是没接进检索链路。
# 与 resolve_drug 的分工：那边输入是 OCR 出的纯药名、要判断「是不是这味药」；
# 这里输入是整句口语、要判断「句子里提到了哪味药」，故**不做向量兜底**，只用词面匹配，
# 避免把一个用户根本没提到的药拉进引用池。
_DRUG_NAME_CACHE = None
_ALIAS_MAP_CACHE = None
_ALIAS_SPLIT_RE = re.compile(r"[、，,；;。\s等]+")
_ALIAS_STOPWORDS = {"通用名", "常见商品名", "常见剂型与规格", "常见剂型", "规格",
                    "缓释胶囊", "片剂", "胶囊", "颗粒", "口服", "注射", "其它", "其他"}
# 不是用药依据的章节：免责声明与药名索引会在语义上"擦边命中"(实测 0.542),
# 放进引用池会让终答去念免责声明。定向检索时直接排除。
_NON_EVIDENCE_SECTIONS = {"资料来源与免责声明", "通用名与常见商品名"}


def invalidate_cache() -> None:
    """索引重建后清空问答侧缓存（rebuild 会自动调用）。"""
    global _DRUG_NAME_CACHE, _ALIAS_MAP_CACHE, _ALIAS_CACHE
    _DRUG_NAME_CACHE = None
    _ALIAS_MAP_CACHE = None
    _ALIAS_CACHE = None


def _all_drugs_cached() -> list:
    """药名清单缓存：match_drugs_in_text 每轮都要用，不重复全量拉元数据。"""
    global _DRUG_NAME_CACHE
    if _DRUG_NAME_CACHE is None:
        _DRUG_NAME_CACHE = all_drugs()
    return _DRUG_NAME_CACHE


def _alias_map() -> dict:
    """{商品名/别名: 通用名}，从「通用名与常见商品名」章节抽取，进程内缓存。"""
    global _ALIAS_MAP_CACHE
    if _ALIAS_MAP_CACHE is not None:
        return _ALIAS_MAP_CACHE
    out = {}
    for drug, head in _alias_texts().items():
        for line in (head or "").splitlines():
            # 只认「常见商品名：xxx」这类带冒号的数据行；章节标题行
            # (「## 通用名与常见商品名」) 也含"商品名"，会被切成噪声词。
            if "商品名" not in line or ("：" not in line and ":" not in line):
                continue
            tail = re.split(r"[：:]", line, maxsplit=1)[-1]
            for tok in _ALIAS_SPLIT_RE.split(tail):
                tok = tok.strip("·-—（）() ")
                if not re.search(r"[\u4e00-\u9fffA-Za-z]", tok):
                    continue
                if 2 <= len(tok) <= 12 and tok != drug and tok not in _ALIAS_STOPWORDS:
                    out.setdefault(tok, drug)
    _ALIAS_MAP_CACHE = out
    return out


def match_drugs_in_text(text: str, limit: int = 3) -> list:
    """
    词面识别整句口语里点名的药品，返回 [(通用名, 命中的词)]，按确定性优先去重。

    先匹配通用名（长名优先，避免「头孢」抢了「头孢克肟」），再匹配说明书登记的商品名。
    """
    q = (text or "").strip()
    if not q:
        return []
    hits, seen = [], set()

    def _add(drug: str, word: str):
        if drug and drug not in seen:
            seen.add(drug)
            hits.append((drug, word))

    for drug in sorted(_all_drugs_cached(), key=len, reverse=True):
        if drug and drug in q:
            _add(drug, drug)
    for word, drug in _alias_map().items():
        if word and word in q:
            _add(drug, word)
    return hits[:max(1, int(limit))]


def search_for_query(query: str, drugs: list, top_k: int = 3,
                     distance_threshold: float = None) -> list:
    """
    在**指定药品**的章节范围内做语义检索，供问答链路引用。

    与 search() 的三点差别：
    1. 用 where 限定 drug，杜绝「问布洛芬却引用了阿司匹林·贮藏」这类串药；
    2. 返回项补 id / route / section，问答侧要靠 doc_id 去重与溯源（search() 缺 id，
       直接接进 kb_search 会让所有药品片段的 doc_id 都变成空串、被去重成一条）；
    3. 片段正文前置「【药名·章节】」，让终答模型知道这段讲的是哪个药、哪一节。
    分数仍是真实余弦相似度，不虚构；门槛交给调用方的 DRUG_RECALL_MIN_SCORE。
    """
    drugs = [d for d in (drugs or []) if d]
    if not drugs:
        return []
    threshold = DEFAULT_DISTANCE if distance_threshold is None else distance_threshold
    col = get_collection()
    out = []
    try:
        total = col.count()
        if not total:
            return []
        for drug in drugs:
            # 逐味药查而不用 $in：兼容不同 Chroma 版本的 where 语法，且每味药只有
            # 9 个章节，多一次查询的成本可忽略。
            res = col.query(
                query_texts=[query],
                n_results=min(max(int(top_k) * 4, 8), total),
                where={"drug": drug},
                include=["documents", "metadatas", "distances"],
            )
            docs = (res or {}).get("documents") or [[]]
            if not docs or not docs[0]:
                continue
            metas = (res or {}).get("metadatas") or [[]]
            dists = (res or {}).get("distances") or [[]]
            for doc, meta, dist in zip(docs[0], metas[0], dists[0]):
                meta = meta or {}
                if dist is not None and float(dist) > threshold:
                    continue
                section = meta.get("section", "") or ""
                if section in _NON_EVIDENCE_SECTIONS:
                    continue
                name = meta.get("drug", "") or drug
                raw = doc or ""
                prefix = f"【{name}】"
                if raw.startswith(prefix):
                    raw = raw.split("\n", 1)[-1] if "\n" in raw else ""
                # chunk 正文自带「## 章节名」标题行，与下面统一加的前缀重复
                raw = re.sub(r"^##[^\n]*\n", "", raw).strip()
                out.append({
                    "id": f"drug:{knowledge_base._derive_doc_id(meta) or meta.get('doc_id', '')}",
                    "text": f"【{name}·{section}】\n{raw}",
                    "source": meta.get("source", "unknown"),
                    "drug": name,
                    "section": section,
                    "chunk_index": meta.get("chunk_index"),
                    "distance": dist,
                    "relevance_score": round(1 - float(dist), 4) if dist is not None else 0.0,
                    "metadata": meta,
                    "route": "drug",
                })
    except Exception as e:  # noqa: BLE001
        logger.error("药品库定向检索失败: %s", e)
    out.sort(key=lambda x: x["relevance_score"], reverse=True)
    return out[:max(1, int(top_k))]


def get_sections(drug: str) -> list:
    """取某味药的全部章节块（按 chunk_index 顺序）。

    药名确认后，说明书解读**不应再靠向量检索去找「用法用量」**——
    直接按元数据取，既准确又完整。向量检索只用于"这是哪味药"。
    """
    col = get_collection()
    try:
        got = col.get(where={"drug": drug}, include=["documents", "metadatas"])
    except Exception as e:  # noqa: BLE001
        logger.error("读取药品章节失败 drug=%s: %s", drug, e)
        return []
    items = []
    for i, doc in enumerate(got.get("documents") or []):
        md = (got.get("metadatas") or [{}] * (i + 1))[i] or {}
        items.append({
            "text": doc,
            "section": md.get("section", ""),
            "chunk_index": md.get("chunk_index", 0),
            "source": md.get("source", ""),
        })
    items.sort(key=lambda x: x.get("chunk_index", 0))
    return items


def section_map(drug: str) -> dict:
    """{章节名: 正文}，便于按固定章节名取值。"""
    return {it["section"]: it["text"] for it in get_sections(drug)}


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "knowledge_drugs"))
    args = ap.parse_args()

    print(f"EMBEDDING = {config.EMBEDDING_MODEL} ({config.EMBEDDING_DIMENSION} 维)")
    r = rebuild(args.dir)
    print(f"文件 {r['files']} 个，章节块 {r['chunks']} 个，库内 {r['count']} 条")
    if r["skipped"]:
        print("跳过：")
        for s in r["skipped"]:
            print("  -", s)
    return 0


if __name__ == "__main__":
    sys.exit(main())
