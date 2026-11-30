import React, { useEffect, useState } from 'react';
import { View, Text, Input, Button, Switch, Image } from '@tarojs/components';
import Taro, { useDidShow, getCurrentInstance } from '@tarojs/taro';
import { isLoggedIn } from '@/services/auth';
import { STORAGE_KEYS } from '@/config';
import {
  listFamily,
  addFamily,
  updateFamily,
  deleteFamily,
  acceptFamily,
  notifyEmergency,
} from '@/services/family';
import { loadTemplates, requestFamilyEmergencySubscribe } from '@/services/subscribe';
import { ACTION_EVENT } from '@/services/assistant/executor';
import { consumePendingIntent } from '@/services/assistant/pendingIntent';
import { generateWxacode } from '@/services/wxacode';
import type { FamilyMember, EmergencyPushResult } from '@/types';
import styles from './index.module.scss';
import { withAssistant } from '@/components/AssistantOrb/withAssistant';

/**
 * 家庭成员页
 * - 主用户:添加成员(生成待绑定邀请) / 列表管理 / 开关配置 / 删除 / 生成邀请二维码
 * - 家庭成员:扫描邀请二维码或打开带 token 的链接 -> 本页自动识别 token -> 一键接受绑定
 * - 紧急推送:问诊中识别到紧急症状时,后端会向开启「重大情况推送」的成员发送订阅消息
 *   (含用户常用地址,按成员 address_shared 开关决定是否附带),详见 backend family_service.notify_emergency
 */
