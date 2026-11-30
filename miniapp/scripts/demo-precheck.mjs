#!/usr/bin/env node
/**
 * 演示前自检(方案 A:笔记本投屏 + 开发者工具低版本基础库)。
 *
 * 为什么需要它:演示翻车几乎从来不是"代码有 bug",而是这几件琐事——
 *   基础库被重置回 3.x(隐私拦截复活)、改完 src 忘了构建、构建里还嵌着局域网 IP、
 *   permission.desc 又超过 30 字(80058)、后端没起、7B 模型没进显存(首字 10s+)。
 * 这些都能在 3 秒内查出来,没必要等到评委面前才发现。
 *
 * 用法:
 *   node scripts/demo-precheck.mjs
 * 退出码:0 全部通过 / 1 存在必须处理的问题
 */

import fs from 'node:fs';
import path from 'node:path';

const ROOT = path.resolve(import.meta.dirname, '..');
const DIST = path.join(ROOT, 'dist');
const SRC = path.join(ROOT, 'src');

/** 基础库窗口:低于 2.20.2 没有 enableChunked(SSE 失效),高于 2.32.3 隐私拦截复活 */
const LIB_MIN = [2, 20, 2];
const LIB_MAX = [2, 32, 3]; // 不含

const rows = [];
let failed = 0;

function add(level, title, detail) {
  rows.push({ level, title, detail });
  if (level === 'FAIL') failed++;
}

function cmp(a, b) {
  for (let i = 0; i < 3; i++) {
    const x = a[i] ?? 0;
    const y = b[i] ?? 0;
    if (x !== y) return x - y;
  }
  return 0;
}

function parseVer(s) {
  return String(s || '')
    .split('.')
    .map((n) => parseInt(n, 10))
    .filter((n) => !Number.isNaN(n));
}

function walk(dir, out = []) {
  for (const name of fs.readdirSync(dir)) {
    const p = path.join(dir, name);
    const st = fs.statSync(p);
    if (st.isDirectory()) walk(p, out);
    else out.push({ p, mtime: st.mtimeMs });
  }
  return out;
}

function readJson(p) {
  try {
    return JSON.parse(fs.readFileSync(p, 'utf8'));
  } catch {
    return null;
  }
}

// ---------- 1. 调试基础库 ----------
const priv = readJson(path.join(ROOT, 'project.private.config.json'));
const lib = priv?.libVersion || '(未设置)';
const v = parseVer(lib);
if (!v.length) {
  add('WARN', '调试基础库', `读不到 libVersion,请在工具「详情-本地设置」确认`);
} else if (cmp(v, LIB_MAX) >= 0) {
  add('FAIL', '调试基础库', `${lib} —— 会触发隐私拦截(112),请降到 2.32.2`);
} else if (cmp(v, LIB_MIN) < 0) {
  add('FAIL', '调试基础库', `${lib} —— 过低,enableChunked 不可用,问诊流式回复会失效`);
} else {
  add('OK', '调试基础库', `${lib}(窗口 2.20.2 ~ 2.32.2 内)`);
}

// ---------- 2. 构建产物是否存在 ----------
if (!fs.existsSync(path.join(DIST, 'app.json'))) {
  add('FAIL', '构建产物', 'dist/app.json 不存在,先跑 node scripts/build-weapp.mjs');
} else {
  // ---------- 3. 构建是否过期 ----------
  const srcFiles = walk(SRC);
  const newest = srcFiles.reduce((a, f) => (f.mtime > a.mtime ? f : a), { mtime: 0, p: '' });
  const distMtime = fs.statSync(path.join(DIST, 'app.json')).mtimeMs;
  if (newest.mtime > distMtime) {
    // 只报警不判失败:mtime 会因"打开/格式化/IDE 自动保存"被刷新,内容未必变。
    // 真正改过代码时同样会命中这一条,所以仍然值得看一眼。
    add('WARN', '构建新鲜度', `src 有文件比 dist 新(${path.relative(ROOT, newest.p)}),确认是否需要重新构建`);
  } else {
    add('OK', '构建新鲜度', 'dist 晚于所有 src 文件');
  }

  // ---------- 4. permission.desc 长度(80058) ----------
  const appJson = readJson(path.join(DIST, 'app.json')) || {};
  const desc = appJson?.permission?.['scope.userLocation']?.desc;
  if (desc === undefined) {
    add('WARN', '定位用途文案', '未配置 permission.scope.userLocation.desc');
  } else if (desc.length > 30) {
    add('FAIL', '定位用途文案', `${desc.length} 字,超 30 上限会报 80058`);
  } else {
    add('OK', '定位用途文案', `${desc.length}/30 字`);
  }

  // ---------- 5. 构建里嵌的接口地址 ----------
  let bundled = '';
  try {
    bundled = fs.readFileSync(path.join(DIST, 'common.js'), 'utf8');
  } catch {
    /* 没有 common.js 就跳过 */
  }
  const lanMatch = bundled.match(/https?:\/\/\d{1,3}(?:\.\d{1,3}){3}:\d+/);
  if (process.env.EXPECT_HTTPS === '1') {
    if (/https:\/\//.test(bundled) && !lanMatch) {
      add('OK', '接口地址', '构建内是 https 域名(发布期)');
    } else {
      add('FAIL', '接口地址', `发布期应注入 https 域名,当前仍是 ${lanMatch ? lanMatch[0] : '未知'}`);
    }
  } else if (lanMatch) {
    add('OK', '接口地址', `${lanMatch[0]}(演示期用法,模拟器会走 127.0.0.1)`);
  } else {
    add('WARN', '接口地址', '没在产物里找到局域网地址,确认 API_BASE 配置');
  }
}

// ---------- 6. 后端 ----------
async function fetchJson(url, ms = 1500) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), ms);
  try {
    const res = await fetch(url, { signal: ctrl.signal });
    return await res.json();
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

const health = await fetchJson('http://127.0.0.1:8000/healthz');
if (health?.status === 'ok') {
  add('OK', '后端', `healthz 正常(${health.mode || 'miniapp-api'})`);
} else {
  add('FAIL', '后端', '127.0.0.1:8000 无响应 —— 双击 start-api.bat');
}

// ---------- 7. Ollama:模型是否已进显存 ----------
const ps = await fetchJson('http://127.0.0.1:11434/api/ps', 2000);
if (!ps) {
  add('WARN', 'Ollama', '连不上 11434,若后端用远程模型可忽略');
} else {
  const loaded = (ps.models || []).map((m) => m.name || m.model || '');
  const warm = loaded.some((n) => n.includes('huatuo-o1'));
  if (warm) {
    add('OK', '模型预热', `已常驻:${loaded.join(', ')}`);
  } else {
    add('WARN', '模型预热', 'huatuo-o1:7b 未常驻,首次问诊要 10s+ —— 先 ollama run 一次');
  }
}

// ---------- 输出 ----------
const icon = { OK: '[OK]  ', WARN: '[WARN]', FAIL: '[FAIL]' };
console.log('\n=== 演示前自检 ===\n');
for (const r of rows) {
  console.log(`${icon[r.level]} ${r.title.padEnd(12, ' ')} ${r.detail}`);
}
const okCount = rows.filter((r) => r.level === 'OK').length;
console.log(`\n通过 ${okCount}/${rows.length},待处理 ${failed} 项。\n`);
process.exit(failed > 0 ? 1 : 0);
