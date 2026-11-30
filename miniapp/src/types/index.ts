// 全局类型定义

export interface UserProfile {
  user_id: number;
  openid_masked?: string;
  nickname?: string;
  avatar_url?: string;
  phone_masked?: string;
  created_at?: string;
  /** 登录资料:性别(profile_gender),新会话创建时由后端预填 */
  gender?: string;
  /** 登录资料:年龄(profile_age),新会话创建时由后端预填 */
  age?: number;
}

export interface WxLoginResult {
  token: string;
  expires_in: number;
  user_id: number;
  is_new: boolean;
}

export interface SessionBrief {
  session_id: string;
  stage: number;
  is_complete: boolean;
  has_report?: boolean;
  /**
   * 本次会话由「个人资料」页自动带入的基本信息(后端在新建/恢复会话时同步)。
   * 仅包含确实带入了的字段,用于向用户展示"已经帮你填好了"。
   */
  profile_prefilled?: { name?: string; gender?: string; age?: number };
  /** 阶段1 仍缺失的基本项(姓名/性别/年龄),本次问诊需要继续询问 */
  profile_missing?: string[];
}

/** .skill 工具固定返回信封（与后端 skilltools.executor.SkillResult 一一对应） */
export interface SkillResult {
  ok: boolean;
  tool_id: string;
  display: string;
  data: Record<string, unknown>;
  error: string | null;
  latency_ms: number;
  source: string;
}

export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  isReport?: boolean;
  streaming?: boolean;
  // 多模态输入:用户上传的图片(本地临时路径),用于气泡内缩略图展示
  imageUrl?: string;
  // 该条是否为语音/图片识别生成(用于气泡角标,可选)
  fromMultimodal?: 'voice' | 'image';
  // ReAct 推理过程(步骤时间线)。实时流式累积 + 历史回放回填共用同一字段。
  steps?: ReactStep[];
  // 该轮推理过程为何缺失(历史会话早于上线 / 未开启 / 指定轮无记录)。
  // 有值时必须展示原因,不允许退化成「暂无推理过程」这类空文案。
  stepsMissingReason?: string;
  /**
   * 模型的思维链原文(<think>...</think> 归一化后的可见部分)。
   * 流式累积写到 `content` 之外的这个字段,正文 `content` 只保留最终答复,
   * 这样"正在思考"的过程不会和正式回答混在同一段里。
   */
  thinking?: string;
  // Skill 类工具结果卡片；仅本轮 SSE 产生，历史回放不回填，因此不会改变老消息样式
  skillResult?: SkillResult;
}

// ==================== ReAct 推理过程(可解释性) ====================
/** 一条知识/记忆引用,绑定到正文里的 [n] */
export interface ReactStepRef {
  n: number;
  /** 稳定片段标识:知识库为 {文件名}_chunk_{i},记忆为 {session_id}_t{n} */
  doc_id?: string;
  source?: string;
  chunk_index?: number | null;
  score?: number;
  quote?: string;
  kind?: string;
  session_id?: string;
}

/** 句子级溯源结果:终答正文按句切开后逐句绑定引用 */
export interface ReactSentence {
  text: string;
  refs: ReactStepRef[];
  /** 该句是否引用了知识片段;false 表示通用表述,不丢内容 */
  cited: boolean;
  /**
   * 该句的来源是否由系统按字面重合度「推断绑定」。
   * 模型漏写 [n] 时后端会兜底挂源,但那不是模型显式引用 ——
   * 标 inferred 是为了在界面上和真实引用区分开,避免伪溯源误导用户。
   */
  inferred?: boolean;
}

/** 推理过程的一步(thought / action / observation / final / fallback / note) */
export interface ReactStep {
  seq: number;
  type: 'thought' | 'action' | 'observation' | 'final' | 'fallback' | 'note';
  text?: string;
  ts?: string;
  elapsed_ms?: number;
  status?: string;
  tool?: string | null;
  args?: Record<string, unknown> | null;
  refs?: ReactStepRef[];
  sentences?: ReactSentence[] | null;
  error?: string | null;
}

/** 一轮问答的推理轨迹 */
export interface ReactTraceTurn {
  turn_index: number;
  branch?: string;
  fallback_reason?: string | null;
  steps: ReactStep[];
}

/** GET /api/sessions/{id}/steps 的响应 */
export interface SessionStepsResult {
  session_id: string;
  turns: ReactTraceTurn[];
  /** 整个会话一条步骤记录都没有时的原因说明(不可能是空字符串以外的缺省态) */
  missing_reason?: string;
}

export interface RecordListItem {
  id: number;
  visit_date: string;
  visit_count: number;
  chief_complaint_preview?: string;
}

export interface RecordDetail {
  id: number;
  patient_name: string;
  patient_gender?: string;
  patient_age?: number;
  chief_complaint?: string;
  present_illness?: string;
  past_history?: string;
  system_review?: string;
  personal_history?: string;
  family_history?: string;
  diagnosis?: string;
  full_report?: string;
  visit_date: string;
  visit_count: number;
}

export interface PagedResult<T> {
  items: T[];
  total: number;
  page: number;
  size: number;
}

export interface SSEEvent {
  // step 为 ReAct 推理过程增量事件(后端 react.loop 下发,老版本前端不认识会自然忽略)
  event: 'reply' | 'report' | 'thinking' | 'step' | 'skill_result' | 'end' | 'report_done' | 'error';
  data: string;
}

// ==================== 地理位置 ====================
export interface UserLocation {
  id: number;
  name: string;
  address?: string;
  latitude?: number;
  longitude?: number;
  is_default: boolean;
  created_at: string;
}

