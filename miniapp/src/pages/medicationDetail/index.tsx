import React, { useCallback, useState } from 'react';
import { View, Text } from '@tarojs/components';
import Taro, { useDidShow, useRouter } from '@tarojs/taro';
import {
  deleteLog,
  deletePlan,
  getPlan,
  setPlanStatus,
} from '@/services/medication';
import type { MedicationLog, MedicationPlanDetail } from '@/types';
import styles from './index.module.scss';

/**
 * 用药方案详情 - 计划信息 / 近 7 日依从性 / 最近记录 / 状态与删除
 *
 * 所有破坏性操作(结束、删除、撤销记录)都二次确认;
 * 删除是软删,文案明确写「历史记录仍保留」,避免用户以为数据被清空。
 */

const PLAN_STATUS_TEXT: Record<string, string> = {
  active: '进行中',
  paused: '已暂停',
  finished: '已结束',
};

function MedicationDetailPage() {
  const router = useRouter();
  const planId = Number(router.params?.id || 0);

  const [plan, setPlan] = useState<MedicationPlanDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [acting, setActing] = useState(false);

  const load = useCallback(async () => {
    if (!planId) return;
    setLoading(true);
    try {
      const data = await getPlan(planId, 30);
      setPlan(data);
    } catch (err) {
      console.error('[MedicationDetail] 加载失败', err);
      Taro.showToast({ title: '方案不存在或已删除', icon: 'none' });
      setTimeout(() => Taro.navigateBack(), 800);
    } finally {
      setLoading(false);
    }
  }, [planId]);

  useDidShow(() => {
    void load();
  });

  const goEdit = () => {
    if (!plan) return;
    Taro.navigateTo({ url: `/pages/medicationEdit/index?id=${plan.id}` });
  };

  const changeStatus = async (status: 'active' | 'paused' | 'finished') => {
    if (!plan || acting) return;

    if (status === 'finished') {
      const r = await Taro.showModal({
        title: '结束这个用药方案?',
        content: '结束后不再生成待办与提醒,历史记录保留。之后可在「全部」中查看。',
        confirmText: '结束',
        cancelText: '取消',
        confirmColor: '#b5714a',
      });
      if (!r.confirm) return;
    }

    setActing(true);
    try {
      await setPlanStatus(plan.id, status);
      Taro.showToast({
        title: status === 'paused' ? '已暂停' : status === 'active' ? '已恢复' : '已结束',
        icon: 'success',
      });
      await load();
    } catch (err) {
      Taro.showToast({ title: (err as Error)?.message || '操作失败', icon: 'none' });
    } finally {
      setActing(false);
    }
  };

  const handleDelete = async () => {
    if (!plan || acting) return;
    const r = await Taro.showModal({
      title: '删除用药方案?',
      content: '删除后将停止提醒与待办,已产生的服药记录仍会保留。此操作不可撤销。',
      confirmText: '删除',
      cancelText: '取消',
      confirmColor: '#a8473f',
    });
    if (!r.confirm) return;

    setActing(true);
    try {
      await deletePlan(plan.id);
      Taro.showToast({ title: '已删除', icon: 'success' });
      setTimeout(() => Taro.navigateBack(), 600);
    } catch (err) {
      Taro.showToast({ title: (err as Error)?.message || '删除失败', icon: 'none' });
    } finally {
      setActing(false);
    }
  };

  const handleRevoke = async (log: MedicationLog) => {
    const r = await Taro.showModal({
      title: '撤销这条记录?',
      content: `${log.plan_date} ${log.plan_time} 的「${log.action_label || log.action}」记录将被删除。`,
      confirmText: '撤销',
      cancelText: '取消',
      confirmColor: '#a8473f',
    });
    if (!r.confirm) return;
    try {
      await deleteLog(log.id);
      Taro.showToast({ title: '已撤销', icon: 'success' });
      await load();
    } catch (err) {
      Taro.showToast({ title: (err as Error)?.message || '撤销失败', icon: 'none' });
    }
  };

  if (loading && !plan) {
    return (
      <View className={styles.container}>
        <View className={styles.loadingBox}>
          <Text className={styles.loadingText}>加载中…</Text>
        </View>
      </View>
    );
  }

  if (!plan) {
    return (
      <View className={styles.container}>
        <View className={styles.loadingBox}>
          <Text className={styles.loadingText}>方案不存在</Text>
        </View>
      </View>
    );
  }

  const stats = plan.stats;

  return (
    <View className={styles.container}>
      {/* ---------- 基本信息 ---------- */}
      <View className={styles.card}>
        <View className={styles.header}>
          <Text className={styles.drugName}>{plan.drug_name}</Text>
          <Text
            className={`${styles.badge} ${
              plan.status === 'active'
                ? styles.badgeActive
                : plan.status === 'paused'
                ? styles.badgePaused
                : styles.badgeFinished
            }`}
          >
            {PLAN_STATUS_TEXT[plan.status] || plan.status}
          </Text>
        </View>

        <View className={styles.divider} />

        <View className={styles.infoRow}>
          <Text className={styles.infoLabel}>单次剂量</Text>
          <Text className={styles.infoValue}>{plan.dosage_text || '未填写'}</Text>
        </View>
        <View className={styles.infoRow}>
          <Text className={styles.infoLabel}>服药频率</Text>
          <Text className={styles.infoValue}>{plan.frequency_text}</Text>
        </View>
        <View className={styles.infoRow}>
          <Text className={styles.infoLabel}>与进餐</Text>
          <Text className={styles.infoValue}>{plan.meal_label}</Text>
        </View>
        <View className={styles.infoRow}>
          <Text className={styles.infoLabel}>用药周期</Text>
          <Text className={styles.infoValue}>
            {plan.start_date} 起 · {plan.end_date ? `${plan.end_date} 止` : '长期'}
          </Text>
        </View>
        <View className={styles.infoRow}>
          <Text className={styles.infoLabel}>今日次数</Text>
          <Text className={styles.infoValue}>
            {plan.status === 'active' ? `${plan.today_slots || 0} 次` : '—'}
          </Text>
        </View>
        {plan.status === 'active' && (
          <View className={styles.infoRow}>
            <Text className={styles.infoLabel}>下次服药</Text>
            <Text className={styles.infoValueStrong}>
              {plan.next_dose
                ? `${plan.next_dose.plan_date} ${plan.next_dose.plan_time}`
                : '暂无'}
            </Text>
          </View>
        )}
        {!!plan.instructions && (
          <View className={styles.noteBox}>
            <Text className={styles.noteLabel}>用法备注</Text>
            <Text className={styles.noteText}>{plan.instructions}</Text>
          </View>
        )}
        <View className={styles.reminderRow}>
          <Text className={styles.infoLabel}>服药提醒</Text>
          <Text className={styles.reminderValue}>
            {plan.reminder_enabled ? '已开启(小程序内待办)' : '未开启'}
          </Text>
        </View>
      </View>

      {/* ---------- 依从性 ---------- */}
      <View className={styles.card}>
        <View className={styles.statsHeader}>
          <Text className={styles.cardTitle}>近 7 日依从性</Text>
          <Text className={styles.adherence}>{stats.adherence}%</Text>
        </View>
        <View className={styles.statsGrid}>
          <View className={styles.statItem}>
            <Text className={styles.statNum}>{stats.expected}</Text>
            <Text className={styles.statLabel}>应服</Text>
          </View>
          <View className={styles.statItem}>
            <Text className={`${styles.statNum} ${styles.numSuccess}`}>{stats.taken}</Text>
            <Text className={styles.statLabel}>已服</Text>
          </View>
          <View className={styles.statItem}>
            <Text className={`${styles.statNum} ${styles.numMuted}`}>{stats.skipped}</Text>
            <Text className={styles.statLabel}>跳过</Text>
          </View>
          <View className={styles.statItem}>
            <Text className={`${styles.statNum} ${styles.numWarn}`}>{stats.missed}</Text>
            <Text className={styles.statLabel}>未记录</Text>
          </View>
        </View>
        <Text className={styles.statsHint}>
          依从率 = 已服次数 ÷ 应服次数。开始服用的日期之前不计入应服,按需服用的方案不参与统计。
        </Text>
      </View>

      {/* ---------- 记录 ---------- */}
      <View className={styles.card}>
        <Text className={styles.cardTitle}>最近记录</Text>
        {plan.recent_logs.length === 0 ? (
          <Text className={styles.emptyText}>还没有服药记录</Text>
        ) : (
          <View className={styles.logList}>
            {plan.recent_logs.map((log) => (
              <View key={log.id} className={styles.logRow}>
                <View className={styles.logMain}>
                  <Text className={styles.logTime}>
                    {log.plan_date.slice(5)} {log.plan_time}
                  </Text>
                  <Text className={styles.logMeta}>
                    {log.dosage_text || '剂量未填'}
                    {log.note ? ` · ${log.note}` : ''}
                  </Text>
                </View>
                <Text
                  className={`${styles.logAction} ${
                    log.action === 'taken' ? styles.logTaken : styles.logSkipped
                  }`}
                >
                  {log.action_label}
                </Text>
                <Text className={styles.logRevoke} onClick={() => void handleRevoke(log)}>
                  撤销
                </Text>
              </View>
            ))}
          </View>
        )}
        {plan.log_total > plan.recent_logs.length && (
          <Text className={styles.moreHint}>共 {plan.log_total} 条记录,仅显示最近 30 条</Text>
        )}
      </View>

      {/* ---------- 操作 ---------- */}
      <View className={styles.actions}>
        <Text className={styles.btnGhost} onClick={goEdit}>
          编辑
        </Text>
        {plan.status === 'active' && (
          <Text className={styles.btnGhost} onClick={() => void changeStatus('paused')}>
            暂停
          </Text>
        )}
        {plan.status === 'paused' && (
          <Text className={styles.btnPrimarySmall} onClick={() => void changeStatus('active')}>
            恢复
          </Text>
        )}
        {plan.status !== 'finished' && (
          <Text className={styles.btnGhost} onClick={() => void changeStatus('finished')}>
            结束
          </Text>
        )}
        <Text className={styles.btnDanger} onClick={handleDelete}>
          删除
        </Text>
      </View>

      <Text className={styles.disclaimer}>
        本功能仅用于记录与提醒,不构成用药指导。剂量调整、停药等请咨询医师或药师。
      </Text>
    </View>
  );
}

export default MedicationDetailPage;
