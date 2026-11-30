"""认证路由 - 微信授权登录 + 用户资料"""

import logging
import os
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, status, File, UploadFile, Request

from app.core.deps import get_current_user
from app.models.schemas import ProfileUpdate, WxLoginRequest, WxLoginResponse
from app.services import auth_service

router = APIRouter(prefix="/auth", tags=["认证"])
logger = logging.getLogger(__name__)

# 头像保存目录(项目根 /static/avatars,由 main.py 统一挂载在 /static)
_AVATAR_DIR = Path(__file__).resolve().parents[2] / "static" / "avatars"
_AVATAR_MAX_BYTES = 2 * 1024 * 1024  # 2MB
_AVATAR_SUPPORTED = {"png", "jpg", "jpeg", "webp", "gif"}


@router.post("/wx-login", response_model=WxLoginResponse)
async def wx_login(req: WxLoginRequest):
    """微信授权登录:用 code 换 openid -> 签发 JWT"""
    try:
        result = auth_service.wx_login(req.code)
        return WxLoginResponse(**result)
    except ValueError as e:
        logger.warning(f"微信登录失败: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"微信登录异常: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="登录服务异常")


@router.get("/me")
async def me(user_id: int = Depends(get_current_user)):
    """获取当前登录用户信息(脱敏)"""
    profile = auth_service.get_profile(user_id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    return profile


@router.put("/profile")
async def update_profile(
    req: ProfileUpdate,
    user_id: int = Depends(get_current_user),
):
    """更新用户资料(phone 加密存储)"""
    auth_service.update_profile(
        user_id,
        nickname=req.nickname,
        avatar_url=req.avatar_url,
        phone=req.phone,
        age=req.age,
        gender=req.gender,
    )
    return {"ok": True}


@router.post("/avatar")
async def upload_avatar(
    file: UploadFile = File(..., description="头像图片(支持 png/jpg/webp/gif,≤2MB)"),
    user_id: int = Depends(get_current_user),
    request: Request = None,
):
    """上传用户头像:微信"头像昵称填写组件"拿到的是临时文件,必须上传到服务器保存。

    - 鉴权:需 Bearer token(小程序 chooseAvatar 后由前端 Taro.uploadFile 携带)。
    - 保存到 <项目根>/static/avatars,返回可访问的完整 URL(前端据此绑定 avatar_url)。
    - 返回结构:{ avatar_url }
    """
    ext = (file.filename or "").rsplit(".", 1)[-1].lower() if file.filename else ""
    if ext not in _AVATAR_SUPPORTED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"不支持的头像格式:.{ext or '(无后缀)'};支持 png/jpg/webp/gif",
        )

    data = await file.read()
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="头像文件为空")
    if len(data) > _AVATAR_MAX_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="头像过大,请控制在 2MB 以内",
        )

    _AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    # 用用户 id + uuid 命名,避免覆盖与冲突
    filename = f"{user_id}_{uuid.uuid4().hex}.{ext}"
    save_path = _AVATAR_DIR / filename
    try:
        with open(save_path, "wb") as f:
            f.write(data)
    except OSError as e:
        logger.error(f"头像写入失败 user={user_id}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="头像保存失败")

    # 返回完整可访问 URL(基于本次请求 base_url,开发/生产均可用)
    base = str(request.base_url).rstrip("/") if request else ""
    avatar_url = f"{base}/static/avatars/{filename}"
    return {"avatar_url": avatar_url}
