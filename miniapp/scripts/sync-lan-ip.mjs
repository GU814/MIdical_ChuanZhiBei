#!/usr/bin/env node
/**
 * 局域网 IP 自动同步（真机调试 / 现场演示专用）
 *
 * 背景：
 *   小程序跑在手机上，127.0.0.1 指的是手机自己，真机必须写 PC 的局域网 IP。
 *   以前这个 IP 硬编码在 src/config/index.ts 里，换 WiFi / 换教室 / DHCP 重新分配后
 *   就会失效，现象是 wx.request 报 net::ERR_CONNECTION_REFUSED（旧 IP 上没人监听 8000）。
 *
 * 本脚本做的事：
 *   1. 自动挑出「当前真正能上网的那块网卡」的 IPv4（Windows 走默认路由，最准；
 *      其他平台回退到 os.networkInterfaces() + 虚拟网卡排除 + 打分）。
 *   2. 生成 src/config/lan-ip.generated.ts，前端从这个文件读地址，源码不再写死 IP。
 *   3. --patch-dist：把 dist/ 里已编译的旧局域网地址文本原地替换成新地址
 *      （应急用，不用重新 npm build；127.0.0.1 模拟器地址保持不动）。
 *   4. --sync-env：同步 .env 里的 PUBLIC_BASE_URL（小程序码落地页用），
 *      逐字节 latin1 往返，不会破坏中文注释的原有编码。
 *
 * 选不准时可手动指定：  set LAN_IP=192.168.43.100 && node scripts/sync-lan-ip.mjs
 * 端口不是 8000：      set API_PORT=8001
 *
 * 用法：
 *   node scripts/sync-lan-ip.mjs                    # 生成配置 + 热修 dist + 同步 .env
 *   node scripts/sync-lan-ip.mjs --no-patch-dist    # 只刷新配置，不动 dist
 *   node scripts/sync-lan-ip.mjs --no-env           # 不动 .env
 *   node scripts/sync-lan-ip.mjs --quiet            # 供构建脚本调用，静默
 */
import os from 'node:os';
import fs from 'node:fs';
import path from 'node:path';
import http from 'node:http';
import { execFileSync } from 'node:child_process';
import { fileURLToPath, pathToFileURL } from 'node:url';

const MINI_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const PROJECT_ROOT = path.resolve(MINI_ROOT, '..');
const GEN_FILE = path.join(MINI_ROOT, 'src', 'config', 'lan-ip.generated.ts');
const DIST_DIR = path.join(MINI_ROOT, 'dist');
const ENV_FILE = path.join(PROJECT_ROOT, '.env');

const VIRTUAL_NIC = /vmware|virtualbox|vethernet|hyper-v|wsl|docker|loopback|tap[- ]?adapter|tailscale|zerotier|npcap|bluetooth|蓝牙|虚拟|隧道|Teredo|isatap/i;

function isValidLanIp(ip) {
  if (!/^(\d{1,3}\.){3}\d{1,3}$/.test(ip)) return false;
  const [a, b] = ip.split('.').map(Number);
  if (a === 0 || a === 127 || a >= 224) return false;
  if (a === 169 && b === 254) return false; // APIPA / 自动专用地址
  return true;
}

/** Windows：默认路由指向哪块网卡，就取那块网卡的 IPv4 —— 多网卡时最可靠。 */
function defaultRouteIp() {
  if (process.platform !== 'win32') return null;
  try {
    const ps = (cmd) =>
      execFileSync(
        'powershell',
        ['-NoProfile', '-NonInteractive', '-Command', cmd],
        { encoding: 'utf8', windowsHide: true, timeout: 10000 },
      ).trim();
    const idx = ps(
      "(Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | Sort-Object RouteMetric | Select-Object -First 1 -ExpandProperty ifIndex)",
    );
    if (!/^\d+$/.test(idx)) return null;
    const list = ps(
      `(Get-NetIPAddress -InterfaceIndex ${idx} -AddressFamily IPv4 -ErrorAction SilentlyContinue | Select-Object -ExpandProperty IPAddress) -join ','`,
    );
    return list.split(',').map((s) => s.trim()).find(isValidLanIp) || null;
  } catch {
    return null;
  }
}

