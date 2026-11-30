import { ASSISTANT } from '@/config';
import AssistantOrb from './index';
import type { PageKey } from '@/services/assistant/types';

/**
 * 给页面挂上语音精灵。
 *
 * 为什么用 HOC 而不是在 app.tsx 里挂一次:
 * 微信端每个页面的 WXML 只序列化**页面自己的 root**(dist/pages/xxx/index.wxml
 * 就是 `<template is="taro_tmpl" data="{{root}}" />`)。app.tsx 里 `props.children`
 * 之外的兄弟节点不进入任何页面模板树 —— 现有 `<PrivacyConsent />` 就是这个形态,
 * 它的可见性一直是存疑的。HOC 产出的浮球是**页面根内的兄弟节点**,才一定渲染。
 *
 * 为什么不是 <PageShell> 包一层:多一层 View 会改变 flex 高度参照,
 * 问诊页是 `height:100vh; overflow:hidden` 的固定布局,很容易被它撑破。
 *
 * 不挂的 3 个页面(见各页面注释):
 *   login          未登录时任何接口都 401,request() 会 reLaunch 回登录页 → 死循环
 *   share          面向外部访客的公开落地页,会读写非本人数据
 *   familyEmergency 家属端身份不同,浮球发求助会以"家属"名义发出
 */
export function withAssistant<P extends object>(
  Page: React.ComponentType<P>,
  page: PageKey,
) {
  function AssistantPage(props: P) {
    if (!ASSISTANT.ENABLED) {
      return <Page {...props} />;
    }
    return (
      <>
        <Page {...props} />
        <AssistantOrb page={page} />
      </>
    );
  }

  AssistantPage.displayName = `withAssistant(${Page.displayName || Page.name || 'Page'})`;
  return AssistantPage;
}