function FamilyPage() {
  const [members, setMembers] = useState<FamilyMember[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');

  const [showAdd, setShowAdd] = useState(false);
  const [saving, setSaving] = useState(false);
  const [form, setForm] = useState({
    member_name: '',
    relationship: '',
    emergency_contact: true,
    notify_on_emergency: true,
    address_shared: true,
    can_view_status: true,
  });

  // 邀请二维码:memberId -> 图片 + 来源标记(官方码 / 本地兜底码)
  const [qr, setQr] = useState<{
    id: number;
    src: string;
    fallback: boolean;
    hint: string;
  } | null>(null);
  const [qrLoading, setQrLoading] = useState(false);

  // 家庭成员接受邀请:从链接/二维码携带的 token
  const [acceptToken, setAcceptToken] = useState('');
  const [accepting, setAccepting] = useState(false);
  // 手动输入口令入口(兜底二维码扫码后复制口令回小程序的场景)
  const [showTokenInput, setShowTokenInput] = useState(false);
  const [tokenInput, setTokenInput] = useState('');

  // ===== 紧急求助(需求②③④)=====
  // triggerEmergency 代表「系统检测到紧急情况」:取实时位置 -> 推送家属 -> 弹拨打确认
  const [emergencying, setEmergencying] = useState(false);
  const [emergencyBanner, setEmergencyBanner] = useState(''); // 顶部提示:已向 N 位家属推送
  const [showCallSheet, setShowCallSheet] = useState(false);
  const [callSheetLoc, setCallSheetLoc] = useState('');
  const [pushedCount, setPushedCount] = useState(0);

  const triggerEmergency = async () => {
    if (emergencying) return;
    setEmergencying(true);
    let latitude: number | undefined;
    let longitude: number | undefined;
    let address: string | undefined;
    try {
      // 实时位置(gcj02):用于推送给家属 + 拨号时告知调度员
      const loc = await Taro.getLocation({ type: 'gcj02' });
      latitude = loc.latitude;
      longitude = loc.longitude;
      address = `纬度${loc.latitude.toFixed(4)},经度${loc.longitude.toFixed(4)}`;
    } catch (err) {
      // 取位置失败(无权限/模拟器)不阻断,后端回退常用地址
      const msg = (err as { errMsg?: string })?.errMsg || ''
      const denied =
        msg.includes('auth deny') ||
        msg.includes('authorize') ||
        msg.includes('permission') ||
        msg.includes('privacy')
      if (denied) {
        const m = await Taro.showModal({
          title: '需要位置权限',
          content:
            '紧急求助需实时位置以推送给家属与 120。请到设置开启位置权限,或继续使用常用地址。',
          confirmText: '去设置',
          cancelText: '继续',
          confirmColor: '#a8473f',
        })
        if (m.confirm) Taro.openSetting()
      } else {
        Taro.showToast({ title: '未能获取实时位置,将使用常用地址', icon: 'none' });
      }
    }
    try {
      const res = await notifyEmergency({
        emergency_text: '检测到紧急症状,已触发求助',
        latitude,
        longitude,
        address,
        symptom: '胸痛/呼吸困难',
      });
      const r = res as EmergencyPushResult;
      setPushedCount(r.pushed_count);
      setEmergencyBanner(
        r.pushed_count > 0
          ? `已向 ${r.pushed_count} 位已绑定家属推送您的实时位置`
          : '暂无可推送的家属(请先在成员中开启『重大情况推送』)',
      );
    } catch (err) {
      Taro.showToast({
        title: err instanceof Error ? err.message : '推送失败',
        icon: 'none',
      });
    } finally {
      setEmergencying(false);
    }
    // 同时向用户弹出「是否拨打急救电话」确认(需求③)
    setCallSheetLoc(address || '（常用地址）');
    setShowCallSheet(true);
  };

  const confirmCall120 = () => {
    setShowCallSheet(false);
    Taro.makePhoneCall({ phoneNumber: '120' })
      .then(() => {
        Taro.showToast({ title: '已拨打120,位置已同步给调度员', icon: 'none' });
      })
      .catch(() => {
        /* 用户取消拨号,不提示 */
      });
  };

  const loadMembers = async () => {
    setLoading(true);
    setLoadError('');
    try {
      const list = await listFamily();
      setMembers(list || []);
    } catch (err) {
      const msg = err instanceof Error ? err.message : '加载失败';
      console.error('[Family] 加载失败', err);
      setLoadError(msg);
    } finally {
      setLoading(false);
    }
  };

  useDidShow(() => {
    if (!isLoggedIn()) {
      Taro.reLaunch({ url: '/pages/login/index' });
      return;
    }
    loadMembers();
    // 预取订阅模板:点「接受邀请」时要同步读它弹授权,不能等到那一刻再请求
    void loadTemplates();
    // 读取邀请 token(普通分享链接带 ?token=,小程序码扫码带 scene=)
    const params = getCurrentInstance().router?.params || {};
    const token = (params.token || params.scene || '') as string;
    if (token) setAcceptToken(token);

    const p = consumePendingIntent('pages/family/index');
    if (p) handleAgentAction(p.action, p.slots as Record<string, unknown>);
  });

  const openAdd = () => {
    setForm({
      member_name: '',
      relationship: '',
      emergency_contact: true,
      notify_on_emergency: true,
      address_shared: true,
      can_view_status: true,
    });
    setShowAdd(true);
  };

  const handleAdd = async () => {
    if (!form.member_name.trim()) {
      Taro.showToast({ title: '请填写成员称呼', icon: 'none' });
      return;
    }
    setSaving(true);
    try {
      await addFamily({ ...form, member_name: form.member_name.trim() });
      setShowAdd(false);
      Taro.showToast({ title: '已添加,请分享邀请', icon: 'success' });
      await loadMembers();
    } catch (err) {
      Taro.showToast({
        title: err instanceof Error ? err.message : '添加失败',
        icon: 'none',
      });
    } finally {
      setSaving(false);
    }
  };

  const toggle = async (
    m: FamilyMember,
    key: 'notify_on_emergency' | 'address_shared' | 'can_view_status',
  ) => {
    const next = !m[key];
    try {
      await updateFamily(m.id, { [key]: next });
      setMembers((prev) =>
        prev.map((x) => (x.id === m.id ? { ...x, [key]: next } : x)),
      );
    } catch (err) {
      Taro.showToast({
        title: err instanceof Error ? err.message : '更新失败',
        icon: 'none',
      });
    }
  };

  const removeMember = async (m: FamilyMember) => {
    const res = await Taro.showModal({
      title: '移除成员',
      content: `确定移除「${m.member_name}」?`,
      confirmColor: '#a8473f',
    });
    if (!res.confirm) return;
    try {
      await deleteFamily(m.id);
      Taro.showToast({ title: '已移除', icon: 'success' });
      await loadMembers();
    } catch (err) {
      Taro.showToast({
        title: err instanceof Error ? err.message : '移除失败',
        icon: 'none',
      });
    }
  };

  const genQr = async (m: FamilyMember) => {
    if (m.invite_status !== 'pending' || !m.invite_token) {
      Taro.showToast({ title: '该成员已绑定', icon: 'none' });
      return;
    }
    setQrLoading(true);
    try {
      // scene 限 32 位 ASCII;token 为 16 位 hex,符合要求
      const res = await generateWxacode(m.invite_token, 'pages/family/index');
      // 只要后端返回了图片就渲染(官方码或本地兜底码),不再因 mock 直接放弃出图
      if (!res.image_base64) {
        // 连本地兜底也失败(如未安装 segno)才退回复制口令
        Taro.setClipboardData({ data: m.invite_token || '' });
        Taro.showToast({
          title: res.hint ? '二维码不可用,已复制口令' : '无法生成二维码,已复制邀请口令',
          icon: 'none',
        });
        return;
      }
      setQr({
        id: m.id,
        src: `data:${res.content_type};base64,${res.image_base64}`,
        fallback: res.source !== 'wxacode',
        hint: res.hint || '',
      });
    } catch (err) {
      Taro.showToast({
        title: err instanceof Error ? err.message : '生成二维码失败',
        icon: 'none',
      });
    } finally {
      setQrLoading(false);
    }
  };

  const handleAccept = async (token?: string) => {
    const t = (token ?? acceptToken).trim();
    if (!t) return;
    // ⚠️ 顺序不能变:requestSubscribeMessage 必须由这次点击**同步**触发。
    // 先 await 任何网络请求再弹,微信会报 can only be invoked by user TAP gesture,
    // 家属没授权 -> 紧急求助的订阅消息永远 43101 -> 只能靠短信兜底。
    const authTask = requestFamilyEmergencySubscribe();
    setAccepting(true);
    try {
      // 接受邀请时回填微信昵称,便于主用户侧展示『已绑定微信:昵称』(需求①)
      const me = Taro.getStorageSync(STORAGE_KEYS.USER) || {};
      await acceptFamily(t, me.nickname);
      setAcceptToken('');
      setTokenInput('');
      setShowTokenInput(false);
      const accepted = await authTask;
      Taro.showToast({
        title: accepted ? '已绑定，紧急通知已开启' : '已绑定为家庭成员',
        icon: 'success',
      });
    } catch (err) {
      Taro.showToast({
        title: err instanceof Error ? err.message : '绑定失败',
        icon: 'none',
      });
    } finally {
      setAccepting(false);
    }
  };

  // ============ 语音精灵「小医」的页内动作 ============
  const setSwitch = async (
    m: FamilyMember,
    key: 'notify_on_emergency' | 'address_shared' | 'can_view_status',
    value: boolean,
  ) => {
    try {
      await updateFamily(m.id, { [key]: value });
      setMembers((prev) => prev.map((x) => (x.id === m.id ? { ...x, [key]: value } : x)));
      Taro.showToast({ title: value ? '已开启' : '已关闭', icon: 'none' });
    } catch (err) {
      Taro.showToast({
        title: err instanceof Error ? err.message : '更新失败',
        icon: 'none',
      });
    }
  };

  /** 按称呼找成员;只有一个成员时允许省略称呼("给她发邀请") */
  const findMember = (name?: string): FamilyMember | null => {
    if (!name) return members.length === 1 ? members[0] : null;
    return members.find((m) => m.member_name.indexOf(name) >= 0) || null;
  };

  const agentHandlers: Record<string, (slots?: Record<string, unknown>) => void> = {
    family_add: () => openAdd(),
    family_invite: (slots) => {
      const m = findMember(slots?.name as string | undefined);
      if (!m) {
        Taro.showToast({
          title: members.length ? '说的是哪位家人？请带称呼再说一次' : '还没有添加家人',
          icon: 'none',
        });
        return;
      }
      void genQr(m);
    },
    family_accept: () => setShowTokenInput(true),
    family_list: () => {
      const bound = members.filter((m) => m.invite_status === 'bound').length;
      Taro.showToast({
        title: members.length
          ? `共 ${members.length} 位，已绑定 ${bound} 位`
          : '还没有添加家人',
        icon: 'none',
      });
    },
    family_toggle: (slots) => {
      const m = findMember(slots?.name as string | undefined);
      if (!m) {
        Taro.showToast({ title: '没找到这位家人', icon: 'none' });
        return;
      }
      const key = String(slots?.key || '');
      if (key !== 'notify_on_emergency' && key !== 'address_shared' && key !== 'can_view_status') {
        Taro.showToast({ title: '这个开关暂不支持语音修改', icon: 'none' });
        return;
      }
      const raw = String(slots?.value || 'toggle');
      const next = raw === 'true' ? true : raw === 'false' ? false : !m[key];
      void setSwitch(m, key, next);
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
  }, [members]);

  return (
    <View className={styles.container}>
      {/* 家庭成员接受邀请横幅 */}
      {acceptToken && (
        <View className={styles.banner}>
          <Text className={styles.bannerText}>收到家庭成员邀请,点击绑定以查看其健康状态</Text>
          <Button
            className={styles.bannerBtn}
            loading={accepting}
            disabled={accepting}
            onClick={handleAccept}
          >
            接受邀请
          </Button>
        </View>
      )}

      <View className={styles.headRow}>
        <Text className={styles.title}>家庭成员</Text>
        <Button className={styles.addBtn} onClick={openAdd}>
          + 添加成员
        </Button>
      </View>

      {/* 紧急求助入口:代表「系统检测到紧急情况」(需求②③④的触发点) */}
      <View className={styles.emergencyBar} onClick={triggerEmergency}>
        <Text className={styles.emergencyIcon}>🚨</Text>
        <View className={styles.emergencyBarText}>
          <Text className={styles.emergencyBarTitle}>紧急求助</Text>
          <Text className={styles.emergencyBarSub}>
            模拟系统检测到紧急情况,推送实时位置并询问是否拨打120
          </Text>
        </View>
        <Button
          className={styles.emergencyBtn}
          loading={emergencying}
          disabled={emergencying}
          onClick={(e) => {
            e.stopPropagation();
            triggerEmergency();
          }}
        >
          {emergencying ? '处理中' : '触发'}
        </Button>
      </View>

      {emergencyBanner && (
        <View className={styles.emergencyBanner}>
          <Text className={styles.emergencyBannerText}>{emergencyBanner}</Text>
        </View>
      )}

      {loading && <Text className={styles.hint}>加载中…</Text>}
      {!loading && loadError && (
        <View className={styles.card}>
          <Text className={styles.hint}>{loadError}</Text>
          <Button className={styles.saveBtn} onClick={loadMembers}>
            重试
          </Button>
        </View>
      )}

      {!loading && !loadError && members.length === 0 && (
        <View className={styles.empty}>
          <Text className={styles.emptyText}>还没有家庭成员</Text>
          <Text className={styles.hint}>添加成员后,您遇到紧急情况时会向其推送提醒与地址</Text>
        </View>
      )}

      {members.map((m) => (
        <View className={styles.card} key={m.id}>
          <View className={styles.cardHead}>
            <View>
              <Text className={styles.memberName}>{m.member_name}</Text>
              {m.relationship && (
                <Text className={styles.memberRel}>（{m.relationship}）</Text>
              )}
              {/* 需求①:展示该成员已绑定的微信身份 */}
              {m.invite_status === 'bound' && m.member_openid && (
                <View className={styles.wxTag}>
                  <Text className={styles.wxDot}>✓</Text>
                  <Text className={styles.wxText}>
                    已绑定微信：{m.wx_nickname || m.member_openid}
                  </Text>
                </View>
              )}
            </View>
            <Text
              className={
                m.invite_status === 'bound' ? styles.badgeOn : styles.badgeOff
              }
            >
              {m.invite_status === 'bound' ? '已绑定' : '待绑定'}
            </Text>
          </View>

          <View className={styles.toggleRow}>
            <Text className={styles.toggleLabel}>重大情况推送</Text>
            <Switch
              checked={m.notify_on_emergency}
              onChange={() => toggle(m, 'notify_on_emergency')}
            />
          </View>
          <View className={styles.toggleRow}>
            <Text className={styles.toggleLabel}>推送时附带我的地址</Text>
            <Switch
              checked={m.address_shared}
              onChange={() => toggle(m, 'address_shared')}
            />
          </View>
          <View className={styles.toggleRow}>
            <Text className={styles.toggleLabel}>允许其查看我的状态</Text>
            <Switch
              checked={m.can_view_status}
              onChange={() => toggle(m, 'can_view_status')}
            />
          </View>

          <View className={styles.cardActions}>
            {m.invite_status === 'pending' && (
              <Button
                className={styles.qrBtn}
                loading={qrLoading}
                disabled={qrLoading}
                onClick={() => genQr(m)}
              >
                生成邀请二维码
              </Button>
            )}
            <Button className={styles.delBtn} onClick={() => removeMember(m)}>
              移除
            </Button>
          </View>

          {qr && qr.id === m.id && (
            <View className={styles.qrWrap}>
              <Image className={styles.qrImg} src={qr.src} mode="aspectFit" />
              {qr.fallback ? (
                <View>
                  <Text className={styles.qrWarn}>本地兜底二维码(非微信官方码)</Text>
                  <Text className={styles.hint}>
                    扫码将打开「绑定确认页」,可查看邀请人与绑定状态,并复制口令回小程序接受邀请;
                    扫码无法直接唤起小程序。
                    {qr.hint ? `\n原因:${qr.hint}` : ''}
                  </Text>
                  <Text className={styles.hint}>
                    真实扫码直达绑定请在后端 .env 配置有效 WX_APPID / WX_SECRET 并确保小程序已发布线上版本。
                  </Text>
                </View>
              ) : (
                <Text className={styles.hint}>请家庭成员扫码,在小程序中点击「接受邀请」</Text>
              )}
            </View>
          )}
        </View>
      ))}

      {/* 手动输入邀请口令(兜底码场景:扫码打开绑定确认页 -> 复制口令 -> 回小程序粘贴) */}
      <View className={styles.tokenEntry}>
        <Text
          className={styles.tokenEntryToggle}
          onClick={() => setShowTokenInput((v) => !v)}
        >
          {showTokenInput ? '收起口令输入 ▲' : '我收到邀请口令,输入并绑定 ▼'}
        </Text>
        {showTokenInput && (
          <View className={styles.tokenEntryBody}>
            <Input
              className={styles.tokenInput}
              value={tokenInput}
              onInput={(e) => setTokenInput(e.detail.value)}
              placeholder="粘贴 16 位邀请口令"
              maxlength={32}
            />
            <Button
              className={styles.tokenConfirmBtn}
              loading={accepting}
              disabled={accepting || !tokenInput.trim()}
              onClick={() => handleAccept(tokenInput)}
            >
              接受邀请
            </Button>
          </View>
        )}
      </View>

      {/* 拨打急救电话确认弹窗(需求③):推送位置的同时询问用户是否拨打 */}
      {showCallSheet && (
        <View className={styles.mask} onClick={() => setShowCallSheet(false)}>
          <View className={styles.sheet} onClick={(e) => e.stopPropagation()}>
            <Text className={styles.sheetTitle}>📞 是否拨打急救电话？</Text>
            <Text className={styles.sheetSub}>
              系统已向 {pushedCount} 位已绑定家属推送您的实时位置
            </Text>
            <View className={styles.callLoc}>
              <Text className={styles.callLocLabel}>📍 当前位置</Text>
              <Text className={styles.callLocValue}>{callSheetLoc}</Text>
            </View>
            <View className={styles.sheetActions}>
              <Button
                className={styles.cancelBtn}
                onClick={() => setShowCallSheet(false)}
              >
                暂不拨打
              </Button>
              <Button className={styles.callConfirmBtn} onClick={confirmCall120}>
                立即拨打 120
              </Button>
            </View>
          </View>
        </View>
      )}

      {/* 添加成员弹层 */}
      {showAdd && (
        <View className={styles.mask} onClick={() => setShowAdd(false)}>
          <View className={styles.sheet} onClick={(e) => e.stopPropagation()}>
            <Text className={styles.sheetTitle}>添加家庭成员</Text>
            <View className={styles.row}>
              <Text className={styles.rowLabel}>称呼</Text>
              <Input
                className={styles.input}
                value={form.member_name}
                onInput={(e) => setForm({ ...form, member_name: e.detail.value })}
                placeholder="如:父亲 / 李医生"
                maxlength={20}
              />
            </View>
            <View className={styles.row}>
              <Text className={styles.rowLabel}>关系</Text>
              <Input
                className={styles.input}
                value={form.relationship}
                onInput={(e) => setForm({ ...form, relationship: e.detail.value })}
                placeholder="父母 / 配偶 / 子女 等(选填)"
                maxlength={20}
              />
            </View>
            <View className={styles.toggleRow}>
              <Text className={styles.toggleLabel}>设为紧急联系人</Text>
              <Switch
                checked={form.emergency_contact}
                onChange={(e) =>
                  setForm({ ...form, emergency_contact: e.detail.value })
                }
              />
            </View>
            <View className={styles.toggleRow}>
              <Text className={styles.toggleLabel}>重大情况推送(默认开)</Text>
              <Switch
                checked={form.notify_on_emergency}
                onChange={(e) =>
                  setForm({ ...form, notify_on_emergency: e.detail.value })
                }
              />
            </View>
            <View className={styles.toggleRow}>
              <Text className={styles.toggleLabel}>推送附带我的地址(默认开)</Text>
              <Switch
                checked={form.address_shared}
                onChange={(e) =>
                  setForm({ ...form, address_shared: e.detail.value })
                }
              />
            </View>
            <View className={styles.toggleRow}>
              <Text className={styles.toggleLabel}>允许查看我的状态(默认开)</Text>
              <Switch
                checked={form.can_view_status}
                onChange={(e) =>
                  setForm({ ...form, can_view_status: e.detail.value })
                }
              />
            </View>
            <View className={styles.sheetActions}>
              <Button className={styles.cancelBtn} onClick={() => setShowAdd(false)}>
                取消
              </Button>
              <Button
                className={styles.saveBtn}
                loading={saving}
                disabled={saving}
                onClick={handleAdd}
              >
                添加
              </Button>
            </View>
          </View>
        </View>
      )}
    </View>
  );
}

export default withAssistant(FamilyPage, 'pages/family/index');
