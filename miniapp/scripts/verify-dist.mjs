#!/usr/bin/env node
/**
 * 小程序产物完整性校验器（纯只读，跨平台）
 *
 * 用法:
 *   node scripts/verify-dist.mjs            # 校验 dist
 *   node scripts/verify-dist.mjs .taro-out  # 校验暂存目录
 *   node scripts/verify-dist.mjs dist --deep # 额外扫描相对 require/import
 *
 * 退出码: 0 = 通过, 1 = 产物不完整, 2 = 配置解析失败（源码问题，不是产物问题）
 *
 * 存在意义：微信开发者工具只会在启动时报「找不到 app.json」，
 * 不会告诉你「其实还缺 45 个文件、app.json 页数与源码不一致」。
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const ROOT_FILES = ['app.js', 'app.json', 'app.wxss'];
const PAGE_EXTS = ['.js', '.json', '.wxml', '.wxss'];

/** 归一化页面路径：去反斜杠、去前导 ./ 或 /、去组件/页面扩展名 */
export function normPage(p) {
  return String(p)
    .replace(/\\/g, '/')
    .replace(/^\.?\//, '')
    .replace(/\.(js|json|wxml|wxss)$/i, '');
}

/** 从 src/app.config.ts 解析 pages 数组（源码是唯一真值） */
export function expectedPages() {
  const file = path.join(ROOT, 'src/app.config.ts');
  if (!fs.existsSync(file)) throw new Error(`找不到源码配置: ${file}`);
  const src = fs.readFileSync(file, 'utf8');
  const block = src.match(/\bpages\s*:\s*\[([\s\S]*?)\]/);
  if (!block) throw new Error('无法从 src/app.config.ts 解析 pages 数组（语法被改动？）');
  const pages = [...block[1].matchAll(/['"`]([^'"`]+)['"`]/g)].map((m) => normPage(m[1]));
  if (!pages.length) throw new Error('src/app.config.ts 的 pages 数组为空');
  return pages;
}

function countFiles(dir) {
  let n = 0;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, entry.name);
    if (entry.isDirectory()) n += countFiles(p);
    else n += 1;
  }
  return n;
}

function statSize(file) {
  try {
    return fs.statSync(file).size;
  } catch {
    return -1;
  }
}

/** 扫描 .js 里的相对依赖是否真实存在（浅层，只查一层） */
function checkRelativeDeps(outDir, file, errors) {
  const code = fs.readFileSync(path.join(outDir, file), 'utf8');
  const re = /(?:require\(\s*|from\s*)['"](\.[^'"]+)['"]/g;
  let m;
  while ((m = re.exec(code))) {
    const target = m[1];
    const base = path.join(outDir, path.dirname(file), target);
    const candidates = [base, `${base}.js`, `${base}.json`, path.join(base, 'index.js')];
    if (!candidates.some((c) => fs.existsSync(c))) {
      errors.push(`依赖缺失: ${file} -> ${target}`);
    }
  }
}

export function verifyDist(target = 'dist', { deep = false } = {}) {
  const out = path.resolve(ROOT, target);
  const errors = [];
  const warns = [];

  if (!fs.existsSync(out)) {
    return { ok: false, out, errors: [`输出目录不存在: ${out}`], warns, pageCount: 0, fileCount: 0 };
  }
  if (!fs.statSync(out).isDirectory()) {
    return { ok: false, out, errors: [`不是目录: ${out}`], warns, pageCount: 0, fileCount: 0 };
  }

  // 1) 根入口三件套
  for (const f of ROOT_FILES) {
    const p = path.join(out, f);
    if (!fs.existsSync(p)) errors.push(`缺少根文件: ${f}`);
    else if (statSize(p) === 0) errors.push(`根文件为空: ${f}`);
  }

  // 2) app.json 可解析
  let app = null;
  const appJsonPath = path.join(out, 'app.json');
  if (fs.existsSync(appJsonPath)) {
    try {
      app = JSON.parse(fs.readFileSync(appJsonPath, 'utf8'));
    } catch (e) {
      errors.push(`app.json 无法解析（可能写盘截断）: ${e.message}`);
    }
  }

  // 3) 页面清单双向比对
  let expected = [];
  try {
    expected = expectedPages();
  } catch (e) {
    return { ok: false, out, errors: [`源码配置解析失败: ${e.message}`], warns, pageCount: 0, fileCount: 0, configError: true };
  }

  if (app) {
    const actual = (app.pages || []).map(normPage);
    const missing = expected.filter((p) => !actual.includes(p));
    const extra = actual.filter((p) => !expected.includes(p));
    if (missing.length) errors.push(`app.json 缺少页面(${missing.length}): ${missing.join(', ')}`);
    if (extra.length) errors.push(`app.json 多出页面(${extra.length}): ${extra.join(', ')}`);
    if (actual.length !== expected.length) {
      errors.push(`页面数不一致: app.json=${actual.length}, src/app.config.ts=${expected.length}`);
    }
    // 顺序不一致只警告：微信不强制，但说明产物来自旧构建
    const common = actual.filter((p) => expected.includes(p));
    if (common.length && common.join('|') !== expected.join('|')) {
      warns.push('页面顺序与源码不一致（产物可能来自旧构建，建议全量重建）');
    }

    // 4) tabBar 图标
    const tabs = (app.tabBar && app.tabBar.list) || [];
    for (const item of tabs) {
      for (const f of [item.iconPath, item.selectedIconPath].filter(Boolean)) {
        if (!fs.existsSync(path.join(out, f))) errors.push(`tabBar 图标缺失: ${f}`);
      }
      if (item.pagePath && !expected.includes(normPage(item.pagePath))) {
        errors.push(`tabBar.pagePath 不在 pages 中: ${item.pagePath}`);
      }
    }
  }

  // 5) 每页四件套
  for (const page of expected) {
    for (const ext of PAGE_EXTS) {
      const rel = page + ext;
      const abs = path.join(out, rel);
      if (!fs.existsSync(abs)) errors.push(`页面产物缺失: ${rel}`);
      else if (statSize(abs) === 0) errors.push(`页面产物为空: ${rel}`);
    }
  }

  // 6) 打包配置（缺失仅警告）
  if (!fs.existsSync(path.join(out, 'project.config.json'))) {
    warns.push('缺少 project.config.json（Taro 通常会自动写入；缺失会影响上传但本地可编译）');
  }

  // 7) 可选：浅依赖检查
  if (deep) {
    for (const f of ['app.js']) {
      if (statSize(path.join(out, f)) > 0) checkRelativeDeps(out, f, errors);
    }
  }

  return {
    ok: errors.length === 0,
    out,
    errors,
    warns,
    pageCount: expected.length,
    fileCount: countFiles(out),
  };
}

const HINTS = [
  'app.* 是 Taro「清空输出目录」时字典序最靠前的资源；它们缺失而部分页面仍在，',
  '几乎只可能是启动阶段的 emptyOutputDir 被中断（沙箱判定批量删除 / 杀软 / ',
  '微信开发者工具占用文件句柄 / 进程被 Ctrl+C 或超时杀死），而不是编译失败。',
  '判别式：目录 mtime 晚于内部最新文件 mtime，且没有任何新文件 → 最后一次操作是删除。',
  '处置：关闭微信开发者工具所有项目窗口 → 清缓存 → 用 npm run build:weapp 重建。',
];

function printReport(r, target) {
  const tag = target || path.basename(r.out);
  if (r.ok) {
    console.log(`[OK] ${tag}: ${r.pageCount} 个页面 / ${r.fileCount} 个文件，完整性校验通过`);
    for (const w of r.warns) console.log(`  [warn] ${w}`);
    return;
  }
  console.error(`[✗] ${tag}: 产物校验失败（${r.errors.length} 项），目录 ${r.out}`);
  const shown = r.errors.slice(0, 25);
  for (const e of shown) console.error(`  · ${e}`);
  if (r.errors.length > shown.length) console.error(`  · …… 另有 ${r.errors.length - shown.length} 项未列出`);
  for (const w of r.warns) console.error(`  [warn] ${w}`);
  if (!r.configError) {
    console.error('');
    console.error('诊断：');
    for (const h of HINTS) console.error(`  ${h}`);
  }
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;
if (isMain) {
  const args = process.argv.slice(2);
  const target = args.find((a) => !a.startsWith('-')) || 'dist';
  const deep = args.includes('--deep');
  try {
    const r = verifyDist(target, { deep });
    printReport(r, target);
    if (!r.ok) {
      if (!r.configError) {
        console.error('');
        console.error('提示：继续重跑构建前先确认没有 wechatdevtools / 残留 node 进程占用目录，');
        console.error('      否则下一次构建会在同一个位置再清一半（本项目已复现两次）。');
      }
      process.exit(1);
    }
  } catch (e) {
    console.error(`[verify-dist] ${e.message}`);
    process.exit(2);
  }
}
