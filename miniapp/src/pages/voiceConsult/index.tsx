import React, { useEffect, useRef, useState } from 'react';
import classnames from 'classnames';
import { View, Text, ScrollView, Input } from '@tarojs/components';
import Taro, { useDidHide } from '@tarojs/taro';
import DisclaimerBanner from '@/components/DisclaimerBanner';
import { streamChat } from '@/services/sse';
import { createSession } from '@/services/medical';
import { createRealtimeAsr, type RealtimeAsrLike } from '@/services/asrRealtime';
import { isGarbageAsrText } from '@/services/asrStream';
import { speechPlayer } from '@/services/tts';
import { audioArbiter } from '@/services/assistant/audioArbiter';
import { stopWakeListener } from '@/services/assistant/wakeListener';
import { ensurePrivacyAuthorized, type PrivacyIssue } from '@/services/privacy';
import { STORAGE_KEYS } from '@/config';
import styles from './index.module.scss';

/**
 * 电话式病情咨询(第一阶段:半双工打断)。
 *
 * 交互:开始通话 -> 点按说话(ASR 边说边出字) -> 松开发送 -> 后端问诊 -> 语音播报;
 * 播报中点按说话 = 立即打断播报并开始聆听(半双工),再次点按发送。
 *
 * 状态流转:
 *   idle 未开始 -> authorizing 授权中 -> calling 通话中 -> processing 处理中
 *   -> speaking 播报中 -> calling;任一环节失败进 error;结束进 ended。
 *
 * 医疗边界:本页不做任何诊断,只呈现后端 SSE 的回复;免责声明常驻,
 * 急症警示由后端模型/知识库给出,前端不改写、不下结论。
 */

type CallStatus = 'idle' | 'authorizing' | 'calling' | 'processing' | 'speaking' | 'ended' | 'error';

interface CallMessage {
  id: string;
  role: 'user' | 'assistant';
  content: string;
}

const STATUS_LABEL: Record<CallStatus, string> = {
  idle: '未开始',
  authorizing: '正在申请权限',
  calling: '通话中',
  processing: '正在分析',
  speaking: '正在播报',
  ended: '通话已结束',
  error: '出现异常',
};

const WELCOME =
  '您好,我是 AI 问诊助手。请像打电话一样描述您的症状,例如"头痛三天,伴有恶心"。我会边听边记,并逐项追问,最后给出就医建议。再次提醒:本功能不替代医生诊断。';

const EMERGENCY_TIP =
  '如出现胸痛、呼吸困难、意识不清、大出血、偏瘫或剧烈腹痛,请立即停止咨询并拨打 120。';

