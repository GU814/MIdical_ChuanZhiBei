import { View, Text } from '@tarojs/components';
import classnames from 'classnames';
import { Dots, Tick, Waveform } from './OrbVisual';
import { describeResult, failedReasons, resultTone } from '@/services/assistant/emergency';
import type { EmergencyResponse, IntentMatch, OrbState } from '@/services/assistant/types';
import styles from './index.module.scss';

export interface PanelProps {
  state: OrbState;
  tip: string;
  seconds: number;
  interim: string;
  match: IntentMatch | null;
  emergency: EmergencyResponse | null;
  onConfirm: () => void;
  onCancel: () => void;
  onRetry: () => void;
  onSendEmergency: () => void;
  onCall120: () => void;
  onCopy: () => void;
  onClose: () => void;
}

/**
 * 展开态面板(灵动岛的"内容区")。
 *
 * 一条硬规则:所有状态都必须有一个**明确的出口**(取消/关闭/重试/拨打),
 * 否则用户会卡在岛上不知道怎么办 —— 老年用户尤其明显。
 */
export default function AssistantPanel(props: PanelProps) {
  const { state, tip, seconds, interim, match, emergency } = props;

  if (state === 'listening') {
    return (
      <View className={styles.panel}>
        <View className={styles.row}>
          <Waveform />
          <Text className={styles.title}>我在听…</Text>
          <Text className={styles.timer}>{seconds}s</Text>
        </View>
        <Text className={styles.content}>{interim || '直接说你想做什么'}</Text>
        <View className={styles.rowEnd}>
          <Text className={styles.linkBtn} onClick={props.onCancel}>
            取消
          </Text>
        </View>
      </View>
    );
  }

  if (state === 'thinking') {
    return (
      <View className={styles.panel}>
        <View className={styles.row}>
          <Dots />
          <Text className={styles.title}>让我想想…</Text>
        </View>
        {!!match?.raw && <Text className={styles.content}>「{match.raw}」</Text>}
      </View>
    );
  }

  if (state === 'confirming') {
    return (
      <View className={styles.panel}>
        <Text className={styles.title}>{tip || '是要这样做吗？'}</Text>
        {!!match?.raw && <Text className={styles.content}>「{match.raw}」</Text>}
        <View className={styles.actions}>
          <View className={classnames(styles.btn, styles.btnGhost)} onClick={props.onCancel}>
            <Text className={styles.btnText}>取消</Text>
          </View>
          <View className={classnames(styles.btn, styles.btnPrimary)} onClick={props.onConfirm}>
            <Text className={styles.btnTextLight}>就这么办</Text>
          </View>
        </View>
      </View>
    );
  }

  if (state === 'executing') {
    return (
      <View className={styles.panel}>
        <View className={styles.row}>
          <Dots />
          <Text className={styles.title}>{tip || '正在打开…'}</Text>
        </View>
      </View>
    );
  }

  if (state === 'feedback') {
    return (
      <View className={styles.panel} onClick={props.onClose}>
        <View className={styles.row}>
          <Tick ok />
          <Text className={styles.title}>{tip}</Text>
        </View>
      </View>
    );
  }

  if (state === 'error') {
    return (
      <View className={styles.panel}>
        <View className={styles.row}>
          <Tick ok={false} />
          <Text className={styles.title}>{tip || '没听清，再说一次？'}</Text>
        </View>
        <View className={styles.actions}>
          <View className={classnames(styles.btn, styles.btnGhost)} onClick={props.onClose}>
            <Text className={styles.btnText}>关闭</Text>
          </View>
          <View className={classnames(styles.btn, styles.btnPrimary)} onClick={props.onRetry}>
            <Text className={styles.btnTextLight}>再说一次</Text>
          </View>
        </View>
      </View>
    );
  }

  if (state === 'emergency_confirm') {
    return (
      <View className={classnames(styles.panel, styles.panelDanger)}>
        <Text className={styles.dangerTitle}>紧急求助</Text>
        <Text className={styles.content}>
          将通知你已绑定的家人，并发送当前所在位置。确定要现在发送吗？
        </Text>
        <View className={styles.actions}>
          <View className={classnames(styles.btn, styles.btnGhost)} onClick={props.onCancel}>
            <Text className={styles.btnText}>取消</Text>
          </View>
          <View className={classnames(styles.btn, styles.btnDanger)} onClick={props.onSendEmergency}>
            <Text className={styles.btnTextLight}>立即求助</Text>
          </View>
        </View>
        <Text className={styles.linkBtnCenter} onClick={props.onCall120}>
          直接拨打 120
        </Text>
      </View>
    );
  }

  if (state === 'emergency_locating' || state === 'emergency_sending') {
    return (
      <View className={classnames(styles.panel, styles.panelDanger)}>
        <View className={styles.row}>
          <View className={styles.pulseDot} />
          <Text className={styles.dangerTitle}>
            {state === 'emergency_locating' ? '正在获取位置…' : '正在通知家人…'}
          </Text>
        </View>
        <Text className={styles.content}>
          {state === 'emergency_locating'
            ? '定位失败也不要紧，会改用你保存的常用地址。'
            : '请保持手机畅通，家人会马上联系你。'}
        </Text>
      </View>
    );
  }

  if (state === 'emergency_result') {
    const tone = emergency ? resultTone(emergency) : 'bad';
    const reasons = emergency ? failedReasons(emergency) : [];
    return (
      <View className={classnames(styles.panel, tone === 'bad' && styles.panelDanger)}>
        <Text
          className={classnames(
            styles.title,
            tone === 'ok' && styles.titleOk,
            tone === 'bad' && styles.dangerTitle,
          )}
        >
          {emergency ? describeResult(emergency) : '未能发送'}
        </Text>
        {reasons.length > 0 && (
          <Text className={styles.reason}>{reasons.slice(0, 2).join('；')}</Text>
        )}
        <View className={styles.actions}>
          <View className={classnames(styles.btn, styles.btnGhost)} onClick={props.onCopy}>
            <Text className={styles.btnText}>复制内容</Text>
          </View>
          <View className={classnames(styles.btn, styles.btnDanger)} onClick={props.onCall120}>
            <Text className={styles.btnTextLight}>拨打 120</Text>
          </View>
        </View>
        <Text className={styles.linkBtnCenter} onClick={props.onClose}>
          关闭
        </Text>
      </View>
    );
  }

  return null;
}
