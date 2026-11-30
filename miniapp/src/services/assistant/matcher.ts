/**
 * L1 规则匹配(以及 L2 兜底的调度)。
 *
 * 打分口径(与 docs/语音精灵与紧急求助设计说明.md 一致):
 *   精确相等        → 1.00
 *   句式正则命中     → 0.90
 *   关键词命中       → 0.60 + min(0.30, 0.10×命中数 + 0.02×最长词长度)
 *   槽位齐全        → +0.05(缺失 -0.15)
 *   当前页面相符     → +0.06(**只加分,不单独构成命中**)
 *
 * 为什么关键词基数是 0.60 而不是更低:语音命令大多是短句("看报告""改昵称"),
 * 只命中一个关键词时 base≈0.74,加上页面加成就能过 0.80 直接执行;
 * 若压到 0.55,几乎所有日常说法都会掉进"先确认"区间,浮球会显得很啰嗦。
 *
 * 判定:
 *   ≥0.80 → 直接执行
 *   0.60~0.80 → 先确认(问一句"你是想…吗")
 *   <0.60 → 交 L2
 *   前二名差 <0.05 且都 ≥0.60 → 交 L2(避免"打开记录/打开报告"互抢)
 */

import { askCommand } from './api';
import { normalize, stripWake } from './normalize';
import { extractSlots } from './slots';
import { allIntents, getIntent } from './registry';
import type { IntentDef, IntentMatch, PageKey, Slots } from './types';

export const EXECUTE_THRESHOLD = 0.8;
export const CONFIRM_THRESHOLD = 0.6;
/** 两条候选过于接近时不猜,直接交给模型 */
const AMBIGUOUS_GAP = 0.05;

/**
 * "查我自己的位置"的确定性护栏。
 *
 * 为什么需要它:曾经 `location.current` 只认 3 个关键词,少一个字("我在哪")
 * 就落到兜底 `consult.ask`,用户说定位却被送进咨询界面。这里在 L1/L2/兜底
 * 三层之前先拦一道:只要是"自己的位置",一律按 location.current 执行,
 * 不再给模型或兜底逻辑改写机会。
 */
const LOCATION_WORDS = /定位|当前位置|现在的位置|我现在位置|我的位置|所在位置|我在哪|我在哪儿/;
// 明确"把位置发给别人/求助"的不算自查位置,交给 emergency.notify
const LOCATION_SHARE = /位置发给|把.{0,4}位置发给|发给.{0,6}(家人|家属|儿子|女儿|爸爸|妈妈|亲友)|通知.{0,6}(家人|家属|儿子|女儿|爸爸|妈妈)|告诉.{0,6}(家人|家属|儿子|女儿|爸爸|妈妈)|求助|救护车|120|急救/;

export function isCurrentLocationRequest(text: string): boolean {
  const norm = normalize(text || '');
  return !!norm && LOCATION_WORDS.test(norm) && !LOCATION_SHARE.test(norm);
}

/**
 * "查看咨询记录"的确定性护栏(与后端 assistant_service.py::is_consult_records_request 同口径)。
 *
 * 这句话同时含"咨询"和"记录":L1 里 nav.consult / nav.records 得分很接近,
 * 千问也容易判成 nav.consult —— 用户要看记录却被送进问诊页。
 * 因此只要明确说了"咨询记录/问诊记录/咨询历史",一律锁定 nav.consultRecords。
 */
const CONSULT_RECORDS_WORDS =
  /咨询记录|问诊记录|咨询历史|历史咨询|咨询过的记录|我的咨询|看过的咨询/;
const NEW_CONSULT_WORDS = /我要咨询|开始问诊|开始咨询|重新问诊|新建问诊|找医生看病/;

export function isConsultRecordsRequest(text: string): boolean {
  const norm = normalize(text || '');
  return !!norm && CONSULT_RECORDS_WORDS.test(norm) && !NEW_CONSULT_WORDS.test(norm);
}

