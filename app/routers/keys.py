from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.deps import get_current_user
from app.models import ApiKey, User
from app.schemas import KeyCreateRequest, KeyCreateResponse, KeyOut
from app.security import generate_api_key, hash_api_key

router = APIRouter(prefix="/api/keys", tags=["keys"])


@router.post("", response_model=KeyCreateResponse, status_code=201)
async def create_key(
    body: KeyCreateRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    plain = generate_api_key()
    key = ApiKey(
        user_id=user.id,
        name=body.name,
        key_prefix=plain[:10],
        key_hash=hash_api_key(plain),
    )
    session.add(key)
    await session.commit()
    await session.refresh(key)
    return KeyCreateResponse(
        id=key.id,
        name=key.name,
        key_prefix=key.key_prefix,
        quota_total=key.quota_total,
        quota_used=key.quota_used,
        is_active=key.is_active,
        api_key=plain,
    )


@router.get("", response_model=list[KeyOut])
async def list_keys(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    result = await session.execute(
        select(ApiKey).where(ApiKey.user_id == user.id).order_by(ApiKey.id.desc())
    )
    return result.scalars().all()


@router.delete("/{key_id}", response_model=KeyOut)
async def disable_key(
    key_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    key = await session.get(ApiKey, key_id)
    # 不属于自己的 Key 也返回 404，避免探测他人 Key 是否存在
    if key is None or key.user_id != user.id:
        raise HTTPException(status_code=404, detail="key not found")
    key.is_active = False
    await session.commit()
    await session.refresh(key)
    return key
