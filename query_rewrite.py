"""查询改写:把口语化症状描述规范化为「标准症状名 + 标准病名」,并给出检索用查询串。

为什么需要
----------
口语与百科文本的相似度天然偏低。实测「一侧太阳穴一跳一跳地疼」对 MedlinePlus「偏头痛」
只有 0.49,过不了 0.55 的证据门槛 —— 不是知识库没有,而是**说法对不上**。
把话"翻译"成术语再检索,是提升召回性价比最高的一步(不用重训模型、不动索引)。

三层处理(全部确定性,毫秒级,不调 LLM)
------------------------------------
1. **症状规范化**:口语/俗称/同义/错别字 → 标准症状名
   「拉肚子」→腹泻、「喘不上气」→呼吸困难、「磁嗽」→咳嗽、「一跳一跳地疼」→搏动性头痛
2. **病名规范化**:简写/英文缩写/别名 → 标准病名(对齐语料里的主题名)
   「甲减」→甲状腺功能减退症、「慢阻肺」→慢性阻塞性肺疾病（COPD）、「腰突」→腰椎间盘突出
   别名来源两处:`data/lexicon/query_lexicon.json`(人工) +
   `data/lexicon/disease_aliases.json`(由 1017 条 MedlinePlus 主题的 also_called/see_refs 生成)
3. **疑似病名补齐**:症状组合命中规则时追加病名(如 尿频+尿痛 → 尿路感染),
   规则见 `disease_hints`,只在**全部条件满足**时触发,不做单症状推断。

输出两种查询串,供两路分别使用
------------------------------
- `canonical`:纯术语(如「尿痛 尿频 尿路感染」)-> 给 B 路科普库,百科文本吃术语
- `expanded` :原句 + 术语(如「小便刺痛、老想上厕所 尿痛 尿频 尿路感染」)
  -> 给 A 路精编库,保留口语语境的同时补充术语
原始语义不被丢弃:改写只做**追加与对齐**,不删改用户原话。
"""

import json
import logging
import os
import re
import time
import unicodedata
from dataclasses import dataclass, asdict
from functools import lru_cache
from typing import Dict, List, Optional, Tuple

import config

logger = logging.getLogger("query_rewrite")

KIND_SYMPTOM = "symptom"
KIND_DISEASE = "disease"

# 命中方式(写进 matches,便于排查"为什么改成了这个")
VIA_TITLE = "title"              # 本身就是标准主题名
VIA_ALIAS = "alias"              # 语料别名/参见词
VIA_SYMPTOM_ALIAS = "symptom"    # 人工症状词典
VIA_ABBREV = "abbrev"            # 人工缩写词典
VIA_TYPO = "typo"                # 拼音容错(错别字/同音字)
VIA_HINT = "hint"                # 症状组合推断的病名
VIA_FILLER = "filler"            # 去口语填充字后的隔字命中(「头很痛」-> 头痛)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9\-]+")
MAX_SCAN_LEN = 300  # 超长输入只扫前 300 字,防止病态耗时
# 含这些高频虚词/代词的窗口一律不做拼音容错(它们组合起来能"纠"成任何病名)
_TYPO_STOP_CHARS = set("的了吗呢吧啊呀哦嗯是在有和与就不都也很我你他她它们这那什么怎"
                       "能会要想说个一下到得地着过还又再才只太多少对给被把从让用")


class _Lexicon:
    """一次加载、进程内复用。改词典后调用 reload() 或重启进程。"""

    def __init__(self, alias_map: Dict[str, tuple], hints: List[dict],
                 canonical_fix: Dict[str, str], pinyin_buckets: Dict[int, Dict[str, tuple]],
                 stats: dict):
        self.alias_map = alias_map          # alias -> (canonical, kind, via)
        self.hints = hints
        self.canonical_fix = canonical_fix
        self.pinyin_buckets = pinyin_buckets
        self.stats = stats
        self.max_len = max((len(a) for a in alias_map), default=2)

    def fix(self, name: str) -> str:
        return self.canonical_fix.get(name, name)


_LEX: Optional[_Lexicon] = None


def _pinyin_sig(text: str) -> str:
    """无声调拼音签名(用于同音/近音容错)。pypinyin 缺失时返回空串,自动退化。"""
    try:
        from pypinyin import lazy_pinyin
    except Exception:  # noqa: BLE001
        return ""
    try:
        parts = lazy_pinyin(text, errors=lambda x: [x])
        return re.sub(r"[^a-z]", "", "".join(parts).lower())
    except Exception:  # noqa: BLE001
        return ""


