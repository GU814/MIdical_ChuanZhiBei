import { useCallback, useEffect, useRef, useState } from 'react';
import { View, Text } from '@tarojs/components';
import Taro, { useDidHide, useDidShow } from '@tarojs/taro';
import classnames from 'classnames';
import { ASSISTANT } from '@/config';
import { ensurePrivacyAuthorized, isPrivacyBlocking } from '@/services/privacy';
import { getSharedLiveAsr, type LiveAsr } from '@/services/asrStream';
import { audioArbiter, busyHint } from '@/services/assistant/audioArbiter';
import {
  confirmText,
  needsConfirm,
  rememberIntent,
  resolveIntent,
  startWakeListener,
  stopWakeListener,
} from '@/services/assistant';
import { isTabPage, runRoute, VOICE_TEXT_EVENT } from '@/services/assistant/executor';
import {
  copyFallbackText,
  describeResult,
  lastEmergency,
  locate,
  triggerEmergency,
} from '@/services/assistant/emergency';
import type {
  EmergencyResponse,
  IntentMatch,
  OrbState,
  PageKey,
} from '@/services/assistant/types';
import { isIsland, reduce } from './stateMachine';
import { OrbCore } from './OrbVisual';
import AssistantPanel from './AssistantPanel';
import styles from './index.module.scss';

/** 单次聆听上限。60s 是 RecorderManager 的上限,但对指令来说 12s 已经很长了 */
const LISTEN_MAX_SEC = 12;
/** 长按多久算"紧急求助"(明确意图,跳过确认) */
const LONG_PRESS_MS = 1500;
/** 打完招呼多久收回小球 */
const GREET_MS = 2400;
/** 反馈态停留多久自动回到小球 */
const FEEDBACK_MS = 1800;
/** 「关闭精灵」后多久内不再自动出现 */
const CLOSED_KEY = 'mb_orb_closed_at';
const CLOSED_TTL = 30 * 60 * 1000;

/** 同一进程只自动打招呼一次,避免每切一个页面就弹一次 */
let greetedOnce = false;

function isClosed(): boolean {
  try {
    const at = Number(Taro.getStorageSync(CLOSED_KEY) || 0);
    return at > 0 && Date.now() - at < CLOSED_TTL;
  } catch {
    return false;
  }
}

function markClosed(): void {
  try {
    Taro.setStorageSync(CLOSED_KEY, Date.now());
  } catch {
    /* ignore */
  }
}

function clearClosed(): void {
  try {
    Taro.removeStorageSync(CLOSED_KEY);
  } catch {
    /* ignore */
  }
}

export interface AssistantOrbProps {
  page: PageKey;
}

