/**
 * 用药管理服务 - 方案 CRUD / 今日待办 / 打卡记录 / 概览
 *
 * 后端接口前缀 /api/medication(见 app/routers/medication.py)。
 * 所有请求都带 Bearer token(由 services/api.ts 统一注入与 401 静默重登)。
 */
import { request } from './api';
import type {
  MedicationLog,
  MedicationLogInput,
  MedicationPlan,
  MedicationPlanDetail,
  MedicationPlanInput,
  MedicationReminderConfig,
  MedicationSummary,
  MedicationToday,
} from '@/types';

export interface MedicationPlanList {
  items: MedicationPlan[];
  total: number;
  page: number;
  size: number;
}

export interface MedicationLogList {
  items: MedicationLog[];
  total: number;
  page: number;
  size: number;
}

/** 方案列表 */
export function listPlans(params?: {
  status?: 'all' | 'active' | 'paused' | 'finished';
  keyword?: string;
  page?: number;
  size?: number;
}) {
  const q: string[] = [];
  if (params?.status) q.push(`status=${encodeURIComponent(params.status)}`);
  if (params?.keyword) q.push(`keyword=${encodeURIComponent(params.keyword)}`);
  if (params?.page) q.push(`page=${params.page}`);
  if (params?.size) q.push(`size=${params.size}`);
  const qs = q.length ? `?${q.join('&')}` : '';
  return request<MedicationPlanList>({ url: `/api/medication/plans${qs}` });
}

/** 方案详情(含近 7 日统计与最近记录) */
export function getPlan(id: number, logLimit = 20) {
  return request<MedicationPlanDetail>({
    url: `/api/medication/plans/${id}?log_limit=${logLimit}`,
  });
}

/** 新建方案 */
export function createPlan(data: MedicationPlanInput) {
  return request<MedicationPlan>({
    url: '/api/medication/plans',
    method: 'POST',
    data: data as Record<string, unknown>,
  });
}

/** 编辑方案(只传要修改的字段) */
export function updatePlan(id: number, data: MedicationPlanInput) {
  return request<MedicationPlan>({
    url: `/api/medication/plans/${id}`,
    method: 'PUT',
    data: data as Record<string, unknown>,
  });
}

/** 删除方案(后端软删,历史记录保留) */
export function deletePlan(id: number) {
  return request<{ id: number; deleted: boolean }>({
    url: `/api/medication/plans/${id}`,
    method: 'DELETE',
  });
}

/** 暂停 / 恢复 / 结束 */
export function setPlanStatus(id: number, status: 'active' | 'paused' | 'finished') {
  return request<MedicationPlan>({
    url: `/api/medication/plans/${id}/status`,
    method: 'POST',
    data: { status },
  });
}

/** 某日待办(date 缺省为今天) */
export function getToday(date?: string) {
  const qs = date ? `?date=${encodeURIComponent(date)}` : '';
  return request<MedicationToday>({ url: `/api/medication/today${qs}` });
}

/** 打卡(已服/跳过);同一时点重复提交是覆盖,不产生重复记录 */
export function createLog(data: MedicationLogInput) {
  return request<MedicationLog>({
    url: '/api/medication/logs',
    method: 'POST',
    data: data as unknown as Record<string, unknown>,
  });
}

/** 记录查询 */
export function listLogs(params?: {
  plan_id?: number;
  start?: string;
  end?: string;
  page?: number;
  size?: number;
}) {
  const q: string[] = [];
  if (params?.plan_id) q.push(`plan_id=${params.plan_id}`);
  if (params?.start) q.push(`start=${encodeURIComponent(params.start)}`);
  if (params?.end) q.push(`end=${encodeURIComponent(params.end)}`);
  if (params?.page) q.push(`page=${params.page}`);
  if (params?.size) q.push(`size=${params.size}`);
  const qs = q.length ? `?${q.join('&')}` : '';
  return request<MedicationLogList>({ url: `/api/medication/logs${qs}` });
}

/** 撤销一条记录(误打卡) */
export function deleteLog(id: number) {
  return request<{ id: number; deleted: boolean }>({
    url: `/api/medication/logs/${id}`,
    method: 'DELETE',
  });
}

/** 概览:方案数 / 今日进度 / 近 7 日依从性 / 提醒通道 */
export function getSummary() {
  return request<MedicationSummary>({ url: '/api/medication/summary' });
}

/** 提醒通道配置(是否已接入微信订阅消息) */
export function getReminderConfig() {
  return request<MedicationReminderConfig>({ url: '/api/medication/reminder-config' });
}

/** 立即处理我的到期提醒(模板已配置时才可能有实际推送) */
export function dispatchReminders() {
  return request<{ scheduler_running: boolean; result: Record<string, number> }>({
    url: '/api/medication/reminders/dispatch',
    method: 'POST',
  });
}

export default {
  listPlans,
  getPlan,
  createPlan,
  updatePlan,
  deletePlan,
  setPlanStatus,
  getToday,
  createLog,
  listLogs,
  deleteLog,
  getSummary,
  getReminderConfig,
  dispatchReminders,
};
