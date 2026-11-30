"""
多模态输入路由 - 语音识别 / 图片识别

- POST /api/asr          : 上传音频文件 -> 转写为文本 {text}
- POST /api/asr/chunk    : 上传**裸 PCM**片段 -> 转写为文本 {text}(准实时增量识别用)
- POST /api/vision       : 上传图片文件 -> 识别为文本 {text}(可选 ?prompt=)
- GET  /api/multimodal/health : 多模态能力自检(模型是否就绪/该拉什么)

语音与图片两条链路最终都接入现有问诊流程:前端拿到 text 后,把 text 作为用户输入复用
/api/chat 的 SSE 问诊。
鉴权:与 /api/chat 一致,需 Authorization: Bearer <token>(AuthMiddleware 已放行白名单之外的路径)。

错误处理与边界:
- 401 未登录(AuthMiddleware / get_current_user)
- 400 文件为空 / 格式不支持
- 413 超过大小上限
- 422 识别结果为空(听不清/看不清)
- 501 功能未启用(ASR_ENABLED / VISION_ENABLED=false)
- 502 底层识别服务失败(网络异常、显存不足等)
- 503 模型缺失(已把「该拉什么、怎么拉」写进 detail,避免用户只看到一句 502)
"""

import asyncio
import logging
import os

from fastapi import APIRouter, Depends, File, HTTPException, Query, status, UploadFile

import config
from app.core.deps import get_current_user
from app.services import asr_service, vision_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["多模态输入"])


def _audio_limit_bytes() -> int:
    """音频大小上限(字节),随配置动态读取"""
    return config.ASR_MAX_SIZE_MB * 1024 * 1024


def _image_limit_bytes() -> int:
    """图片大小上限(字节),随配置动态读取"""
    return config.VISION_MAX_SIZE_MB * 1024 * 1024


def _check_size(upload: UploadFile, limit_bytes: int, kind: str):
    """优先用 UploadFile.size(来自 Content-Length),缺失则读完后再校验"""
    declared = getattr(upload, "size", None)
    if isinstance(declared, int) and declared > limit_bytes:
        mb = limit_bytes // (1024 * 1024)
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"{kind}过大,请控制在 {mb}MB 以内",
        )


def _check_format(upload: UploadFile, supported, kind: str):
    ext = (upload.filename or "").rsplit(".", 1)[-1].lower() if upload.filename else ""
    if ext and ext not in supported:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"不支持的{kind}格式:.{ext};支持 {', '.join(supported)}",
        )


@router.post("/asr")
async def asr(
    audio: UploadFile = File(..., description="音频文件(支持 mp3/wav/m4a/amr/pcm)"),
    user_id: int = Depends(get_current_user),
):
    """语音识别:音频 -> 文本"""
    limit = _audio_limit_bytes()
    _check_size(audio, limit, "音频")
    _check_format(audio, config.ASR_SUPPORTED_FORMATS, "音频")

    data = await audio.read()
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="音频文件为空")
    if len(data) > limit:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"音频过大,请控制在 {config.ASR_MAX_SIZE_MB}MB 以内",
        )

    # 打点:服务端收到了定稿音频 —— 关键判据(对照前端 upload:done)
    logger.info(
        "POST /api/asr 收到 filename=%s content_type=%s bytes=%d approx_seconds=%.2f",
        audio.filename,
        audio.content_type,
        len(data),
        len(data) / (config.ASR_PCM_SAMPLE_RATE * 2),
    )

    try:
        text = await asyncio.to_thread(asr_service.transcribe, data, audio.filename)
    except NotImplementedError as e:
        raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=str(e))
    except ValueError as e:
        # 业务逻辑层已明确判定的非法输入
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"语音识别失败 user={user_id}: {e}")
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"语音识别失败:{e}")

    if not text:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="未能识别出文字,请重试或改用文字输入",
        )
    return {"text": text}


@router.post("/asr/chunk")
async def asr_chunk(
    audio: UploadFile = File(..., description="裸 PCM 片段(16bit 小端/单声道/16kHz,无文件头)"),
    sample_rate: int | None = Query(None, description="采样率,默认取 ASR_PCM_SAMPLE_RATE"),
    user_id: int = Depends(get_current_user),
):
    """
    准实时语音识别的增量解码端点。

    小程序端在录音过程中用 RecorderManager.onFrameRecorded 采集 PCM 帧,
    按 ~1.5s 的滚动窗口把这批音频 POST 到这里,前端用返回的 text 覆盖"输入中"的临时文本,
    用户松开/停止录音时再调 /api/asr 做一次全量定稿(含方言纠错)。

    与 /api/asr 的差异:
    - 入参是**裸 PCM**,没有文件名可推断格式,因此这里不做格式白名单校验;
    - 明确跳过后处理(纠错),把延迟压到最低;
    - 单次大小上限沿用 ASR_MAX_SIZE_MB。
    """
    data = await audio.read()
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="音频片段为空")

    limit = _audio_limit_bytes()
    if len(data) > limit:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"音频片段过大,请控制在 {config.ASR_MAX_SIZE_MB}MB 以内",
        )

    # 打点:增量片段到达 —— 与 /api/asr 的日志对照即可判断"有没有真的发过来"
    logger.info(
        "POST /api/asr/chunk 收到 bytes=%d sample_rate=%s approx_seconds=%.2f",
        len(data),
        sample_rate,
        len(data) / ((sample_rate or config.ASR_PCM_SAMPLE_RATE) * 2),
    )

    try:
        text = await asyncio.to_thread(asr_service.transcribe_chunk, data, sample_rate)
    except NotImplementedError as e:
        raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"增量语音识别失败 user={user_id}: {e}")
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"语音识别失败:{e}")

    # 增量结果为空是正常的(用户还没开口/静音),返回空串而不是 422
    return {"text": text or ""}


