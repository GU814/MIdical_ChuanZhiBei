/**
 * 语音文本归一化。
 *
 * 为什么值得单独一层:
 * ASR 回来的文本几乎不会是我们写在 exact 里的那种"标准句"。实测高频差异:
 *   全角标点("你好，小医。")、中文数字("打开第三条")、同音错字("病例"→"病历")、
 *   繁简混用("記錄")、多余语气词("嗯……那个……打开记录吧")。
 * 不归一化就得给每种写法都写一条 exact,规则表会爆炸。
 *
 * 铁律:normalize 的结果**只用于匹配**,不得用于业务(喂给问诊的永远是 raw)。
 */

/** 中文数字(仅覆盖"第 N 条"这类量词场景) */
const CN_DIGITS: Record<string, number> = {
  零: 0, 一: 1, 二: 2, 两: 2, 三: 3, 四: 4, 五: 5, 六: 6, 七: 7, 八: 8, 九: 9, 十: 10,
};

/** 繁 -> 简:只收语音场景会出现的字,不做通用转换(通用表太大且易误伤) */
const TRAD_MAP: Record<string, string> = {
  醫: '医', 記: '记', 錄: '录', 診: '诊', 療: '疗', 藥: '药', 歷: '历',
  護: '护', 個: '个', 這: '这', 說: '说', 話: '话', 麼: '么', 開: '开', 關: '关',
  緊: '紧', 聯: '联', 繫: '系', 幫: '帮', 點: '点', 號: '号', 電: '电',
  頁: '页', 資: '资', 隱: '隐', 設: '设',
  詢: '询', 問: '问', 檢: '检', 報: '报', 刪: '删',
};

/** 同音/近音纠正:只收"会被路由器误判"的高频词,不做通用拼音容错(会误伤症状描述) */
const HOMOPHONE: Array<[RegExp, string]> = [
  [/病例/g, '病历'],
  [/病厉/g, '病历'],
  [/记路/g, '记录'],
  [/记陸/g, '记录'],
  [/付近/g, '附近'],
  [/支询/g, '咨询'],
  [/咨寻/g, '咨询'],
  [/咨洵/g, '咨询'],
  [/倒出/g, '导出'],
  [/倒出pdf/gi, '导出pdf'],
  [/tob|退避|推比/g, 'pdf'],
  [/家庭成圆/g, '家庭成员'],
  [/加人/g, '家人'],
  [/极救|急就|就急/g, '急救'],
];

const WAKE_RE =
  /^(?:你好|您好|嗨|喂|哈喽)?[\s,，、。.!！~～]*(?:小医|小依|小易|小艺|晓医|小伊)(?:小医|小依)?[\s,，、。.!！~～]*/;

/** 唤醒词检测。命中即剥离,后续匹配只看剩下的部分。 */
export function stripWake(raw: string): { text: string; woken: boolean } {
  const src = (raw || '').trim();
  if (!src) return { text: '', woken: false };
  const m = WAKE_RE.exec(src);
  if (!m) return { text: src, woken: false };
  return { text: src.slice(m[0].length).trim(), woken: true };
}

/** 全角 -> 半角(数字/字母/常见标点) */
function toHalfWidth(s: string): string {
  return s.replace(/[\uFF01-\uFF5E]/g, (ch) =>
    String.fromCharCode(ch.charCodeAt(0) - 0xfee0),
  );
}

/** 中文数字串 -> 阿拉伯数字(支持 十/十一/二十三) */
export function cnToNumber(s: string): number | null {
  if (!s) return null;
  if (/^\d+$/.test(s)) return parseInt(s, 10);
  if (s.length === 1) return CN_DIGITS[s] ?? null;
  const idx = s.indexOf('十');
  if (idx >= 0) {
    const tens = idx === 0 ? 1 : CN_DIGITS[s.slice(0, idx)] ?? 0;
    const ones = idx === s.length - 1 ? 0 : CN_DIGITS[s.slice(idx + 1)] ?? 0;
    return tens * 10 + ones;
  }
  return null;
}

/**
 * 归一到"可匹配形态":小写、去标点空格、繁转简、同音纠正。
 * 注意:会丢掉语气词以外的信息(标点),所以不要拿它当展示文本。
 */
export function normalize(raw: string): string {
  let s = toHalfWidth(String(raw || '')).toLowerCase();
  s = s.replace(/[\u3000-\u303f\uFF00-\uFFEF]/g, '');
  // 常见语气/停顿词:不影响语义,但会让 exact 匹配失败
  s = s.replace(/(嗯|呃|额|那个|然后|就是|吧|呢|啊|呀|哈|哦|诶)+/g, '');
  s = s.split('').map((ch) => TRAD_MAP[ch] ?? ch).join('');
  s = s.replace(/[^\u4e00-\u9fa5a-z0-9]/g, '');
  for (const [re, to] of HOMOPHONE) {
    s = s.replace(re, to);
  }
  return s;
}

/**
 * 把「第N条」里的中文数字换成阿拉伯数字,返回新文本与解析出的序号。
 * 单独抽出来是因为 slots.ts 与 matcher.ts 都要用。
 */
export function extractIndex(text: string): { text: string; index?: number } {
  const re = /第([零一二两三四五六七八九十\d]+)(?:条|个|份|次|篇)/;
  const m = re.exec(text);
  if (!m) return { text };
  const n = cnToNumber(m[1]);
  if (n == null) return { text };
  return { text: text.replace(re, `第${n}条`), index: n };
}
