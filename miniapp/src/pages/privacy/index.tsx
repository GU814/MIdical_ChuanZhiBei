import React, { useEffect, useState } from 'react';
import { View, Text, Switch, Button } from '@tarojs/components';
import Taro from '@tarojs/taro';
import { logout } from '@/services/auth';
import { diagnosePrivacy, openPrivacyContract } from '@/services/privacy';
import { getAsrDiagLog } from '@/services/asrStream';
import { ACTION_EVENT } from '@/services/assistant/executor';
import { consumePendingIntent } from '@/services/assistant/pendingIntent';
import styles from './index.module.scss';
import { withAssistant } from '@/components/AssistantOrb/withAssistant';

const PRIVACY_PREFS_KEY = 'mb_privacy_prefs';

interface PrivacyPrefs {
  report_share: boolean; // 允许生成分享链接
  local_cache: boolean; // 允许本地缓存问诊历史
  analytics: boolean; // 匿名使用统计
}

const DEFAULT_PREFS: PrivacyPrefs = {
  report_share: true,
  local_cache: true,
  analytics: false,
};

/**
 * 隐私与数据安全页
 * - 展示端到端加密机制说明
 * - 提供数据使用偏好开关(本地持久化)
 * - 提供数据清除入口
 */
function PrivacyPage() {
  const [prefs, setPrefs] = useState<PrivacyPrefs>(() => {
    const cached = Taro.getStorageSync(PRIVACY_PREFS_KEY) as PrivacyPrefs;
    return { ...DEFAULT_PREFS, ...cached };
  });

  const updatePref = (key: keyof PrivacyPrefs, value: boolean) => {
    const next = { ...prefs, [key]: value };
    setPrefs(next);
    Taro.setStorageSync(PRIVACY_PREFS_KEY, next);
    Taro.showToast({ title: '已更新', icon: 'none', duration: 800 });
  };

  const handleClearData = async () => {
    const res = await Taro.showModal({
      title: '清除本地数据',
      content:
        '将清除本设备上的问诊缓存与登录信息,并退出登录。云端加密记录不受影响,是否继续?',
      confirmColor: '#a8473f',
      confirmText: '清除退出',
    });
    if (!res.confirm) return;
    Taro.removeStorageSync(PRIVACY_PREFS_KEY);
    Taro.removeStorageSync('mb_session_id');
    logout();
  };

  /**
   * 隐私能力自检。
   *
   * 后台勾选隐私项之后没有任何"已生效"的即时反馈,以前只能反复试功能、猜原因。
   * 这里把三个硬信号(基础库 / 当前生效协议名 / 最近一次原始错误)摊开:
   * 协议名为空 = 后台改动没生效;协议名在 + 112 = 少勾了某一类;103 = 用户没同意。
   */
  const handleDiagnose = async () => {
    const d = await diagnosePrivacy();
    // 语音"不报错但没文字"时,光看隐私状态不够 —— 把 ASR 链路日志一起带出来,
    // 便于确认「音频有没有发出去 / 服务端回了什么 / 结果是不是被前端丢掉」。
    const asrLog = getAsrDiagLog();
    const content = asrLog
      ? `${d.lines.join('\n')}\n\n【语音链路日志】\n${asrLog}`
      : d.lines.join('\n');
    const res = await Taro.showModal({
      title: d.verdict === 'ok' ? '隐私链路看起来正常' : '隐私链路有问题',
      content,
      showCancel: true,
      cancelText: '关闭',
      confirmText: '查看协议',
      confirmColor: '#2a5d7c',
    });
    if (res.confirm) openPrivacyContract();
  };

  // ============ 语音精灵「小医」的页内动作 ============
  // ⚠️ 本页没有 useDidShow(纯展示 + 本地偏好),所以跨页投递只能靠 eventCenter。
  //    首次进入即收到指令的概率极低;真发生时由下面的 effect 兜住。
  const agentHandlers: Record<string, () => void> = {
    privacy_share_off: () => updatePref('report_share', false),
    privacy_cache_off: () => updatePref('local_cache', false),
    privacy_clear: () => void handleClearData(),
  };

  const handleAgentAction = (action: string) => {
    const fn = agentHandlers[action];
    if (fn) fn();
  };

  useEffect(() => {
    const onPending = (p: { action: string }) => {
      if (p && p.action) handleAgentAction(p.action);
    };
    Taro.eventCenter.on(ACTION_EVENT, onPending);
    // onShow 之后才可能收到投递,这里补一次(覆盖"跳转即投递"的场景)
    const queued = consumePendingIntent('pages/privacy/index');
    if (queued) handleAgentAction(queued.action);
    return () => {
      Taro.eventCenter.off(ACTION_EVENT, onPending);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const techPoints = [
    '所有患者敏感字段(病史、诊断、报告)采用 AES-256-GCM 端到端加密存储',
    '三层密钥体系:主密钥 → KEK → DEK,数据密钥按用户隔离',
    '问诊会话与历史记录按用户唯一标识隔离,杜绝同名混淆',
    '分享链接采用一次性 Token,默认 72 小时过期,可随时撤销',
    '所有数据访问行为写入审计日志,可供合规追溯',
  ];

  return (
    <View className={styles.container}>
      {/* 加密概览 */}
      <View className={styles.hero}>
        <View className={styles.heroIcon}>
          <Text>🔐</Text>
        </View>
        <View className={styles.heroText}>
          <Text className={styles.heroTitle}>数据已加密保护</Text>
          <Text className={styles.heroDesc}>AES-256-GCM 端到端加密 · 用户级密钥隔离</Text>
        </View>
      </View>

      {/* 加密技术说明 */}
      <View className={styles.section}>
        <Text className={styles.sectionTitle}>加密与隔离机制</Text>
        <Text className={styles.sectionDesc}>
          本系统遵循医疗数据隐私保护要求,对患者数据进行全链路加密与权限控制。
        </Text>
        <View className={styles.techList}>
          {techPoints.map((p, i) => (
            <View key={i} className={styles.techItem}>
              <Text className={styles.techDot}>✓</Text>
              <Text className={styles.techText}>{p}</Text>
            </View>
          ))}
        </View>
      </View>

      {/* 数据使用偏好 */}
      <View className={styles.section}>
        <Text className={styles.sectionTitle}>数据使用偏好</Text>
        <View className={styles.switchRow}>
          <View className={styles.switchLabel}>
            <Text className={styles.switchTitle}>允许生成报告分享链接</Text>
            <Text className={styles.switchHint}>关闭后将无法向医生分享问诊报告</Text>
          </View>
          <Switch
            checked={prefs.report_share}
            color="#2a5d7c"
            onChange={(e) => updatePref('report_share', e.detail.value)}
          />
        </View>
        <View className={styles.switchRow}>
          <View className={styles.switchLabel}>
            <Text className={styles.switchTitle}>本地缓存问诊历史</Text>
            <Text className={styles.switchHint}>关闭后每次进入需重新加载,流量略增</Text>
          </View>
          <Switch
            checked={prefs.local_cache}
            color="#2a5d7c"
            onChange={(e) => updatePref('local_cache', e.detail.value)}
          />
        </View>
        <View className={styles.switchRow}>
          <View className={styles.switchLabel}>
            <Text className={styles.switchTitle}>匿名使用统计</Text>
            <Text className={styles.switchHint}>用于改进问诊体验,不含任何医疗信息</Text>
          </View>
          <Switch
            checked={prefs.analytics}
            color="#2a5d7c"
            onChange={(e) => updatePref('analytics', e.detail.value)}
          />
        </View>
      </View>

      {/* 隐私能力自检:确认后台「用户隐私保护指引」是否真的生效 */}
      <View className={styles.section}>
        <Text className={styles.sectionTitle}>隐私能力自检</Text>
        <Text className={styles.sectionDesc}>
          语音、图片、定位都依赖微信的隐私声明。如果后台改完还是不生效,点这里看当前生效的协议名与原始错误码。
        </Text>
        <Button className={styles.checkBtn} onClick={handleDiagnose}>
          检查隐私授权状态
        </Button>
      </View>

      {/* 数据权利 */}
      <View className={styles.section}>
        <Text className={styles.sectionTitle}>您的数据权利</Text>
        <View className={styles.linkRow}>
          <Text className={styles.linkText}>查看隐私政策全文</Text>
          <Text className={styles.linkArrow}>›</Text>
        </View>
        <View className={styles.linkRow}>
          <Text className={styles.linkText}>查看数据访问审计记录</Text>
          <Text className={styles.linkArrow}>›</Text>
        </View>
        <Button className={styles.dangerBtn} onClick={handleClearData}>
          清除本机数据并退出
        </Button>
      </View>

      <Text className={styles.footer}>
        本应用提供的建议仅供参考,不构成医疗诊断{'\n'}
        如有紧急情况请立即就医
      </Text>
    </View>
  );
}

export default withAssistant(PrivacyPage, 'pages/privacy/index');
