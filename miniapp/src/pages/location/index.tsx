import React, { useEffect, useState } from 'react';
import { View, Text, Button } from '@tarojs/components';
import Taro, { useDidShow } from '@tarojs/taro';
import {
  listLocations,
  addLocation,
  deleteLocation,
  setDefaultLocation,
} from '@/services/location';
import { ACTION_EVENT } from '@/services/assistant/executor';
import { consumePendingIntent } from '@/services/assistant/pendingIntent';
import type { UserLocation } from '@/types';
import styles from './index.module.scss';
import { withAssistant } from '@/components/AssistantOrb/withAssistant';
import FontScaleButton, { useFontScale } from '@/components/FontScale';

/**
 * 我的地点页 - 选点保存常用地点(如常就诊医院)
 * 经纬度为公开坐标,不进加密/RAG
 */
function LocationPage() {
  const [list, setList] = useState<UserLocation[]>([]);
  const [loading, setLoading] = useState(true);
  // 全局字号档位（标准/大/特大），持久化于本地存储
  const { level: fontLevel, cycle: cycleFontScale } = useFontScale();
  const fsCls =
    fontLevel === 'large' ? styles.fsLarge : fontLevel === 'xlarge' ? styles.fsXlarge : '';

  const load = async () => {
    setLoading(true);
    try {
      const data = await listLocations();
      setList(data || []);
    } catch (err) {
      console.error('[Location] 加载失败', err);
      Taro.showToast({ title: '加载失败', icon: 'none' });
    } finally {
      setLoading(false);
    }
  };

  useDidShow(() => {
    load();
    const p = consumePendingIntent('pages/location/index');
    if (p) handleAgentAction(p.action, p.slots as Record<string, unknown>);
  });

  // 位置权限被拒绝时的明确提示 + 降级入口(引导去设置或暂不)
  const promptLocationSetting = async () => {
    const m = await Taro.showModal({
      title: '需要位置权限',
      content:
        '保存当前位置需在系统设置中允许"使用我的位置"。您可前往设置开启,或选择"暂不"跳过本步。',
      confirmText: '去设置',
      cancelText: '暂不',
      confirmColor: '#2a5d7c',
    })
    if (m.confirm) {
      Taro.openSetting()
    }
  }

  const isAuthDenied = (err: unknown): boolean => {
    const msg = (err as { errMsg?: string })?.errMsg || ''
    return (
      msg.includes('auth deny') ||
      msg.includes('authorize') ||
      msg.includes('permission') ||
      msg.includes('privacy') ||
      msg.includes('system permission')
    )
  }

  const handlePick = async () => {
    try {
      const res = await Taro.chooseLocation();
      await addLocation({
        name: res.name || '未命名地点',
        address: res.address,
        latitude: res.latitude,
        longitude: res.longitude,
        is_default: list.length === 0,
      });
      Taro.showToast({ title: '已保存', icon: 'success' });
      load();
    } catch (err) {
      // 用户取消选点不提示;权限/隐私被拒则引导去设置
      if (isAuthDenied(err)) {
        await promptLocationSetting()
      }
    }
  };

  const handleLocate = async () => {
    try {
      const res = await Taro.getLocation({ type: 'gcj02' });
      await addLocation({
        name: '当前位置',
        latitude: res.latitude,
        longitude: res.longitude,
        is_default: list.length === 0,
      });
      Taro.showToast({ title: '已保存当前位置', icon: 'success' });
      load();
    } catch (err) {
      console.warn('[Location] getLocation 失败', err)
      if (isAuthDenied(err)) {
        await promptLocationSetting()
      } else {
        Taro.showToast({ title: '获取位置失败,请稍后重试', icon: 'none' })
      }
    }
  };

  const handleDelete = async (id: number) => {
    const m = await Taro.showModal({
      title: '删除地点',
      content: '确定删除该地点?',
      confirmColor: '#a8473f',
    });
    if (!m.confirm) return;
    try {
      await deleteLocation(id);
      load();
    } catch {
      Taro.showToast({ title: '删除失败', icon: 'none' });
    }
  };

  const handleDefault = async (id: number) => {
    try {
      await setDefaultLocation(id);
      load();
    } catch {
      Taro.showToast({ title: '设置失败', icon: 'none' });
    }
  };

  // ============ 语音精灵「小医」的页内动作 ============
  /** 按名称或"第 N 个"定位地点;都没给时:只有一个就直接用 */
  const pickTarget = (slots?: Record<string, unknown>): UserLocation | null => {
    const name = String(slots?.name || '').trim();
    const idx = Number(slots?.index);
    if (name) {
      return list.find((l) => (l.name || '').indexOf(name) >= 0 || (l.address || '').indexOf(name) >= 0) || null;
    }
    if (Number.isFinite(idx) && idx >= 1) return list[idx - 1] || null;
    return list.length === 1 ? list[0] : null;
  };

  const agentHandlers: Record<string, (slots?: Record<string, unknown>) => void> = {
    location_pick: () => void handlePick(),
    location_locate: () => void handleLocate(),
    location_set_default: (slots) => {
      const target = pickTarget(slots);
      if (!target) {
        Taro.showToast({ title: '说的是哪个地点？', icon: 'none' });
        return;
      }
      void handleDefault(target.id);
    },
    location_delete: (slots) => {
      const target = pickTarget(slots);
      if (!target) {
        Taro.showToast({ title: '说的是哪个地点？', icon: 'none' });
        return;
      }
      void handleDelete(target.id);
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
  }, [list]);

  return (
    <View className={`${styles.container} ${fsCls}`}>
      <View className={styles.topBar}>
        <View className={styles.actions}>
          <Button className={styles.primaryBtn} onClick={handlePick}>
            选择地点
          </Button>
          <Button className={styles.ghostBtn} onClick={handleLocate}>
            定位当前位置
          </Button>
        </View>
        <FontScaleButton level={fontLevel} onCycle={cycleFontScale} />
      </View>

      {loading ? (
        <Text className={styles.tip}>加载中…</Text>
      ) : list.length === 0 ? (
        <View className={styles.empty}>
          <Text className={styles.emptyIcon}>🗺️</Text>
          <Text className={styles.emptyText}>还没有保存的地点</Text>
        </View>
      ) : (
        list.map((loc) => (
          <View key={loc.id} className={styles.card}>
            <View className={styles.cardMain}>
              <Text className={styles.name}>{loc.name}</Text>
              {loc.address && <Text className={styles.addr}>{loc.address}</Text>}
            </View>
            <View className={styles.cardOps}>
              {loc.is_default ? (
                <Text className={styles.defaultTag}>默认</Text>
              ) : (
                <Text className={styles.op} onClick={() => handleDefault(loc.id)}>
                  设为默认
                </Text>
              )}
              <Text className={styles.op} onClick={() => handleDelete(loc.id)}>
                删除
              </Text>
            </View>
          </View>
        ))
      )}
    </View>
  );
}

export default withAssistant(LocationPage, 'pages/location/index');
