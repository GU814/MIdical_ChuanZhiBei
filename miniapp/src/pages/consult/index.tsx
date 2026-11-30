import React, { useEffect, useMemo, useRef, useState } from 'react';
import { View, Text, ScrollView, Textarea, Button, Image } from '@tarojs/components';
import Taro, { useDidHide, useDidShow, useReady } from '@tarojs/taro';
import classnames from 'classnames';
import ChatBubble from '@/components/ChatBubble';
import { streamChat } from '@/services/sse';
import {
  createSession,
  getLatestSession,
  getSessionHistory,
  getSessionReport,
  getSessionSteps,
  listSessions,
  retryReport,
} from '@/services/medical';
import { recognizeImage } from '@/services/multimodal';
import { createRealtimeAsr, describeRealtimeStrategy, type RealtimeAsrLike } from '@/services/asrRealtime';
import { audioArbiter, busyHint } from '@/services/assistant/audioArbiter';
// 问诊页开麦前必须让精灵的口令监听让出 RecorderManager(全局单例)
import { stopWakeListener } from '@/services/assistant/wakeListener';
import { ACTION_EVENT, VOICE_TEXT_EVENT } from '@/services/assistant/executor';
import { consumePendingIntent } from '@/services/assistant/pendingIntent';
import { classifyPrivacyError, ensurePrivacyAuthorized, isPrivacyBlocking, reportPrivacyIssue } from '@/services/privacy';
import { resolveAllIcons, type IconDef } from '@/config/icons';
import { API_BASE, STORAGE_KEYS } from '@/config';
import type { ChatMessage, ReactStep } from '@/types';
import styles from './index.module.scss';
import { withAssistant } from '@/components/AssistantOrb/withAssistant';

const WELCOME_MESSAGE: ChatMessage = {
  id: 'welcome',
  role: 'assistant',
  content:
    '您好,我是 AI 问诊助手。请描述您的主要症状或不适,我将引导您完成问诊并生成报告。\n\n例如:头痛三天,伴有恶心。\n\n您也可以点按语音按钮直接说话,或点按相机按钮上传检查单/病历照片。',
};

/**
 * 图标渲染:统一处理"emoji 字符"与"自定义图片"两种形态。
 * 图片形态用 Image 承载,内联 background 由按钮负责,所以这里只画图标本身。
 */
function Glyph({ icon, size = 40 }: { icon: IconDef; size?: number }) {
  if (icon.type === 'image' && icon.value) {
    return <Image className={styles.iconImg} src={icon.value} mode="aspectFit" />;
  }
  return (
    <Text className={styles.iconGlyph} style={{ fontSize: `${size}rpx`, color: icon.color }}>
      {icon.value}
    </Text>
  );
}

/**
 * 问诊页 - 核心交互页
 * 流程:加载/创建会话 -> 加载历史 -> SSE 流式发送 -> 处理 reply/report/end 事件
 * 多模态入口:🎤 语音识别、🖼️ 图片识别,识别结果作为文本输入复用同一套问诊流程。
 */
