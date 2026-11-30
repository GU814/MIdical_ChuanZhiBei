/**
 * 语音链路核心逻辑回归测试(不依赖真机、不引入测试框架)。
 *
 * 运行: node scripts/check-asr-logic.mjs
 *
 * 为什么这么写:
 *   小程序(source)里没有 jest/vitest,而"静音自动断句"恰恰是**只能在真机录到第 2~3 个 tick
 *   才暴露**的故障。这里用项目自带的 typescript 把纯逻辑文件(asrSilence.ts)原地转译,
 *   再以 data URL 动态 import —— 测的是**真实源码本身**,不是复刻副本,不会出现测试与实现漂移。
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.join(__dirname, '..');

let passed = 0;
let failed = 0;

function check(name, cond, detail = '') {
  if (cond) {
    passed += 1;
    console.log(`  PASS  ${name}`);
  } else {
    failed += 1;
    console.error(`  FAIL  ${name}${detail ? ` — ${detail}` : ''}`);
  }
}

function group(title) {
  console.log(`\n${title}`);
}

/** 把 TS 源文件就地转译成 ESM 并加载 */
async function loadTsSource(relPath) {
  const file = path.join(ROOT, relPath);
  const src = fs.readFileSync(file, 'utf8');
  const js = ts.transpileModule(src, {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  const url = `data:text/javascript;base64,${Buffer.from(js, 'utf8').toString('base64')}`;
  return import(url);
}

/**
 * 构造一帧 16bit 单声道 PCM,归一化 RMS 约为 targetRms ∈ (0,1]。
 *
 * ⚠️ 不能拿周期性的 sin 当测试信号:rmsOf 内部按 step≈4 抽样,
 * 一旦周期与抽样步长整除(如每 8 点一周期),所有抽样点落在同一相位上,
 * 算出来的 RMS 恒为 0 —— 测试会给出"正常说话也判为静音"的假失败。
 * 这里用线性同余伪随机白噪声(确定性、无 Math.random,避免 flaky),
 * 均匀分布的 RMS = amp/√3,反解 amp 即可精确命中目标 RMS。
 */
function frameWithTargetRms(targetRms, samples = 2048) {
  const amp = Math.min(1, targetRms * Math.sqrt(3));
  const buf = new ArrayBuffer(samples * 2);
  const view = new DataView(buf);
  let seed = 20240921;
  for (let i = 0; i < samples; i += 1) {
    seed = (seed * 1103515245 + 12345) & 0x7fffffff;
    const v = (seed / 0x7fffffff) * 2 - 1;
    view.setInt16(i * 2, Math.max(-32768, Math.min(32767, Math.round(v * amp * 32767))), true);
  }
  return buf;
}

/** dBFS 语义的构造入口,便于表达" -54dBFS 底噪 "" -26dBFS 正常说话" */
function frameAtDbfs(dbfs) {
  return frameWithTargetRms(Math.pow(10, dbfs / 20));
}

const {
  applyFrame, newSilenceState, shouldAutoStop, rmsOf,
  SILENCE_RMS, SILENCE_HOLD_MS, MIN_VOICED_FRAMES,
} = await loadTsSource('src/services/asrSilence.ts');

// 每帧 8KB 16kHz/16bit ≈ 256ms
const FRAME_MS = 256;

/**
 * 回放一段"帧 RMS 序列"。
 * ⚠️ 触发收尾后立刻中断 —— 真实链路里 stop() 会马上停掉 RecorderManager,
 * 不会再有后续帧;若继续喂帧,判据每帧都成立,会把"只停一次"掩盖成"停了 N 次"。
 */
function replay(rmsSeq) {
  const stops = [];
  let s = newSilenceState();
  let t = 1000;
  for (const rms of rmsSeq) {
    s = applyFrame(s, rms, t);
    t += FRAME_MS;
    if (shouldAutoStop(s, t)) {
      stops.push(t);
      break;
    }
  }
  return { state: s, stops, now: t };
}

// ---------------------------------------------------------------------------
group('[1] rmsOf:归一化 RMS 计算');
// ---------------------------------------------------------------------------
check('全零帧 RMS ≈ 0', rmsOf(new ArrayBuffer(4096)) === 0);
check('目标 RMS 构造精确(±10%)', Math.abs(rmsOf(frameWithTargetRms(0.05)) - 0.05) < 0.005,
  `实际 ${rmsOf(frameWithTargetRms(0.05)).toFixed(5)}`);
check('空 buffer 返回 0 不抛异常', rmsOf(new ArrayBuffer(0)) === 0);

const quietFrame = frameAtDbfs(-54); // 环境底噪
const normalSpeech = frameAtDbfs(-26); // 手机正常说话
const whisper = frameAtDbfs(-38); // 轻声说话(旧阈值 0.012 的边缘)
check('环境底噪声不判为有声', rmsOf(quietFrame) < SILENCE_RMS,
  `rms=${rmsOf(quietFrame).toFixed(5)} 阈值=${SILENCE_RMS}`);
check('正常说话判为有声', rmsOf(normalSpeech) >= SILENCE_RMS,
  `rms=${rmsOf(normalSpeech).toFixed(5)}`);
check('轻声说话也判为有声(阈值下调的收益)', rmsOf(whisper) >= SILENCE_RMS,
  `rms=${rmsOf(whisper).toFixed(5)} 阈值=${SILENCE_RMS}`);

// ---------------------------------------------------------------------------
group('[2] 静音自动断句(P0-1 回归)');
// ---------------------------------------------------------------------------
{
  // 回归用例:用户点了麦克风但一直没开口 —— 30 帧纯静音(约 7.7s),旧实现会立刻自动停止
  const quiet = Array(30).fill(rmsOf(quietFrame));
  const { state, stops } = replay(quiet);
  check('开口前永不自动停止(旧 bug 会在此失败)', stops.length === 0,
    `frames=${state.frames} voiced=${state.voicedFrames}`);
  check('纯静音下 voicedFrames 保持 0', state.voicedFrames === 0);
  check('纯静音下 frames 仍在累加(证明"帧数"不能作为说话依据)', state.frames === 30);
}

{
  // 说了 10 帧(约 2.6s)后长时间静音 → 应当在 1.2s 静音后收尾
  const seq = [...Array(10).fill(rmsOf(normalSpeech)), ...Array(12).fill(rmsOf(quietFrame))];
  const lastSpeechAt = 1000 + 9 * FRAME_MS;
  const { stops } = replay(seq);
  check('说完 + 静音后自动停止(只停一次)', stops.length === 1, `stops=${JSON.stringify(stops)}`);
  check('收尾延迟落在 1.2s~1.5s 之间', stops[0] - lastSpeechAt >= SILENCE_HOLD_MS
    && stops[0] - lastSpeechAt <= SILENCE_HOLD_MS + FRAME_MS,
  `实际静音 ${stops[0] - lastSpeechAt}ms`);
}

{
  // 句中自然停顿 600ms(< SILENCE_HOLD_MS)不应被截断
  const speech = rmsOf(normalSpeech);
  const quiet = rmsOf(quietFrame);
  const seq = [...Array(6).fill(speech), quiet, quiet, ...Array(6).fill(speech)];
  const { stops } = replay(seq);
  check('句中停顿 <1.2s 不截断', stops.length === 0);
}

{
  // 单次瞬时噪声(咳嗽/关门)不应触发自动收尾
  const seq = [rmsOf(normalSpeech), ...Array(15).fill(rmsOf(quietFrame))];
  const { stops, state } = replay(seq);
  check('瞬时噪声不触发收尾', stops.length === 0, `voiced=${state.voicedFrames}`);
}

{
  // 恰好 MIN_VOICED_FRAMES 帧有声后应可以收尾
  const seq = [...Array(MIN_VOICED_FRAMES).fill(rmsOf(normalSpeech)), ...Array(10).fill(rmsOf(quietFrame))];
  const { stops } = replay(seq);
  check(`有声 ${MIN_VOICED_FRAMES} 帧后可收尾`, stops.length === 1);
}

{
  // ⚠️ 最危险的那个 bug 的直击:旧 start() 里 `this.lastVoiceAt = Date.now()`。
  // 即使判据被改坏,只要"未出声"被兜住,也不会出现"点开麦克风就自动停止"。
  check('即使 lastVoiceAt 被误置为起始时间,未出声也不自动停止',
    !shouldAutoStop({ lastVoiceAt: 1000, voicedFrames: 0, frames: 5 }, 1000 + 5000));
  check('newSilenceState() 的 lastVoiceAt 恒为 0(禁止预置当前时间)',
    newSilenceState().lastVoiceAt === 0 && newSilenceState().voicedFrames === 0);
}

{
  // 边界:静音刚满 SILENCE_HOLD_MS 的前一刻不能停
  let s = newSilenceState();
  for (let i = 0; i < MIN_VOICED_FRAMES + 3; i += 1) s = applyFrame(s, 0.1, i * FRAME_MS);
  const lastVoice = (MIN_VOICED_FRAMES + 2) * FRAME_MS;
  check('静音未达阈值不停止', !shouldAutoStop(s, lastVoice + SILENCE_HOLD_MS - 1));
  check('静音刚好达阈值停止', shouldAutoStop(s, lastVoice + SILENCE_HOLD_MS));
}

// ---------------------------------------------------------------------------
group('[3] 源码级回归守卫(防止未来改回错误写法)');
// ---------------------------------------------------------------------------
{
  const src = fs.readFileSync(path.join(ROOT, 'src/services/asrStream.ts'), 'utf8');
  check('静音判据不再使用帧总数', !/if\s*\(\s*this\.lastVoiceAt\s*>\s*0\s*&&\s*this\.frames\s*>\s*0\s*\)/.test(src));
  check('每轮录音都用 newSilenceState() 重置(禁止预置当前时间)',
    (src.match(/this\.silence = newSilenceState\(\);/g) || []).length >= 2,
    `出现 ${(src.match(/this\.silence = newSilenceState\(\);/g) || []).length} 次`);
  check('帧总数是 silence.frames 的派生视图(避免两处计数漂移)',
    /private get frames\(\): number \{\s*\n\s*return this\.silence\.frames;/.test(src));
  check('rmsOf 未在 asrStream 中重复实现', !/function rmsOf/.test(src));
  check('判定统一走 shouldAutoStop', /shouldAutoStop\(this\.silence,/.test(src));

  // 空识别结果不得以 onFinal 二次回调(P0-2)
  const finishBody = src.slice(src.indexOf('private async finish('));
  const onFinalCalls = finishBody.match(/this\.hooks\.onFinal\?\./g) || [];
  check('finish() 中 onFinal 只调用一次', onFinalCalls.length === 1, `实际 ${onFinalCalls.length} 次`);
  check('catch 分支不再回调 onFinal', !/hooks\.onError\?\.\(msg\);\s*\n\s*this\.hooks\.onFinal\?\.\(''\)/.test(src));
  check('存在孤儿 onStop 保护', /finish:orphan-stop/.test(src) && /orphanStopUntil/.test(src));
}

// ---------------------------------------------------------------------------
console.log(`\n结果: ${passed} 通过 / ${failed} 失败\n`);
process.exit(failed ? 1 : 0);
