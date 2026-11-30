import React, { useCallback, useState } from 'react';
import { View, Text } from '@tarojs/components';
import Taro, { useDidShow } from '@tarojs/taro';
import {
  createLog,
  getReminderConfig,
  getToday,
  listPlans,
} from '@/services/medication';
import type {
  MedicationPlan,
  MedicationPlanStatus,
  MedicationReminderConfig,
  MedicationTodoItem,
  MedicationTodoStatus,
  MedicationToday,
} from '@/types';
import styles from './index.module.scss';

/**
 * 用药管理 - 今日待办 + 方案列表
 *
 * 交互约定:
 * - 待办行直接打卡(已服/跳过),成功后同时刷新待办与方案列表 ——
 *   因为「下次服药」与「今日次数」都由方案派生,只刷待办会让列表显示过期值。
 * - 方案卡片点击进详情,编辑/暂停/删除都在详情页做,避免列表页误触。
 * - 提醒口径如实展示:未接入微信订阅模板时明确写「小程序内提醒」,
 *   不承诺推送,避免用户以为会收到微信消息。
 */

const STATUS_TEXT: Record<MedicationTodoStatus, string> = {
  pending: '待服',
  taken: '已服',
  skipped: '已跳过',
  overdue: '已过点',
  missed: '未记录',
};

const PLAN_STATUS_TEXT: Record<MedicationPlanStatus, string> = {
  active: '进行中',
  paused: '已暂停',
  finished: '已结束',
};

type FilterKey = 'active' | 'paused' | 'finished' | 'all';

const FILTERS: { key: FilterKey; label: string }[] = [
  { key: 'active', label: '进行中' },
  { key: 'paused', label: '已暂停' },
  { key: 'finished', label: '已结束' },
  { key: 'all', label: '全部' },
];

function todayLabel(d: Date): string {
  return `${d.getMonth() + 1} 月 ${d.getDate()} 日`;
}

