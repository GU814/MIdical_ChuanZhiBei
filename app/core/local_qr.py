"""
本地二维码生成 - 微信接口不可用时的兜底渲染

背景:
  /wxa/getwxacodeunlimit 在以下情况拿不到图:
    - 未配置 WX_APPID/WX_SECRET(dev 模式,wx_api 直接进入 mock 分支,根本不触网)
    - 小程序未发布过线上版本 / page 不存在(errcode 41030 invalid page)
    - 服务器出口 IP 未加入微信 IP 白名单(get access_token 报 40164)
    - appid/secret 填错或已重置(errcode 40001 / 40125)
  这些场景下前端原本只能拿到一串 token 字符串(降级成「复制邀请口令」),
  PC/开发者工具里永远看不到二维码,渲染链路也就无法自测。

作用:
  用纯 Python 的 segno 在本地直接画一张二维码 PNG 返回,让「生成 + 展示」这条链路
  在任何环境下都能跑通。兜底码不是微信官方小程序码,扫码无法直接唤起小程序,
  仅用于开发自测与展示验证;真实绑定仍需配置有效凭证后生成官方码。

依赖:
  segno —— 纯 Python、零第三方依赖、自带 PNG 输出(pip install segno)。
  未安装时本模块所有函数返回 None,由调用方继续降级,绝不抛异常中断请求。
"""

import io
import logging

logger = logging.getLogger(__name__)

try:
    import segno  # type: ignore
except ImportError:  # 未安装则整体不可用
    segno = None
    logger.info("[local_qr] 未安装 segno,本地二维码兜底不可用(可 pip install segno 开启)")


def is_available() -> bool:
    """本地二维码能力是否可用。"""
    return segno is not None


def render_png(text: str, scale: int = 12, border: int = 4) -> bytes | None:
    """
    把文本渲染成二维码 PNG 字节。

    :param text: 编码内容(scene token 或落地页 URL)
    :param scale: 每个模块的像素数,越大图越清晰(12 -> 约 350px)
    :param border: 静默区宽度(单位:模块数),建议 >= 4 以保证扫码识别率
    :return: PNG 字节;不可用或失败返回 None
    """
    if segno is None or not text:
        return None
    try:
        # error='m' 在容量与容错间取平衡;兜底码内容很短,足够用
        qr = segno.make(text, error="m")
        buf = io.BytesIO()
        qr.save(buf, kind="png", scale=scale, border=border)
        data = buf.getvalue()
        # PNG 魔数校验,避免把异常内容当图片返回给前端
        if data[:4] != b"\x89PNG":
            logger.warning("[local_qr] 生成的字节不是合法 PNG,丢弃")
            return None
        return data
    except Exception as e:
        logger.warning(f"[local_qr] 生成二维码失败: {e}")
        return None
