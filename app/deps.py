from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWTError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import ApiKey, User
from app.security import decode_access_token, hash_api_key

# auto_error=False：统一自己抛 401 并带 WWW-Authenticate，方便区分未登录与无权限
bearer_scheme = HTTPBearer(auto_error=False)

_UNAUTHORIZED = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="invalid or missing credentials",
    headers={"WWW-Authenticate": "Bearer"},
)


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    session: AsyncSession = Depends(get_session),
) -> User:
    """管理面接口依赖：校验 JWT，返回当前用户。"""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _UNAUTHORIZED
    try:
        payload = decode_access_token(credentials.credentials)
        user_id = int(payload["sub"])
    except (PyJWTError, KeyError, ValueError):
        raise _UNAUTHORIZED from None

    user = await session.get(User, user_id)
    if user is None:
        raise _UNAUTHORIZED from None
    return user


async def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="admin role required"
        )
    return user


async def get_caller_api_key(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    session: AsyncSession = Depends(get_session),
) -> ApiKey:
    """推理入口依赖：校验网关 API Key（不用 JWT），停用或不存在均返回 401。"""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _UNAUTHORIZED
    result = await session.execute(
        select(ApiKey).where(ApiKey.key_hash == hash_api_key(credentials.credentials))
    )
    api_key = result.scalar_one_or_none()
    if api_key is None or not api_key.is_active:
        raise _UNAUTHORIZED
    return api_key
