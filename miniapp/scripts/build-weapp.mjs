#!/usr/bin/env node
/**
 * 微信小程序构建入口（暂存构建 + 完整性校验 + 原子替换）
 *
 * 为什么不是直接 `taro build --type weapp`：
 *   Taro 在编译**之前**会先清空输出目录（@tarojs/helper 的 emptyDirectory，
 *   按 readdir 字典序逐项 unlink，且文件删除没有 try/catch）。一旦这步被中断
 *   （沙箱拦截批量删除 / 杀软 / 开发者工具占用句柄 / Ctrl+C / 超时），
 *   就会留下一个「app.js/app.json/app.wxss 已被删除、部分页面还在」的半成品 dist，
 *   微信开发者工具随即报「dist/app.json 未找到」。本项目已在 2026-09-27、10-14 复现两次。
 *
 * 本脚本的做法：让 Taro 只清 .taro-out（隐藏目录，不叫 dist*、不被 IDE 监听），
 * 校验通过后把 dist 整体 rename 成 dist.prev.<ts>、再把 .taro-out rename 成 dist。
 * 全程对 dist 只有 rename，没有任何删除动作；失败时 dist 原封不动。
 *
 * 用法:
 *   node scripts/build-weapp.mjs               # 构建 → 校验 → 替换
 *   node scripts/build-weapp.mjs --promote-only # 跳过构建，直接校验 .taro-out 并替换
 *   node scripts/build-weapp.mjs --skip-verify  # 仅构建到 .taro-out（调试用）
 */
