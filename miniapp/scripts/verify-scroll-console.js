/**
 * consult 页滚动自检片段（不是 node 脚本，是给微信开发者工具 Console 用的）
 *
 * 用法：
 *   1. 开发者工具打开「在线问诊」页（pages/consult/index），等对话加载出来
 *   2. 打开 Console，把本文件从 `(function` 开始到结尾整段粘贴进去，回车
 *   3. 按输出判读；滚动一下消息列表后再跑一次，对比「输入框 top」是否变化
 *
 * 判据：
 *   - 可滚动距离 > 1        → 高度链已闭合，能滚动
 *   - 可滚动距离 <= 0       → scroll-view 仍被内容撑满，检查 .scrollArea 的 height:0/min-height:0 是否生效
 *   - 输入框 bottom 越过窗口 → 被挤出视口（高度链断裂的连带症状）
 *   - 两次 top 相同          → 输入框真正固定在底部，不随消息滚动
 */
(function checkConsultScroll() {
  var win = (wx.getWindowInfo ? wx.getWindowInfo() : wx.getSystemInfoSync()).windowHeight;
  var q = wx.createSelectorQuery();
  q.select('#msg-scroll').boundingClientRect();
  q.select('#msg-scroll').scrollOffset();
  q.select('#input-bar').boundingClientRect();
  q.exec(function (res) {
    var rect = res[0];
    var off = res[1];
    var bar = res[2];
    if (!rect || !off) {
      console.warn('[scroll-check] 未找到 #msg-scroll，确认当前页面是 consult 页');
      return;
    }
    var scrollable = off.scrollHeight - rect.height;
    console.log('[scroll-check] 可视高度 ' + rect.height.toFixed(1) + 'px');
    console.log('[scroll-check] 内容高度 ' + off.scrollHeight.toFixed(1) + 'px');
    console.log(
      '[scroll-check] 可滚动距离 ' + scrollable.toFixed(1) + 'px  ' +
        (scrollable > 1 ? '✅ 可滚动' : '❌ 无可滚动区间（高度链仍未闭合）')
    );
    console.log('[scroll-check] scrollTop ' + off.scrollTop.toFixed(1) + 'px');
    if (bar) {
      console.log('[scroll-check] 输入框 top ' + bar.top.toFixed(1) + 'px  （滚动消息后再跑一次，数值不变 = 真正固定）');
      console.log(
        '[scroll-check] 输入框 bottom ' + bar.bottom.toFixed(1) + 'px / 窗口 ' + win + 'px  ' +
          (bar.bottom <= win + 1 ? '✅ 在视口内' : '❌ 被挤出视口')
      );
    } else {
      console.warn('[scroll-check] 未找到 #input-bar');
    }
  });
})();