function MedicationPage() {
  const [today, setToday] = useState<MedicationToday | null>(null);
  const [plans, setPlans] = useState<MedicationPlan[]>([]);
  const [filter, setFilter] = useState<FilterKey>('active');
  const [reminder, setReminder] = useState<MedicationReminderConfig | null>(null);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [initialized, setInitialized] = useState(false);

  const loadToday = useCallback(async () => {
    try {
      const data = await getToday();
      setToday(data);
    } catch (err) {
      console.error('[Medication] 待办加载失败', err);
    }
  }, []);

  const loadPlans = useCallback(async (key: FilterKey) => {
    try {
      const res = await listPlans({ status: key, page: 1, size: 50 });
      setPlans(res.items || []);
    } catch (err) {
      console.error('[Medication] 方案加载失败', err);
      setPlans([]);
    }
  }, []);

  const loadAll = useCallback(
    async (key: FilterKey) => {
      setLoading(true);
      try {
        await Promise.all([loadToday(), loadPlans(key), getReminderConfig()
          .then(setReminder)
          .catch(() => setReminder(null))]);
      } finally {
        setLoading(false);
        setInitialized(true);
      }
    },
    [loadToday, loadPlans]
  );

  useDidShow(() => {
    void loadAll(filter);
  });

  const submitLog = async (item: MedicationTodoItem, action: 'taken' | 'skipped') => {
    if (submitting) return;
    setSubmitting(true);
    try {
      await createLog({
        plan_id: item.plan_id,
        plan_date: item.plan_date,
        plan_time: item.plan_time,
        action,
      });
      Taro.showToast({
        title: action === 'taken' ? '已记录服药' : '已记录跳过',
        icon: 'success',
      });
      await Promise.all([loadToday(), loadPlans(filter)]);
    } catch (err) {
      const msg = (err as Error)?.message || '记录失败,请重试';
      Taro.showToast({ title: msg, icon: 'none' });
    } finally {
      setSubmitting(false);
    }
  };

  const handleSkip = async (item: MedicationTodoItem) => {
    const res = await Taro.showModal({
      title: '跳过这一次?',
      content: `${item.plan_time} ${item.drug_name} 将记录为「跳过」,可稍后在记录里撤销。`,
      confirmText: '跳过',
      cancelText: '再想想',
      confirmColor: '#b5714a',
    });
    if (res.confirm) void submitLog(item, 'skipped');
  };

  const goAdd = () => Taro.navigateTo({ url: '/pages/medicationEdit/index' });
  const goDetail = (id: number) =>
    Taro.navigateTo({ url: `/pages/medicationDetail/index?id=${id}` });

  const onFilterChange = (key: FilterKey) => {
    setFilter(key);
    void loadPlans(key);
  };

  const summary = today?.summary;
  const percent = summary && summary.total > 0 ? Math.min(100, summary.completion_rate) : 0;
  const items = today?.items || [];

  return (
    <View className={styles.container}>
      {/* ---------- 今日进度 ---------- */}
      <View className={styles.todayCard}>
        <View className={styles.todayTop}>
          <View>
            <Text className={styles.todayDate}>今天 · {todayLabel(new Date())}</Text>
            <Text className={styles.todaySub}>
              {summary && summary.total > 0
                ? `已完成 ${summary.done}/${summary.total} 次`
                : '今天没有待服药物'}
            </Text>
          </View>
          <Text className={styles.todayPercent}>{percent}%</Text>
        </View>
        <View className={styles.progressTrack}>
          <View className={styles.progressFill} style={{ width: `${percent}%` }} />
        </View>
        {summary && summary.overdue > 0 && (
          <Text className={styles.todayWarn}>有 {summary.overdue} 次已过点未记录</Text>
        )}
        {reminder && !reminder.configured && (
          <Text className={styles.todayHint}>
            当前为小程序内提醒:打开本页即可看到待办(未接入微信推送)
          </Text>
        )}
      </View>

      {/* ---------- 今日待办 ---------- */}
      <View className={styles.sectionHead}>
        <Text className={styles.sectionTitle}>今日待办</Text>
        <View className={styles.sectionRule} />
      </View>

      {items.length === 0 ? (
        <View className={styles.emptyCard}>
          <Text className={styles.emptyIcon}>🕊️</Text>
          <Text className={styles.emptyTitle}>今天没有服药安排</Text>
          <Text className={styles.emptyDesc}>
            添加用药方案后,每天该吃什么、什么时候吃会显示在这里
          </Text>
          <Text className={styles.emptyBtn} onClick={goAdd}>
            添加用药方案
          </Text>
        </View>
      ) : (
        <View className={styles.todoList}>
          {items.map((item) => {
            const key = `${item.plan_id}-${item.plan_time}`;
            const done = item.status === 'taken';
            const skipped = item.status === 'skipped';
            const late = item.status === 'overdue';
            return (
              <View
                key={key}
                className={`${styles.todoRow} ${done ? styles.todoRowDone : ''}`}
              >
                <View className={styles.todoTimeBox}>
                  <Text className={`${styles.todoTime} ${late ? styles.todoTimeLate : ''}`}>
                    {item.plan_time}
                  </Text>
                  <Text className={`${styles.todoStatus} ${late ? styles.todoStatusLate : ''}`}>
                    {STATUS_TEXT[item.status]}
                  </Text>
                </View>

                <View className={styles.todoMain} onClick={() => goDetail(item.plan_id)}>
                  <Text className={`${styles.todoDrug} ${done ? styles.todoDrugDone : ''}`}>
                    {item.drug_name}
                  </Text>
                  <Text className={styles.todoMeta}>
                    {[item.dosage_text, item.meal_label]
                      .filter((s) => s && s !== '不限')
                      .join(' · ') || '按医嘱服用'}
                  </Text>
                  {!!item.instructions && (
                    <Text className={styles.todoNote}>{item.instructions}</Text>
                  )}
                </View>

                {done || skipped ? (
                  <Text className={styles.doneTag}>{done ? '✓ 已服' : '已跳过'}</Text>
                ) : (
                  <View className={styles.todoActions}>
                    <Text
                      className={styles.btnTake}
                      onClick={() => void submitLog(item, 'taken')}
                    >
                      已服
                    </Text>
                    <Text className={styles.btnSkip} onClick={() => void handleSkip(item)}>
                      跳过
                    </Text>
                  </View>
                )}
              </View>
            );
          })}
        </View>
      )}

      {/* ---------- 用药方案 ---------- */}
      <View className={styles.sectionHead}>
        <Text className={styles.sectionTitle}>我的用药方案</Text>
        <View className={styles.sectionRule} />
        <Text className={styles.sectionAction} onClick={goAdd}>
          + 添加
        </Text>
      </View>

      <View className={styles.filters}>
        {FILTERS.map((f) => (
          <Text
            key={f.key}
            className={`${styles.filterChip} ${filter === f.key ? styles.filterChipOn : ''}`}
            onClick={() => onFilterChange(f.key)}
          >
            {f.label}
          </Text>
        ))}
      </View>

      {plans.length === 0 ? (
        <View className={styles.emptySimple}>
          <Text className={styles.emptySimpleText}>
            {initialized && !loading
              ? filter === 'active'
                ? '还没有进行中的用药方案'
                : '该分类下暂无方案'
              : '加载中…'}
          </Text>
        </View>
      ) : (
        <View className={styles.planList}>
          {plans.map((plan) => (
            <View
              key={plan.id}
              className={styles.planCard}
              onClick={() => goDetail(plan.id)}
            >
              <View className={styles.planHeader}>
                <Text className={styles.planName}>{plan.drug_name}</Text>
                <Text
                  className={`${styles.planBadge} ${
                    plan.status === 'active'
                      ? styles.badgeActive
                      : plan.status === 'paused'
                      ? styles.badgePaused
                      : styles.badgeFinished
                  }`}
                >
                  {PLAN_STATUS_TEXT[plan.status]}
                </Text>
              </View>
              <Text className={styles.planFreq}>{plan.frequency_text}</Text>
              <View className={styles.planFooter}>
                <Text className={styles.planDose}>
                  {plan.dosage_text || '剂量未填'} · {plan.meal_label}
                </Text>
                <Text className={styles.planNext}>
                  {plan.status !== 'active'
                    ? '—'
                    : plan.next_dose
                    ? `下次 ${plan.next_dose.plan_date.slice(5)} ${plan.next_dose.plan_time}`
                    : '暂无下次'}
                </Text>
              </View>
            </View>
          ))}
        </View>
      )}

      <Text className={styles.disclaimer}>
        本功能仅用于记录与提醒,不提供用药建议。药物剂量与用法请遵医嘱或药品说明书。
      </Text>
    </View>
  );
}

export default MedicationPage;