// ==================== 家庭成员 ====================
export interface FamilyMember {
  id: number;
  member_name: string;
  relationship?: string;
  gender?: string;
  birth_date?: string;
  phone?: string;
  /** 家庭成员微信号(openid),紧急推送目标;非空即代表已绑定微信 */
  member_openid?: string;
  /** 家庭成员微信昵称,绑定后展示用(需求①:展示『已绑定微信:昵称』) */
  wx_nickname?: string;
  can_view_status: boolean;
  emergency_contact: boolean;
  notify_on_emergency: boolean;
  address_shared: boolean;
  invite_status: 'pending' | 'bound';
  invite_token?: string;
  created_at?: string;
}

// ==================== 紧急求助(实时位置推送) ====================
export interface EmergencyNotifyRequest {
  emergency_text: string;
  latitude?: number;
  longitude?: number;
  address?: string;
  symptom?: string;
}

export interface EmergencyPushResult {
  ok: boolean;
  pushed_count: number;
  is_realtime: boolean;
  results: { member: string; status: string; reason?: string }[];
}

// ==================== 小程序码 ====================
export interface WxacodeResult {
  image_base64?: string;
  content_type: string;
  mock: boolean;
  /** wxacode=微信官方小程序码(扫码可直达小程序) / local=本地兜底码 / none=无图 */
  source?: string;
  /** 降级或失败原因,便于提示与排查 */
  hint?: string;
}

// ==================== 订阅提醒 ====================
export interface ReminderItem {
  id: number;
  template_id: string;
  data: Record<string, unknown>;
  status: string;
  scheduled_at: string;
  sent_at?: string;
  fail_reason?: string;
}

// ==================== 用药管理 ====================
export type MedicationFrequency = 'daily' | 'every_n_days' | 'weekly' | 'as_needed';
export type MedicationPlanStatus = 'active' | 'paused' | 'finished';
export type MedicationMealRelation = 'before' | 'after' | 'with' | 'none';
export type MedicationLogAction = 'taken' | 'skipped';
/** 待办状态:pending 未到点 / taken 已服 / skipped 跳过 / overdue 今天已过点未记 / missed 历史漏服 */
export type MedicationTodoStatus = 'pending' | 'taken' | 'skipped' | 'overdue' | 'missed';

/** 下一次服药时点(next_dose) */
export interface MedicationNextDose {
  plan_date: string;
  plan_time: string;
  at: string;
}

export interface MedicationPlan {
  id: number;
  drug_name: string;
  dosage_value?: number | null;
  dosage_unit?: string;
  /** 后端拼好的展示文案,如「1片」「0.5g」 */
  dosage_text?: string;
  frequency_type: MedicationFrequency;
  frequency_label?: string;
  /** 后端拼好的频率文案,如「每天 2 次 · 08:00、20:00」 */
  frequency_text?: string;
  times: string[];
  weekdays: number[];
  interval_days: number;
  meal_relation: MedicationMealRelation;
  meal_label?: string;
  start_date: string;
  end_date?: string | null;
  instructions?: string;
  status: MedicationPlanStatus;
  reminder_enabled: boolean;
  /** 今天该服的次数(仅 active 计算) */
  today_slots?: number;
  next_dose?: MedicationNextDose | null;
  paused_at?: string | null;
  finished_at?: string | null;
  created_at?: string;
  updated_at?: string;
}

export interface MedicationLog {
  id: number;
  plan_id: number;
  plan_date: string;
  plan_time: string;
  action: MedicationLogAction;
  action_label?: string;
  dosage_value?: number | null;
  dosage_unit?: string;
  dosage_text?: string;
  note?: string;
  recorded_at?: string;
  /** 记录列表接口补充的药名 */
  drug_name?: string;
}

export interface MedicationTodoItem {
  plan_id: number;
  drug_name: string;
  plan_date: string;
  plan_time: string;
  dosage_text?: string;
  meal_label?: string;
  instructions?: string;
  status: MedicationTodoStatus;
  log_id?: number | null;
  recorded_at?: string | null;
}

export interface MedicationTodoSummary {
  total: number;
  done: number;
  skipped: number;
  overdue: number;
  pending: number;
  completion_rate: number;
  pending_plan_count: number;
}

export interface MedicationToday {
  date: string;
  is_today: boolean;
  items: MedicationTodoItem[];
  summary: MedicationTodoSummary;
}

export interface MedicationPlanDetail extends MedicationPlan {
  recent_logs: MedicationLog[];
  log_total: number;
  stats: {
    days: number;
    expected: number;
    taken: number;
    skipped: number;
    missed: number;
    adherence: number;
  };
}

export interface MedicationReminderConfig {
  scene: string;
  template_id: string;
  configured: boolean;
  channel: 'inapp' | 'wx_subscribe';
  horizon_days: number;
  note: string;
}

export interface MedicationSummary {
  plans: { active: number; paused: number; finished: number; total: number };
  today: MedicationTodoSummary;
  week: { days: number; expected: number; taken: number; adherence: number };
  reminder: MedicationReminderConfig;
}

/** 创建/编辑方案的请求体(编辑时只需传要改的字段) */
export interface MedicationPlanInput {
  drug_name?: string;
  dosage_value?: number | null;
  dosage_unit?: string;
  frequency_type?: MedicationFrequency;
  times?: string[];
  weekdays?: number[];
  interval_days?: number;
  meal_relation?: MedicationMealRelation;
  start_date?: string;
  end_date?: string | null;
  instructions?: string;
  reminder_enabled?: boolean;
}

export interface MedicationLogInput {
  plan_id: number;
  plan_date: string;
  plan_time: string;
  action: MedicationLogAction;
  note?: string;
}
