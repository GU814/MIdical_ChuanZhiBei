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
"""

import argparse
import logging
import os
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