import fs from 'node:fs';
import path from 'node:path';
import { spawn, execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { verifyDist } from './verify-dist.mjs';
import { syncLanIp } from './sync-lan-ip.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const STAGE = '.taro-out';
const LOG = path.join(ROOT, 'build-weapp.log');
const TARO_BIN = path.join(ROOT, 'node_modules', '@tarojs', 'cli', 'bin', 'taro');
const PREV_RE = /^dist\.prev\.\d+$/;
const KEEP_PREV = 2;

const abs = (p) => path.join(ROOT, p);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const RETRYABLE = new Set(['EPERM', 'EBUSY', 'EACCES', 'ENOTEMPTY', 'ENOENT']);

function stamp() {
  return new Date().toISOString().replace('T', ' ').slice(0, 19);
}

function logLine(text) {
  try {
    fs.appendFileSync(LOG, `${text}\n`, 'utf8');
  } catch {
    /* 日志写不进去不影响构建 */
  }
}

function warnDevtools() {
  if (process.platform !== 'win32') return;
  try {
    const out = execFileSync('tasklist', ['/FI', 'IMAGENAME eq wechatdevtools.exe', '/NH'], {
      encoding: 'utf8',
      windowsHide: true,
    });
    if (/wechatdevtools\.exe/i.test(out)) {
      console.warn('[warn] 检测到微信开发者工具正在运行。');
      console.warn('       它常驻监听 dist/，会占用目录内文件句柄，导致最后的 rename 失败（EPERM）。');
      console.warn('       建议：先关闭所有项目窗口（或退出工具）再构建；若已构建成功只是替换失败，');
      console.warn('       关掉工具后执行 node scripts/build-weapp.mjs --promote-only 即可完成替换。');
      console.warn('');
    }
  } catch {
    /* tasklist 不可用就算了 */
  }
}

function preflight() {
  if (!fs.existsSync(TARO_BIN)) {
    throw new Error(`找不到 Taro CLI：${TARO_BIN}\n请先在本目录执行 npm install --legacy-peer-deps`);
  }
  if (!fs.existsSync(abs('src/app.config.ts'))) {
    throw new Error(`找不到 src/app.config.ts（当前目录：${ROOT}）`);
  }
}

function buildOnce(attempt) {
  return new Promise((resolve) => {
    const header = `\n=== ${stamp()} attempt ${attempt} (TARO_OUTPUT_DIR=${STAGE}) ===\n`;
    logLine(header.trimEnd());
    const child = spawn(process.execPath, [TARO_BIN, 'build', '--type', 'weapp'], {
      cwd: ROOT,
      env: { ...process.env, TARO_OUTPUT_DIR: STAGE },
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    });
    child.stdout.on('data', (d) => {
      process.stdout.write(d);
      logLine(String(d).trimEnd());
    });
    child.stderr.on('data', (d) => {
      process.stderr.write(d);
      logLine(String(d).trimEnd());
    });
    child.on('error', (e) => {
      logLine(`spawn error: ${e.message}`);
      resolve(1);
    });
    child.on('close', (code) => resolve(code ?? 1));
  });
}

async function renameRetry(from, to, tries = 8, delay = 250) {
  let last;
  for (let i = 0; i < tries; i += 1) {
    try {
      fs.renameSync(abs(from), abs(to));
      return;
    } catch (e) {
      last = e;
      if (!RETRYABLE.has(e.code)) throw e;
      await sleep(delay);
    }
  }
  throw last;
}

function prunePrev() {
  try {
    const dirs = fs
      .readdirSync(ROOT)
      .filter((n) => PREV_RE.test(n))
      .sort((a, b) => Number(b.split('.').pop()) - Number(a.split('.').pop()));
    for (const d of dirs.slice(KEEP_PREV)) {
      try {
        // 只清我们自己命名并校验过前缀的目录，失败静默（下一轮再来）
        fs.rmSync(abs(d), { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
        console.log(`[cleanup] 已移除旧版本备份 ${d}`);
      } catch {
        /* ignore */
      }
    }
  } catch {
    /* ignore */
  }
}

async function promote() {
  const hasDist = fs.existsSync(abs('dist'));
  const prev = `dist.prev.${Date.now()}`;
  if (hasDist) {
    await renameRetry('dist', prev);
  }
  try {
    await renameRetry(STAGE, 'dist');
  } catch (e) {
    if (hasDist) {
      try {
        await renameRetry(prev, 'dist');
        console.error('[rollback] 替换失败，已把上一版恢复为 dist（dist 未被破坏）。');
      } catch (e2) {
        console.error(`[!!] 回滚也失败：${e2.message}`);
        console.error(`     上一版仍在 ${prev}，新产物仍在 ${STAGE}，请手动重命名其一为 dist。`);
      }
    }
    throw e;
  }
  console.log(`[ok] dist 已原子替换${hasDist ? `；上一版保留在 ${prev}` : ''}`);
  prunePrev();
}

function printSummary(r, label) {
  console.log('');
  console.log(`[verify] ${label}: OK — ${r.pageCount} 个页面 / ${r.fileCount} 个文件`);
  for (const w of r.warns) console.log(`         [warn] ${w}`);
}

function printFailure(r, label) {
  console.error('');
  console.error(`[verify] ${label}: 失败（${r.errors.length} 项）`);
  const shown = r.errors.slice(0, 20);
  for (const e of shown) console.error(`  · ${e}`);
  if (r.errors.length > shown.length) console.error(`  · …… 另有 ${r.errors.length - shown.length} 项`);
  for (const w of r.warns) console.error(`  [warn] ${w}`);
  console.error('');
  console.error('  这是产物不完整，不是「找不到 app.json」这么简单：');
  console.error('  app.* 是 Taro 清空输出目录时字典序最靠前的资源，缺失通常意味着');
  console.error('  上一次的清空动作被中断，随后根本没进入编译。');
}

async function main() {
  const argv = process.argv.slice(2);
  const promoteOnly = argv.includes('--promote-only');
  const skipVerify = argv.includes('--skip-verify');

  warnDevtools();

  // 构建前自动识别本机当前局域网 IP 并刷新 src/config/lan-ip.generated.ts，
  // 避免换 WiFi / DHCP 重新分配后，产物里仍是上一次写死的旧地址（真机 ERR_CONNECTION_REFUSED）。
  // 这里只刷新源码配置：不动 dist（马上会被新产物替换）、不动 .env（避免影响运行中的后端）。
  if (!promoteOnly) {
    try {
      const r = syncLanIp({ patchDist: false, syncEnv: false, quiet: true });
      console.log(`[lan-ip] 真机地址已自动同步 → ${r.url}（来源：${r.source}）`);
    } catch (e) {
      console.warn(`[lan-ip] 自动识别失败，沿用上一次生成的地址：${e.message}`);
      console.warn('        可手动执行：set LAN_IP=192.168.x.x && npm run build:weapp');
    }
  }

  preflight();

  if (promoteOnly) {
    if (!fs.existsSync(abs(STAGE))) throw new Error(`没有可 promote 的暂存目录 ${STAGE}`);
    const r = verifyDist(STAGE);
    if (!r.ok) {
      printFailure(r, STAGE);
      throw new Error(`${STAGE} 未通过校验，dist 未被改动`);
    }
    printSummary(r, STAGE);
    await promote();
    return;
  }

  let lastResult = null;
  for (let attempt = 1; attempt <= 2; attempt += 1) {
    if (attempt > 1) {
      console.warn('[retry] 首次失败，1500ms 后重试一次…');
      await sleep(1500);
    }
    const code = await buildOnce(attempt);
    if (code !== 0) {
      console.error(`[✗] 第 ${attempt} 次编译失败（退出码 ${code}），详见 build-weapp.log`);
      continue;
    }
    if (skipVerify) {
      console.log(`[ok] 已构建到 ${STAGE}（未校验、未替换 dist）`);
      return;
    }
    const r = verifyDist(STAGE);
    lastResult = r;
    if (!r.ok) {
      printFailure(r, STAGE);
      continue;
    }
    printSummary(r, STAGE);
    await promote();
    console.log('');
    console.log('下一步：回到微信开发者工具点「编译」。若它原本正开着，先关掉项目窗口再重开，避免读到旧句柄。');
    return;
  }

  if (lastResult) printFailure(lastResult, STAGE);
  console.error('');
  console.error(`[✗] 构建未能产出完整产物。dist 未被改动（上一版仍可运行）。`);
  console.error(`     新产物（若有）保留在 ${STAGE}，日志：${LOG}`);
  process.exit(1);
}

main().catch((e) => {
  console.error(`[✗] ${e && e.message ? e.message : e}`);
  console.error('     dist 未被改动；如需回退，直接把最新的 dist.prev.* 改名为 dist。');
  process.exit(1);
});
