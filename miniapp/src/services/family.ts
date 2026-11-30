import { request } from './api';
import type { FamilyMember, EmergencyNotifyRequest, EmergencyPushResult } from '@/types';

// ==================== 家庭成员 ====================

export function listFamily() {
  return request<FamilyMember[]>({ url: '/api/family' });
}

export function addFamily(data: {
  member_name: string;
  relationship?: string;
  gender?: string;
  birth_date?: string;
  phone?: string;
  emergency_contact?: boolean;
  notify_on_emergency?: boolean;
  address_shared?: boolean;
  can_view_status?: boolean;
}) {
  return request<FamilyMember>({ url: '/api/family', method: 'POST', data });
}

export function updateFamily(
  id: number,
  data: Partial<{
    member_name: string;
    relationship: string;
    gender: string;
    birth_date: string;
    phone: string;
    emergency_contact: boolean;
    notify_on_emergency: boolean;
    address_shared: boolean;
    can_view_status: boolean;
  }>,
) {
  return request<FamilyMember>({ url: `/api/family/${id}`, method: 'PUT', data });
}

export function deleteFamily(id: number) {
  return request<{ ok: boolean }>({ url: `/api/family/${id}`, method: 'DELETE' });
}

export function acceptFamily(token: string, wxNickname?: string) {
  return request<FamilyMember>({
    url: '/api/family/accept',
    method: 'POST',
    data: wxNickname ? { token, wx_nickname: wxNickname } : { token },
  });
}

/**
 * 触发紧急求助(需求②):向已开启推送的家属微信发送含实时位置的通知。
 * 调用前客户端应先 wx.getLocation 取实时坐标并填 latitude/longitude/address。
 */
export function notifyEmergency(data: EmergencyNotifyRequest) {
  return request<EmergencyPushResult>({ url: '/api/family/emergency', method: 'POST', data });
}
