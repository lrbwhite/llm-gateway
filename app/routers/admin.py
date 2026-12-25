from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.deps import require_admin
from app.models import ApiKey, Provider, RequestRecord, User
from app.schemas import (
    ProviderCreateRequest,
    ProviderOut,
    ProviderUpdateRequest,
    QuotaUpdateRequest,
    RequestOut,
)

router = APIRouter(
    prefix="/api/admin", tags=["admin"], dependencies=[Depends(require_admin)]
)


@router.post("/providers", response_model=ProviderOut, status_code=201)
async def create_provider(
    body: ProviderCreateRequest, session: AsyncSession = Depends(get_session)
):
    existing = await session.execute(
        select(Provider).where(Provider.name == body.name)
    )
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="provider name already exists")
    provider = Provider(**body.model_dump())
    session.add(provider)
    await session.commit()
    await session.refresh(provider)
    return provider


@router.get("/providers", response_model=list[ProviderOut])
async def list_providers(session: AsyncSession = Depends(get_session)):
    result = await session.execute(select(Provider).order_by(Provider.id))
    return result.scalars().all()


@router.put("/providers/{provider_id}", response_model=ProviderOut)
async def update_provider(
    provider_id: int,
    body: ProviderUpdateRequest,
    session: AsyncSession = Depends(get_session),
):
    provider = await session.get(Provider, provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="provider not found")
    # exclude_unset=True：只更新调用方显式传了字段，区分「没传」与「传了空值」
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(provider, field, value)
    await session.commit()
    await session.refresh(provider)
    return provider


@router.put("/keys/{key_id}/quota")
async def set_key_quota(
    key_id: int,
    body: QuotaUpdateRequest,
    session: AsyncSession = Depends(get_session),
):
    key = await session.get(ApiKey, key_id)
    if key is None:
        raise HTTPException(status_code=404, detail="key not found")
    key.quota_total = body.quota_total
    await session.commit()
    return {"id": key.id, "quota_total": key.quota_total, "quota_used": key.quota_used}


@router.get("/usage", response_model=list[RequestOut])
async def admin_usage(
    limit: int = 100, session: AsyncSession = Depends(get_session)
):
    result = await session.execute(
        select(RequestRecord).order_by(RequestRecord.created_at.desc()).limit(limit)
    )
    return result.scalars().all()