def _read_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load(force: bool = False) -> _Lexicon:
    """加载(并缓存)词典。文件缺失时降级为空词典,改写退化为 no-op。"""
    global _LEX
    if _LEX is not None and not force:
        return _LEX

    lex_dir = getattr(config, "QUERY_LEXICON_DIR", os.path.join("data", "lexicon"))
    curated_path = os.path.join(lex_dir, "query_lexicon.json")
    generated_path = os.path.join(lex_dir, "disease_aliases.json")

    curated, generated = {}, {}
    try:
        curated = _read_json(curated_path)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[rewrite] 人工词典不可用({curated_path}): {e}")
    try:
        generated = _read_json(generated_path)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[rewrite] 病名别名词典不可用({generated_path}): {e}"
                       f"(可跑 scripts/build_query_lexicon.py 生成)")

    alias_map: Dict[str, tuple] = {}
    # ① 语料主题名(标准病名本身)
    for t in generated.get("titles") or []:
        alias_map[str(t)] = (str(t), KIND_DISEASE, VIA_TITLE)
    # ② 语料别名(别称/参见词)
    for a, t in (generated.get("aliases") or {}).items():
        alias_map.setdefault(str(a), (str(t), KIND_DISEASE, VIA_ALIAS))
    # ③ 人工词典优先级最高,允许覆盖生成结果
    for a, s in (curated.get("symptom_aliases") or {}).items():
        alias_map[str(a)] = (str(s), KIND_SYMPTOM, VIA_SYMPTOM_ALIAS)
    for a, s in (curated.get("abbrev_aliases") or {}).items():
        alias_map[str(a)] = (str(s), KIND_DISEASE, VIA_ABBREV)

    # 拼音容错索引:只给中文条目建,按字数分桶(错别字替换通常同字数)
    buckets: Dict[int, Dict[str, tuple]] = {}
    for alias, ent in alias_map.items():
        if not _CJK_RE.search(alias) or len(alias) < 2 or len(alias) > 6:
            continue
        sig = _pinyin_sig(alias)
        if not sig:
            break
        buckets.setdefault(len(alias), {})[sig] = (alias, ent)

    hints = curated.get("disease_hints") or []
    fix = curated.get("canonical_fix") or {}
    stats = {
        "aliases": len(alias_map),
        "titles": len(generated.get("titles") or []),
        "symptoms": len(curated.get("symptom_aliases") or {}),
        "abbrevs": len(curated.get("abbrev_aliases") or {}),
        "hints": len(hints),
        "pinyin": bool(buckets),
    }
    _LEX = _Lexicon(alias_map, hints, fix, buckets, stats)
    logger.info(f"[rewrite] 词典已加载: {stats}")
    return _LEX


def reload() -> _Lexicon:
    """强制重新加载词典(改 JSON 后 / 单测注入用)。"""
    return load(force=True)


# ==================== 文本规范化 ====================

def normalize(text: str) -> str:
    """全角转半角、英文小写、压缩空白、去零宽字符。保留原标点(句子边界有用)。"""
    s = unicodedata.normalize("NFKC", text or "")
    s = s.replace("\u200b", "").replace("\ufeff", "")
    s = re.sub(r"[ \t\u3000]+", " ", s)
    return s.strip()


def _boundary_ok(text: str, start: int, length: int, alias: str) -> bool:
    """英文别名必须整词命中(避免 'ad' 命中 'adult'/'load' 内部)。"""
    if not _ASCII_TOKEN_RE.fullmatch(alias):
        return True
    before = text[start - 1] if start > 0 else " "
    after = text[start + length] if start + length < len(text) else " "
    return not (_ASCII_TOKEN_RE.match(before) or _ASCII_TOKEN_RE.match(after))


@lru_cache(maxsize=512)
def _fuzzy_lookup(window: str) -> Optional[tuple]:
    """
    同字数、拼音相差 ≤1 的别名(错别字/同音字)。

    只查 2~4 字窗口,且必须满足**字面重合**要求,否则误伤极大:
    实测不加约束时「注意」被纠成「鼠疫」(zhuyi vs shuyi 只差 1 个拼音字母)、
    「近血」被纠成「贫血」—— 这类错误会直接把查询带偏。

    规则:2 字窗口至少 1 个字相同且同位置;≥3 字窗口至少 len-1 个字相同且同位置。
    「磁嗽→咳嗽」「心季→心悸」「胃馈疡→胃溃疡」都能过,「注意→鼠疫」过不了。

    pypinyin 缺失时 _pinyin_sig 返回空串 → 直接返回 None,功能退化但不报错。
    """
    lex = _LEX
    if lex is None or not lex.pinyin_buckets:
        return None
    if any(ch in _TYPO_STOP_CHARS for ch in window):
        return None
    bucket = lex.pinyin_buckets.get(len(window)) or {}
    if not bucket:
        return None
    sig = _pinyin_sig(window)
    if not sig:
        return None

    def _ok(alias: str) -> bool:
        same = sum(1 for a, b in zip(window, alias) if a == b)
        need = len(window) - 1 if len(window) >= 3 else 1
        return same >= need

    hit = bucket.get(sig)
    if hit and hit[0] != window and _ok(hit[0]):
        return hit
    # 二字窗口只接受**同音**(拼音完全一致);差一个字母的"近音"在 2 字上误伤太大
    # (实测「最近血糖」里的「近血」会被纠成「贫血」)。三字以上才放近音。
    if len(window) < 3:
        return None
    # 近音:签名等长且只差 1 个字符
    if len(bucket) > 1500:  # 桶过大时放弃近音匹配,避免拖慢请求
        return None
    for other_sig, ent in bucket.items():
        if len(other_sig) != len(sig):
            continue
        diff = sum(1 for a, b in zip(sig, other_sig) if a != b)
        if diff == 1 and _ok(ent[0]):
            return ent
    return None


