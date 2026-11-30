"""语音合成路由 - 文本 -> mp3 音频流

- POST /api/tts : 传入 {text},返回 audio/mpeg 二进制(小程序端写临时文件后播放)
- GET  /api/tts/health : 合成能力自检(密钥是否配置/参数是否就绪)

鉴权与 /api/chat 一致:需 Authorization: Bearer <token>。

错误处理与边界(与 multimodal.py 风格一致):
- 400 文本为空 / 非法字符
- 401 未登录(AuthMiddleware / get_current_user)
- 413 文本超过上限
- 422 合成结果为空
- 501 未配置讯飞密钥(功能不可用,前端应降级为纯文字展示)
- 502 合成失败(网络异常、讯飞错误码等)

合规:在线语音合成不带 AIGC 元数据水印,显式标识由小程序界面常驻提示承担。
"""

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import Response

import config
from app.core.deps import get_current_user
from app.services import xfyun_tts

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["语音合成"])


@router.post("/tts")
async def tts(request: dict, user_id: int = Depends(get_current_user)):
    """把一段问诊回复文本合成 mp3,前端用 InnerAudioContext 播放"""
    text = request.get("text") if isinstance(request, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="播报内容不能为空"
        )

    if not (config.XF_APPID and config.XF_API_KEY and config.XF_API_SECRET):
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="语音播报未配置,请在服务端 .env 填写 XF_APPID/XF_API_KEY/XF_API_SECRET",
        )

    try:
        audio = await asyncio.to_thread(xfyun_tts.synthesize_sync, text)
    except xfyun_tts.XfyunTtsError as e:
        # 超长属于用户输入问题;其余合成异常统一 502,由前端降级为文字
        code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE if e.code == 10109 else status.HTTP_502_BAD_GATEWAY
        logger.warning("语音合成失败 user=%s code=%s: %s", user_id, e.code, e.message)
        raise HTTPException(status_code=code, detail=xfyun_tts.hint_for(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:  # noqa: BLE001
        logger.error("语音合成异常 user=%s: %s", user_id, e)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail=f"语音合成失败:{e}"
        )

    if not audio:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="语音合成结果为空"
        )

    logger.info("POST /api/tts 成功 user=%s text_len=%d audio_bytes=%d", user_id, len(text), len(audio))
    return Response(
        content=audio,
        media_type="audio/mpeg",
        headers={
            "Cache-Control": "no-store",
            "X-Audio-Bytes": str(len(audio)),
        },
    )


@router.get("/tts/health")
async def tts_health(user_id: int = Depends(get_current_user)):
    """合成能力自检:现场排查时先看这里,不用翻日志"""
    configured = bool(config.XF_APPID and config.XF_API_KEY and config.XF_API_SECRET)
    return {
        "enabled": configured,
        "ok": configured,
        "provider": "xfyun-online-tts",
        "vcn": getattr(config, "XF_TTS_VCN", "x4_xiaoyan"),
        "aue": getattr(config, "XF_TTS_AUE", "lame"),
        "max_text_bytes": int(getattr(config, "XF_TTS_MAX_TEXT_BYTES", 2000)),
        "hint": "" if configured else "请在 .env 配置 XF_APPID/XF_API_KEY/XF_API_SECRET",
    }