export default function AssistantOrb({ page }: AssistantOrbProps) {
  const [state, setState] = useState<OrbState>('hidden');
  const [tip, setTip] = useState('');
  const [interim, setInterim] = useState('');
  const [seconds, setSeconds] = useState(0);
  const [match, setMatch] = useState<IntentMatch | null>(null);
  const [emergency, setEmergency] = useState<EmergencyResponse | null>(null);
  const [keyboardUp, setKeyboardUp] = useState(false);

  const asrRef = useRef<LiveAsr | null>(null);
  /** 本次唤醒来自点击还是语音口令;点击唤醒时强制按"已唤醒"解析,不再说唤醒词 */
  const wakeSourceRef = useRef<'click' | 'voice' | null>(null);
  const longPressRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const longPressedRef = useRef(false);
  const processedAtRef = useRef(0);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const go = useCallback((ev: Parameters<typeof reduce>[1]) => {
    setState((prev) => reduce(prev, ev));
  }, []);

  const clearTimer = () => {
    if (timerRef.current) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  };

  const later = (fn: () => void, ms: number) => {
    clearTimer();
    timerRef.current = setTimeout(fn, ms);
  };

  // ---------- 生命周期 ----------
  useDidShow(() => {
    if (isClosed()) {
      setState('hidden');
      return;
    }
    if (greetedOnce) {
      setState((prev) => (prev === 'hidden' ? 'idle' : prev));
      return;
    }
    greetedOnce = true;
    setState((prev) => reduce(prev, { type: 'SHOW' }));
    later(() => go({ type: 'GREET_END' }), GREET_MS);
  });

  useDidHide(() => {
    clearTimer();
    void stopWakeListener();
    if (asrRef.current?.isRecording) {
      void asrRef.current.stop();
    }
    audioArbiter.release('orb');
    asrRef.current?.releaseHooks('orb');
    setState('hidden');
  });

  useEffect(() => {
    return () => {
      clearTimer();
      void stopWakeListener();
      if (longPressRef.current) clearTimeout(longPressRef.current);
      audioArbiter.release('orb');
      asrRef.current?.releaseHooks('orb');
    };
  }, []);

  // 键盘弹起时把浮球藏起来:否则它会悬在键盘上方,遮住输入框
  useEffect(() => {
    const wx = (globalThis as unknown as {
      wx?: {
        onKeyboardHeightChange?: (cb: (res: { height: number }) => void) => void;
        offKeyboardHeightChange?: (cb: (res: { height: number }) => void) => void;
      };
    }).wx;
    if (!wx || typeof wx.onKeyboardHeightChange !== 'function') return;
    const handler = (res: { height: number }) => setKeyboardUp(res.height > 0);
    wx.onKeyboardHeightChange(handler);
    return () => wx.offKeyboardHeightChange?.(handler);
  }, []);

  // 聆听计时 + 到点自动收
  useEffect(() => {
    if (state !== 'listening') return;
    setSeconds(0);
    const t = setInterval(() => setSeconds((s) => s + 1), 1000);
    return () => clearInterval(t);
  }, [state]);

  useEffect(() => {
    if (state === 'listening' && seconds >= LISTEN_MAX_SEC) {
      void stopAndRecognize();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [seconds, state]);

  // ---------- 文字模式(未发布环境的语音替代) ----------
  /**
   * 纯文字唤醒。
   *
   * 为什么用 showModal(editable) 而不是在浮球里塞一个 Textarea:
   *  1) 浮球是 position:fixed,键盘弹起时 WebView 会整体位移,自绘输入框很容易被键盘盖住
   *     或被顶出屏幕,机型差异极大;
   *  2) 原生输入弹窗不吃隐私声明、不需要任何权限,未发布环境也能用;
   *  3) 复用同一条 handleText 链路,指令解析 / 路由 / 紧急求助的行为与语音**完全一致**。
   * 代价是没有实时字幕、不能方言纠错 —— 但作为"语音被 112 挡住"时的兜底,这是最稳的。
   */
  const openTextMode = async (opts?: { title?: string; reason?: 'not_declared' | 'banned' }) => {
    // 先解释为什么没有走语音,再给输入框;两步合成一次交互,免得用户以为按钮坏了
    if (opts?.reason) {
      const hint =
        opts.reason === 'banned'
          ? '当前小程序被微信回收了隐私接口权限，暂时只能打字。'
          : '当前版本还没开通微信隐私接口（未发布时《用户隐私保护指引》不生效），暂时只能打字。';
      const gate = await Taro.showModal({
        title: opts.title || '麦克风暂不可用',
        content: `${hint}\n\n打字的指令识别、页面跳转、紧急求助都照常可用。`,
        confirmText: '打字',
        cancelText: '算了',
        confirmColor: '#2a5d7c',
      });
      if (!gate.confirm) return;
    }

    try {
      // `editable` 是基础库 2.17.1+ 的参数,Taro 4.1.9 的 showModal 类型定义还没跟上,
      // 这里断言成原生选项类型(运行时是微信接收的,不是 Taro 自造的字段)。
      const opts = {
        title: '告诉小医',
        editable: true,
        placeholderText: '例如：打开记录 / 我头疼三天了',
        confirmText: '发送',
        cancelText: '取消',
        confirmColor: '#2a5d7c',
      } as unknown as Parameters<typeof Taro.showModal>[0];
      const res = await Taro.showModal(opts);
      if (!res.confirm) return;
      const text = ((res as unknown as { content?: string }).content || '').trim();
      if (!text) {
        setTip('没有输入内容');
        setState('error');
        return;
      }
      // 打字入口同样是"点开即唤醒",不需要先说唤醒词
      wakeSourceRef.current = 'click';
      await processOnce(text);
    } catch {
      setTip('输入失败，请重试');
      setState('error');
    }
  };

  // ---------- 录音 ----------
  const startListening = async () => {
    if (audioArbiter.isBusy('orb')) {
      setTip(busyHint('orb'));
      setState('error');
      return;
    }
    // ⚠️ 必须在本函数的同步链路里调,await 之后才调会丢掉"用户点击"上下文
    const auth = await ensurePrivacyAuthorized();
    if (!auth.ok) {
      // 隐私声明缺失/权限被回收属于"改配置才能解决"的问题,重试一百次也没用。
      // 与其把入口堵死,不如直接切到打字模式 —— 指令解析、路由、紧急求助全都照常可用,
      // 只有"音频变文字"这一步换成了用户自己输入。
      if (isPrivacyBlocking(auth.issue)) {
        setState('idle');
        void openTextMode({
          title: '麦克风暂不可用',
          reason: auth.issue?.kind === 'banned' ? 'banned' : 'not_declared',
        });
        return;
      }
      setTip(auth.issue?.message || '需要麦克风权限才能语音操作');
      setState('error');
      return;
    }
    // 点击精灵=立即唤醒:先停掉后台口令监听,把麦克风完整交给本次指令。
    // 必须放在隐私预检之后,保持"用户点击 → 授权"的同步上下文。
    await stopWakeListener();
    if (!audioArbiter.tryAcquire('orb')) {
      setTip(busyHint('orb'));
      setState('error');
      return;
    }

    let asr: LiveAsr;
    try {
      asr = getSharedLiveAsr();
    } catch {
      audioArbiter.release('orb');
      setTip('当前环境不支持语音，请用文字');
      setState('error');
      return;
    }
    asrRef.current = asr;
    setInterim('');
    setTip('');
    setState('listening');

    await asr.start({
      onInterim: (text) => setInterim(text),
      onFinal: (text) => {
        audioArbiter.release('orb');
        void processOnce(text);
      },
      onError: (msg) => {
        audioArbiter.release('orb');
        setTip(msg || '录音失败，请重试');
        setState('error');
      },
      onAutoStop: () => {
        /* 60s 上限由 LiveAsr 处理,12s 由本组件自己的计时器处理 */
      },
      // 带 owner:卸载时只清自己注册的回调,不误伤正在使用同一个共享实例的问诊页
    },
      'orb',
    );

    if (!asr.isRecording) {
      audioArbiter.release('orb');
      setTip('没能启动录音，请检查麦克风权限');
      setState('error');
    }
  };

  const stopAndRecognize = async () => {
    const asr = asrRef.current;
    if (!asr) return;
    setState('thinking');
    const text = await asr.stop();
    audioArbiter.release('orb');
    asr.releaseHooks('orb');
    // onFinal 正常会先跑到;若回调被顶掉(LiveAsr 的 8s 兜底),用 stop 的返回值补一次
    if (text) await processOnce(text);
    else if (!match) {
      setTip('没听清，再说一次？');
      setState('error');
    }
  };

  const processOnce = async (text: string) => {
    const now = Date.now();
    if (now - processedAtRef.current < 800) return;
    processedAtRef.current = now;
    await handleText(text);
  };

  /**
   * 语音口令唤醒:只在浮球空闲、页面可见、键盘未弹起时常驻。
   * 一旦进入 listening/thinking/确认态就立刻让出麦克风(见 stopWakeListener)。
   */
  useEffect(() => {
    if (!ASSISTANT.VOICE_WAKE_ENABLED || state !== 'idle' || keyboardUp || isClosed()) {
      void stopWakeListener();
      return;
    }
    startWakeListener({
      onWakeText: (text) => {
        wakeSourceRef.current = 'voice';
        void processOnce(text);
      },
    });
    return () => {
      void stopWakeListener();
    };
    // processOnce 每次渲染都会新建,但这里只关心状态切换,不把它列进依赖
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state, keyboardUp]);

  // ---------- 意图处理 ----------
  const handleText = async (text: string) => {
    const clean = (text || '').trim();
    if (!clean) {
      setTip('没听清，再说一次？');
      setState('error');
      return;
    }
    setState('thinking');

    // 点击唤醒时即使没说"你好晓医",也按已唤醒处理:不会掉进问诊页的症状兜底。
    const wokenOverride = wakeSourceRef.current === 'click';
    wakeSourceRef.current = null;

    let m: IntentMatch;
    try {
      m = await resolveIntent(clean, page, wokenOverride);
    } catch {
      setTip('我这边出了点问题，再说一次？');
      setState('error');
      return;
    }

    // 处理只说唤醒词的情况
    if (m.woken && !m.raw.trim() && m.intent?.id === 'assistant.wake') {
      setTip('你继续说');
      setState('feedback');
      later(() => {
        setState('idle');
        void startListening();
      }, 1500);
      return;
    }

    if (!m.intent) {
      // ⚠️ 原实现只弹一句"没听懂"就把识别结果**丢掉了** —— 用户明明说清楚了,
      // 说完却什么都没有。这里把文本投递给当前页:问诊页会直接填进输入框,
      // 用户可改完再发;没有输入框的页面至少能看到"听到:xxx"。
      Taro.eventCenter.trigger(VOICE_TEXT_EVENT, { text: clean });
      setTip(clean.length > 24 ? `听到:${clean.slice(0, 24)}…` : `听到:${clean}`);
      setState('feedback');
      later(() => go({ type: 'RESET' }), FEEDBACK_MS * 2);
      return;
    }

    // 识别/匹配失败:只回话 + 把听到的文本投给当前页,**绝不跳页**。
    if (m.intent.id === 'assistant.unknown') {
      Taro.eventCenter.trigger(VOICE_TEXT_EVENT, { text: m.raw || clean });
      setTip(clean.length > 24 ? `没听懂：${clean.slice(0, 24)}…` : `没听懂：${clean}`);
      setState('feedback');
      later(() => go({ type: 'RESET' }), FEEDBACK_MS * 2);
      return;
    }

    rememberIntent(m.intent.id);
    setMatch(m);
    const action = m.intent.route.type === 'action' ? m.intent.route.action : '';

    // 自控类:就地解决,不跳页
    if (action === 'assistant_cancel') {
      setTip('好的，已取消');
      setState('feedback');
      later(() => go({ type: 'RESET' }), FEEDBACK_MS);
      return;
    }
    if (action === 'assistant_close') {
      markClosed();
      setState('hidden');
      Taro.showToast({ title: '已收起，下拉页面可再叫我', icon: 'none' });
      return;
    }
    if (action === 'assistant_help' || action === 'assistant_repeat') {
      setTip(m.intent.reply || '我可以帮你问诊、查记录、找家人');
      setState('feedback');
      later(() => go({ type: 'RESET' }), FEEDBACK_MS * 2);
      return;
    }
    if (action === 'emergency_status') {
      const last = lastEmergency();
      if (!last) {
        setTip('最近没有求助记录');
        setState('feedback');
        later(() => go({ type: 'RESET' }), FEEDBACK_MS);
        return;
      }
      setEmergency(last);
      setTip(describeResult(last));
      setState('emergency_result');
      return;
    }

    // 紧急求助单独用红岛:"通知家人"和"清数据"虽然都要确认,
    // 但用户此刻的心理状态完全不同,不能用同一套灰白面板。
    if (action === 'emergency_start') {
      setTip(confirmText(m));
      setState('emergency_confirm');
      return;
    }

    // 其他危险动作(清数据/退出/删地点)一律先确认
    if (needsConfirm(m)) {
      setTip(confirmText(m));
      setState('confirming');
      return;
    }

    await execute(m);
  };

  const execute = async (m: IntentMatch) => {
    if (!m.intent) return;
    const action = m.intent.route.type === 'action' ? m.intent.route.action : '';

    // 紧急求助不走"打开页面",直接进入发送流程
    if (action === 'emergency_start') {
      await sendEmergency(m);
      return;
    }
    if (action === 'emergency_call120') {
      dial120();
      go({ type: 'RESET' });
      return;
    }

    setTip('正在打开…');
    setState('executing');
    const out = await runRoute(m);

    if (out.status === 'failed') {
      setTip('这一步没成功，再试一次？');
      setState('error');
      return;
    }
    setTip(m.intent.reply || m.intent.title);
    setState('feedback');
    later(() => go({ type: 'RESET' }), FEEDBACK_MS);
  };

  // ---------- 紧急求助 ----------
  const sendEmergency = async (m?: IntentMatch | null) => {
    setState('emergency_locating');
    // 定位自己有 3s 超时,失败就空着发,后端会回退常用地址
    const coords = await locate();
    setState('emergency_sending');
    const text = m?.slots?.symptom
      ? String(m.slots.symptom)
      : m?.raw || '紧急求助';
    const res = await triggerEmergency({
      text,
      symptom: m?.slots?.symptom ? String(m.slots.symptom) : undefined,
      source: longPressedRef.current ? 'longpress' : 'voice',
      coords,
    });
    setEmergency(res);
    setTip(describeResult(res));
    setState('emergency_result');
    try {
      Taro.vibrateShort({ type: 'heavy' });
    } catch {
      /* 部分机型不支持 */
    }
  };

  const dial120 = () => {
    Taro.showModal({
      title: '拨打 120',
      content: '将拨通急救电话 120',
      confirmText: '拨打',
      confirmColor: '#a8473f',
      success: (r) => {
        if (r.confirm) {
          Taro.makePhoneCall({ phoneNumber: '120' }).catch(() => {
            Taro.showToast({ title: '拨号未完成', icon: 'none' });
          });
        }
      },
    });
  };

  // ---------- 交互 ----------
  const onTouchStart = () => {
    longPressedRef.current = false;
    longPressRef.current = setTimeout(() => {
      longPressedRef.current = true;
      // 长按是明确意图:跳过确认面板,直接进入定位→发送
      void sendEmergency(null);
    }, LONG_PRESS_MS);
  };

  const onTouchEnd = () => {
    if (longPressRef.current) {
      clearTimeout(longPressRef.current);
      longPressRef.current = null;
    }
    if (longPressedRef.current) {
      // 长按已经触发了求助,别再当成普通点击
      longPressedRef.current = false;
      return;
    }
    onTap();
  };

  const onTap = () => {
    if (state === 'hidden' || state === 'greeting' || state === 'idle') {
      // 点击即唤醒:不要求用户再说"你好，晓医"
      wakeSourceRef.current = 'click';
      void startListening();
      return;
    }
    if (state === 'listening') {
      void stopAndRecognize();
      return;
    }
    if (state === 'feedback' || state === 'executing') return;
    if (isIsland(state)) return; // 其余展开态由面板按钮负责
  };

  const onConfirm = async () => {
    if (!match) {
      go({ type: 'RESET' });
      return;
    }
    const action = match.intent?.route.type === 'action' ? match.intent.route.action : '';
    if (action === 'emergency_start') {
      await sendEmergency(match);
      return;
    }
    if (action === 'emergency_call120') {
      dial120();
      go({ type: 'RESET' });
      return;
    }
    await execute(match);
  };

  const onCopy = async () => {
    const text = emergency
      ? `我刚刚在小医里发起了紧急求助，请尽快联系我。${new Date().toLocaleString('zh-CN')}`
      : undefined;
    await copyFallbackText(text);
    Taro.showToast({ title: '已复制，可发给家人', icon: 'none' });
  };

  const onRetryListen = () => {
    clearClosed();
    wakeSourceRef.current = 'click';
    void startListening();
  };

  const onCancelListening = async () => {
    const asr = asrRef.current;
    if (!asr) return;
    try {
      await asr.cancel();
      audioArbiter.release('orb');
      asr.releaseHooks('orb');
    } catch {
      /* ignore */
    }
    go({ type: 'RESET' });
  };

  // ---------- 渲染 ----------
  if (state === 'hidden' || keyboardUp) return null;

  const island = isIsland(state);
  const danger = state.indexOf('emergency_') === 0;
  const bottomClass =
    page === 'pages/consult/index'
      ? styles.hostConsult
      : isTabPage(page)
        ? styles.hostTab
        : styles.hostPlain;

  return (
    <View
      className={classnames(
        styles.host,
        bottomClass,
        island ? styles.hostIsland : styles.hostOrb,
      )}
    >
      {island ? (
        <View className={classnames(styles.island, danger && styles.islandDanger)}>
          <AssistantPanel
            state={state}
            tip={tip}
            seconds={seconds}
            interim={interim}
            match={match}
            emergency={emergency}
            onConfirm={() => void onConfirm()}
            onCancel={() => void onCancelListening()}
            onRetry={onRetryListen}
            onSendEmergency={() => void sendEmergency(match)}
            onCall120={dial120}
            onCopy={() => void onCopy()}
            onClose={() => go({ type: 'RESET' })}
          />
        </View>
      ) : (
        <View className={styles.orbWrap}>
          {state === 'greeting' && (
            <View className={styles.bubble}>
              <Text className={styles.bubbleText}>你好，我是小医，点我说或直接喊我</Text>
            </View>
          )}
          {state === 'idle' && (
            // 打字入口:未发布环境语音会被隐私声明挡住,必须给一条不依赖麦克风的等价路径
            <View className={styles.textChip} onClick={() => void openTextMode()}>
              <Text className={styles.textChipLabel}>打字</Text>
            </View>
          )}
          <View
            className={styles.orbHit}
            onTouchStart={onTouchStart}
            onTouchEnd={onTouchEnd}
            onTouchCancel={onTouchEnd}
          >
            <OrbCore />
          </View>
        </View>
      )}
    </View>
  );
}