def _scan_window(text: str, lex: _Lexicon, allow_typo: bool = True) -> List[tuple]:
    """
    在给定串上做「最长匹配 + 拼音容错」扫描，返回 [(start, length, match_dict), ...]。

    带位置是为了让压缩副本的命中能映射回用户原话（见 _scan）。
    """
    hits: List[tuple] = []
    i, n = 0, len(text)
    typo_budget = 3 if allow_typo else 0  # 容错命中最多 3 个,防止把整句"纠"成噪声

    while i < n:
        hit = None
        for length in range(min(lex.max_len, n - i), 1, -1):
            sub = text[i:i + length]
            ent = lex.alias_map.get(sub)
            if ent and _boundary_ok(text, i, length, sub):
                hit = (sub, length, ent, ent[2])
                break

        if hit is None and typo_budget and _CJK_RE.match(text[i]):
            for length in (4, 3, 2):
                if i + length > n:
                    continue
                window = text[i:i + length]
                if window in lex.alias_map:
                    continue
                fz = _fuzzy_lookup(window)
                if fz:
                    alias, ent = fz
                    # 纠错不改变标准术语,只记录"用户这边写法不同"
                    hit = (window, length, ent, VIA_TYPO)
                    typo_budget -= 1
                    break

        if hit:
            raw, length, ent, via = hit
            canonical, kind, _origin = ent
            hits.append((i, length, {
                "raw": raw,
                "standard": lex.fix(canonical),
                "kind": kind,
                "via": via,
            }))
            i += length
        else:
            i += 1
    return hits


# 口语里最常见的程度/语气插入字。只删这些**单字**,且累计删除数受
# QUERY_REWRITE_MAX_FILLER_GAP 约束,避免把相隔很远的字拼成假词。
# 刻意不含「不」(删掉会把「不舒服」反转成「舒服」)与「好」(可能是症状描述)。
_FILLER_CHARS = set("很挺太特总老就还又再才都也有点些地了着过更最蛮")


def _compact_filler(text: str) -> tuple:
    """去掉填充字,返回 (压缩串, 压缩下标 -> 原下标 映射)。"""
    chars, pos = [], []
    for i, ch in enumerate(text):
        if ch in _FILLER_CHARS:
            continue
        chars.append(ch)
        pos.append(i)
    return "".join(chars), pos


def _scan(text: str, lex: _Lexicon) -> List[dict]:
    """
    两遍扫描,返回命中列表(按出现顺序)。

    ① 原串:连续最长匹配 + 拼音容错(原有行为,完全保留);
    ② 压缩串:去掉口语填充字后再扫一遍,专治电话/语音里被修饰词打断的词典匹配。
       实测「头很痛,有什么办法缓解一下」在第①遍术语为空,连 term_hit 豁免的
       入场券都拿不到,直吐"知识库未覆盖";而打字的「头痛怎么缓解」能命中 3 条。
       这不是库里缺词(11-29 补别名的老办法无效),是匹配机制只认连续子串。

    第②遍的命中按位置映射回原句:raw 保留用户原话(含插入字)、via 标 filler 便于排查;
    跨度差(插入的填充字数)超过上限即丢弃;已在第①遍命中的标准术语不重复追加。
    """
    out = [m for _, _, m in _scan_window(text, lex)]
    if not getattr(config, "QUERY_REWRITE_FILLER_TOLERANCE", True):
        return out

    compact, pos_map = _compact_filler(text)
    if not compact or compact == text or len(pos_map) != len(compact):
        return out
    gap = max(0, int(getattr(config, "QUERY_REWRITE_MAX_FILLER_GAP", 2)))
    seen = {m["standard"] for m in out}

    # 压缩串上只做精确词典匹配,不再开拼音容错:叠加两种容错会显著放大误纠风险。
    for start, length, m in _scan_window(compact, lex, allow_typo=False):
        if m["standard"] in seen or start + length > len(pos_map):
            continue
        o_start = pos_map[start]
        o_end = pos_map[start + length - 1] + 1
        # 跨度差 = 被删掉的填充字数;过大说明是把相距很远的字硬拼成词,丢弃
        if (o_end - o_start) - length > gap:
            continue
        m = dict(m)
        m["raw"] = text[o_start:o_end]
        m["via"] = VIA_FILLER
        seen.add(m["standard"])
        out.append(m)
    return out


