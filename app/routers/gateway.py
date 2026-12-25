from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.deps import get_current_user, get_caller_api_key
from app.models import ApiKey, RequestRecord, User
from app.schemas import RequestOut, UsageSummary
from app.services.gateway import handle_chat_completions

router = APIRouter(tags=["gateway"])


@router.post("/v1/chat/completions")
async def chat_completions(
    body: dict,
    request: Request,
    api_key: ApiKey = Depends(get_caller_api_key),
    session: AsyncSession = Depends(get_session),
):
    return await handle_chat_completions(body, api_key, request, session)


@router.get("/api/requests/{request_id}", response_model=RequestOut)
async def get_request_detail(
    request_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    record = await session.get(RequestRecord, request_id)
    # 他人的请求同样返回 404，不泄露请求是否存在
    if record is None or (record.user_id != user.id and user.role != "admin"):
        raise HTTPException(status_code=404, detail="request not found")
    return record


@router.get("/api/usage", response_model=UsageSummary)
async def my_usage(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    result = await session.execute(
        select(
            func.count(RequestRecord.id),
            func.coalesce(
                func.sum(
                    case((RequestRecord.state == "completed", 1), else_=0)
                ),
                0,
            ),
            func.coalesce(func.sum(RequestRecord.prompt_tokens), 0),
            func.coalesce(func.sum(RequestRecord.completion_tokens), 0),
            func.coalesce(func.sum(RequestRecord.total_tokens), 0),
        ).where(RequestRecord.user_id == user.id)
    )
    total, completed, pt, ct, tt = result.one()
    return UsageSummary(
        total_requests=int(total),
        completed_requests=int(completed),
        prompt_tokens=int(pt),
        completion_tokens=int(ct),
        total_tokens=int(tt),
    )
