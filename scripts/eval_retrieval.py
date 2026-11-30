"""检索质量评测（Hit@k / MRR / Precision@k）——用于回归与阈值标定。

为什么需要它：
- 检索层是 RAG 的瓶颈，换嵌入模型、改分块策略、调阈值都可能悄悄劣化召回。
- 本脚本用两组**带标注的患者式提问**做固定基准，改动前后跑一次即可对比。

两组用例：
- A 组（CASES）22 条，全部指向 `data/knowledge` 的精编库。作用是**回归守门**：
  加双路召回后 A 组指标不得下降（B 路不能把精编片段挤下去）。
- B 组（MEDLINE_CASES）12 条，全部指向 MedlinePlus 科普库，且刻意挑精编库
  **没有覆盖**的病种（带状疱疹/甲减/青光眼/肾结石…）。作用是**覆盖面验收**：
  单路时代这些查询应当零命中，双路后应当命中。
  查询句一律用患者口语（"背上起一串水疱还疼"），不用主题名，
  否则等于直接匹配标题，指标虚高。

指标定义（每条查询标注 1 个正确片段，故 P@k 上限为 1/k）：
- Hit@k：正确片段是否出现在前 k 条
- MRR  ：正确片段排名的倒数均值
- P@k  ：前 k 条中来自正确文档且章节匹配的比例

用法（项目根目录）：
    .venv\\Scripts\\python.exe scripts\\eval_retrieval.py                 # 单路基线
    .venv\\Scripts\\python.exe scripts\\eval_retrieval.py --dual          # 双路召回
    .venv\\Scripts\\python.exe scripts\\eval_retrieval.py --compare       # 并排对比
    .venv\\Scripts\\python.exe scripts\\eval_retrieval.py --topk 3 --verbose
"""

import argparse
import os
import statistics
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import config  # noqa: E402
import knowledge_base as kb  # noqa: E402

# (查询, 期望来源文档, 期望章节关键词)
CASES = [
    ("发烧39度一直不退怎么办", "常见症状自查与就医指引.md", "发热"),
    ("咳嗽咳痰两个星期了", "常见症状自查与就医指引.md", "咳嗽"),
    ("肚子疼得厉害是什么原因", "常见症状自查与就医指引.md", "腹痛"),
    ("身上起疹子很痒", "常见症状自查与就医指引.md", "皮疹"),
    ("最近总是心慌心跳快", "常见症状自查与就医指引.md", "心悸"),
    ("高血压平时怎么控制", "慢性病日常护理与随访.md", "高血压"),
    ("2型糖尿病饮食要注意什么", "慢性病日常护理与随访.md", "2 型糖尿病"),
    ("血脂高怎么办", "慢性病日常护理与随访.md", "高脂血症"),
    ("胃溃疡吃什么药", "消化系统疾病.md", "胃溃疡"),
    ("胆囊炎有什么症状", "消化系统疾病.md", "胆囊炎"),
    ("胃食管反流病怎么治疗", "消化系统疾病.md", "胃食管反流病"),
    ("脑卒中怎么早期识别", "神经系统疾病.md", "脑卒中"),
    ("帕金森病早期有什么表现", "神经系统疾病.md", "帕金森病"),
    ("腰椎间盘突出怎么治疗", "骨科与运动系统疾病.md", "腰椎间盘突出"),
    ("痛风发作怎么处理", "骨科与运动系统疾病.md", "痛风"),
    ("哮喘急性发作怎么办", "呼吸系统疾病.md", "支气管哮喘"),
    ("肺结核会传染吗", "呼吸系统疾病.md", "肺结核"),
    ("胸痛是不是心肌梗死", "急症初步识别与现场处理.md", "胸痛"),
    ("孩子高热惊厥怎么处理", "急症初步识别与现场处理.md", "高热"),
    ("检查报告单上的箭头看不懂", "就医过程与检查报告解读指引.md", "报告解读"),
    ("吃药吃多了怎么办", "常用药物与用药安全.md", "药物误服"),
    ("老年人用药要注意什么", "儿童与老年患者用药注意.md", "老年患者用药"),
]

# (查询, 期望 MedlinePlus 主题名) —— 期望来源 = f"MedlinePlus·{主题名}"
MEDLINE_CASES = [
    ("背上起一串水疱还特别疼", "带状疱疹"),
    ("总是怕冷、体重增加,是不是甲减", "甲状腺功能减退症"),
    ("最近总是睡不着,躺下就想事情", "失眠"),
    ("脸上反复长痘怎么处理", "痤疮"),
    ("眼睛胀痛,看灯光有光圈", "青光眼"),
    ("腰疼得厉害还带血尿", "肾结石"),
    ("蹲久了站起来头晕、脸色白", "贫血"),
    ("年纪大了骨密度低,怕骨折", "骨质疏松症"),
    ("小便刺痛、老想上厕所", "尿路感染"),
    ("一侧太阳穴一跳一跳地疼", "偏头痛"),
    ("身上起红疹,越挠越痒", "湿疹"),
    ("心情低落,对什么都没兴趣", "抑郁症"),
]