function nicScore(name, ip) {
  let s = 0;
  if (VIRTUAL_NIC.test(name)) s -= 100;
  if (/^wlan|wi-?fi|wireless|无线/i.test(name)) s += 30;
  if (/^ethernet|以太网|本地连接/i.test(name)) s += 20;
  if (/^192\.168\./.test(ip)) s += 10; // 手机热点 / 家用路由
  else if (/^10\./.test(ip)) s += 8; // 校园网
  else if (/^172\.(1[6-9]|2\d|3[01])\./.test(ip)) s += 6;
  return s;
}

function detectLanIp() {
  const manual = (process.env.LAN_IP || process.env.DEV_LAN_IP || '').trim();
  if (manual) {
    if (!isValidLanIp(manual)) throw new Error(`LAN_IP=${manual} 不是合法的局域网 IPv4`);
    return { ip: manual, source: '环境变量 LAN_IP（手动指定）' };
  }

  const byRoute = defaultRouteIp();
  const candidates = [];
  const nics = os.networkInterfaces();
  for (const [name, addrs] of Object.entries(nics)) {
    for (const a of addrs || []) {
      if (a.family !== 'IPv4' || a.internal || !isValidLanIp(a.address)) continue;
      let score = nicScore(name, a.address);
      let source = `网卡 ${name}`;
      if (byRoute && a.address === byRoute) {
        score += 1000;
        source = `默认路由网卡 ${name}`;
      }
      candidates.push({ ip: a.address, score, source });
    }
  }
  // 默认路由的地址可能没出现在 networkInterfaces 里（极少见），补一个候选
  if (byRoute && !candidates.some((c) => c.ip === byRoute)) {
    candidates.push({ ip: byRoute, score: 1000, source: '默认路由（PowerShell）' });
  }
  if (!candidates.length) {
    throw new Error(
      '没找到可用的局域网 IPv4。请确认已连上 WiFi/网线；也可手动执行 set LAN_IP=192.168.x.x 后重试。',
    );
  }
  candidates.sort((a, b) => b.score - a.score || a.ip.localeCompare(b.ip));
  return candidates[0];
}

function writeGenerated(ip, port) {
  const content =
    '// 本文件由 scripts/sync-lan-ip.mjs 自动生成，请勿手动编辑。\n' +
    '// 换网络后：双击项目根目录「一键同步IP.bat」，或在构建时自动刷新。\n' +
    `export const LAN_IP = ${JSON.stringify(ip)}\n` +
    `export const API_PORT = ${port}\n` +
    `export const LAN_API = ${JSON.stringify(`http://${ip}:${port}`)}\n`;
  let changed = false;
  try {
    changed = fs.readFileSync(GEN_FILE, 'utf8') !== content;
  } catch {
    changed = true;
  }
  if (changed) {
    fs.mkdirSync(path.dirname(GEN_FILE), { recursive: true });
    fs.writeFileSync(GEN_FILE, content, 'utf8');
  }
  return changed;
}

function walk(dir, fn) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, entry.name);
    if (entry.isDirectory()) walk(p, fn);
    else if (entry.isFile()) fn(p);
  }
}

/** 只替换「非 127.0.0.1 的 IPv4:端口」地址，模拟器地址保持不动。 */
function patchDist(ip, port) {
  if (!fs.existsSync(DIST_DIR)) return { files: 0, hits: 0, skipped: true };
  const re = new RegExp(`http://((?:\\d{1,3}\\.){3}\\d{1,3}):${port}(?![0-9])`, 'g');
  let files = 0;
  let hits = 0;
  walk(DIST_DIR, (file) => {
    if (!/\.(js|json|wxml|wxss)$/.test(file)) return;
    const buf = fs.readFileSync(file);
    if (buf.length > 8 * 1024 * 1024) return;
    const text = buf.toString('utf8');
    const out = text.replace(re, (match, oldIp) => {
      if (oldIp === ip || oldIp === '127.0.0.1') return match;
      hits += 1;
      return `http://${ip}:${port}`;
    });
    if (out !== text) {
      fs.writeFileSync(file, out, 'utf8');
      files += 1;
    }
  });
  return { files, hits, skipped: false };
}

