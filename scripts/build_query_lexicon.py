"""从 MedlinePlus 中文语料生成「病名别名 → 标准主题名」词典。

为什么用它:语料自带 506 条 `also_called`(别称)和 749 条 `see_refs`(参见词),
这是现成的**标准病名同义词表** —— 用户说「甲低」「血糖高」「老慢支」,都能对齐到
语料里真实存在的主题名,从而让 B 路(科普库)按主题名精确命中。

产出 `data/lexicon/disease_aliases.json`,与人工维护的 `query_lexicon.json` 分离:
- 人工词典管口语/错别字/缩写(会频繁改);
- 生成的病名词典随语料更新重建(不该手改)。

用法:
    .venv\\Scripts\\python.exe scripts/build_query_lexicon.py
    .venv\\Scripts\\python.exe scripts/build_query_lexicon.py --dry-run
"""

import argparse
import json
import os
import re
import sys
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

SOURCE = os.path.join(ROOT, "data", "knowledge", "zh", "knowledge_zh.jsonl")
OUT_DIR = os.path.join(ROOT, "data", "lexicon")
OUT_FILE = os.path.join(OUT_DIR, "disease_aliases.json")

# 泛词不算"病名别名":命中这些词不代表在说某个具体病
GENERIC = {
    "血压", "血糖", "症状", "治疗", "检查", "诊断", "药物", "疾病", "健康", "预防",
    "康复", "护理", "营养", "饮食", "运动", "儿童", "老年", "女性", "男性", "孕期",
    "手术", "疫苗", "感染", "疼痛", "发热", "疲劳", "急救", "监护",
}
# 别名长度上下限(过短易误命中,过长没用)
# 中文 2 字别名风险最高(「血液」→「ABO血型」这种会污染查询),故中文至少 3 字;
# 英文按整词匹配(见 query_rewrite),2 个字母的缩写可以保留。
MIN_LEN_CN, MIN_LEN_EN = 3, 2
MAX_LEN = 14
_EN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9\- ]{1,12}$")


def _clean(s: str) -> str:
    return re.sub(r"\s+", "", (s or "").strip())


def _add(table: dict, alias: str, title: str, origin: str) -> None:
    a = _clean(alias)
    if not a or len(a) > MAX_LEN:
        return
    is_ascii = bool(re.fullmatch(r"[A-Za-z0-9\- ]+", a))
    if len(a) < (MIN_LEN_EN if is_ascii else MIN_LEN_CN):
        return
    if a in GENERIC or a == title:
        return
    table[a].append((title, origin))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default=SOURCE)
    ap.add_argument("--out", default=OUT_FILE)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not os.path.isfile(args.source):
        raise SystemExit(f"[错误] 语料不存在: {args.source}")

    agg = defaultdict(list)
    titles = []
    n = 0
    for line in open(args.source, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        n += 1
        title = _clean(rec.get("title"))
        if not title:
            continue
        titles.append(title)

        # 主题名去掉括注后,本身也是一个常用说法(慢性阻塞性肺疾病（COPD）→ 慢性阻塞性肺疾病)
        stripped = re.sub(r"[（(].*?[)）]", "", title).strip()
        if stripped and stripped != title:
            _add(agg, stripped, title, "title_stripped")

        for a in rec.get("also_called") or []:
            _add(agg, a, title, "also_called")
        for a in rec.get("see_refs") or []:
            _add(agg, a, title, "see_refs")

        # 英文缩写/代号:只收全大写或含数字的短串(COPD/GERD/HIV/A1C),普通英文词不收
        for key in ("title_en",):
            en = (rec.get(key) or "").strip()
            if _EN_RE.match(en) and (en.isupper() or any(c.isdigit() for c in en)):
                _add(agg, en.lower(), title, "title_en")

    # 歧义处理:同一别名指向多个主题时,取最短标题(通常是更一般的那个主题),
    # 冲突明细写进产物,便于人工复核后覆盖。
    aliases, conflicts = {}, {}
    for alias, pairs in agg.items():
        uniq = sorted({t for t, _ in pairs}, key=lambda t: (len(t), t))
        if len(uniq) == 1:
            aliases[alias] = uniq[0]
        else:
            aliases[alias] = uniq[0]
            conflicts[alias] = uniq[:6]

    payload = {
        "meta": {
            "desc": "由 MedlinePlus 中译语料生成的病名别名表(勿手改,重跑脚本即可)",
            "source": os.path.relpath(args.source, ROOT).replace("\\", "/"),
            "records": n,
            "titles": len(titles),
            "aliases": len(aliases),
            "conflicts": len(conflicts),
        },
        # 主题名本身就是标准病名,单独列一份供检索侧直接识别("痛风""贫血""尿路感染")
        "titles": sorted(set(titles)),
        "aliases": dict(sorted(aliases.items())),
        "conflicts": dict(sorted(conflicts.items())),
    }

    print("=" * 74)
    print(f"语料 {n} 条 / 主题 {len(titles)} 个 -> 别名 {len(aliases)} 条"
          f"（有歧义 {len(conflicts)} 条，已取最短标题）")
    for sample in list(payload["aliases"].items())[:8]:
        print(f"  {sample[0]:<20} -> {sample[1]}")
    if args.dry_run:
        print("[dry-run] 未写文件")
        return 0

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"已写入 {args.out}（{os.path.getsize(args.out) / 1024:.1f} KB）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