def _is_hit(item: dict, exp_src: str, exp_sec: str) -> bool:
    src = item.get("source") or ""
    sec = (item.get("metadata") or {}).get("section") or ""
    if src != exp_src:
        return False
    return (exp_sec in sec) if exp_sec else True


def evaluate(cases, fetch, topk: int, verbose: bool = False) -> dict:
    """在给定用例上跑一遍检索,返回指标字典。fetch(query) -> 结果列表(已排序)。"""
    h1 = h3 = hk = 0
    rr = 0.0
    precs, nrets, pos_scores, neg_scores = [], [], [], []
    misses = []

    for case in cases:
        q, exp_src = case[0], case[1]
        exp_sec = case[2] if len(case) > 2 else ""
        try:
            res = fetch(q) or []
        except Exception as e:  # noqa: BLE001 —— 单条失败不该中断整轮评测
            print(f"  [警告] 查询失败 {q}: {e}")
            res = []
        res = res[:topk]
        nret = len(res)
        nrets.append(nret)
        rank, correct = None, 0
        for i, r in enumerate(res, 1):
            if _is_hit(r, exp_src, exp_sec):
                correct += 1
                if rank is None:
                    rank = i
                    pos_scores.append(float(r.get("relevance_score") or 0))
            else:
                neg_scores.append(float(r.get("relevance_score") or 0))
        precs.append(correct / nret if nret else 0.0)
        if rank:
            h1 += rank == 1
            h3 += rank <= 3
            hk += rank <= topk
            rr += 1.0 / rank
        else:
            misses.append((q, exp_src))
        if verbose:
            print(f"  {q:<28} 排名={rank or '未命中':<7} 返回={nret} 精确率={precs[-1]:.2f}")

    n = len(cases)
    return {
        "n": n,
        "hit1": h1 / n,
        "hit3": h3 / n,
        "hitk": hk / n,
        "mrr": rr / n,
        "prec": statistics.mean(precs) if precs else 0.0,
        "avg_n": statistics.mean(nrets) if nrets else 0.0,
        "pos_min": min(pos_scores) if pos_scores else None,
        "neg_max": max(neg_scores) if neg_scores else None,
        "misses": misses,
    }


def report(name: str, m: dict, topk: int) -> None:
    print(f"\n【{name}】n={m['n']}")
    print(f"  Hit@1            = {m['hit1'] * 100:5.1f}%")
    print(f"  Hit@3            = {m['hit3'] * 100:5.1f}%")
    print(f"  Hit@{topk} (召回率)   = {m['hitk'] * 100:5.1f}%")
    print(f"  MRR              = {m['mrr']:.3f}")
    print(f"  Precision@{topk} 均值 = {m['prec']:.3f}（1 个相关片段时上限 {1 / topk:.2f}）")
    print(f"  平均返回条数     = {m['avg_n']:.2f}")
    if m["pos_min"] is not None:
        print(f"  命中片段相似度   = 最低 {m['pos_min']:.3f}")
    if m["neg_max"] is not None:
        print(f"  未命中片段相似度 = 最高 {m['neg_max']:.3f}")
    if m["pos_min"] is not None and m["neg_max"] is not None:
        lo, hi = m["neg_max"], m["pos_min"]
        print(f"  → 建议证据门槛取 ({lo:.2f}, {hi:.2f}) 之间"
              f"{'（区间有效）' if hi > lo else '（区间重叠，阈值无法完美分离）'}")
    if m["misses"]:
        shown = "；".join(f"{q}→{s}" for q, s in m["misses"][:4])
        print(f"  未命中示例       = {shown}")


