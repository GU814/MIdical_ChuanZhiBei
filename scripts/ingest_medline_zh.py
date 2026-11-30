"""把 MedlinePlus 中文分块(rag_chunks/chunks_all.jsonl)写入 B 路向量库。

为什么单独写脚本,而不是复用 knowledge_base.add_documents
--------------------------------------------------------
`add_documents` 面向「目录里的 .txt/.md/.pdf」:它用 `os.listdir` 非递归遍历、
再按 `##` 切分。zh 语料是 JSONL,正文里**没有 `##`**(实测 1341 块中 0 块含标题行),
硬走那条路会退化成「整篇一块」,把已经切好的 1341 块结构白白丢掉。

这里直接消费**已切好的分块**,并且保留它最关键的一点:
向量化用 `embed_text = 主题名｜正文`,而 `documents` 存**纯正文**。
主题名进向量能显著提升「按主题问」的召回(README 实测),
但它不该出现在返回给用户的引文里,否则每条引文都以重复标题开头。

为什么必须分片
--------------
实测 chromadb 1.5.9(Windows):单集合写入 ≥1000 条后退出进程,重开时 HNSW 段回填失败
("Error sending backfill request to compactor: Error loading hnsw index"),集合从此不可读;
300/600/900 条均稳定,1000/1100/1200 条均失败。故按 `MEDLINE_SHARD_SIZE`(默认 900)
切成 `medical_knowledge_medline_1..N`,检索侧并行查再合并(见 dual_recall.search_medline)。

用法(项目根目录):
    .venv\\Scripts\\python.exe scripts\\ingest_medline_zh.py --dry-run
    .venv\\Scripts\\python.exe scripts\\ingest_medline_zh.py                 # 幂等增量/覆盖
    .venv\\Scripts\\python.exe scripts\\ingest_medline_zh.py --recreate      # 全量重建(删掉旧分片)
    .venv\\Scripts\\python.exe scripts\\ingest_medline_zh.py --clean         # 只删分片(修坏索引)
    .venv\\Scripts\\python.exe scripts\\ingest_medline_zh.py --limit 20      # 冒烟

幂等:主键 = `medline::{原始 id}`(如 medline::Abscess-000),重复跑只覆盖不翻倍。
"""

import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import config  # noqa: E402
import dual_recall  # noqa: E402
import knowledge_base  # noqa: E402


def _meta_of(rec: dict) -> dict:
    """
    把分块记录压成 Chroma 可接受的元数据(只允许 str/int/float/bool)。

    溯源口径与 A 路对齐:`source` 是"文件名"位,`chunk_index` 是文件内序号,
    两者能反推出稳定 doc_id(`MedlinePlus·支气管炎_chunk_0`),
    这样 `knowledge_base._derive_doc_id` 不需要为新集合写特例。
    """
    m = rec.get("metadata") or {}
    title = m.get("title") or ""
    groups = m.get("groups") or []
    mesh = m.get("mesh") or []
    return {
        "source": f"MedlinePlus·{title}",
        "doc_id": f"medline::{rec.get('id', '')}",
        "chunk_index": int(m.get("chunk_index") or 0),
        "section": title,
        "title": title,
        "title_en": m.get("title_en") or "",
        "category": m.get("category") or "",
        # 列表字段必须拼成字符串,否则 Chroma 写入直接抛
        "groups": "、".join(groups) if isinstance(groups, list) else str(groups or ""),
        "mesh": "、".join(mesh) if isinstance(mesh, list) else str(mesh or ""),
        "url": m.get("url") or "",
        "route": dual_recall.ROUTE_MEDLINE,
        "total_parts": int(m.get("total_chunks") or 1),
        "lang": "zh",
    }


def load_chunks(path: str, limit: int = 0, min_len: int = 0) -> tuple:
    if not os.path.isfile(path):
        raise SystemExit(f"[错误] 分块文件不存在: {path}")
    records, skipped = [], 0
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                skipped += 1
                continue
            text = (rec.get("text") or "").strip()
            embed = (rec.get("embed_text") or "").strip() or text
            if not text or len(text) < min_len:
                skipped += 1
                continue
            rec["text"], rec["embed_text"] = text, embed
            records.append(rec)
            if limit and len(records) >= limit:
                break
    return records, skipped


def _write_shard(col, records: list, embed_fn, batch: int) -> int:
    """写入一片,返回成功条数。维度/数量不一致直接中止(避免写脏库)。"""
    done = 0
    for start in range(0, len(records), batch):
        chunk = records[start:start + batch]
        inputs = [r["embed_text"] for r in chunk]
        try:
            vectors = embed_fn(input=inputs)
        except Exception as e:  # noqa: BLE001
            raise SystemExit(
                f"\n[错误] 嵌入失败: {e}\n"
                f"       请确认 ollama 正在运行且已 pull 嵌入模型: "
                f"ollama pull {config.EMBEDDING_MODEL}"
            )
        if len(vectors) != len(chunk):
            raise SystemExit(f"\n[错误] 向量数不匹配: {len(vectors)} != {len(chunk)}")
        dims = {len(v) for v in vectors}
        if dims != {config.EMBEDDING_DIMENSION}:
            raise SystemExit(
                f"\n[错误] 向量维度 {sorted(dims)} 与 EMBEDDING_DIMENSION="
                f"{config.EMBEDDING_DIMENSION} 不一致(换嵌入模型必须重建全部集合)"
            )
        col.upsert(
            ids=[f"medline::{r.get('id')}" for r in chunk],
            documents=[r["text"] for r in chunk],
            embeddings=vectors,
            metadatas=[_meta_of(r) for r in chunk],
        )
        done += len(chunk)
    return done


