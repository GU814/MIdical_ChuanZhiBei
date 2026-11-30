/**
 * 紧急求助(前端侧)。
 *
 * 三条产品规则:
 * 1) **定位失败不阻断求助**。3s 拿不到坐标就直接发,后端会回退到常用地址;
 *    紧急场景里"晚 3 秒"比"位置不准"更糟。
 * 2) **文案分级**。全失败时不能只显示"发送失败",必须给出可执行的下一步:
 *    复制求助文案 + 一键拨 120。
 * 3) **结果落本地**。`mb_emergency_last` 让"家人收到了吗"能立刻回答,
 *    不用再打一次接口(那时可能已经没网了)。
 */

import Taro from '@tarojs/taro';
import { notifyEmergency } from '../family';
import type { EmergencyResponse, EmergencyResultRow } from './types';

const LAST_KEY = 'mb_emergency_last';
const LOCATE_TIMEOUT_MS = 3000;

export interface Coords {
  latitude: number;
  longitude: number;
  address?: string;
}

/** 取实时位置。失败/超时/用户拒绝都返回 null,绝不抛。 */
export async function locate(timeout = LOCATE_TIMEOUT_MS): Promise<Coords | null> {
  return new Promise<Coords | null>((resolve) => {
    let done = false;
    const timer = setTimeout(() => {
      if (!done) {
        done = true;
        resolve(null);
      }
    }, timeout);
    try {
      Taro.getLocation({
        type: 'gcj02',
        isHighAccuracy: true,
        success: (res) => {
          if (done) return;
          done = true;
          clearTimeout(timer);
          resolve({ latitude: res.latitude, longitude: res.longitude });
        },
        fail: () => {
          if (done) return;
          done = true;
          clearTimeout(timer);
          resolve(null);
        },
      });
    } catch {
      if (!done) {
        done = true;
        clearTimeout(timer);
        resolve(null);
      }
    }
  });
}

function uid(): string {
  return `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

/**
 * 触发求助。request_id 由调用方传入,保证"重试/双击"命中后端同一条事件。
 *
 * coords 语义:
 *   undefined → 自己定位(3s 超时)
 *   null      → 明确不定位(后端回退常用地址)
 *   对象      → 用调用方已拿到的坐标(浮球会先进入"正在获取位置"状态,避免重复定位)
 */
export async function triggerEmergency(opts: {
  text: string;
  symptom?: string;
  source: 'voice' | 'longpress' | 'page' | 'consult_keyword';
  requestId?: string;
  withLocation?: boolean;
  coords?: Coords | null;
}): Promise<EmergencyResponse> {
  const requestId = opts.requestId || uid();
  let coords: Coords | null;
  if (opts.coords !== undefined) coords = opts.coords;
  else if (opts.withLocation === false) coords = null;
  else coords = await locate();
  const payload = {
    emergency_text: (opts.text || '紧急求助').slice(0, 200),
    symptom: opts.symptom,
    latitude: coords?.latitude,
    longitude: coords?.longitude,
    address: coords?.address,
    request_id: requestId,
    trigger_source: opts.source,
  };

  try {
    const res = await notifyEmergency(payload);
    rememberLast(res);
    return res;
  } catch (err) {
    const failed: EmergencyResponse = {
      ok: false,
      summary: { total: 0, delivered: 0, failed: 0, skipped: 0 },
      results: [],
    };
    rememberLast(failed);
    // 网络失败时把文案留下来,让用户能复制发给家人
    await copyFallbackText(opts.text);
    return failed;
  }
}

function rememberLast(res: EmergencyResponse): void {
  try {
    Taro.setStorageSync(LAST_KEY, { ...res, at: Date.now() });
  } catch {
    /* ignore */
  }
}

export function lastEmergency(): (EmergencyResponse & { at: number }) | null {
  try {
    const v = Taro.getStorageSync(LAST_KEY);
    return v || null;
  } catch {
    return null;
  }
}

/** 把求助文案复制到剪贴板(全通道失败时的最后手段)。 */
export async function copyFallbackText(text?: string): Promise<void> {
  const body =
    text ||
    `我在外面需要帮助，请尽快联系我。(${new Date().toLocaleString('zh-CN')})`;
  try {
    await Taro.setClipboardData({ data: body });
  } catch {
    /* 用户可能拒绝剪贴板权限,静默 */
  }
}

/** 把人话结果拼出来: "已通知 2/3 位家人 · 1 位走短信" */
export function describeResult(res: EmergencyResponse): string {
  const s = res.summary;
  if (!s || !s.total) return '还没有绑定家人，点这里去绑定';
  if (res.deduped) return `刚刚已经通知过 ${s.delivered} 位家人，不用重复发送`;
  const viaSms = (res.results || []).filter((r) => r.channel === 'sms' && r.status === 'sent').length;
  const tail = viaSms > 0 ? ` · ${viaSms} 位走短信` : '';
  if (s.delivered > 0) return `已通知 ${s.delivered}/${s.total} 位家人${tail}`;
  if ((s.mock || 0) > 0) return `已向 ${s.mock} 位家人发起通知（开发环境，未真正下发）`;
  if (s.failed > 0) return `${s.failed} 位家人发送失败，已复制求助文案`;
  return '家人还没开启紧急通知，已复制求助文案';
}

export function resultTone(res: EmergencyResponse): 'ok' | 'warn' | 'bad' {
  const s = res.summary;
  if (!s || !s.total) return 'warn';
  if (s.delivered > 0) return 'ok';
  if (s.mock && s.mock > 0) return 'warn';
  return 'bad';
}

export function failedReasons(res: EmergencyResponse): string[] {
  return (res.results || [])
    .filter((r: EmergencyResultRow) => r.status === 'failed' || r.status === 'skipped')
    .map((r) => `${r.name || r.member || '家人'}：${r.reason || r.status || '未送达'}`);
}