@router.post("/vision")
async def vision(
    image: UploadFile = File(..., description="图片文件(支持 jpg/png/webp/bmp/gif)"),
    prompt: str | None = None,
    scene: str | None = Query(
        None,
        description="识别场景:auto(自动判断类型) / drug(药品,三段式结构) / report(报告化验单)",
    ),
    user_id: int = Depends(get_current_user),
):
    """图片识别:图片 -> 文本(可选识别指令 / 识别场景)"""
    limit = _image_limit_bytes()
    _check_size(image, limit, "图片")
    _check_format(image, config.VISION_SUPPORTED_FORMATS, "图片")

    # 未知场景静默退化会让前端以为"传了但不生效",这里直接 400 指出来
    if scene and scene.strip().lower() not in vision_service.VISION_SCENES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"不支持的识别场景:{scene};支持 {', '.join(vision_service.VISION_SCENES)}",
        )

    data = await image.read()
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="图片文件为空")
    if len(data) > limit:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"图片过大,请控制在 {config.VISION_MAX_SIZE_MB}MB 以内",
        )

    try:
        text = await asyncio.to_thread(
            vision_service.recognize, data, image.filename, prompt, scene
        )
    except NotImplementedError as e:
        raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=str(e))
    except vision_service.VisionModelUnavailable as e:
        # 模型缺失属于"环境没配好",不是"识别失败":503 + 可直接照做的修复指引
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"图片识别失败 user={user_id}: {e}")
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"图片识别失败:{e}")

    if not text:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="未能从图片中识别出信息,请重试或更换图片",
        )
    return {"text": text}


@router.get("/multimodal/health")
async def multimodal_health(user_id: int = Depends(get_current_user)):
    """
    多模态能力自检:一次性看清"语音/图片输入现在到底能不能用、缺什么"。

    排查现场问题时不必再翻日志或手工调 ollama,直接看这个接口的返回即可。
    """
    status = vision_service.probe_vision_backend()
    installed = status["models"]

    # 语音
    asr = {
        "enabled": bool(config.ASR_ENABLED),
        "backend": getattr(config, "ASR_BACKEND", "ollama"),
        "model": getattr(config, "ASR_MODEL", ""),
        "model_size": getattr(config, "ASR_MODEL_SIZE", ""),
        "language": getattr(config, "ASR_LANGUAGE", ""),
        "dialect_mode": getattr(config, "ASR_DIALECT_MODE", "off"),
        "hotwords_count": len([w for w in (getattr(config, "ASR_HOTWORDS", "") or "").replace("，", ",").split(",") if w.strip()]),
        "correction_enabled": bool(getattr(config, "ASR_CORRECTION_ENABLED", False)),
        "llm_correction_model": getattr(config, "ASR_CORRECT_MODEL", "") or None,
        "local_model_dir_exists": bool(
            getattr(config, "ASR_LOCAL_MODEL_DIR", "")
            and os.path.isdir(config.ASR_LOCAL_MODEL_DIR)
        ),
    }
    if asr["enabled"]:
        asr["ok"] = True if asr["backend"] != "local" else asr["local_model_dir_exists"]
    else:
        asr["ok"] = False

    # 图片。ok 必须反映「服务是否真的可达」:
    # 旧版在 Ollama 没启动时把 /api/tags 失败折叠成空列表,resolve_model() 又信任配置,
    # 于是自检接口报 ok=true,而用户上传图片才 502 —— 现场排查全靠猜。
    vision = {
        "enabled": bool(config.VISION_ENABLED),
        "backend": "ollama" if status["local"] else "openai-compatible",
        "base_url": config.VISION_API_BASE_URL,
        "service_reachable": status["ok"],
        "configured_model": config.VISION_MODEL,
        "auto_fallback": bool(getattr(config, "VISION_MODEL_AUTO_FALLBACK", True)),
        "ollama_installed_models": installed,
        "ollama_vision_models": [m for m in installed if vision_service.is_vision_model(m)],
    }
    if not vision["enabled"]:
        vision["ok"] = False
        vision["error"] = "VISION_ENABLED=false,图片识别未启用"
    elif status["local"] and not status["ok"]:
        vision["ok"] = False
        vision["error"] = vision_service.service_unavailable_message(status)
        vision["hint"] = "启动 Ollama:双击桌面应用 / ollama serve / start-all.bat"
    else:
        try:
            # 自检要反映当下状态,强制重新解析而不是吃缓存
            vision["resolved_model"] = vision_service.resolve_model(force=True)
            vision["ok"] = True
        except vision_service.VisionServiceUnavailable as e:
            vision["ok"] = False
            vision["error"] = str(e)
            vision["hint"] = "启动 Ollama:双击桌面应用 / ollama serve / start-all.bat"
        except vision_service.VisionModelUnavailable as e:
            vision["ok"] = False
            vision["error"] = str(e)
            vision["hint"] = f"ollama pull {config.VISION_MODEL}"

    return {"asr": asr, "vision": vision}