/** 最近命中过的意图(供 L2 做指代消解,不进 storage,进程级即可) */
const recent: string[] = [];

export function rememberIntent(id: string): void {
  if (!id) return;
  recent.unshift(id);
  recent.splice(5);
}

export function recentIntents(): string[] {
  return recent.slice();
}

function scoreOf(def: IntentDef, norm: string, slots: Slots, page?: PageKey): number {
  let base = 0;
  let matched = false;

  if (def.exact && def.exact.some((e) => norm === e)) {
    base = 1.0;
    matched = true;
  } else if (def.patterns && def.patterns.some((re) => re.test(norm))) {
    base = 0.9;
    matched = true;
  } else if (def.keywords.length) {
    const hits = def.keywords.filter((k) => k && norm.includes(k));
    if (hits.length) {
      const longest = hits.reduce((m, h) => Math.max(m, h.length), 0);
      base = 0.6 + Math.min(0.3, 0.1 * hits.length + 0.02 * longest);
      matched = true;
    }
  }

  // 页面加成**不能**把零命中变成命中,否则在记录页说任何话都会"打开记录"
  if (!matched) return 0;

  if (def.requiredSlots && def.requiredSlots.length) {
    const ok = def.requiredSlots.every((s) => slots[s] != null && slots[s] !== '');
    base += ok ? 0.05 : -0.15;
  }
  if (page && def.pages && def.pages.includes(page)) base += 0.06;

  return Math.min(1, Math.max(0, base));
}

interface Scored {
  def: IntentDef;
  score: number;
}

function rank(norm: string, slots: Slots, page?: PageKey): Scored[] {
  return allIntents()
    .map((def) => ({ def, score: scoreOf(def, norm, slots, page) }))
    .filter((x) => x.score > 0)
    .sort((a, b) => b.score - a.score || (b.def.priority || 0) - (a.def.priority || 0));
}

/** 纯规则匹配,不触网。同步、<5ms。 */
export function matchByRule(rawInput: string, page?: PageKey, wokenOverride?: boolean): IntentMatch {
  const { text, woken } = stripWake(rawInput);
  const isWoken = wokenOverride === undefined ? woken : wokenOverride;
  const raw = text || rawInput;

  // 只说了"你好小医"没有正文
  if (!raw.trim()) {
    const wake = getIntent('assistant.wake');
    return {
      intent: isWoken ? wake : null,
      slots: {},
      confidence: isWoken ? 1 : 0,
      matchedBy: 'rule',
      raw: '',
      woken: isWoken,
    };
  }

  const norm = normalize(raw);
  const slots = extractSlots(norm, raw);
  const ranked = rank(norm, slots, page);

  if (!ranked.length) {
    return { intent: null, slots, confidence: 0, matchedBy: 'rule', raw, woken: isWoken };
  }

  const top = ranked[0];
  const second = ranked[1];

  // 两个候选咬得太近 → 不猜
  if (second && top.score >= CONFIRM_THRESHOLD && second.score >= CONFIRM_THRESHOLD
      && top.score - second.score < AMBIGUOUS_GAP) {
    return { intent: null, slots, confidence: Math.max(0, top.score - 0.1), matchedBy: 'rule', raw, woken: isWoken };
  }

  return {
    intent: top.def,
    slots,
    confidence: top.score,
    matchedBy: 'rule',
    raw,
    woken: isWoken,
  };
}

/**
 * 完整解析:L1 → 确定性护栏 → L2(千问) → 页面级纠偏 → 不跳页兜底。
 *
 * 兜底策略:`assistant.unknown`(route=none)。历史实现兜到 `consult.ask`,
 * 导致"模型没认出来"就被送进问诊页 —— 与"匹配失败不得误跳转"冲突。
 * 只有一种例外:当前就在问诊页、且用户没有主动唤醒(直接说话=症状口述),
 * 此时保持原行为把文本送进当前输入框,不构成跨页跳转。
 *
 * @param wokenOverride 点击精灵/语音口令已唤醒时传 true。唤醒后的话不是"页面上的
 *   随意自言自语",因此不能再走问诊页症状兜底。
 */
