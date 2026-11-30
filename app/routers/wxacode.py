"""小程序码路由 - 生成带 scene 的无限小程序码(复用 wx_api token 底座)

降级策略(保证任何环境下都能「出图」):
  1) 优先调微信 /wxa/getwxacodeunlimit 拿官方小程序码;
  2) 拿不到(dev 无凭证 / 页面未发布 41030 / IP 未白名单 / 凭证无效)时,
     若开启 WXACODE_LOCAL_FALLBACK,则用 segno 在本地生成一张二维码兜底,
     并标记 source=local + hint 说明原因,前端照常渲染并提示「非官方码」;
  3) 兜底也不可用(未装 segno)才返回 source=none,前端退回复制口令。

注意:官方码与兜底码的语义不同 —— 只有官方小程序码被微信扫描后才能直接唤起
小程序并把 scene 传给落地页完成绑定;兜底码仅供开发自测与展示验证。
"""

import base64
import logging

from fastapi import APIRouter, Depends

from app.core import wx_api, local_qr
from app.core.deps import get_current_user
from app.models.schemas import WxacodeRequest, WxacodeResponse
import config

router = APIRouter(prefix="/api/wxacode", tags=["小程序码"])
logger = logging.getLogger(__name__)


def _fallback_text(scene: str) -> str:
    """兜底二维码编码的内容:配了 PUBLIC_BASE_URL 就编码落地页 URL,否则编码 token 原文。"""
    base = getattr(config, "PUBLIC_BASE_URL", "") or ""
    base = base.rstrip("/")
    if base:
        return f"{base}/invite?token={scene}"
    return scene


@router.post("", response_model=WxacodeResponse)
async def generate(req: WxacodeRequest, user_id: int = Depends(get_current_user)):
    page = req.page or config.WXACODE_DEFAULT_PAGE
    payload = {"scene": req.scene, "page": page, "width": req.width}
    reason = ""

    if wx_api.is_dev():
        reason = "未配置 WX_APPID/WX_SECRET,处于 dev 模式,未调用微信接口"
        logger.info(f"[wxacode] {reason}")
    else:
        content, ctype = await wx_api.wx_get_bytes("POST", "/wxa/getwxacodeunlimit", json=payload)
        if content is not None:
            return WxacodeResponse(
                image_base64=base64.b64encode(content).decode("ascii"),
                content_type=ctype or "image/png",
                mock=False,
                source="wxacode",
            )
        reason = (
            "微信 getwxacodeunlimit 未返回图片(详见后端日志:"
            "常见原因为 page 未发布/不存在 41030、IP 未加白名单 40164、appid/secret 无效)"
        )
        logger.info(f"[wxacode] {reason},尝试本地兜底")

    # ---------- 本地兜底:无凭证/失败也要能出图 ----------
    if getattr(config, "WXACODE_LOCAL_FALLBACK", True):
        png = local_qr.render_png(_fallback_text(req.scene))
        if png:
            return WxacodeResponse(
                image_base64=base64.b64encode(png).decode("ascii"),
                content_type="image/png",
                mock=True,
                source="local",
                hint=f"{reason};已生成本地兜底二维码(非微信官方码)",
            )
        reason = f"{reason};且本地兜底不可用(未安装 segno)"

    logger.warning(f"[wxacode] 无可用图片返回: {reason}")
    return WxacodeResponse(mock=True, source="none", hint=reason)
