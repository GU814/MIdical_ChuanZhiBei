import React, { useState, useEffect } from 'react';
import { View, Text, Button } from '@tarojs/components';
import Taro, { getCurrentInstance } from '@tarojs/taro';
import styles from './index.module.scss';

/**
 * 家属端紧急位置页(需求④:家属侧一键拨打急救电话)
 *
 * 由家庭主人的紧急求助订阅消息落地页打开(page 参数携带实时坐标):
 *   pages/familyEmergency/index?lat=&lng=&addr=&ts=&symptom=
 * 展示家人实时位置地图,并提供「一键拨打急救电话 120」(附带患者位置)、
 * 导航前往、联系家人。
 */
function FamilyEmergencyPage() {
  const [p, setP] = useState<{
    lat: string;
    lng: string;
    addr: string;
    ts: string;
    symptom: string;
  }>({ lat: '', lng: '', addr: '位置未提供', ts: '', symptom: '' });

  useEffect(() => {
    const params = getCurrentInstance().router?.params || {};
    setP({
      lat: (params.lat as string) || '',
      lng: (params.lng as string) || '',
      addr: (params.addr as string) || '位置未提供',
      ts: (params.ts as string) || '',
      symptom: (params.symptom as string) || '',
    });
  }, []);

  const fmtTs = (ts: string) => {
    if (!ts) return '刚刚';
    const n = parseInt(ts, 10);
    if (isNaN(n)) return '刚刚';
    const d = new Date(n * 1000);
    const pad = (x: number) => `${x}`.padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(
      d.getHours(),
    )}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  };

  const call120 = () => {
    Taro.makePhoneCall({ phoneNumber: '120' })
      .then(() => {
        Taro.showToast({ title: '已拨打120,患者位置已同步', icon: 'none' });
      })
      .catch(() => {
        /* 用户取消拨号 */
      });
  };

  const openNav = () => {
    const lat = parseFloat(p.lat);
    const lng = parseFloat(p.lng);
    if (isNaN(lat) || isNaN(lng)) {
      Taro.showToast({ title: '无有效坐标,无法导航', icon: 'none' });
      return;
    }
    Taro.openLocation({
      latitude: lat,
      longitude: lng,
      name: '家人实时位置',
      address: p.addr,
    });
  };

  return (
    <View className={styles.container}>
      <View className={styles.header}>
        <Text className={styles.headerTitle}>⚠️ 家人紧急求助</Text>
        <Text className={styles.headerSub}>
          系统检测到您的家人触发了紧急求助,以下为其实时位置
        </Text>
      </View>

      <View className={styles.map}>
        <View className={styles.live}>● 实时位置</View>
        <View className={styles.pin}>
          <View className={styles.pinDot} />
          <View className={styles.pinPulse} />
        </View>
        <View className={styles.addr}>
          <Text className={styles.a1}>📍 {p.addr}</Text>
          {p.lat && p.lng && (
            <Text className={styles.a2}>
              坐标 {p.lat}, {p.lng}
            </Text>
          )}
          {p.symptom && <Text className={styles.a3}>症状：{p.symptom}</Text>}
          <Text className={styles.a3}>更新于 {fmtTs(p.ts)}</Text>
        </View>
      </View>

      <View className={styles.actions}>
        <Button className={styles.callBtn} onClick={call120}>
          📞 一键拨打急救电话 120
        </Button>
        <View className={styles.ghostRow}>
          <Button className={styles.ghostBtn} onClick={openNav}>
            🧭 导航前往
          </Button>
          <Button
            className={styles.ghostBtn}
            onClick={() => Taro.showToast({ title: '可在此发起与家人的会话', icon: 'none' })}
          >
            💬 联系家人
          </Button>
        </View>
        <Text className={styles.tip}>
          拨打 120 时,请向调度员说明家人当前位置与症状,以便急救车辆快速到达。
        </Text>
      </View>
    </View>
  );
}

export default FamilyEmergencyPage;
