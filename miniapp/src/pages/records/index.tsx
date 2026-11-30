import React, { useEffect, useState } from 'react';
import { View, Text } from '@tarojs/components';
import Taro, { useDidShow, usePullDownRefresh, useReachBottom, useShareAppMessage, useShareTimeline } from '@tarojs/taro';
import { listRecords } from '@/services/medical';
import { isLoggedIn } from '@/services/auth';
import { ACTION_EVENT } from '@/services/assistant/executor';
import { consumePendingIntent } from '@/services/assistant/pendingIntent';
import type { RecordListItem } from '@/types';
import styles from './index.module.scss';
import { withAssistant } from '@/components/AssistantOrb/withAssistant';

const PAGE_SIZE = 10;

/**
 * 就诊记录列表页
 * - 下拉刷新 + 上拉加载更多
 * - 点击进入详情
 */
function RecordsPage() {
  const [list, setList] = useState<RecordListItem[]>([]);
  const [page, setPage] = useState(1);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [initialized, setInitialized] = useState(false);

  const loadList = async (pageNum: number, reset = false) => {
    if (loading) return;
    setLoading(true);
    try {
      const res = await listRecords(pageNum, PAGE_SIZE);
      setList((prev) => (reset ? res.items : [...prev, ...res.items]));
      setTotal(res.total);
      setPage(pageNum);
    } catch (err) {
      console.error('[Records] 加载失败', err);
      if (reset) setList([]);
    } finally {
      setLoading(false);
      setInitialized(true);
    }
  };

  useDidShow(() => {
    if (!isLoggedIn()) {
      Taro.reLaunch({ url: '/pages/login/index' });
      return;
    }
    loadList(1, true);
    // 浮球"打开最新记录"会先跳到这里再排队,onShow 是主要消费点
    const p = consumePendingIntent('pages/records/index');
    if (p) handleAgentAction(p.action, p.slots as Record<string, unknown>);
  });

  usePullDownRefresh(() => {
    loadList(1, true).finally(() => Taro.stopPullDownRefresh());
  });

  useReachBottom(() => {
    if (list.length < total && !loading) {
      loadList(page + 1);
    }
  });

  const goDetail = (id: number) => {
    Taro.navigateTo({ url: `/pages/recordDetail/index?id=${id}` });
  };

  // ============ 语音精灵「小医」的页内动作 ============
  // 刻意直接调接口而不用组件里的 list/page 状态:
  // 事件订阅只注册一次(deps=[]),闭包里的状态必然过期,用接口取最新数据更可靠。
  const openLatest = async () => {
    try {
      const res = await listRecords(1, 1);
      if (!res.items.length) {
        Taro.showToast({ title: '还没有就诊记录', icon: 'none' });
        return;
      }
      goDetail(res.items[0].id);
    } catch {
      Taro.showToast({ title: '记录加载失败', icon: 'none' });
    }
  };

  const openIndex = async (rawIndex?: number) => {
    const n = Number(rawIndex) || 1;
    if (n < 1) {
      Taro.showToast({ title: '没有这一条', icon: 'none' });
      return;
    }
    try {
      const pageNum = Math.ceil(n / PAGE_SIZE);
      const res = await listRecords(pageNum, PAGE_SIZE);
      const item = res.items[n - 1 - (pageNum - 1) * PAGE_SIZE];
      if (!item) {
        Taro.showToast({ title: `只有 ${res.total} 条记录`, icon: 'none' });
        return;
      }
      goDetail(item.id);
    } catch {
      Taro.showToast({ title: '记录加载失败', icon: 'none' });
    }
  };

  const agentHandlers: Record<string, (slots?: Record<string, unknown>) => void> = {
    records_open_latest: () => void openLatest(),
    records_open_index: (slots) => void openIndex(slots?.index as number | undefined),
    records_refresh: () => void loadList(1, true),
    records_load_more: () => {
      if (list.length < total && !loading) void loadList(page + 1);
      else Taro.showToast({ title: '已经到底了', icon: 'none' });
    },
  };

  const handleAgentAction = (action: string, slots?: Record<string, unknown>) => {
    const fn = agentHandlers[action];
    if (fn) fn(slots);
  };

  useEffect(() => {
    const onPending = (p: { action: string; slots?: Record<string, unknown> }) => {
      if (p && p.action) handleAgentAction(p.action, p.slots);
    };
    Taro.eventCenter.on(ACTION_EVENT, onPending);
    return () => {
      Taro.eventCenter.off(ACTION_EVENT, onPending);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [list, total, page, loading]);

  const formatDate = (iso: string) => {
    if (!iso) return '';
    return iso.replace('T', ' ').slice(0, 16);
  };

  const hasMore = list.length < total;

  // 原生转发 / 分享朋友圈
  useShareAppMessage(() => ({
    title: '我的就诊记录 · 智康医疗 AI 助手',
    path: '/pages/records/index',
  }));

  useShareTimeline(() => ({
    title: '我的就诊记录 · 智康医疗 AI 助手',
  }));

  return (
    <View className={styles.container}>
      {initialized && list.length === 0 ? (
        <View className={styles.empty}>
          <Text className={styles.emptyIcon}>📋</Text>
          <Text className={styles.emptyTitle}>暂无就诊记录</Text>
          <Text className={styles.emptyDesc}>
            完成首次问诊后,记录将显示在此处
          </Text>
        </View>
      ) : (
        <View className={styles.list}>
          {list.map((item) => (
            <View
              key={item.id}
              className={styles.card}
              onClick={() => goDetail(item.id)}
            >
              <View className={styles.cardHeader}>
                <Text className={styles.date}>{formatDate(item.visit_date)}</Text>
                <Text className={styles.badge}>第 {item.visit_count} 次</Text>
              </View>
              <Text className={styles.preview}>
                {item.chief_complaint_preview || '主诉信息待补充'}
              </Text>
              <View className={styles.cardFooter}>
                <Text className={styles.visitCount}>查看详情</Text>
                <Text className={styles.arrow}>›</Text>
              </View>
            </View>
          ))}
        </View>
      )}

      {list.length > 0 && (
        <View className={styles.footer}>
          {loading ? '加载中…' : hasMore ? '上拉加载更多' : '— 已全部加载 —'}
        </View>
      )}
    </View>
  );
}

export default withAssistant(RecordsPage, 'pages/records/index');