def _dual_fetcher(topk: int, rewrite: bool = False):
    """
    构造双路召回取数函数。

    rewrite=True 时按**生产口径**改写:原句给 A 路(保留口语语境)、纯术语给 B 路。
    strong_hit 短语一律从原句抽(与 react/tools._kb_search 一致)——
    改写追加的术语不该抢"用户点名实体"的置顶权。
    """
    import dual_recall
    import query_rewrite
    from react import tools as react_tools

    stats_acc = {"core": 0, "medline": 0, "rewritten": 0}

    def fetch(query: str) -> list:
        if rewrite:
            core_q, med_q, rw = query_rewrite.rewrite_for_search(query)
            stats_acc["rewritten"] += 1 if rw.has_terms else 0
        else:
            core_q = med_q = query
        pid4 = react_tools._query_phrases(query, 4)
        pid5 = react_tools._query_phrases(query, 5)
        fused, stats = dual_recall.dual_search(
            core_q,
            per_route_n=config.DUAL_RECALL_PER_ROUTE,
            rerank=lambda text: react_tools._phrase_bonus(text, pid4, pid5),
            top_k=topk,
            medline_query=med_q,
        )
        stats_acc["core"] += stats["core"]
        stats_acc["medline"] += stats["medline"]
        return fused

    fetch.stats = stats_acc  # type: ignore[attr-defined]
    return fetch


def _single_fetcher(topk: int):
    """
    构造单路基线取数函数:复刻生产路径 `_kb_search_single` 的召回与重排,
    但**不套证据门槛**(评的是检索排序,门槛是下游防幻觉的闸)。

    为什么不直接用 `kb.search`:它只取 top_k*2 条候选、且先按 distance≤0.6 砍一刀,
    与生产路径(probe 100 条 + 短语重排)不是同一套机制。
    拿它当基线会得出"双路让 Hit@1 从 100% 掉到 90.9%"的假结论 ——
    实际是两条基线口径不同,不是召回退化。
    """
    from react import tools as react_tools

    ctx = react_tools.ToolContext()
    n = max(topk * 6, 100)

    def fetch(query: str) -> list:
        pid4 = react_tools._query_phrases(query, 4)
        pid5 = react_tools._query_phrases(query, 5)
        items = react_tools._kb_search_resilient(query, n, ctx, wide_n=n) or []
        for it in items:
            bonus, strong = react_tools._phrase_bonus(it.get("text") or "", pid4, pid5)
            it["strong_hit"] = strong
            it["_order"] = float(it.get("relevance_score") or 0.0) + bonus
        items.sort(key=lambda x: (not x.get("strong_hit"), -x["_order"]))
        return items

    return fetch


# 查询改写验收:输入是患者口语(含错别字/简写/俗称),期望是规范后的标准术语。
# 判据是「期望术语是否出现在 canonical 里」—— 只看改写层,不掺检索。
REWRITE_CASES = [
    ("一侧太阳穴一跳一跳地疼", ["偏头痛"]),
    ("小便刺痛、老想上厕所", ["尿路感染"]),
    ("蹲久了站起来头晕、脸色白", ["贫血"]),
    ("心情低落，对什么都没兴趣", ["抑郁症"]),
    ("肚子疼还拉肚子", ["腹痛", "腹泻"]),
    # 「心口窝」按临床解剖是剑突下/上腹部,规范为上腹痛(不是胸痛)
    ("心口窝疼，反酸烧心", ["上腹痛", "烧心"]),
    ("晚上睡不着，翻来覆去", ["失眠"]),
    ("嗓子疼还流鼻涕", ["咽痛", "鼻溢"]),
    ("喘不上气，晚上躺不平", ["呼吸困难"]),
    ("腿肿了按下去一个坑", ["水肿"]),
    ("孩子发烧抽风了", ["发热", "抽搐"]),
    ("我磁嗽好几天了，痰还多", ["咳嗽"]),
    ("胃馈疡老不好", ["胃溃疡"]),
    ("糖料病能不能吃水果", ["糖尿病"]),
    ("甲减要注意什么", ["甲状腺功能减退症"]),
    ("慢阻肺能治好吗", ["慢性阻塞性肺疾病"]),
    ("腰突疼得厉害", ["腰椎间盘突出"]),
    ("老慢支一到冬天就犯", ["慢性支气管炎"]),
    ("心季、喘不上气", ["心悸", "呼吸困难"]),
    ("最近血糖高，还老想喝水", ["高血糖", "口渴"]),
]


def eval_rewrite(verbose: bool = False) -> dict:
    """只评改写层:期望术语是否出现在 canonical 里。"""
    import query_rewrite

    ok = 0
    rows = []
    for text, expects in REWRITE_CASES:
        try:
            r = query_rewrite.rewrite(text)
            hit = all(e in r.canonical for e in expects)
            rows.append((text, r.canonical, hit, [(m["raw"], m["standard"], m["via"])
                                                  for m in r.matches]))
        except Exception as e:  # noqa: BLE001
            rows.append((text, f"<异常 {e}>", False, []))
        ok += rows[-1][2]

    n = len(rows)
    print(f"\n【C 组 · 查询改写准确率】n={n}")
    if verbose:
        for text, canonical, hit, ms in rows:
            print(f"  {'✓' if hit else '✗'} {text:<22} -> {canonical or '(无命中)'}")
            if ms:
                print(f"      {'; '.join(f'{a}->{b}({v})' for a, b, v in ms[:5])}")
    print(f"  改写准确率 = {ok}/{n} = {ok / n * 100:.1f}%")
    return {"n": n, "acc": ok / n}


