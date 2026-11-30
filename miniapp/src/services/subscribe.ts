import Taro from '@tarojs/taro';
import { request } from './api';
import { SUBSCRIBE_TEMPLATES } from '@/config';
import type { ReminderItem } from '@/types';

const TEMPLATES_KEY = 'mb_templates';
const TEMPLATES_TTL = 24 * 60 * 60 * 1000;

export interface TemplateInfo {
  template_id: string;
  configured: boolean;
}

/**
 * 预取模板配置。
 *
 * 为什么必须预取:`wx.requestSubscribeMessage` 只能由用户点击**同步**触发,
 * 一旦前面 await 了一个网络请求,微信会报
 * `can only be invoked by user TAP gesture`,授权弹窗根本弹不出来。
 * 所以进页面时就先缓存,点击时同步读取。
 */
export async function loadTemplates(force = false): Promise<Record<string, TemplateInfo>> {
  try {
    if (!force) {
      const cached = Taro.getStorageSync(TEMPLATES_KEY);
      if (cached && cached.at && Date.now() - cached.at < TEMPLATES_TTL) {
        return cached.data || {};
      }
    }
  } catch {
    /* ignore */
  }
  try {
    const data = await request<Record<string, TemplateInfo>>({ url: '/api/subscribe/templates' });
    try {
      Taro.setStorageSync(TEMPLATES_KEY, { at: Date.now(), data });
    } catch {
      /* ignore */
    }
    return data || {};
  } catch (err) {
    console.warn('[subscribe] 模板预取失败', err);
    return {};
  }
}

/** 同步读取缓存(供点击链路使用,不能 await) */
export function getCachedTemplate(scene: string): string {
  try {
    const cached = Taro.getStorageSync(TEMPLATES_KEY);
    const info = cached?.data?.[scene];
    if (info?.template_id) return info.template_id;
  } catch {
    /* ignore */
  }
  return SUBSCRIBE_TEMPLATES[scene] || '';
}

/**
 * 家属侧「紧急求助」模板授权。
 *
 * ⚠️ 必须在点击回调里**同步调用**(不要 await 别的请求后再调),
 * 否则微信判定不是用户手势,弹窗不会出现 —— 家属没授权,
 * 紧急求助的订阅消息就永远 43101,只能靠短信兜底。
 */
export function requestFamilyEmergencySubscribe(): Promise<boolean> {
  const tplId = getCachedTemplate('family_emergency');
  if (!tplId) return Promise.resolve(false);
  let task: Promise<{ [k: string]: string }>;
  try {
    task = Taro.requestSubscribeMessage({ tmplIds: [tplId] }) as unknown as Promise<{
      [k: string]: string;
    }>;
  } catch {
    return Promise.resolve(false);
  }
  return task
    .then(async (res) => {
      const accepted = res?.[tplId] === 'accept';
      if (accepted) {
        try {
          await request({
            url: '/api/subscribe/authorize',
            method: 'POST',
            data: { template_id: tplId, scene: 'family_emergency' },
          });
        } catch (err) {
          console.warn('[subscribe] 授权上报失败', err);
        }
      }
      return accepted;
    })
    .catch(() => false);
}

/**
 * 问诊完成场景:请求订阅消息授权并上报后端。
 * 模板 ID 未配置(SUBSCRIBE_TEMPLATES.consult_done 为空)时直接跳过(dev/未申请)。
 */
export async function requestConsultDoneSubscribe(): Promise<void> {
  const tmplId = SUBSCRIBE_TEMPLATES.consult_done || getCachedTemplate('consult_done');
  if (!tmplId) return;
  try {
    await Taro.requestSubscribeMessage({ tmplIds: [tmplId] });
    await request({
      url: '/api/subscribe/authorize',
      method: 'POST',
      data: { template_id: tmplId, scene: 'consult_done' },
    });
  } catch (err) {
    // 用户拒绝或接口异常都不阻断主流程
    console.warn('[subscribe] 授权/上报失败', err);
  }
}

export function createReminder(
  templateId: string,
  data: Record<string, unknown>,
  scheduledAt?: string
) {
  return request<{ id: number }>({
    url: '/api/subscribe/reminders',
    method: 'POST',
    data: { template_id: templateId, data, scheduled_at: scheduledAt },
  });
}

export function listReminders() {
  return request<ReminderItem[]>({ url: '/api/subscribe/reminders' });
}