function VoiceConsultPage() {
  const [status, setStatus] = useState<CallStatus>('idle');
  const [messages, setMessages] = useState<CallMessage[]>([]);
  const [interim, setInterim] = useState('');
  const [errorText, setErrorText] = useState('');
  const [textMode, setTextMode] = useState(false);
  const [input, setInput] = useState('');
  const [elapsed, setElapsed] = useState(0);
  // 是否正在录音:独立于 status,让按钮/聆听条给出即时反馈,不让用户猜"到底点没点到"
  const [listening, setListening] = useState(false);

  const statusRef = useRef<CallStatus>('idle');
  const sessionRef = useRef('');
  const asrRef = useRef<RealtimeAsrLike | null>(null);
  const abortRef = useRef<{ abort: () => void } | null>(null);
  const sendingRef = useRef(false);
  const startedAtRef = useRef(0);
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null);

  // 状态更新同时写入 ref:ASR 回调闭包里拿到的永远是最新值
  const changeStatus = (next: CallStatus) => {
    statusRef.current = next;
    setStatus(next);
  };

  // 所有录音态切换走同一入口,避免遗漏复位(暂停/结束/失败/定稿)
  const changeListening = (next: boolean) => setListening(next);

  useEffect(() => {
    asrRef.current = createRealtimeAsr();
    return () => {
      // 组件卸载:停播、停录、释放仲裁,避免麦克风被通话页长期占用
      abortRef.current?.abort();
      speechPlayer.destroy();
      asrRef.current?.dispose();
      audioArbiter.release('consult');
      if (timerRef.current) clearInterval(timerRef.current);
    };
  }, []);

  useDidHide(() => {
    // 切后台:打断播报并停录,通话不继续在后台占用资源
    speechPlayer.stop();
    void asrRef.current?.cancel();
    changeListening(false);
    audioArbiter.release('consult');
  });

  // ---------- 通话控制 ----------
  const startCall = async () => {
    changeStatus('authorizing');
    setErrorText('');
    try {
      const auth = await ensurePrivacyAuthorized();
      if (!auth.ok) {
        setErrorText(auth.issue?.message || '麦克风权限未授权,请检查设置后重试');
        setTextMode(true);
        changeStatus('error');
        return;
      }
      await stopWakeListener(); // 语音精灵的常驻监听必须让出全局 RecorderManager
      if (!audioArbiter.tryAcquire('consult')) {
        setErrorText('麦克风正被其他功能占用,请稍后再试');
        changeStatus('error');
        return;
      }
      const session = await createSession();
      sessionRef.current = (session as { session_id?: string }).session_id || '';
      Taro.setStorageSync(STORAGE_KEYS.SESSION_ID, sessionRef.current);

      const welcome: CallMessage = { id: `sys-${Date.now()}`, role: 'assistant', content: WELCOME };
      setMessages([welcome]);
      startedAtRef.current = Date.now();
      setElapsed(0);
      timerRef.current = setInterval(() => {
        setElapsed(Math.floor((Date.now() - startedAtRef.current) / 1000));
      }, 1000);

      changeStatus('speaking');
      await speechPlayer.speak(WELCOME, {
        onEnd: () => changeStatus('calling'),
        onError: (msg) => {
          setErrorText(`${msg},已改为文字展示`);
          changeStatus('calling'); // TTS 失败降级:文字仍可见,通话继续
        },
      });
    } catch (e) {
      setErrorText(e instanceof Error ? e.message : '开始通话失败,请重试');
      changeStatus('error');
    }
  };

  const endCall = async () => {
    abortRef.current?.abort();
    speechPlayer.stop();
    await asrRef.current?.cancel();
    changeListening(false);
    audioArbiter.release('consult');
    setInterim('');
    if (timerRef.current) {
      clearInterval(timerRef.current);
      timerRef.current = null;
    }
    changeStatus('ended');
    Taro.showToast({ title: '通话已结束,记录已保存', icon: 'success' });
  };

  // ---------- 语音输入 ----------
  const toggleListen = async () => {
    const cur = statusRef.current;
    if (cur === 'speaking') {
      // 半双工打断:用户重新开口,立即停播并切回聆听
      speechPlayer.stop();
      changeStatus('calling');
    }
    if (cur !== 'calling' && cur !== 'speaking') {
      if (cur === 'processing') Taro.showToast({ title: '正在分析,请稍候', icon: 'none' });
      return;
    }
    const asr = asrRef.current;
    if (!asr) return;
    if (asr.isRecording) {
      // 再点一次 = 说完并发送;先收起录音态,避免用户以为还卡在聆听
      changeListening(false);
      Taro.showToast({ title: '正在识别…', icon: 'none' });
      await asr.stop(); // 结果从 onFinal 回来
      return;
    }
    setInterim('');
    // 乐观反馈:按下瞬间按钮就切成"正在聆听",不等待异步 start(权限校验/仲裁)
    changeListening(true);
    try {
      await asr.start(
        {
          onStart: () => {
            setErrorText('');
            changeListening(true);
          },
          onInterim: (text) => {
            // 增量文本只用于展示,但静音幻觉(整屏同一个字)必须先挡在 setState 之前。
            // 超长文本截断展示,避免一个气泡把整屏撑满。
            if (isGarbageAsrText(text)) return;
            setInterim(text.length > 200 ? text.slice(0, 200) : text);
          },
          onFinal: (text) => {
            changeListening(false);
            setInterim('');
            const clean = (text || '').trim();
            // ⚠️ 提交闸门:ASR 幻觉文本若被当成主诉发给 /api/chat,会污染
            // conversation_history、虚增轮次,并让后端因采不到槽位触发
            // 「您这次主要是哪里不舒服？」兜底模板(表现为答过又从头问)。
            // 非法输入一律不提交、不落气泡、不计 turns。
            if (!clean || isGarbageAsrText(clean)) {
              Taro.showToast({ title: '没有听清,请再说一次', icon: 'none' });
              return;
            }
            void handleUserText(clean);
          },
          onError: (message: string, issue?: PrivacyIssue) => {
            changeListening(false);
            setInterim('');
            setErrorText(issue?.message || message);
            setTextMode(true);
            changeStatus('error');
          },
          onAutoStop: () => Taro.showToast({ title: '单次说话已达上限,已自动发送', icon: 'none' }),
        },
        'consult'
      );
      // start 若因权限/仲裁失败未真正进入录音态,兜底复位,别让按钮一直亮着
      if (!asr.isRecording) changeListening(false);
    } catch (e) {
      changeListening(false);
      setErrorText(e instanceof Error ? e.message : '无法开始录音,可改用文字输入');
      setTextMode(true);
      changeStatus('error');
    }
  };

  // ---------- 文本降级输入 ----------
  const sendText = () => {
    const value = input.trim();
    if (!value || sendingRef.current) return;
    setInput('');
    void handleUserText(value);
  };

  // ---------- 一轮问诊:文本 -> SSE -> 播报 ----------
  const handleUserText = async (text: string) => {
    if (sendingRef.current || statusRef.current === 'ended') return;
    if (!sessionRef.current) {
      setErrorText('会话尚未就绪,请重新开始通话');
      changeStatus('error');
      return;
    }
    sendingRef.current = true;
    setTextMode(false);
    changeStatus('processing');
    setMessages((prev) => [...prev, { id: `u-${Date.now()}`, role: 'user', content: text }]);

    const replyId = `a-${Date.now()}`;
    setMessages((prev) => [...prev, { id: replyId, role: 'assistant', content: '' }]);

    let reply = '';
    const controller = streamChat({
      url: '/api/chat',
      body: { message: text, session_id: sessionRef.current },
      onEvent: (ev) => {
        switch (ev.event) {
          case 'reply':
            reply += ev.data || '';
            setMessages((prev) =>
              prev.map((m) => (m.id === replyId ? { ...m, content: reply } : m))
            );
            break;
          case 'end':
            try {
              const data = JSON.parse(ev.data) as { reply_clean?: string; session_id?: string };
              const clean = typeof data.reply_clean === 'string' && data.reply_clean ? data.reply_clean : '';
              if (clean) {
                reply = clean;
                setMessages((prev) =>
                  prev.map((m) => (m.id === replyId ? { ...m, content: clean } : m))
                );
              }
              if (data.session_id && data.session_id !== sessionRef.current) {
                sessionRef.current = data.session_id;
                Taro.setStorageSync(STORAGE_KEYS.SESSION_ID, data.session_id);
              }
            } catch {
              /* end 负载非法时保留流式正文,不影响播报 */
            }
            break;
          case 'error':
            setErrorText(`问诊服务异常:${ev.data || '未知错误'}`);
            break;
        }
      },
      onError: (err) => {
        setErrorText(err instanceof Error ? err.message : '网络异常,请重试');
      },
      onComplete: () => {
        sendingRef.current = false;
        const spoken = reply.replace(/[#*`>]/g, '').trim();
        if (!spoken) {
          changeStatus('calling');
          return;
        }
        changeStatus('speaking');
        void speechPlayer.speak(spoken.slice(0, 600), {
          onEnd: () => changeStatus('calling'),
          onError: (msg) => {
            setErrorText(`${msg},以下文字内容可继续查阅`);
            changeStatus('calling'); // TTS 失败:文字完整保留,通话继续
          },
        });
      },
    });
    abortRef.current = controller;
  };

  const retry = () => {
    setErrorText('');
    changeStatus('calling');
    if (!textMode) void toggleListen();
  };

  const canTalk = status === 'calling' || status === 'speaking';
  const turns = messages.filter((m) => m.role === 'user').length;

  return (
    <View className={styles.page}>
      <View className={styles.topBar}>
        <View className={styles.statusWrap}>
          <View className={`${styles.dot} ${canTalk ? styles.dotLive : styles.dotIdle}`} />
          <Text className={styles.statusText}>{STATUS_LABEL[status]}</Text>
          <Text className={styles.timer}>{formatElapsed(elapsed)}</Text>
        </View>
        <Text className={styles.turns}>已问诊 {turns} 轮</Text>
      </View>

      {/* 合规:AI 生成语音 + 不替代医生诊断,全程常驻可见 */}
      <View className={styles.aiBadge}>
        <Text className={styles.aiBadgeText}>AI 生成语音 · 内容仅供参考,不替代医生诊断</Text>
      </View>

      <ScrollView className={styles.transcript} scrollY scrollIntoView="last">
        {messages.length === 0 && (
          <View className={styles.empty}>
            <Text className={styles.emptyTitle}>开始通话后,这里会实时显示对话记录</Text>
            <Text className={styles.emptyDesc}>按下方按钮说话,松手即发送;系统会逐项追问症状、持续时间、既往病史、用药与危险信号。</Text>
          </View>
        )}
        {messages.map((m) => (
          <View
            key={m.id}
            className={`${styles.bubble} ${m.role === 'user' ? styles.mine : styles.theirs}`}
          >
            <Text className={styles.role}>{m.role === 'user' ? '我' : 'AI 问诊助手'}</Text>
            <Text className={styles.content}>{m.content || '正在整理回复…'}</Text>
          </View>
        ))}
        {interim && (
          <View className={`${styles.bubble} ${styles.mine}`}>
            <Text className={styles.role}>我(正在聆听)</Text>
            <Text className={styles.content}>{interim}</Text>
          </View>
        )}
        <View id="last" className={styles.anchor} />
      </ScrollView>

      <View className={styles.warn}>
        <Text className={styles.warnText}>{EMERGENCY_TIP}</Text>
      </View>

      {/* 录音态反馈:闪烁圆点 + 实时转写,让"在不在听/听到了什么"一眼可见 */}
      {listening && (
        <View className={styles.listeningBar}>
          <View className={styles.pulseDot} />
          <Text className={styles.listeningBarText}>{interim || '正在聆听，请说话…'}</Text>
        </View>
      )}

      {errorText && (
        <View className={styles.errorBar}>
          <Text className={styles.errorText}>{errorText}</Text>
          <Text className={styles.retry} onClick={retry}>
            重试
          </Text>
        </View>
      )}

      {textMode && status !== 'ended' && (
        <View className={styles.textRow}>
          <Input
            className={styles.input}
            placeholderClass={styles.placeholder}
            value={input}
            placeholder="无法录音时,在这里输入症状"
            onInput={(e) => setInput(e.detail.value)}
            onConfirm={sendText}
          />
          <View className={styles.sendBtn} onClick={sendText}>
            <Text className={styles.sendText}>发送</Text>
          </View>
        </View>
      )}

      <View className={styles.controls}>
        {status === 'idle' && (
          <View className={styles.mainBtn} onClick={startCall}>
            <Text className={styles.mainBtnText}>开始通话</Text>
          </View>
        )}
        {status === 'ended' && (
          <View className={styles.mainBtn} onClick={startCall}>
            <Text className={styles.mainBtnText}>重新通话</Text>
          </View>
        )}
        {status === 'authorizing' && (
          <View className={styles.mainBtnDisabled}>
            <Text className={styles.mainBtnText}>正在申请麦克风权限…</Text>
          </View>
        )}
        {canTalk && (
          <View
            className={classnames(styles.mainBtn, listening && styles.mainBtnListening)}
            hoverClass={styles.mainBtnHover}
            hoverStayTime={100}
            onClick={toggleListen}
          >
            <Text className={styles.mainBtnText}>
              {listening
                ? '正在聆听…说完点此发送'
                : status === 'speaking'
                ? '插话(打断播报)'
                : '按住说话'}
            </Text>
          </View>
        )}
        {status === 'processing' && (
          <View className={styles.mainBtnDisabled}>
            <Text className={styles.mainBtnText}>正在分析您的描述…</Text>
          </View>
        )}
        {status === 'error' && (
          <View className={styles.mainBtn} onClick={retry}>
            <Text className={styles.mainBtnText}>继续通话</Text>
          </View>
        )}
        {(canTalk || status === 'processing' || status === 'error') && (
          <View className={styles.endBtn} onClick={endCall}>
            <Text className={styles.endBtnText}>结束通话</Text>
          </View>
        )}
      </View>

      <DisclaimerBanner />
    </View>
  );
}

function formatElapsed(seconds: number): string {
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

export default VoiceConsultPage;