/** latin1 逐字节往返，保证 .env 里中文注释的原始编码不被破坏。 */
function syncEnv(ip, port) {
  if (!fs.existsSync(ENV_FILE)) return { changed: false, skipped: true };
  const raw = fs.readFileSync(ENV_FILE).toString('latin1');
  const url = `http://${ip}:${port}`;
  const re = /^PUBLIC_BASE_URL=[^\r\n]*/m;
  const out = re.test(raw)
    ? raw.replace(re, `PUBLIC_BASE_URL=${url}`)
    : `${raw.replace(/\s*$/, '')}\nPUBLIC_BASE_URL=${url}\n`;
  if (out === raw) return { changed: false, skipped: false };
  fs.writeFileSync(ENV_FILE, Buffer.from(out, 'latin1'));
  return { changed: true, skipped: false };
}

export function syncLanIp(opts = {}) {
  const { patchDist: wantPatch = true, syncEnv: wantEnv = true, quiet = false } = opts;
  const say = (...a) => { if (!quiet) console.log(...a); };
  const port = Number(process.env.API_PORT || 8000) || 8000;
  const { ip, source } = detectLanIp();
  const url = `http://${ip}:${port}`;

  say('==========================================');
  say(' 知况晓医 · 局域网 IP 自动同步');
  say('==========================================');
  say(`[1/4] 识别到本机地址：${ip}  (${source})`);
  say(`[2/4] 前端配置：${writeGenerated(ip, port) ? '已更新' : '无变化'}  → src/config/lan-ip.generated.ts`);

  if (wantPatch) {
    const r = patchDist(ip, port);
    say(
      r.skipped
        ? '[3/4] dist 不存在，跳过热替换（下次构建会带上新地址）'
        : `[3/4] 已编译产物：替换 ${r.hits} 处旧地址 / ${r.files} 个文件（127.0.0.1 保持不变）`,
    );
  } else {
    say('[3/4] 已编译产物：本次不热替换（构建产物会自动带上新地址）');
  }

  if (wantEnv) {
    const r = syncEnv(ip, port);
    say(r.skipped ? '[4/4] .env 不存在，跳过' : `[4/4] .env PUBLIC_BASE_URL：${r.changed ? '已更新' : '无变化'}`);
  } else {
    say('[4/4] .env：本次不同步');
  }

  say('');
  say(` 真机调试地址：${url}`);
  say(' 若后端正在运行且改了 .env，需重启后端让 PUBLIC_BASE_URL 生效。');
  return { ip, port, url, source };
}

/** 自测一下这个地址上的后端是否活着（仅本机视角，手机可达性还要看防火墙/AP 隔离）。 */
function probeBackend(url) {
  return new Promise((resolve) => {
    const req = http.get(`${url}/healthz`, (res) => {
      res.resume();
      resolve(res.statusCode || 0);
    });
    req.setTimeout(2500, () => { req.destroy(); resolve(0); });
    req.on('error', () => resolve(0));
  });
}

const isCli = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href;
if (isCli) {
  const argv = process.argv.slice(2);
  try {
    const r = syncLanIp({
      patchDist: !argv.includes('--no-patch-dist'),
      syncEnv: !argv.includes('--no-env'),
      quiet: argv.includes('--quiet'),
    });
    const code = await probeBackend(r.url);
    if (code > 0) {
      console.log(`[自检] 后端在线 /healthz = ${code} ✓`);
    } else {
      console.log('[自检] 该地址上没有服务响应 → 请先双击 start-all.bat 启动后端');
    }
    console.log('[提示] 若真机仍连不上（超时而非拒绝），多为 Windows 防火墙拦截 python.exe');
    console.log('       或校园网 AP 隔离；可改用「电脑连手机热点」后重跑本脚本。');
    console.log('');
    console.log(' 下一步：微信开发者工具点「编译」→ 重新「预览」扫码（真机要重新扫码才加载新包）');
    console.log('');
  } catch (e) {
    console.error(`[失败] ${e && e.message ? e.message : e}`);
    process.exit(1);
  }
}
