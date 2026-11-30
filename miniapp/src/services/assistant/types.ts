/**
 * 语音精灵「小医」的类型契约。
 *
 * 设计原则:意图是**数据**不是代码。intents.ts 里一张表就能覆盖全部页面,
 * matcher/executor 都不出现 switch(intent),以后加页面只追加条目。
 */

/** 小程序页面路径(与 src/app.config.ts 的 pages 一一对应) */
export type PageKey =
  | 'pages/index/index'
  | 'pages/consult/index'
  | 'pages/records/index'
  | 'pages/profile/index'
  | 'pages/recordDetail/index'
  | 'pages/privacy/index'
  | 'pages/location/index'
  | 'pages/family/index'
  | 'pages/login/index'
  | 'pages/share/index'
  | 'pages/familyEmergency/index';

/** 槽位:都是可选的短值,不做嵌套 */
export type Slots = Record<string, string | number | undefined>;

/**
 * 页内动作 id。
 * 命名约定 `<域>_<动作>`;跨页投递时作为 ACTION_HOME_PAGE / ACTION_RUNNERS 的键。
 */
export type ActionId =
  | 'consult_ask'
  | 'consult_new'
  | 'consult_history'
  | 'consult_voice'
  | 'consult_image'
  | 'consult_report'
  | 'consult_stop'
  | 'records_open_latest'
  | 'records_open_index'
  | 'records_refresh'
  | 'records_load_more'
  | 'record_export'
  | 'record_share'
  | 'profile_edit'
  | 'profile_avatar'
  | 'profile_subscribe'
  | 'profile_logout'
  | 'privacy_share_off'
  | 'privacy_cache_off'
  | 'privacy_clear'
  | 'location_pick'
  | 'location_locate'
  | 'location_set_default'
  | 'location_delete'
  | 'family_add'
  | 'family_invite'
  | 'family_accept'
  | 'family_list'
  | 'family_toggle'
  | 'emergency_start'
  | 'emergency_call120'
  | 'emergency_status'
  | 'assistant_cancel'
  | 'assistant_repeat'
  | 'assistant_close'
  | 'assistant_help';

/** 跳转目标。switchTab 不能带 query,所以带参场景一律走 action + pendingIntent */
export type RouteTarget =
  | { type: 'switchTab'; url: string }
  | { type: 'navigateTo'; url: string; params?: Record<string, string> }
  | { type: 'action'; action: ActionId }
  | { type: 'none' };

export type ConfirmLevel = 'none' | 'inline' | 'modal';

export interface IntentDef {
  /** 全局唯一,必须与后端 app/services/assistant_service.py::INTENT_CATALOG 完全一致 */
  id: string;
  /** 给帮助面板/兜底回复用的短标题 */
  title: string;
  /** ≥3 条示例说法(文档与后端 LLM few-shot 共用) */
  examples: string[];
  /** 归一化后**完全相等**即可命中,权重 1.0 */
  exact?: string[];
  /** 包含即加分,权重与命中数与最长词长度相关 */
  keywords: string[];
  /** 带槽位的句式,命中权重 0.90 */
  patterns?: RegExp[];
  /** 缺任一槽位就降级为确认(不带 requiredSlots 表示无槽位要求) */
  requiredSlots?: string[];
  /** 命中该页面时加分(解决「打开记录」在记录页应指"刷新"的歧义) */
  pages?: PageKey[];
  route: RouteTarget;
  confirm?: ConfirmLevel;
  /** 危险动作:无视置信度一律先确认 */
  danger?: boolean;
  /** 同分时的排序优先级,默认 0 */
  priority?: number;
  /** 回给用户的短句(默认用 title) */
  reply?: string;
}

export interface IntentMatch {
  intent: IntentDef | null;
  slots: Slots;
  /** 0~1 */
  confidence: number;
  matchedBy: 'rule' | 'llm' | 'fallback';
  /** 已剥离唤醒词的原话 */
  raw: string;
  /** 是否带了「你好小医」这类唤醒前缀 */
  woken: boolean;
}

/** 精灵状态机 */
export type OrbState =
  | 'hidden'
  | 'greeting'
  | 'idle'
  | 'listening'
  | 'thinking'
  | 'confirming'
  | 'executing'
  | 'feedback'
  | 'error'
  | 'emergency_confirm'
  | 'emergency_locating'
  | 'emergency_sending'
  | 'emergency_result';

/** 紧急求助结果摘要(与后端 /api/family/emergency 的 summary 对齐) */
export interface EmergencySummary {
  total: number;
  delivered: number;
  failed: number;
  skipped: number;
  mock?: number;
}

export interface EmergencyResultRow {
  member_id?: number;
  member?: string;
  name?: string;
  channel?: 'subscribe' | 'sms' | 'none' | string;
  status?: 'sent' | 'mock' | 'failed' | 'skipped' | string;
  reason?: string;
}

export interface EmergencyResponse {
  ok: boolean;
  event_id?: number;
  deduped?: boolean;
  is_realtime?: boolean;
  pushed_count?: number;
  summary?: EmergencySummary;
  results?: EmergencyResultRow[];
}

/** 跨页待处理指令 */
export interface PendingIntent {
  id: string;
  intent: string;
  action: ActionId;
  slots: Slots;
  targetPage: PageKey;
  source: 'voice' | 'longpress' | 'tap' | 'text';
  created_at: number;
  expires_at: number;
}