function ConsultPage() {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState('');
  const [sending, setSending] = useState(false);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [scrollAnchor, setScrollAnchor] = useState('');
  // 滚动跟随控制:scroll-view 的可视高度 scroll 事件里不提供,需自己测量。
  // atBottomRef 用于判断"用户此刻是否贴在底部",只有贴底才自动跟随新内容。
  const scrollViewHRef = useRef(0);
  const atBottomRef = useRef(true);
  // 多模态交互态:录音中 / 上传识别中
  const [recording, setRecording] = useState(false);
  const [uploading, setUploading] = useState(false);
  // 准实时语音识别的"聆听中"临时文本与已录时长
  const [interimText, setInterimText] = useState('');
  const [listenSec, setListenSec] = useState(0);
  // 按住说话:手指是否滑到"取消区"(上滑取消),驱动按钮文案与松手处理
  const [cancelZone, setCancelZone] = useState(false);
  // 语音被隐私声明挡住时,引导用户改用「系统键盘语音输入」——需要把焦点打进输入框
  const [inputFocus, setInputFocus] = useState(false);
  // 整个会话一条推理步骤都没有时的原因(历史会话早于上线 / 当时未启用),由后端给出
  const [stepsNotice, setStepsNotice] = useState<string | null>(null);
  // 后端在新建/恢复会话时自动带入的个人资料项与仍缺的项,用于如实告知用户
  const [profileTip, setProfileTip] = useState<{
    prefilled: { name?: string; gender?: string; age?: number };
    missing: string[];
  } | null>(null);

  // 图标配置:一次性解析(改 config/icons.ts 即可换图标)
  const icons = useMemo(() => resolveAllIcons(), []);

  const abortRef = useRef<{ abort: () => void } | null>(null);
  // 用 ref 保存最新会话/发送态,供录音回调(挂载时注册一次)安全读取
  const sessionIdRef = useRef<string | null>(null);
  const sendingRef = useRef(false);
  // 准实时语音采集器(PCM 帧 -> 增量解码 -> 定稿)
  const asrRef = useRef<RealtimeAsrLike | null>(null);
  // 按住说话:按下瞬间输入框的原文。转写文字叠加在它之后;取消/失败时原样恢复,
  // 保证用户之前敲的内容永远不会被语音流程吞掉。
  const dictationBaseRef = useRef('');
  // 触摸起点 Y,用于判断"上滑取消"(Taro touch 事件的 clientY)
  const touchStartYRef = useRef(0);
  // 手指是否已进入取消区(ref 版,供 touchend 同步读取,避免 setState 异步导致读到旧值)
  const cancelZoneRef = useRef(false);
  // 一次按压的完整生命周期标记:touchstart 置 true,touchend/cancel 置 false。
  // 用来过滤松开后微信补发的 onClick(否则会二次 start,导致"松手后又开始录音")。
  const pressingRef = useRef(false);
  // 松手早于 start 完成(权限校验异步)时置 true,onStart 到达后立即补做 stop/cancel
  const pendingStopRef = useRef(false);
  // 语音精灵投递来的"要说的话":会话还没加载好时先存着,等 sessionId 就绪再发
  const pendingAskRef = useRef<string | null>(null);
  /** 语音文本因"忙/会话未就绪"被挡下时的重试定时器与计数 */
  const flushRetryRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const flushTriesRef = useRef(0);
  // 后台报告轮询定时器(报告由后端任务生成,前端轮询拿取结果)
  const pollTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const clearPoll = () => {
    if (pollTimerRef.current) {
      clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  };

  // 组件卸载时清理轮询、进行中的流与语音采集器(避免定时器泄漏)
  useEffect(() => {
    return () => {
      clearPoll();
      abortRef.current?.abort();
      // 先归还麦克风占用,再 dispose(否则浮球会一直以为问诊页在录音)
      audioArbiter.release('consult');
      asrRef.current?.dispose();
    };
  }, []);

  // 切 tab / 退后台:录音必须主动收尾,否则 RecorderManager 会一直占用,
  // 回到页面后浮球点不动(仲裁器认为 'consult' 仍持有麦克风)。
  useDidHide(() => {
    if (asrRef.current?.isRecording) {
      void asrRef.current.stop(); // 定稿走 onFinal,已识别文字留在输入框
    }
    audioArbiter.release('consult');
    // 手势中途被打断,复位所有按压态,避免回来后按钮卡在"松开发送"
    pressingRef.current = false;
    pendingStopRef.current = false;
    cancelZoneRef.current = false;
    setCancelZone(false);
    setRecording(false);
    setUploading(false);
  });

  const REPORT_PENDING_ID = 'report-pending';

  // 展示"报告生成中"占位气泡(复用 streaming 指示,不新增样式)
  const showPendingBubble = () => {
    setMessages((prev) =>
      prev.some((m) => m.id === REPORT_PENDING_ID)
        ? prev
        : [
            ...prev,
            {
              id: REPORT_PENDING_ID,
              role: 'assistant' as const,
              content: '📋 正在为您生成问诊报告,请稍候…',
              streaming: true,
            },
          ]
    );
    scrollToBottom(true);
  };

  // 用后台返回的报告正文替换占位气泡
  const appendReportBubble = (report: string) => {
    setMessages((prev) =>
      prev
        .filter((m) => m.id !== REPORT_PENDING_ID)
        .some((m) => m.isReport)
        ? prev.filter((m) => m.id !== REPORT_PENDING_ID)
        : [
            ...prev.filter((m) => m.id !== REPORT_PENDING_ID),
            {
              id: `report-${Date.now()}`,
              role: 'assistant' as const,
              content: report,
              isReport: true,
            },
          ]
    );
    scrollToBottom(true);
  };

  /**
   * 轮询后台报告状态(断点续传核心):
   * running/pending -> 3s 后继续;done -> 渲染报告;failed -> 自动重试一次,再失败提示。
   */
  const pollReport = (sid: string) => {
    clearPoll();
    let ticks = 0;
    let retriedOnce = false;
    pollTimerRef.current = setInterval(async () => {
      ticks += 1;
      if (ticks > 100) {
        // 约 5 分钟仍未完成:停止轮询,保留占位气泡,下次进页会重新续接
        clearPoll();
        return;
      }
      try {
        const st = await getSessionReport(sid);
        if (st.report_status === 'done' && st.report) {
          appendReportBubble(st.report);
          clearPoll();
          return;
        }
        if (st.report_status === 'failed') {
          if (!retriedOnce) {
            retriedOnce = true;
            await retryReport(sid);
            return;
          }
          clearPoll();
          Taro.showToast({ title: '报告生成失败,请稍后重进本页重试', icon: 'none' });
        }
        // none/pending/running: 继续轮询
      } catch {
        /* 网络抖动忽略,下一轮继续 */
      }
    }, 3000);
  };

  /**
   * 进入页面时的断点续传检查:
   * - 报告生成中 -> 续接轮询;
   * - 已生成但历史里没有(旧会话/历史接口截断) -> 直接展示;
   * - 失败 -> 提示可重试。
   */
  const resumeReportCheck = async (sid: string, hasReportInHistory: boolean) => {
    try {
      const st = await getSessionReport(sid);
      if (st.report_status === 'pending' || st.report_status === 'running') {
        showPendingBubble();
        pollReport(sid);
      } else if (st.report_status === 'done' && st.report && !hasReportInHistory) {
        appendReportBubble(st.report);
      }
      // none/failed: 保持安静,不打扰用户
    } catch {
      /* 会话不存在或网络异常:忽略 */
    }
  };

  useEffect(() => {
    sessionIdRef.current = sessionId;
  }, [sessionId]);

  /**
   * 记录后端告知的"资料带入情况"。
   * 后端已在新建/恢复会话时把「个人资料」页的昵称/性别/年龄同步进会话,
   * 这里只负责如实展示:带入了什么、还缺什么,避免用户以为"又要重填一遍"。
   */
  const applyProfileTip = (brief: {
    profile_prefilled?: { name?: string; gender?: string; age?: number };
    profile_missing?: string[];
  }) => {
    const prefilled = brief?.profile_prefilled || {};
    const missing = brief?.profile_missing || [];
    if (!Object.keys(prefilled).length && !missing.length) {
      setProfileTip(null);
      return;
    }
    setProfileTip({ prefilled, missing });
  };

  // 创建语音采集器(仅一次)。RecorderManager 是单例,事件由 LiveAsr 统一注册,
  // 页面只负责把"临时文本/错误"渲染出来,避免重复注册回调导致的多次触发。
  // ⚠️ 必须包 try/catch:构造期若抛异常会冒泡进 useEffect,导致整个问诊页挂掉
  //    —— 表现就是语音与图片入口"一起失效"。这里失败只降级为"语音不可用",页面照常。
  useEffect(() => {
    // 启动自检:一句话确认"小程序正在连哪个后端 / 走哪条识别链路"
    console.info(
      '[Consult] API_BASE =', API_BASE,
      '| 平台 =', Taro.getSystemInfoSync().platform,
      '| 识别链路 =', describeRealtimeStrategy(),
    );
    try {
      // 统一入口:优先微信同声传译插件(实时流式、首字 300~600ms),
      // 插件未启用时自动回退到共享的 LiveAsr 分片链路。
      // ⚠️ 回退分支必须用**共享实例**:RecorderManager 是全局单例,
      // 浮球(语音精灵)也会用它,两个实例会把彼此的回调顶掉。
      asrRef.current = createRealtimeAsr();
    } catch (e) {
      console.error('[Consult] 语音采集器初始化失败,语音输入已降级', e);
      asrRef.current = null;
    }
  }, []);

  /**
   * 校验本地缓存的 session_id 是否仍属于当前用户。
   *
   * 为什么需要:后端 GET /api/sessions/{id}/history 对「不存在的会话」返回
   * 200 + 空列表(而不是 404),前端无法区分「会话是空的」和「这个 ID 根本不存在」。
   * 一旦 storage 里的 ID 失效(换账号、库被重置、会话被删),
   * 每轮发送都会被后端静默新建会话 → 历史永远为空 → 模型反复问同样的问题。
   * 所以用会话列表交叉验证一次。
   */
  const isSessionAlive = async (sid: string): Promise<boolean> => {
    try {
      const { items } = await listSessions(50);
      return (items || []).some((s) => s.session_id === sid);
    } catch {
      // 列表接口偶发失败时不阻断,保持原有行为
      return true;
    }
  };

  const loadSession = async () => {
    setLoading(true);
    try {
      const cached = Taro.getStorageSync(STORAGE_KEYS.SESSION_ID) as string;
      if (cached && (await isSessionAlive(cached))) {
        setSessionId(cached);
        const hasReport = await loadHistory(cached);
        await resumeReportCheck(cached, hasReport);
        return;
      }
      try {
        // 复用最近一条会话(不论是否已完成),保证历史可回溯;
        // 只有当该用户从未有过会话时后端才返回 404,此时才新建。
        const latest = await getLatestSession();
        setSessionId(latest.session_id);
        applyProfileTip(latest);
        Taro.setStorageSync(STORAGE_KEYS.SESSION_ID, latest.session_id);
        const hasReport = await loadHistory(latest.session_id);
        await resumeReportCheck(latest.session_id, hasReport);
      } catch {
        // 该用户暂无任何会话:静默降级为新建,无需提示用户。
        await createNewSession();
      }
    } catch (err) {
      console.error('[Consult] 加载会话失败', err);
      setMessages([WELCOME_MESSAGE]);
    } finally {
      setLoading(false);
    }
  };

  /**
   * 把后端推理步骤回填到历史气泡上(历史回放的核心)。
   *
   * 后端 session_steps 以 (session_id, turn_index) 定位,turn_index = 该轮开始前
   * conversation_history 长度 // 2;而历史 items 是扁平按序返回的第 idx 条,
   * 因此第 idx 条助手回复对应 turn_index = idx // 2。
   *
   * 兜底策略(不允许出现「暂无推理过程」空态):
   * - 有步骤 -> 按 seq 排序后挂到对应气泡,完整回放;
   * - 部分轮次缺失 -> 在该轮气泡上写明「第 N 轮未记录」的原因;
   * - 整条会话都没有 -> 用后端 missing_reason(上线前旧会话 / 当时未启用)统一提示。
   */
  const attachStepsToHistory = async (
    sid: string,
    messages: ChatMessage[]
  ): Promise<ChatMessage[]> => {
    if (!sid) return messages;
    try {
      const data = await getSessionSteps(sid);
      const byTurn = new Map<number, ReactStep[]>();
      for (const t of data.turns || []) {
        const steps = [...(t.steps || [])].sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0));
        if (steps.length > 0) byTurn.set(t.turn_index, steps);
      }

      let matched = 0;
      const next = messages.map((m, idx) => {
        if (m.role !== 'assistant') return m;
        const steps = byTurn.get(Math.floor(idx / 2));
        if (steps && steps.length > 0) {
          matched += 1;
          return { ...m, steps, stepsMissingReason: undefined };
        }
        // 该轮没有步骤:给出明确原因,而不是什么都不显示
        if (byTurn.size > 0) {
          return {
            ...m,
            stepsMissingReason: `第 ${Math.floor(idx / 2) + 1} 轮问答未记录推理过程,可能当时未命中直接问答分支,或该轮产生于「推理过程」功能上线前。`,
          };
        }
        return m;
      });

      if (matched === 0 && data.missing_reason) {
        setStepsNotice(data.missing_reason);
      } else {
        setStepsNotice(null);
      }
      return next;
    } catch {
      // 步骤接口异常绝不能影响历史消息的正常展示
      return messages;
    }
  };

  const loadHistory = async (sid: string): Promise<boolean> => {
    try {
      const { items } = await getSessionHistory(sid, 0, 50);
      if (!items || items.length === 0) {
        setMessages([WELCOME_MESSAGE]);
        setStepsNotice(null);
        return false;
      }
      const history: ChatMessage[] = items.map((item, idx) => ({
        id: `history-${idx}`,
        role: item.role === 'user' ? 'user' : 'assistant',
        content: item.content,
        isReport: item.role === 'assistant' && item.content.includes('## '),
        imageUrl: (item as { image_url?: string }).image_url,
      }));
      const withSteps = await attachStepsToHistory(sid, history);
      setMessages(withSteps);
      // 切会话/首次加载属于"用户主动换了内容",强制回到底部展示最新一条
      setTimeout(() => scrollToBottom(true), 100);
      return withSteps.some((m) => m.isReport);
    } catch (err) {
      console.error('[Consult] 加载历史失败', err);
      setMessages([WELCOME_MESSAGE]);
      setStepsNotice(null);
      return false;
    }
  };

  const createNewSession = async () => {
    try {
      const session = await createSession();
      setSessionId(session.session_id);
      // 新建时会话会自动带入个人资料:如实告知用户,省去重复作答
      applyProfileTip(session);
      Taro.setStorageSync(STORAGE_KEYS.SESSION_ID, session.session_id);
      setMessages([WELCOME_MESSAGE]);
    } catch (err) {
      console.error('[Consult] 创建会话失败', err);
      Taro.showToast({ title: '初始化失败,请重试', icon: 'none' });
      setMessages([WELCOME_MESSAGE]);
    }
  };

  // 主动「新建对话」:只新建,不删除旧会话(旧会话仍可从「历史会话」回溯)
  const handleNewSession = async () => {
    if (sending || recording || uploading) {
      Taro.showToast({ title: '请等待当前操作结束', icon: 'none' });
      return;
    }
    const res = await Taro.showModal({
      title: '新建对话',
      content: '开始一个新的问诊对话?当前对话会保留,可在「历史会话」中查看。',
      confirmColor: '#2a5d7c',
    });
    if (!res.confirm) return;
    try {
      clearPoll();
      await createNewSession();
      setInput('');
      Taro.showToast({ title: '已新建对话', icon: 'success' });
    } catch (err) {
      console.error('[Consult] 新建会话失败', err);
      Taro.showToast({ title: '新建失败', icon: 'none' });
    }
  };

  // 历史会话回溯:列出该用户全部会话,选择后加载其完整消息
  const handleHistory = async () => {
    if (sending || recording || uploading) {
      Taro.showToast({ title: '请等待当前操作结束', icon: 'none' });
      return;
    }
    try {
      const { items } = await listSessions(20);
      if (!items || items.length === 0) {
        Taro.showToast({ title: '暂无历史会话', icon: 'none' });
        return;
      }
      // 微信 showActionSheet 最多 6 项
      const shown = items.slice(0, 6);
      const labels = shown.map((s) => {
        const time = (s.updated_at || '').slice(5, 16);
        const title = s.title || (s.message_count ? '对话记录' : '空会话');
        const cur = s.session_id === sessionId ? ' · 当前' : '';
        return `${time} ${title}${cur}`;
      });
      const picked = await Taro.showActionSheet({ itemList: labels });
      const target = shown[picked.tapIndex];
      if (!target || target.session_id === sessionId) return;
      clearPoll();
      setSessionId(target.session_id);
      // 切到历史会话:资料带入情况未知,先清掉提示,避免展示与当前会话不符的信息
      setProfileTip(null);
      Taro.setStorageSync(STORAGE_KEYS.SESSION_ID, target.session_id);
      const hasReport = await loadHistory(target.session_id);
      await resumeReportCheck(target.session_id, hasReport);
    } catch (err) {
      // 用户点击取消会走进 catch,静默忽略
      const msg = err instanceof Error ? err.message : String(err);
      if (msg.includes('cancel')) return;
      console.error('[Consult] 加载会话列表失败', err);
    }
  };

  // ============ 核心:把一段文本作为用户输入,跑现有 SSE 问诊流程 ============
  const runChatTurn = (messageText: string, userMsg: ChatMessage) => {
    const sid = sessionIdRef.current;
    if (!messageText.trim() || !sid || sendingRef.current) return;

    const typingId = `bot-${Date.now()}`;
    setMessages((prev) => [...prev, userMsg]);
    setInput('');
    setSending(true);
    sendingRef.current = true;
    scrollToBottom(true);

    setMessages((prev) => [
      ...prev,
      { id: typingId, role: 'assistant', content: '', streaming: true, steps: [] },
    ]);
    // 新开一轮:先清掉上一会话残留的缺失提示
    setStepsNotice(null);
    scrollToBottom(true);

    abortRef.current?.abort();
    // 🔴 BUG修复(2026-10-21):检测重复片段无限循环,超过阈值主动断开
    let repeatCount = 0;
    let lastChunk = '';
    const MAX_REPEAT = 10;  // 允许同一片段最多重复10次(正常流式不会重复)
    const controller = streamChat({
      url: '/api/chat',
      body: { message: messageText, session_id: sid },
      onEvent: (ev) => {
        switch (ev.event) {
          case 'thinking':
            // 推理模型的「思考过程」:累加到当前机器人气泡,不影响正文
            setMessages((prev) =>
              prev.map((m) =>
                m.id === typingId
                  ? { ...m, thinking: (m.thinking || '') + ev.data }
                  : m
              )
            );
            scrollToBottom();
            break;
          case 'reply':
            // 🔴 BUG修复(2026-10-21):防止重复片段无限累加
            // 检测1:末尾已包含本次 chunk → 跳过累加
            // 检测2:同一 chunk 重复 >MAX_REPEAT 次 → 主动断开连接
            {
              const newChunk = ev.data || '';
              if (!newChunk) break;
              
              // 重复检测:同一片段连续出现
              if (newChunk === lastChunk) {
                repeatCount++;
                if (repeatCount >= MAX_REPEAT) {
                  console.error('[SSE] 检测到无限循环(同一片段重复', repeatCount, '次),主动断开:', newChunk.slice(0, 30));
                  controller.abort();
                  setMessages((prev) =>
                    prev
                      .filter((m) => m.id !== typingId)
                      .concat({
                        id: `err-${Date.now()}`,
                        role: 'assistant',
                        content: `⚠️ 检测到输出异常(无限重复),已自动终止。请重试或联系管理员。`,
                      })
                  );
                  setSending(false);
                  sendingRef.current = false;
                  break;
                }
              } else {
                lastChunk = newChunk;
                repeatCount = 1;
              }

              setMessages((prev) =>
                prev.map((m) => {
                  if (m.id !== typingId) return m;
                  // 判重:末尾已包含本次 chunk → 跳过累加
                  if (m.content.endsWith(newChunk)) {
                    console.warn('[SSE] 跳过重复片段:', newChunk.slice(0, 30));
                    return m;
                  }
                  return { ...m, content: m.content + newChunk, streaming: true };
                })
              );
            }
            break;
          case 'step':
            // ReAct 推理过程增量:按 seq 去重排序后累积到当前气泡
            try {
              const step = JSON.parse(ev.data) as ReactStep;
              if (step && typeof step.seq === 'number') {
                setMessages((prev) =>
                  prev.map((m) =>
                    m.id === typingId
                      ? {
                          ...m,
                          steps: [
                            ...(m.steps || []).filter((s) => s.seq !== step.seq),
                            step,
                          ].sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0)),
                        }
                      : m
                  )
                );
                scrollToBottom();
              }
            } catch {
              /* 非 JSON 负载忽略,不影响正文 */
            }
            break;
          case 'skill_result':
            // Skill 类工具的固定信封：整块挂到当前气泡，由 ChatBubble 渲染卡片。
            // 解析失败时忽略，绝不把原始 JSON 泄漏到正文里。
            try {
              const skill = JSON.parse(ev.data);
              if (skill && typeof skill.tool_id === 'string') {
                setMessages((prev) =>
                  prev.map((m) =>
                    m.id === typingId ? { ...m, skillResult: skill } : m
                  )
                );
                scrollToBottom();
              }
            } catch {
              /* 非法负载忽略，不影响正文 */
            }
            break;
          case 'report':
            setMessages((prev) =>
              prev.map((m) =>
                m.id === typingId
                  ? {
                      ...m,
                      content: m.isReport ? m.content + ev.data : ev.data,
                      isReport: true,
                      streaming: true,
                    }
                  : m
              )
            );
            break;
          case 'end':
            try {
              const endData = JSON.parse(ev.data);
              // 采纳后端回传的 session_id:后端在「传进来的 ID 查不到」时会静默新建会话,
              // 若不在这里同步,下一轮仍拿旧 ID 去请求,就会每轮都开一个新会话、
              // 历史永远为空(模型只能看到本轮一句话,反复问同样的问题)。
              const nextSid = typeof endData.session_id === 'string' ? endData.session_id : '';
              if (nextSid && nextSid !== sessionIdRef.current) {
                setSessionId(nextSid);
                Taro.setStorageSync(STORAGE_KEYS.SESSION_ID, nextSid);
              }
              const finalText =
                typeof endData.reply_clean === 'string' && endData.reply_clean
                  ? endData.reply_clean
                  : null;
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === typingId
                    ? {
                        ...m,
                        content: finalText ?? m.content,
                        streaming: false,
                        // 本轮没有推理步骤时说明原因,而不是留下「暂无推理过程」空态
                        stepsMissingReason:
                          endData.react_enabled === false
                            ? '当前服务未启用推理过程记录(ENABLE_REACT=false),本轮不展示推理步骤。'
                            : m.stepsMissingReason,
                      }
                    : m
                )
              );
              // 后台报告架构:问诊完成但报告未就绪 -> 展示占位气泡并轮询续传
              // 优先用本轮 end 事件里的新 ID(刚 setSessionId 时 ref 还没随渲染更新)
              const sid = nextSid || sessionIdRef.current;
              if (
                sid &&
                endData.is_complete &&
                endData.report_status &&
                endData.report_status !== 'done'
              ) {
                setTimeout(() => {
                  showPendingBubble();
                  pollReport(sid);
                }, 300);
              }
            } catch {
              setMessages((prev) =>
                prev.map((m) => (m.id === typingId ? { ...m, streaming: false } : m))
              );
            }
            setSending(false);
            sendingRef.current = false;
            break;
          case 'report_done':
            setMessages((prev) =>
              prev.map((m) =>
                m.id === typingId ? { ...m, isReport: true, streaming: false } : m
              )
            );
            setSending(false);
            sendingRef.current = false;
            break;
          case 'error':
            setMessages((prev) =>
              prev
                .filter((m) => m.id !== typingId)
                .concat({
                  id: `err-${Date.now()}`,
                  role: 'assistant',
                  content: `⚠️ ${ev.data || '服务异常'}`,
                })
            );
            setSending(false);
            sendingRef.current = false;
            break;
        }
        scrollToBottom();
      },
      onError: (err) => {
        setMessages((prev) =>
          prev
            .filter((m) => m.id !== typingId)
            .concat({
              id: `err-${Date.now()}`,
              role: 'assistant',
              content: `⚠️ 发送失败:${err instanceof Error ? err.message : '网络错误'}`,
            })
        );
        setSending(false);
        sendingRef.current = false;
        // 报错必须让用户看见,不受"用户是否贴底"约束
        scrollToBottom(true);
      },
    });
    abortRef.current = controller;
  };

  // 文字发送
  const sendMessage = () => {
    const text = input.trim();
    if (!text || !sessionId || sending || recording || uploading) return;
    runChatTurn(text, { id: `user-${Date.now()}`, role: 'user', content: text });
  };

  // ============ 语音输入入口(准实时:边说边出字) ============
  /** 收尾:清空聆听态与手势临时态(不碰输入框,输入框由各场景自己处理) */
  const resetListenState = () => {
    setInterimText('');
    setListenSec(0);
    setCancelZone(false);
    cancelZoneRef.current = false;
    pendingStopRef.current = false;
  };

  /**
   * 转写文字合成到输入框:以按下瞬间的原文为前缀,叠加本次识别的累积文本。
   * onInterim/onFinal 给的都是累积文本(逐帧覆盖),所以每帧都从 base 重算,不会越叠越长。
   */
  const composeDictation = (recognized: string): string => {
    const base = dictationBaseRef.current;
    if (!recognized) return base;
    if (!base) return recognized;
    // 中文语境直接拼接;原文以空白/标点结尾时不额外加分隔
    return /[\s，。！？、,.!?]$/.test(base) ? base + recognized : base + recognized;
  };

  /**
   * 录音被隐私声明挡住(112 / banned)时的出路:改用「系统键盘语音输入」。
   *
   * 为什么这是正解:录音接口(RecorderManager.start)是隐私接口,声明没生效就必然失败;
   * 但"点输入框、按键盘右下角的麦克风说话"走的是**系统输入法**,小程序不调用任何
   * 隐私接口、不需要任何声明与权限,落地即用。识别质量由系统输入法保证。
   */
  const offerKeyboardVoice = async () => {
    const r = await Taro.showModal({
      title: '语音暂不可用',
      content:
        '录音需要微信隐私声明,当前版本还没开通。\n' +
        '你仍然可以点「去输入」,在输入框里点键盘右下角的麦克风图标,用系统语音输入说话 —— ' +
        '效果一样,且不需要任何权限。',
      confirmText: '去输入',
      cancelText: '算了',
      confirmColor: '#2a5d7c',
    });
    if (r.confirm) setInputFocus(true);
  };

  /**
   * 启动录音。mode:
   *  - 'dictation':按住说话 —— 转写文字实时写回输入框,定稿后留在输入框由用户确认发送;
   *  - 'send':语音精灵程序化触发 —— 沿用原行为,定稿即发送(保持精灵问答体验不变)。
   */
  const startRecording = async (mode: 'dictation' | 'send' = 'send') => {
    const asr = asrRef.current;
    if (!asr) return;
    // 浮球可能正在做语音口令监听(同样占用 RecorderManager),先让它停下再争抢。
    // stopWakeListener 内部会等录音真正结束,避免 start() 被 LiveAsr 的 recording 守卫吞掉。
    await stopWakeListener();
    if (!audioArbiter.tryAcquire('consult')) {
      const hint = busyHint('consult');
      Taro.showToast({ title: hint || '麦克风正被占用', icon: 'none' });
      pressingRef.current = false;
      return;
    }
    resetListenState();
    // 乐观置位:让按钮立刻变成"正在聆听"状态,老人/小孩能明确感知"按下生效了"
    setRecording(true);
    await asr.start({
      onStart: () => {
        setRecording(true);
        // 松手早于 start 完成:onStart 一到就补做收尾,避免"松手后仍在录音"
        if (pendingStopRef.current) {
          if (cancelZoneRef.current) void cancelDictation();
          else void asr.stop();
        }
      },
      onInterim: (text, sec) => {
        setInterimText(text);
        // 插件路径不产出录音时长,这里兼容 undefined
        setListenSec(sec ?? 0);
        // 流式写回输入框:用户能实时看到文字落进输入区,而不是只在悬浮面板里
        if (mode === 'dictation') setInput(composeDictation(text));
      },
      // 弱网:增量识别连续失败,但录音仍在继续 —— 只提示一次,不打断
      onWeakNet: (msg) => Taro.showToast({ title: msg, icon: 'none' }),
      onAutoStop: () => {
        Taro.showToast({ title: '已达最长录音时长,正在识别', icon: 'none' });
      },
      onError: (msg, issue) => {
        audioArbiter.release('consult');
        setRecording(false);
        resetListenState();
        pressingRef.current = false;
        // 失败时把输入框恢复到按下前的原文,避免半截错误文字留在里面被误发
        if (mode === 'dictation') setInput(dictationBaseRef.current);
        // 隐私/权限类失败:给出真实且可操作的原因(而不是笼统的"录音失败,请重试")
        if (issue && issue.kind !== 'other') {
          if (isPrivacyBlocking(issue)) {
            // 112 / 权限被回收:重试一百次也没用,直接切到"系统键盘语音"
            void offerKeyboardVoice();
            return;
          }
          void reportPrivacyIssue(issue, {
            context: '语音输入无法使用。',
            showContract: issue.kind === 'denied',
          });
          return;
        }
        Taro.showToast({ title: msg, icon: 'none' });
      },
      onFinal: (text) => {
        audioArbiter.release('consult');
        setRecording(false);
        resetListenState();
        pressingRef.current = false;
        // LiveAsr 已保证"空结果只走 onError、不回调 onFinal",这里保留兜底
        if (!text) {
          if (mode === 'dictation') setInput(dictationBaseRef.current);
          Taro.showToast({ title: '没有识别到内容,请靠近麦克风重试', icon: 'none' });
          return;
        }
        if (mode === 'dictation') {
          // 定稿文字留在输入框,用户能明确看到"已成功输入",确认后自行点发送
          setInput(composeDictation(text));
          Taro.showToast({ title: '已转成文字,确认后可发送', icon: 'success' });
          return;
        }
        runChatTurn(text, {
          id: `user-${Date.now()}`,
          role: 'user',
          content: text,
          fromMultimodal: 'voice',
        });
      },
      // 'consult':释放 hooks 时按归属校验,避免被浮球的 release 清掉
    },
      'consult',
    );
    // start 因权限失败时不会进入录音态,这里兜底复位
    if (!asr.isRecording) {
      audioArbiter.release('consult');
      setRecording(false);
      pressingRef.current = false;
    }
  };

  /** 取消本次按住说话:丢弃转写,恢复按下前的输入框原文 */
  const cancelDictation = async () => {
    const asr = asrRef.current;
    audioArbiter.release('consult');
    setRecording(false);
    resetListenState();
    pressingRef.current = false;
    setInput(dictationBaseRef.current);
    if (asr?.isRecording) await asr.cancel();
    Taro.showToast({ title: '已取消录音', icon: 'none' });
  };

  /**
   * 语音精灵程序化触发(consult_voice):保持旧的"点按切换 + 说完即发送"语义。
   * UI 上的语音按钮已改为按住说话手势,不再走这里。
   */
  const toggleRecord = async () => {
    if (sending || uploading) return;
    const asr = asrRef.current;
    if (!asr) {
      Taro.showToast({ title: '当前环境不支持语音输入,请用文字或图片', icon: 'none' });
      return;
    }
    if (asr.isRecording) {
      // 定稿结果统一走 onFinal 回调(自动停止也会走同一条路径)
      await asr.stop();
    } else {
      dictationBaseRef.current = input;
      await startRecording('send');
    }
  };

  // ============ 按住说话(touch 手势) ============
  /** 手指按下:记录原文起点、进入录音态并立即给出视觉反馈 */
  const onPressStart = async (e: { touches?: Array<{ clientY?: number; pageY?: number }> }) => {
    if (sending || uploading) return;
    const asr = asrRef.current;
    if (!asr) {
      Taro.showToast({ title: '当前环境不支持语音输入,请用文字或图片', icon: 'none' });
      return;
    }
    if (asr.isRecording) return; // 防止多指重复触发
    pressingRef.current = true;
    touchStartYRef.current = e?.touches?.[0]?.clientY ?? e?.touches?.[0]?.pageY ?? 0;
    cancelZoneRef.current = false;
    setCancelZone(false);
    // 保存按下前的输入框原文:转写叠加在它后面,取消/失败时原样恢复
    dictationBaseRef.current = input;
    await startRecording('dictation');
  };

  /** 手指移动:上滑超过阈值进入"取消区",松开即丢弃本次识别 */
  const onPressMove = (e: { touches?: Array<{ clientY?: number; pageY?: number }> }) => {
    if (!pressingRef.current) return;
    const y = e?.touches?.[0]?.clientY ?? e?.touches?.[0]?.pageY ?? 0;
    const dy = touchStartYRef.current - y; // 上滑为正
    const inZone = dy > 80; // 约 80px 上滑判定为取消
    if (inZone !== cancelZoneRef.current) {
      cancelZoneRef.current = inZone;
      setCancelZone(inZone);
    }
  };

  /** 手指松开:取消区->丢弃;否则结束录音,定稿文字留在输入框 */
  const onPressEnd = async () => {
    if (!pressingRef.current) return; // 已被 onPressCancel 处理
    pressingRef.current = false;
    const asr = asrRef.current;
    if (cancelZoneRef.current) {
      await cancelDictation();
      return;
    }
    if (!asr?.isRecording) {
      // 还在异步 start 中:标记待停,onStart 到达时补做
      pendingStopRef.current = true;
      return;
    }
    // stop 的定稿走 onFinal('dictation'),文字落输入框
    await asr.stop();
  };

  /** 系统中断手势(来电/切后台等):按取消处理,恢复原文 */
  const onPressCancel = async () => {
    if (!pressingRef.current) return;
    await cancelDictation();
  };

  // ============ 图片识别入口 ============
  const errMsg = (e: unknown): string =>
    e instanceof Error ? e.message : '识别失败,请重试';

  /** 拿到本地图片路径后的统一处理:上传识别 -> 作为一条用户消息进问诊 */
  const afterImagePicked = async (path: string) => {
    try {
      const { text } = await recognizeImage(path);
      if (!text) {
        Taro.showToast({ title: '未识别到信息,请换一张', icon: 'none' });
        return;
      }
      runChatTurn(text, {
        id: `user-${Date.now()}`,
        role: 'user',
        content: text,
        imageUrl: path,
        fromMultimodal: 'image',
      });
    } catch (e) {
      // 后端 503 会把"该拉什么模型、怎么拉"写进 detail,原样展示给用户
      Taro.showModal({
        title: '图片识别暂不可用',
        content: errMsg(e),
        showCancel: false,
        confirmColor: '#2a5d7c',
      });
    }
  };

  /**
   * 备用通道:从「微信聊天记录」里选图(wx.chooseMessageFile)。
   *
   * 为什么要它:chooseMedia 读的是相册/相机,属隐私接口,隐私声明没生效时必然 112;
   * 而 chooseMessageFile 读的是聊天里的文件,**不在隐私接口清单内**,不受声明约束,
   * 未发布的环境也能用。代价是用户要先把照片发到「文件传输助手」再从这里选,
   * 但识别走的是同一条 /api/vision,结果完全一样。
   * ⚠️ 仅手机端可用,开发者工具会报 not supported。
   */
  const pickFromChat = async () => {
    if (sending || recording || uploading) return;
    const fn = (Taro as unknown as {
      chooseMessageFile?: (opts: unknown) => Promise<{
        tempFiles?: Array<{ path?: string; tempFilePath?: string }>;
      }>;
    }).chooseMessageFile;
    if (typeof fn !== 'function') {
      Taro.showModal({
        title: '当前环境不支持',
        content: '请在手机微信里使用「从聊天记录选图」。',
        showCancel: false,
        confirmColor: '#2a5d7c',
      });
      return;
    }
    setUploading(true);
    try {
      const res = await fn.call(Taro, { count: 1, type: 'image' });
      const f = (res?.tempFiles || [])[0] || {};
      const path = String(f.path || f.tempFilePath || '');
      if (!path) return;
      await afterImagePicked(path);
    } catch (e) {
      // 用户取消是常态,静默
      const raw = (e as { errMsg?: string })?.errMsg || '';
      if (raw.includes('cancel')) return;
      Taro.showModal({
        title: '没有选中图片',
        content: raw || '请重试',
        showCancel: false,
        confirmColor: '#2a5d7c',
      });
    } finally {
      setUploading(false);
    }
  };

  /**
   * 112 / 接口被回收时的出路:改用「从聊天记录选图」。
   *
   * 为什么不再只弹「请去后台声明」:声明未生效时用户什么也做不了,
   * 入口就等于死了。这里给一条马上能走通的路,功能不至于整体不可用。
   */
  const offerChatPick = async () => {
    const r = await Taro.showModal({
      title: '换个方式选图',
      content:
        '相册/相机需要微信隐私声明,当前版本还没开通。\n' +
        '可以先把检查单照片发给「文件传输助手」,再点下面的按钮从聊天记录里选 —— ' +
        '识别效果和相册选图完全一样。',
      confirmText: '聊天选图',
      cancelText: '算了',
      confirmColor: '#2a5d7c',
    });
    if (r.confirm) await pickFromChat();
  };

  const pickImage = async () => {
    if (sending || recording || uploading) return;
    // ⚠️ chooseMedia(相册/相机)属于隐私接口「收集你选中的照片或视频信息」:
    //    既要在后台隐私指引里声明(errno 112),也要用户已同意(103/104),缺一不可。
    const auth = await ensurePrivacyAuthorized();
    if (!auth.ok) {
      const issue = auth.issue ?? classifyPrivacyError('privacy authorize failed');
      if (isPrivacyBlocking(issue)) {
        await offerChatPick();
        return;
      }
      void reportPrivacyIssue(issue, { context: '图片输入无法使用。', showContract: true });
      return;
    }
    setUploading(true);
    let picked = '';
    try {
      const res = await Taro.chooseMedia({
        mediaType: ['image'],
        count: 1,
        sourceType: ['album', 'camera'],
        // ⚠️ 必须用原图:compressed 会把长边压到 1KB 级别,药盒上的小字、化验单数值
        //    直接糊掉 —— 这是"图片上传成功但模型什么都不认"的隐形元凶之一。
        //    VISION_MAX_SIZE_MB(默认 10MB)足够兜住手机原图。
        sizeType: ['original'],
      });
      picked = res.tempFiles?.[0]?.tempFilePath || '';
    } catch (e) {
      // 用户取消是常态,必须静默(否则每次取消都弹窗)
      const raw = (e as { errMsg?: string })?.errMsg || '';
      if (raw.includes('cancel')) {
        setUploading(false);
        return;
      }
      // 失败要给出**真实且可操作**的原因:
      // 隐私未声明(112)/权限被回收(banned)/未同意(103·104)/权限被拒,处置方式各不相同
      const issue = classifyPrivacyError(e);
      if (isPrivacyBlocking(issue)) {
        // 112 / banned:重试没有意义,直接给一条不经过相册的通道。
        // ⚠️ 必须先把 uploading 复位:pickFromChat 的守卫会读它,不清就会被自己挡回去。
        setUploading(false);
        await offerChatPick();
        return;
      }
      if (issue.kind !== 'other') {
        void reportPrivacyIssue(issue, { context: '无法打开相册/相机。', showContract: true });
      } else {
        Taro.showModal({
          title: '无法打开相册/相机',
          content: issue.message || '请检查相册与相机权限后重试',
          showCancel: false,
          confirmColor: '#2a5d7c',
        });
      }
      setUploading(false);
      return;
    }
    if (!picked) {
      setUploading(false);
      return;
    }
    await afterImagePicked(picked);
    setUploading(false);
  };

  // ============ 语音精灵「小医」的页内动作 ============
  // 浮球只能"决定做什么",真正的执行必须落回页面自己的函数(它们才持有最新状态)。
  // 一个 Record 查表,新增动作只加一行,不改分发逻辑。

  /** 会话未就绪时先把话存起来,等 onShow 里 loadSession 完成后再发 */
  const flushPendingAsk = () => {
    const text = pendingAskRef.current;
    if (!text) return;
    // ⚠️ 原实现在这里是"没就绪就 return",等于**把用户说出来的话直接扔掉**:
    // 上一轮还在流式输出(sending)时浮球投递过来的文本会永久丢失,
    // 表现就是"明明说了、也识别出来了,但一个字都没进对话"。
    // 现在改为排队重试:等到空闲/会话就绪再发,最多等 ~20s。
    if (!sessionIdRef.current || sendingRef.current) {
      scheduleFlushPendingAsk();
      return;
    }
    pendingAskRef.current = null;
    flushTriesRef.current = 0;
    runChatTurn(text, {
      id: `user-${Date.now()}`,
      role: 'user',
      content: text,
      fromMultimodal: 'voice',
    });
  };

  /** 排队重试发送被"忙/未就绪"挡下的语音文本(有上限,避免无限轮询) */
  const scheduleFlushPendingAsk = () => {
    if (flushRetryRef.current) return;
    // 提升重试上限至 120 次(60 秒),覆盖弱网环境和真机冷启动场景。
    // 原 40 次(20s)在真机首次加载时会话初始化耗时较长,导致语音文本被丢弃。
    if (flushTriesRef.current >= 120) {
      // 超时后显式提示用户,而不是静默丢弃
      pendingAskRef.current = null;
      flushTriesRef.current = 0;
      Taro.showToast({
        title: '语音识别结果未能发送，请手动输入',
        icon: 'none',
        duration: 3000,
      });
      return;
    }
    flushRetryRef.current = setTimeout(() => {
      flushRetryRef.current = null;
      flushTriesRef.current += 1;
      flushPendingAsk();
    }, 500);
  };

  const agentHandlers: Record<string, () => void> = {
    consult_ask: () => flushPendingAsk(),
    consult_new: () => void handleNewSession(),
    consult_history: () => void handleHistory(),
    consult_voice: () => void toggleRecord(),
    consult_image: () => void pickImage(),
    consult_report: () => {
      const sid = sessionIdRef.current;
      if (!sid) {
        Taro.showToast({ title: '还没有生成报告', icon: 'none' });
        return;
      }
      scrollToBottom(true);
      // 复用现成的报告状态检查(会拉取 done 的报告气泡,未完成则继续轮询)
      void resumeReportCheck(sid, false);
    },
    consult_stop: () => abortRef.current?.abort(),
  };

  const handleAgentAction = (action: string, slots?: Record<string, unknown>) => {
    if (action === 'consult_ask' && slots && typeof slots.text === 'string') {
      pendingAskRef.current = slots.text;
    }
    const fn = agentHandlers[action];
    if (fn) fn();
  };

  // 消费语音精灵投递过来的指令。
  // ⚠️ 双通道(onShow + eventCenter)是必要的:不同基础库对"switchTab 到当前 tab
  //    是否触发 onShow"表现不一致,只挂一个会偶发收不到。
  useEffect(() => {
    const onPending = (p: { action: string; slots?: Record<string, unknown> }) => {
      // 本页事件不经过 storage,直接由 executor 触发
      if (p && p.action) handleAgentAction(p.action, p.slots);
    };
    Taro.eventCenter.on(ACTION_EVENT, onPending);
    // 语音识别出来了但没有匹配到指令时:把文本填进输入框,用户改完自己发
    const onVoiceText = (p: { text?: string }) => {
      const t = (p?.text || '').trim();
      if (!t) return;
      setInput(t);
      setInputFocus(true);
      scrollToBottom(true);
    };
    Taro.eventCenter.on(VOICE_TEXT_EVENT, onVoiceText);
    return () => {
      Taro.eventCenter.off(ACTION_EVENT, onPending);
      Taro.eventCenter.off(VOICE_TEXT_EVENT, onVoiceText);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // ============ 滚动跟随:只在用户贴底时自动滚,不抢正在翻历史的人 ============
  // scroll-view 的 scroll 事件 detail 只有 scrollTop/scrollHeight,不含可视高度,只能自己量
  const measureScrollView = () => {
    Taro.createSelectorQuery()
      .select('#msg-scroll')
      .boundingClientRect()
      .exec((res) => {
        const rect = res && res[0];
        const h = rect && typeof rect.height === 'number' ? rect.height : 0;
        if (h > 0) scrollViewHRef.current = h;
      });
  };

  const handleScroll = (e: { detail: { scrollTop: number; scrollHeight: number } }) => {
    if (!scrollViewHRef.current) measureScrollView();
    const d = e && e.detail;
    if (!d) return;
    const viewH = scrollViewHRef.current;
    if (!viewH || !d.scrollHeight) return;
    // 距底 60px 内即视为贴底(留余量,避免气泡底部留白导致永远判不到底)
    atBottomRef.current = d.scrollHeight - d.scrollTop - viewH <= 60;
  };

  /**
   * 滚动到底部。
   * force=true 用于「用户主动触发的新内容」(发消息、切会话、报告出炉、报错),
   * 流式增量走默认值:只有用户本来就贴底才跟随 —— 否则会把正在翻历史的人反复拽回底部,
   * 表现就是"往上滑没反应/自己弹回去"。
   */
  const scrollToBottom = (force = false) => {
    if (!force && !atBottomRef.current) return;
    atBottomRef.current = true;
    setScrollAnchor('');
    setTimeout(() => setScrollAnchor('msg-bottom'), 50);
  };

  useDidShow(() => {
    loadSession();
    // 从其他页面跳过来时,浮球可能已经把"要说的话"排在这里了
    const p = consumePendingIntent('pages/consult/index');
    if (p) handleAgentAction(p.action, p.slots as Record<string, unknown>);
  });

  // 会话就绪后补发排队的问诊文本(浮球可能在 loadSession 完成前就投递了)
  useEffect(() => {
    if (!sessionId || !pendingAskRef.current) return;
    const timer = setTimeout(flushPendingAsk, 150);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId]);

  // 首屏量一次 scroll-view 可视高度(此时布局已稳定,但留一帧余量)
  useReady(() => {
    setTimeout(measureScrollView, 120);
  });

  // 录音面板出现/消失会改变剩余高度,重测一次,否则贴底判定会偏移
  useEffect(() => {
    const timer = setTimeout(measureScrollView, 120);
    return () => clearTimeout(timer);
  }, [recording]);

  const isEmpty = messages.length === 0;
  const inputDisabled = sending || recording || uploading;

  // 资料带入提示的展示文案
  const prefilledText = profileTip
    ? [
        profileTip.prefilled.name,
        profileTip.prefilled.gender,
        profileTip.prefilled.age ? `${profileTip.prefilled.age}岁` : '',
      ]
        .filter(Boolean)
        .join(' · ')
    : '';
  const missingText = profileTip?.missing?.length ? profileTip.missing.join('、') : '';
  const goProfile = () => Taro.switchTab({ url: '/pages/profile/index' });

  return (
    <View className={styles.container}>
      {/* 顶部操作栏:流程指示条已移除,「历史会话 / 新建对话」升级为页面常驻入口 */}
      <View className={styles.actionBar}>
        <Button
          className={classnames(styles.actionBtn, styles.historyBtn)}
          onClick={handleHistory}
        >
          <Text className={styles.actionBtnIcon}>🕘</Text>
          <Text className={styles.actionBtnText}>历史会话</Text>
        </Button>
        <Button
          className={classnames(styles.actionBtn, styles.resetBtn)}
          onClick={handleNewSession}
        >
          <Text className={styles.actionBtnIcon}>＋</Text>
          <Text className={styles.actionBtnText}>新建对话</Text>
        </Button>
      </View>
      <ScrollView
        id="msg-scroll"
        className={styles.scrollArea}
        scrollY
        scrollIntoView={scrollAnchor}
        onScroll={handleScroll}
        enhanced
        showScrollbar={false}
      >
        <View className={styles.scrollInner}>
          {/* 资料自动带入提示:让用户知道"已经帮你填好了、还缺什么",不必重复作答 */}
          {profileTip ? (
            <View className={styles.profileTip}>
              <Text className={styles.profileTipIcon}>👤</Text>
              <Text className={styles.profileTipText}>
                {prefilledText
                  ? `已自动带入个人资料：${prefilledText}`
                  : '个人资料暂无可带入的信息'}
                {missingText ? `；还需补充：${missingText}` : '；基本信息已齐全'}
              </Text>
              <Text className={styles.profileTipLink} onClick={goProfile}>
                去完善
              </Text>
            </View>
          ) : null}
          {/* 整条会话都没有推理步骤时,在会话顶部用后端给的原因统一说明 */}
          {stepsNotice ? (
            <View className={styles.stepsNotice}>
              <Text className={styles.stepsNoticeIcon}>🧠</Text>
              <Text className={styles.stepsNoticeText}>{stepsNotice}</Text>
            </View>
          ) : null}
          {loading ? (
            <View className={styles.emptyState}>
              <Text className={styles.emptyIcon}>⏳</Text>
              <Text className={styles.emptyText}>正在加载问诊…</Text>
            </View>
          ) : isEmpty ? (
            <View className={styles.emptyState}>
              <Text className={styles.emptyIcon}>💬</Text>
              <Text className={styles.emptyText}>
                开始描述您的症状,与 AI 医生对话
              </Text>
            </View>
          ) : (
            messages.map((msg) => (
              <ChatBubble
                key={msg.id}
                role={msg.role}
                content={msg.content}
                isReport={msg.isReport}
                streaming={msg.streaming}
                imageUrl={msg.imageUrl}
                fromMultimodal={msg.fromMultimodal}
                thinking={msg.thinking}
                steps={msg.steps}
                stepsMissingReason={msg.stepsMissingReason}
                skillResult={msg.skillResult}
              />
            ))
          )}
          <View id="msg-bottom" />
        </View>
      </ScrollView>
      {/* 聆听中面板:按住说话期间实时显示识别文字与明确的操作提示 */}
      {recording ? (
        <View className={classnames(styles.listeningPanel, cancelZone && styles.listeningPanelCancel)}>
          <View className={styles.listeningHead}>
            <View className={styles.waveDot} />
            <Text className={styles.listeningTitle}>
              {cancelZone ? '松开取消本次录音' : '正在聆听…松开发送'}
            </Text>
            <Text className={styles.listeningTimer}>{Math.floor(listenSec)}″</Text>
          </View>
          <Text className={styles.listeningText}>
            {interimText || '请直接说出您的症状,文字会实时填入下方输入框'}
          </Text>
          <Text className={styles.listeningHint}>上滑手指到此处可取消,文字不会输入</Text>
        </View>
      ) : null}

      <View id="input-bar" className={styles.inputBar}>
        <Button
          className={classnames(
            styles.mediaBtn,
            recording && styles.mediaBtnRecording,
            cancelZone && styles.mediaBtnCancel
          )}
          style={{ backgroundImage: (recording ? icons.voiceActive : icons.voice).bgColor }}
          disabled={sending || uploading}
          onTouchStart={onPressStart}
          onTouchMove={onPressMove}
          onTouchEnd={onPressEnd}
          onTouchCancel={onPressCancel}
        >
          <Glyph icon={recording ? icons.voiceActive : icons.voice} size={44} />
          <Text className={styles.mediaBtnLabel}>
            {cancelZone ? '松开取消' : recording ? '松开发送' : '按住说话'}
          </Text>
        </Button>
        <Button
          className={styles.mediaBtn}
          style={{ backgroundImage: icons.image.bgColor }}
          disabled={inputDisabled}
          onClick={pickImage}
        >
          {uploading ? (
            <Text className={styles.iconGlyph} style={{ fontSize: '40rpx' }}>
              ⏳
            </Text>
          ) : (
            <Glyph icon={icons.image} size={44} />
          )}
          <Text className={styles.mediaBtnLabel}>{uploading ? '识别中' : icons.image.label || '图片'}</Text>
        </Button>
        <Textarea
          className={styles.input}
          value={input}
          focus={inputFocus}
          onBlur={() => setInputFocus(false)}
          onInput={(e) => setInput(e.detail.value)}
          placeholder={recording ? '正在聆听,可直接说话…' : '请输入您的症状或问题…'}
          maxlength={500}
          autoHeight
          showConfirmBar={false}
          adjustPosition
        />
        <Button
          className={classnames(
            styles.sendBtn,
            (!input.trim() || inputDisabled) && styles.sendBtnDisabled
          )}
          disabled={!input.trim() || inputDisabled}
          onClick={sendMessage}
        >
          {sending ? (
            <View>
              <Text className={styles.loadingDot}>.</Text>
              <Text className={styles.loadingDot}>.</Text>
              <Text className={styles.loadingDot}>.</Text>
            </View>
          ) : (
            <Text className={styles.sendText}>发送</Text>
          )}
        </Button>
      </View>
    </View>
  );
}

export default withAssistant(ConsultPage, 'pages/consult/index');