export async function resolveIntent(
  rawInput: string,
  page?: PageKey,
  wokenOverride?: boolean,
): Promise<IntentMatch> {
  const rule = matchByRule(rawInput, page, wokenOverride);
  const { woken: voiceWoken } = stripWake(rawInput);
  const woken = wokenOverride === undefined ? voiceWoken : wokenOverride || voiceWoken;

  // 定位请求硬护栏:必须早于"问诊页症状兜底"和 L2,否则任何漏命中都会
  // 被 `consult.ask` 吞掉,表现为"说了定位却进了咨询界面"。
  if (isCurrentLocationRequest(rule.raw)) {
    const locate = getIntent('location.current');
    if (locate) {
      return {
        intent: locate,
        slots: rule.slots,
        confidence: Math.max(rule.confidence, 0.9),
        matchedBy: 'rule',
        raw: rule.raw,
        woken,
      };
    }
  }

  // 咨询记录硬护栏:早于 L1 执行 / L2,保证"咨询记录"必定落在记录页。
  if (isConsultRecordsRequest(rule.raw)) {
    const records = getIntent('nav.consultRecords');
    if (records) {
      return {
        intent: records,
        slots: rule.slots,
        confidence: Math.max(rule.confidence, 0.9),
        matchedBy: 'rule',
        raw: rule.raw,
        woken,
      };
    }
  }

  if (rule.intent && rule.confidence >= EXECUTE_THRESHOLD) return rule;

  // 问诊页 + 没唤醒 → 一定是症状描述,绝不能被意图引擎吞掉
  // (定位/咨询记录已在上面拦下,不会被这一条误伤)
  if (page === 'pages/consult/index' && !woken && rule.raw.trim()) {
    const ask = getIntent('consult.ask');
    if (ask) {
      return {
        intent: ask,
        slots: { ...rule.slots, text: rule.raw },
        confidence: 1,
        matchedBy: 'rule',
        raw: rule.raw,
        woken: false,
      };
    }
  }

  // 已确定要执行(含危险动作)就别再花 2.5s 去问模型
  if (rule.intent && rule.confidence >= CONFIRM_THRESHOLD) return rule;

  const res = await askCommand(rule.raw, page || '', recentIntents());
  if (res && res.intent) {
    // 千问已调用,但结果要与确定性页面规则对账:规则冲突时以规则为准。
    let intentId = res.intent;
    let corrected = false;
    if (isConsultRecordsRequest(rule.raw) && intentId !== 'nav.consultRecords') {
      intentId = 'nav.consultRecords';
      corrected = true;
    }
    if (isCurrentLocationRequest(rule.raw) && intentId !== 'location.current') {
      intentId = 'location.current';
      corrected = true;
    }
    const def = getIntent(intentId);
    if (def) {
      return {
        intent: def,
        slots: { ...rule.slots, ...res.slots },
        confidence: corrected
          ? Math.max(Number(res.confidence) || 0, 0.9)
          : Math.max(rule.confidence, Number(res.confidence) || 0),
        matchedBy: corrected || res.source === 'rule' ? 'rule' : 'llm',
        raw: rule.raw,
        woken,
      };
    }
  }

  // L2 也拿不到 → 只提示"没听懂",不跳页。
  // 置信度写 1:unknown 是确定的失败结论,不是"不确定的导航",避免被 needsConfirm 拦成确认框。
  const fallback = getIntent('assistant.unknown');
  if (fallback && rule.raw.trim()) {
    return {
      intent: fallback,
      slots: { ...rule.slots, text: rule.raw },
      confidence: 1,
      matchedBy: 'fallback',
      raw: rule.raw,
      woken,
    };
  }

  return { ...rule, matchedBy: 'fallback' };
}