def _compact(name: str, m: dict) -> None:
    print(f"  {name:<26} Hit@1 {m['hit1'] * 100:5.1f}%   Hit@3 {m['hit3'] * 100:5.1f}%   "
          f"Hit@5 {m['hitk'] * 100:5.1f}%   MRR {m['mrr']:.3f}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--topk", type=int, default=5)
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--dual", action="store_true", help="用双路召回(+改写)评测")
    ap.add_argument("--compare", action="store_true", help="单路 / 双路 / 双路+改写 并排对比")
    ap.add_argument("--rewrite-only", action="store_true", help="只跑改写层验收")
    args = ap.parse_args()

    kb.init_knowledge_base()
    total = kb.get_collection().count()

    dual_total = None
    if args.dual or args.compare:
        import dual_recall
        try:
            dual_total = dual_recall.medline_count()
        except Exception as e:  # noqa: BLE001
            print(f"[警告] B 路集合不可用: {e}")

    print("=" * 78)
    print(f"EMBEDDING_MODEL = {config.EMBEDDING_MODEL} ({config.EMBEDDING_DIMENSION} 维)")
    print(f"A 路片段数      = {total}（medical_knowledge）")
    if dual_total is not None:
        print(f"B 路片段数      = {dual_total}（{config.MEDLINE_COLLECTION}_N）")
    print(f"检索 top_k      = {args.topk}")
    print(f"单路阈值        = distance ≤ {kb.RELEVANCE_THRESHOLD}"
          f"（等价相似度 ≥ {1 - kb.RELEVANCE_THRESHOLD:.2f}）")
    print(f"双路阈值        = 精编库 ≥ {config.REACT_MIN_SCORE} / 科普库 ≥ "
          f"{config.DUAL_RECALL_MEDLINE_MIN_SCORE}")
    print(f"查询改写        = {'开' if config.ENABLE_QUERY_REWRITE else '关'}")
    print("=" * 78)

    if args.rewrite_only:
        eval_rewrite(True)
        return 0

    single = _single_fetcher(args.topk)

    # MEDLINE_CASES 只写主题名,这里补上来源前缀,与 `_is_hit` 的"来源+章节"判据对齐。
    # (曾经漏掉这一步,导致 B 组恒为 0% —— 判据永远不等,不是召回失败。)
    medline_cases = [(q, f"MedlinePlus·{t}", t) for q, t in MEDLINE_CASES]

    if args.compare:
        dual_raw = _dual_fetcher(args.topk, rewrite=False)
        dual_rw = _dual_fetcher(args.topk, rewrite=True)
        for group, cases in (("A 组 · 精编库回归（22 条问诊查询）", CASES),
                             ("B 组 · 覆盖面（12 条精编库未覆盖病种）", medline_cases)):
            print(f"\n【{group}】")
            _compact("单路（精编库）", evaluate(cases, single, args.topk, args.verbose))
            _compact("双路（不改写）", evaluate(cases, dual_raw, args.topk))
            _compact("双路 + 查询改写", evaluate(cases, dual_rw, args.topk, args.verbose))
        print("\n  说明：Hit@1 是「标注的精编片段是否排第 1」；科普库同主题片段相似度更高时"
              "它排第 1 属合理，关键看 A 组 Hit@3 是否守住。")
        eval_rewrite(args.verbose)
        print(f"\n  改写覆盖：{dual_rw.stats['rewritten']}/{len(CASES) + len(MEDLINE_CASES)} "
              f"条查询产出标准术语")
        return 0

    if args.dual:
        dfetch = _dual_fetcher(args.topk, rewrite=True)
        report("A 组 · 双路 + 改写（精编库回归）",
               evaluate(CASES, dfetch, args.topk, args.verbose), args.topk)
        report("B 组 · 双路 + 改写（MedlinePlus 覆盖）",
               evaluate(medline_cases, dfetch, args.topk, args.verbose), args.topk)
        eval_rewrite(args.verbose)
        return 0

    report("A 组 · 单路（基线）", evaluate(CASES, single, args.topk, args.verbose), args.topk)
    return 0


if __name__ == "__main__":
    sys.exit(main())