def _apply_hints(terms: set, lex: _Lexicon) -> List[dict]:
    """症状组合 → 疑似病名。all 全部满足、any 至少满足一个才触发。"""
    out = []
    for rule in lex.hints:
        all_of = rule.get("all") or []
        any_of = rule.get("any") or []
        disease = rule.get("disease")
        if not disease or not all_of:
            continue
        if not all(t in terms for t in all_of):
            continue
        if any_of and not any(t in terms for t in any_of):
            continue
        out.append({"raw": "+".join(all_of), "standard": lex.fix(disease),
                    "kind": KIND_DISEASE, "via": VIA_HINT})
    return out


# ==================== 对外接口 ====================

@dataclass
class RewriteResult:
    raw: str
    normalized: str
    symptoms: List[str]
    diseases: List[str]
    canonical: str
    expanded: str
    matches: List[dict]
    elapsed_ms: int = 0

    @property
    def has_terms(self) -> bool:
        return bool(self.canonical)

    def to_dict(self) -> dict:
        return asdict(self)


def rewrite(text: str, lex: Optional[_Lexicon] = None) -> RewriteResult:
    """
    对一句用户输入做规范化改写。永不抛异常:任何内部失败都退化为"原样返回"。
    """
    t0 = time.time()
    raw = (text or "").strip()
    if not raw:
        return RewriteResult(raw="", normalized="", symptoms=[], diseases=[],
                             canonical="", expanded="", matches=[], elapsed_ms=0)

    try:
        lex = lex or load()
        norm = normalize(raw)[:MAX_SCAN_LEN]
        matches = _scan(norm, lex)

        symptoms: List[str] = []
        diseases: List[str] = []
        seen = set()
        for m in matches:
            std, kind = m["standard"], m["kind"]
            if not std or std in seen:
                continue
            seen.add(std)
            (symptoms if kind == KIND_SYMPTOM else diseases).append(std)

        # 症状组合 → 疑似病名(补在已识别的病名之后)
        for m in _apply_hints(set(symptoms) | set(diseases), lex):
            if m["standard"] not in seen:
                seen.add(m["standard"])
                diseases.append(m["standard"])
                matches.append(m)

        max_sym = int(getattr(config, "QUERY_REWRITE_MAX_SYMPTOMS", 6))
        max_dis = int(getattr(config, "QUERY_REWRITE_MAX_DISEASES", 3))
        symptoms, diseases = symptoms[:max_sym], diseases[:max_dis]

        # canonical 先病名后症状:B 路按主题名检索,病名词最"值钱"
        ordered = diseases + symptoms
        canonical = " ".join(ordered)
        # 原句里已经出现过的术语不重复追加(避免 "高血压 ... 高血压")
        add = [t for t in ordered if t and t not in norm]
        expanded = raw if not add else f"{raw} {' '.join(add)}"

        return RewriteResult(
            raw=raw, normalized=norm, symptoms=symptoms, diseases=diseases,
            canonical=canonical, expanded=expanded, matches=matches,
            elapsed_ms=int((time.time() - t0) * 1000),
        )
    except Exception as e:  # noqa: BLE001 —— 改写失败绝不能影响检索主流程
        logger.warning(f"[rewrite] 改写异常,按原句检索: {e}")
        return RewriteResult(raw=raw, normalized=raw, symptoms=[], diseases=[],
                             canonical="", expanded=raw, matches=[], elapsed_ms=0)


def rewrite_for_search(text: str) -> Tuple[str, str, RewriteResult]:
    """
    检索侧便捷入口:返回 (给 A 路的 expanded, 给 B 路的 canonical, 完整结果)。
    开关关闭时两者都等于原句。
    """
    if not getattr(config, "ENABLE_QUERY_REWRITE", True):
        res = RewriteResult(raw=text, normalized=text, symptoms=[], diseases=[],
                            canonical="", expanded=text, matches=[])
        return text, text, res
    res = rewrite(text)
    return res.expanded or text, res.canonical or res.expanded or text, res