def _warm_up(col, label: str) -> bool:
    """
    主动查一次,强制把 HNSW 图落盘。

    实测:写完到进程退出之间若没有读取,索引可能停在"只有 index_metadata.pickle"的半成品状态。
    分片后单片 ≤900 条本就稳定,预热是双保险。
    """
    for attempt in range(1, 6):
        try:
            col.query(query_texts=["发热咳嗽怎么处理"], n_results=1, include=["documents"])
            print(f"    {label} 索引预热成功（第 {attempt} 次查询）")
            return True
        except Exception as e:  # noqa: BLE001
            print(f"    {label} 索引预热 {attempt}/5 失败: {str(e)[:70]}")
            time.sleep(1.5)
    print(f"    [警告] {label} 索引预热未成功:该分片可能不可读,"
          f"请 --clean 后重跑(不要直接删 data/chroma_db)")
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description="MedlinePlus 中译分块 -> B 路向量库(分片)")
    ap.add_argument("--chunks", default=config.MEDLINE_CHUNKS_PATH)
    ap.add_argument("--batch", type=int, default=64)
    ap.add_argument("--shard-size", type=int, default=config.MEDLINE_SHARD_SIZE)
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条(冒烟用)")
    ap.add_argument("--min-len", type=int, default=0, help="正文短于此长度则跳过")
    ap.add_argument("--recreate", action="store_true", help="先删全部分片再建")
    ap.add_argument("--clean", action="store_true", help="只删除全部分片,不写入")
    ap.add_argument("--dry-run", action="store_true", help="只统计,不写库")
    args = ap.parse_args()

    print("=" * 78)
    print(f"EMBEDDING_MODEL = {config.EMBEDDING_MODEL} ({config.EMBEDDING_DIMENSION} 维)")
    print(f"分块文件        = {args.chunks}")
    print(f"目标集合        = {config.MEDLINE_COLLECTION}_1..N"
          f"（每片 ≤ {args.shard_size} 条）")
    print("=" * 78)

    records, skipped = load_chunks(args.chunks, args.limit, args.min_len)
    if not records:
        print("[错误] 没有可写入的分块")
        return 1

    lens = sorted(len(r["text"]) for r in records)
    topics = {r["metadata"].get("title") for r in records}
    print(f"待写入 {len(records)} 块 / {len(topics)} 主题   跳过 {skipped} 条")
    print(f"正文长度 最短 {lens[0]} / 中位 {lens[len(lens) // 2]} / 最长 {lens[-1]}"
          f"   （<80 字的短块 {sum(1 for x in lens if x < 80)} 条）")
    print(f"嵌入文本带主题名前缀: {sum(1 for r in records if r['embed_text'] != r['text'])}/{len(records)}")

    size = max(int(args.shard_size), 1)
    shards = [records[i:i + size] for i in range(0, len(records), size)]
    print(f"分片计划        = {len(shards)} 片，各片块数 {[len(s) for s in shards]}")
    if args.dry_run:
        print("[dry-run] 未写库")
        return 0

    knowledge_base.init_knowledge_base()
    client = knowledge_base.get_chroma_client()

    if args.clean:
        for name in dual_recall.list_shard_names(client):
            try:
                client.delete_collection(name)
                print(f"[clean] 已删除 {name}")
            except Exception as e:  # noqa: BLE001
                print(f"[clean] 删除 {name} 失败: {e}")
        return 0

    ef = knowledge_base.get_embedding_function()
    ok = True
    t0 = time.time()
    written = []

    for idx, chunk in enumerate(shards, 1):
        label = f"片{idx}"
        col = dual_recall.open_shard(idx, recreate=args.recreate)
        before = col.count()
        print(f"  [{label}] 写入前 {before} 条，本次 {len(chunk)} 条")
        n = _write_shard(col, chunk, ef, args.batch)
        ok = _warm_up(col, label) and ok
        written.append((dual_recall.shard_name(idx), col.count()))
        print(f"  [{label}] 完成 {n} 条，当前集合 {col.count()} 条"
              f"（累计 {time.time() - t0:.1f}s）")

    print("-" * 78)
    for name, cnt in written:
        print(f"  {name:<40} {cnt:>6} 条")
    total = sum(c for _, c in written)
    print(f"合计 {total} 条（本次写入 {sum(len(s) for s in shards)}，"
          f"耗时 {time.time() - t0:.1f}s）")
    if total < len(records):
        print("[警告] 合计小于本次写入数,可能有旧数据被覆盖或写入丢失")
    return 0 if ok else 3


if __name__ == "__main__":
    sys.exit(main())
