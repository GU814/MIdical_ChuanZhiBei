"""全量重建向量索引（切换嵌入模型时使用）。

为什么需要它：
- `reindex_knowledge.py` 只做 upsert。换嵌入模型后新旧向量维度不同（768 → 1024），
  upsert 会因维度冲突失败或留下脏数据。
- 直接删 `data/chroma_db` 虽然能重建 `medical_knowledge`，但会连带丢掉
  其他集合（`consultation_memory` 历史遗留数据、`drug_labels` 药品库等，不能丢）。

做法：
1. 备份整个 chroma 目录（默认开启）；
2. 读出目标集合的**全部原文与元数据**；
3. 删除并用当前 `EMBEDDING_MODEL` 重建集合；
4. 按原 id 回灌原文（向量重新生成）；
5. 校验条数与向量维度。

用法（项目根目录）：
    .venv\\Scripts\\python.exe rebuild_index.py                # 重建全部集合
    .venv\\Scripts\\python.exe rebuild_index.py --only medical_knowledge
    .venv\\Scripts\\python.exe rebuild_index.py --dry-run      # 只体检不动手
    .venv\\Scripts\\python.exe rebuild_index.py --no-backup
"""

import argparse
import os
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import chromadb  # noqa: E402

import config  # noqa: E402
import knowledge_base  # noqa: E402

BATCH = 16


def _vec_dim(col, name: str):
    """取一条向量看维度；集合为空或读取失败时返回 None。"""
    try:
        if col.count() == 0:
            return None
        got = col.get(include=["embeddings"], limit=1)
        embs = got.get("embeddings")
        if embs is None or len(embs) == 0:
            return None
        return len(embs[0])
    except Exception as e:
        print(f"  [warn] 读取 {name} 向量维度失败: {e}")
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default=None, help="只重建指定集合名")
    ap.add_argument("--dry-run", action="store_true", help="只体检,不修改")
    ap.add_argument("--no-backup", action="store_true", help="跳过目录备份(不推荐)")
    args = ap.parse_args()

    path = config.CHROMA_PATH
    model = config.EMBEDDING_MODEL
    want_dim = config.EMBEDDING_DIMENSION
    print("=" * 70)
    print(f"CHROMA_PATH        = {path}")
    print(f"EMBEDDING_MODEL    = {model}")
    print(f"EMBEDDING_DIMENSION= {want_dim}")
    print(f"EMBEDDING_API      = {config.EMBEDDING_API_BASE_URL}")
    print("=" * 70)

    if not os.path.isdir(path):
        print(f"目录不存在: {path}")
        return 1

    client = chromadb.PersistentClient(path=path)
    cols = [c if isinstance(c, str) else c.name for c in client.list_collections()]
    print(f"现有集合: {cols}")

    targets = [args.only] if args.only else cols
    missing = [t for t in targets if t not in cols]
    if missing:
        print(f"集合不存在: {missing}")
        return 1

    # ---- 体检 ----
    snapshot = {}
    print("\n[体检] 重建前")
    for name in targets:
        col = client.get_collection(name)
        dim = _vec_dim(col, name)
        snapshot[name] = col.count()
        flag = "" if dim == want_dim else "  <-- 维度与目标不一致"
        print(f"  {name:<22} 条数={col.count():<5} 向量维度={dim}{flag}")

    if args.dry_run:
        print("\n--dry-run: 未做任何修改。")
        return 0

    # ---- 备份 ----
    if not args.no_backup:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        bak = f"{path}.bak_{stamp}"
        print(f"\n[备份] {path} -> {bak}")
        try:
            shutil.copytree(path, bak)
            size = sum(os.path.getsize(os.path.join(r, f))
                       for r, _, fs in os.walk(bak) for f in fs)
            print(f"  备份完成, {size/1024/1024:.1f} MB")
        except Exception as e:
            print(f"  备份失败: {e}")
            print("  已中止(避免不可逆操作)。可用 --no-backup 跳过备份,但不推荐。")
            return 1

    # ---- 读出原文 ----
    payload = {}
    print("\n[读取] 待回灌原文")
    for name in targets:
        col = client.get_collection(name)
        got = col.get(include=["documents", "metadatas"])
        ids = got.get("ids") or []
        docs = got.get("documents") or []
        metas = got.get("metadatas") or []
        payload[name] = (ids, docs, metas)
        print(f"  {name:<22} 读到 {len(ids)} 条")

    # ---- 重建 + 回灌 ----
    ef = knowledge_base._get_embedding_function()
    print(f"\n[重建] embedding = {type(ef).__name__}")
    for name in targets:
        ids, docs, metas = payload[name]
        print(f"\n  -- {name}")
        try:
            client.delete_collection(name)
        except Exception as e:
            print(f"     删除失败: {e}")
            return 1
        col = client.create_collection(
            name=name, embedding_function=ef, metadata={"hnsw:space": "cosine"})

        if not ids:
            print("     集合原本为空,已重建为空集合")
            continue

        t0 = time.time()
        for i in range(0, len(ids), BATCH):
            col.add(ids=ids[i:i + BATCH],
                    documents=docs[i:i + BATCH],
                    metadatas=metas[i:i + BATCH])
            done = min(i + BATCH, len(ids))
            print(f"     {done}/{len(ids)} ...", end="\r")
        print(f"     回灌完成 {len(ids)} 条, 用时 {time.time()-t0:.1f}s")

    # ---- 校验 ----
    print("\n[校验] 重建后")
    ok = True
    for name in targets:
        col = client.get_collection(name)
        dim = _vec_dim(col, name)
        before = snapshot[name]
        after = col.count()
        same = (before == after)
        dim_ok = (dim == want_dim)
        ok = ok and same and dim_ok
        print(f"  {name:<22} 条数 {before} -> {after} {'OK' if same else 'MISMATCH'}"
              f" | 维度={dim} {'OK' if dim_ok else f'期望 {want_dim}'}")

    print("\n" + ("全部通过" if ok else "存在不一致,请检查"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
