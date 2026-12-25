import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import AsyncIterator

import anyio
import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import SessionLocal
from app.models import ApiKey, Provider, RequestRecord
from app.request_state import RequestState, transition

logger = logging.getLogger(__name__)


def get_http_client(request: Request) -> httpx.AsyncClient:
    """复用应用级 httpx 连接池。

    惰性创建：pytest 用 ASGITransport 直接调用 app 时不会触发 lifespan，
    不能假设 startup 一定执行过。
    """
    client = getattr(request.app.state, "http_client", None)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=get_settings().upstream_timeout_seconds)
        request.app.state.http_client = client
    return client


def _apply_transition(record: RequestRecord, target: RequestState) -> None:
    """状态变更只走状态机模块，非法迁移在这里直接抛异常。"""
    current = RequestState(record.state)
    record.state = transition(current, target).value


def _openai_error(message: str, err_type: str) -> dict:
    return {"error": {"message": message, "type": err_type}}


def _get_circuit_breaker(app, provider_id: int):
    """按供应商获取进程内熔断器。

    延迟导入 circuit_breaker：该文件由使用者实现，模块未就绪时不影响其他接口加载。
    已知限制：熔断状态存在当前 API 进程内存中，多实例部署时各实例独立统计。
    """
    from app.circuit_breaker import CircuitBreaker

    settings = get_settings()
    registry = getattr(app.state, "circuit_breakers", None)
    if registry is None:
        registry = {}
        app.state.circuit_breakers = registry
    if provider_id not in registry:
        registry[provider_id] = CircuitBreaker(
            failure_threshold=settings.circuit_failure_threshold,
            recovery_timeout=settings.circuit_recovery_timeout_seconds,
        )
    return registry[provider_id]


async def _pick_providers(session: AsyncSession, model: str) -> list[Provider]:
    """选出支持该模型且启用的供应商，按权重从高到低返回候选列表供故障切换使用。"""
    result = await session.execute(
        select(Provider)
        .where(Provider.is_active.is_(True))
        .order_by(Provider.weight.desc(), Provider.id.asc())
    )
    return [p for p in result.scalars().all() if model in (p.models or {})]


def _upstream_headers(provider: Provider) -> dict[str, str]:
    return {"Authorization": f"Bearer {provider.api_key}"} if provider.api_key else {}


def _parse_usage(data: dict) -> tuple[int, int, int]:
    usage = data.get("usage") or {}
    prompt_tokens = int(usage.get("prompt_tokens", 0))
    completion_tokens = int(usage.get("completion_tokens", 0))
    total_tokens = int(usage.get("total_tokens", prompt_tokens + completion_tokens))
    return prompt_tokens, completion_tokens, total_tokens


async def _add_quota_used(api_key_id: int, total_tokens: int) -> None:
    """SQL 层原子加法累加已用配额，避免并发下 ORM 读改写互相覆盖。"""
    if total_tokens <= 0:
        return
    async with SessionLocal() as s:
        await s.execute(
            update(ApiKey)
            .where(ApiKey.id == api_key_id)
            .values(quota_used=ApiKey.quota_used + total_tokens)
        )
        await s.commit()


async def handle_chat_completions(
    body: dict,
    api_key: ApiKey,
    request: Request,
    session: AsyncSession,
):
    settings = get_settings()
    model = body.get("model")
    messages = body.get("messages")
    if not isinstance(model, str) or not model:
        return JSONResponse(_openai_error("model is required", "invalid_request_error"), status_code=400)
    if not isinstance(messages, list) or not messages:
        return JSONResponse(_openai_error("messages must be a non-empty list", "invalid_request_error"), status_code=400)

    is_stream = bool(body.get("stream"))
    record = RequestRecord(
        id=uuid.uuid4().hex,
        user_id=api_key.user_id,
        api_key_id=api_key.id,
        model=model,
        state=RequestState.CREATED.value,
    )
    session.add(record)
    await session.flush()

    candidates = await _pick_providers(session, model)
    if not candidates:
        _apply_transition(record, RequestState.FAILED)
        record.error_message = f"no active provider supports model {model}"
        record.finished_at = datetime.now(timezone.utc)
        await session.commit()
        return JSONResponse(_openai_error(record.error_message, "model_not_found"), status_code=503)

    if is_stream:
        return await _start_stream(record, body, api_key, request, session, candidates)

    return await _do_non_stream(record, body, api_key, request, session, candidates)


async def _do_non_stream(
    record: RequestRecord,
    body: dict,
    api_key: ApiKey,
    request: Request,
    session: AsyncSession,
    candidates: list[Provider],
) -> JSONResponse:
    """非流式转发：首字节（完整响应）前可在候选供应商间切换，耗尽后才落终态。

    注意：切换过程中状态一直保持 upstream_calling，不能先落 failed 再切——
    failed 是终态无出边，落了就没法回到 upstream_calling。
    """
    settings = get_settings()
    client = get_http_client(request)
    timeout_s = settings.upstream_timeout_seconds

    last_kind = "transport"
    last_detail = "all upstream attempts failed"
    last_http_status: int | None = None
    last_error_body: dict | None = None
    attempted = False

    for provider in candidates:
        breaker = _get_circuit_breaker(request.app, provider.id)
        if not breaker.allow_request():
            logger.info("skip provider %s for request %s: circuit not closed", provider.id, record.id)
            continue
        attempted = True

        if RequestState(record.state) != RequestState.UPSTREAM_CALLING:
            _apply_transition(record, RequestState.UPSTREAM_CALLING)
        record.provider_id = provider.id
        record.status_code = None
        await session.commit()

        upstream_body = dict(body, model=provider.models[body["model"]], stream=False)
        start = time.perf_counter()
        try:
            upstream_resp = await client.post(
                f"{provider.base_url}/v1/chat/completions",
                json=upstream_body,
                headers=_upstream_headers(provider),
                timeout=timeout_s,
            )
        except httpx.TimeoutException:
            breaker.record_failure()
            last_kind, last_detail, last_http_status, last_error_body = (
                "timeout", f"upstream timeout after {timeout_s}s (provider {provider.id})", None, None,
            )
            logger.warning("request %s upstream timeout on provider %s", record.id, provider.id)
            continue
        except httpx.HTTPError as exc:
            breaker.record_failure()
            last_kind, last_detail, last_http_status, last_error_body = (
                "transport", f"upstream transport error: {type(exc).__name__}"[:512], None, None,
            )
            logger.warning("request %s transport error on provider %s: %r", record.id, provider.id, exc)
            continue

        elapsed_ms = (time.perf_counter() - start) * 1000
        last_http_status = upstream_resp.status_code

        if upstream_resp.status_code >= 400:
            last_error_body = _safe_json(upstream_resp)
            last_detail = upstream_resp.text[:500]
            last_kind = "http"
            record.status_code = upstream_resp.status_code
            if upstream_resp.status_code >= 500:
                # 5xx 属于供应商侧故障：计入熔断并尝试下一个候选
                breaker.record_failure()
                continue
            # 4xx 是请求本身或参数问题，换供应商无意义也不计入熔断失败：直接透传
            breaker.record_success()
            _apply_transition(record, RequestState.FAILED)
            record.error_message = last_detail
            record.finished_at = datetime.now(timezone.utc)
            await session.commit()
            return JSONResponse(content=last_error_body, status_code=upstream_resp.status_code)

        # 2xx 成功
        breaker.record_success()
        data = upstream_resp.json()
        prompt_tokens, completion_tokens, total_tokens = _parse_usage(data)
        record.prompt_tokens = prompt_tokens
        record.completion_tokens = completion_tokens
        record.total_tokens = total_tokens
        record.response_json = data
        record.status_code = 200
        record.error_message = None
        _apply_transition(record, RequestState.COMPLETED)
        record.finished_at = datetime.now(timezone.utc)

        # M1 先按实际用量同步累加（预扣防超扣与多退少补结算在 M3 实现）
        await session.execute(
            update(ApiKey)
            .where(ApiKey.id == api_key.id)
            .values(quota_used=ApiKey.quota_used + total_tokens)
        )
        await session.commit()
        logger.info("request %s completed in %.1f ms, tokens=%s", record.id, elapsed_ms, total_tokens)
        return JSONResponse(content=data, status_code=200)

    # 所有候选都失败或被熔断跳过：此时才从 upstream_calling（或 created）落终态
    record.finished_at = datetime.now(timezone.utc)
    if not attempted:
        _apply_transition(record, RequestState.FAILED)
        record.error_message = "no available provider: all candidate circuits open"[:512]
        record.status_code = 503
        await session.commit()
        return JSONResponse(_openai_error(record.error_message, "service_unavailable"), status_code=503)

    record.error_message = last_detail[:512]
    record.status_code = last_http_status
    if last_kind == "timeout":
        # 依赖 M2 新边 upstream_calling -> timeout
        _apply_transition(record, RequestState.TIMEOUT)
        status_code = 504
        content = _openai_error("upstream timeout", "upstream_timeout")
    else:
        _apply_transition(record, RequestState.FAILED)
        status_code = last_http_status if last_http_status and last_http_status >= 400 else 502
        content = last_error_body if last_error_body is not None else _openai_error(last_detail, "bad_gateway")
    await session.commit()
    return JSONResponse(content=content, status_code=status_code)


async def _start_stream(
    record: RequestRecord,
    body: dict,
    api_key: ApiKey,
    request: Request,
    session: AsyncSession,
    candidates: list[Provider],
):
    """流式首字节前：拿到上游 2xx 响应头才进入 streaming，失败可在首字节前切换供应商。"""
    settings = get_settings()
    client = get_http_client(request)
    timeout_s = settings.upstream_timeout_seconds

    last_detail = "all upstream attempts failed"
    last_http_status: int | None = None
    last_error_body: dict | None = None
    attempted = False

    for provider in candidates:
        breaker = _get_circuit_breaker(request.app, provider.id)
        if not breaker.allow_request():
            logger.info("stream skip provider %s (circuit open), request %s", provider.id, record.id)
            continue
        attempted = True

        if RequestState(record.state) != RequestState.UPSTREAM_CALLING:
            _apply_transition(record, RequestState.UPSTREAM_CALLING)
        record.provider_id = provider.id
        record.status_code = None
        await session.commit()

        upstream_body = dict(body, model=provider.models[body["model"]], stream=True)
        req = client.build_request(
            "POST",
            f"{provider.base_url}/v1/chat/completions",
            json=upstream_body,
            headers=_upstream_headers(provider),
            timeout=timeout_s,
        )
        try:
            # stream=True 只读到上游响应头就返回，尚未消费 body，因此此时失败仍可安全切换
            upstream_resp = await client.send(req, stream=True)
        except httpx.TimeoutException:
            breaker.record_failure()
            last_detail, last_http_status, last_error_body = f"stream connect timeout: {timeout_s}s", None, None
            continue
        except httpx.HTTPError as exc:
            breaker.record_failure()
            last_detail, last_http_status, last_error_body = f"stream connect error: {type(exc).__name__}", None, None
            continue

        if upstream_resp.status_code >= 400:
            raw_err = await upstream_resp.aread()
            await upstream_resp.aclose()
            last_http_status = upstream_resp.status_code
            try:
                last_error_body = json.loads(raw_err)
            except ValueError:
                last_error_body = {"error": {"message": raw_err.decode(errors="replace")[:200], "type": "upstream_error"}}
            last_detail = raw_err.decode(errors="replace")[:500]
            if upstream_resp.status_code >= 500:
                breaker.record_failure()
                continue
            breaker.record_success()
            record.status_code = upstream_resp.status_code
            record.error_message = last_detail
            record.finished_at = datetime.now(timezone.utc)
            _apply_transition(record, RequestState.FAILED)
            await session.commit()
            return JSONResponse(content=last_error_body, status_code=upstream_resp.status_code)

        # 上游 2xx 响应头已拿到：进入流式阶段，此后不再切换供应商
        _apply_transition(record, RequestState.STREAMING)
        record.status_code = upstream_resp.status_code
        await session.commit()
        # 流式期间不占用请求级 session 的数据库连接，终态落库另开短事务
        await session.close()
        breaker.record_success()  # 响应头可达，先释放可能存在的半开探测占用；流中途故障再单独记失败

        return StreamingResponse(
            _iter_sse_stream(upstream_resp, record.id, api_key.id, body, request, provider.id, breaker),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    record.finished_at = datetime.now(timezone.utc)
    record.error_message = last_detail[:512]
    record.status_code = last_http_status
    if not attempted:
        _apply_transition(record, RequestState.FAILED)
        record.status_code = 503
        await session.commit()
        return JSONResponse(_openai_error(record.error_message, "service_unavailable"), status_code=503)
    if last_http_status is None:
        # 流式连接阶段全部超时/传输失败：超时归 timeout，传输错误归 failed
        if last_detail.startswith("stream connect timeout"):
            _apply_transition(record, RequestState.TIMEOUT)
            await session.commit()
            return JSONResponse(_openai_error("upstream timeout", "upstream_timeout"), status_code=504)
        _apply_transition(record, RequestState.FAILED)
        await session.commit()
        return JSONResponse(content=last_error_body or _openai_error(last_detail, "bad_gateway"), status_code=502)
    _apply_transition(record, RequestState.FAILED)
    await session.commit()
    return JSONResponse(content=last_error_body or _openai_error(last_detail, "bad_gateway"), status_code=last_http_status)


def _estimate_prompt_tokens(body: dict) -> int:
    chars = sum(len(m.get("content", "")) for m in body.get("messages", []) if isinstance(m.get("content"), str))
    return max(1, chars // 4)


async def _finalize_stream_record(
    record_id: str,
    target: RequestState,
    api_key_id: int,
    breaker,
    *,
    breaker_outcome: str | None,
    prompt_tokens: int,
    completion_tokens: int,
    status_code: int,
    error_message: str | None,
) -> None:
    """流式终态落库：独立短事务 + shield，防止客户端断连取消作用域把数据库写回打断。"""
    total_tokens = prompt_tokens + completion_tokens
    with anyio.CancelScope(shield=True):
        async with SessionLocal() as s:
            rec = await s.get(RequestRecord, record_id)
            if rec is None:
                return
            rec.prompt_tokens = prompt_tokens
            rec.completion_tokens = completion_tokens
            rec.total_tokens = total_tokens
            rec.status_code = status_code
            rec.error_message = error_message[:512] if error_message else None
            rec.finished_at = datetime.now(timezone.utc)
            current = RequestState(rec.state)
            # 终态幂等保护：若已因其他路径落终态则不重复迁移/重复累加配额
            if current in (RequestState.COMPLETED, RequestState.FAILED, RequestState.CANCELLED, RequestState.TIMEOUT):
                return
            rec.state = transition(current, target).value
            if total_tokens > 0:
                await s.execute(
                    update(ApiKey)
                    .where(ApiKey.id == api_key_id)
                    .values(quota_used=ApiKey.quota_used + total_tokens)
                )
            await s.commit()

    # 熔断上报放在数据库落库成功后，保证半开探测名额一定被释放
    if breaker_outcome == "failure":
        breaker.record_failure()
    elif breaker_outcome == "success":
        breaker.record_success()


async def _iter_sse_stream(
    upstream_resp: httpx.Response,
    record_id: str,
    api_key_id: int,
    body: dict,
    request: Request,
    provider_id: int,
    breaker,
) -> AsyncIterator[bytes]:
    """把上游 SSE 原样转发给客户端，并统计已发送内容用于断连/断流结算。

    token 口径：上游带 usage（include_usage）时以精确 usage 为准；否则按 mock 同口径
    用已收到 delta 文本字符数 // 4 估算 completion_tokens，prompt_tokens 按请求文本估算。
    流式中途断流/超时归 failed（M2 状态表 streaming 无 timeout 边）；客户端断连归 cancelled。
    两者上游算力已消耗，均按已产生 token 累加 quota_used；流式开始后绝不重试供应商。
    """
    settings = get_settings()
    idle_timeout = settings.upstream_stream_idle_timeout_seconds
    prompt_est = _estimate_prompt_tokens(body)
    prompt_tokens, completion_tokens = prompt_est, 0
    content_chars = 0
    usage_seen = False
    done_received = False
    buffer = ""
    aiter = upstream_resp.aiter_text()

    try:
        while True:
            if await request.is_disconnected():
                await _finalize_stream_record(
                    record_id, RequestState.CANCELLED, api_key_id, breaker,
                    breaker_outcome="success",  # 客户端主动断连不算供应商故障，同时释放半开名额
                    prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                    status_code=200, error_message="client disconnected",
                )
                return

            try:
                raw = await asyncio.wait_for(aiter.__anext__(), timeout=idle_timeout)
            except StopAsyncIteration:
                # 流正常读完：以收到 [DONE] 或自然 EOF 结束
                await _finalize_stream_record(
                    record_id, RequestState.COMPLETED, api_key_id, breaker,
                    breaker_outcome="success",
                    prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                    status_code=200, error_message=None,
                )
                return
            except asyncio.TimeoutError:
                raise TimeoutError(f"stream idle timeout after {idle_timeout}s") from None

            buffer += raw.replace("\r\n", "\n")
            # 按 SSE 帧边界（空行）切分，避免半个 chunk 被截断转发
            while "\n\n" in buffer:
                frame, buffer = buffer.split("\n\n", 1)
                for line in frame.split("\n"):
                    if not line.startswith("data:"):
                        continue
                    payload = line[len("data:"):].strip()
                    if payload == "[DONE]":
                        done_received = True
                        continue
                    try:
                        chunk = json.loads(payload)
                    except ValueError:
                        continue
                    if chunk.get("usage"):
                        usage_seen = True
                        u = chunk["usage"]
                        prompt_tokens = int(u.get("prompt_tokens", prompt_tokens))
                        completion_tokens = int(u.get("completion_tokens", completion_tokens))
                    for choice in chunk.get("choices") or []:
                        content = (choice.get("delta") or {}).get("content")
                        if isinstance(content, str):
                            content_chars += len(content)

                if not usage_seen:
                    completion_tokens = content_chars // 4
                yield (frame + "\n\n").encode("utf-8")
                if done_received:
                    # 收到 [DONE] 即代表流完整结束，立即落 completed，不等上游关闭 TCP
                    # （否则客户端收完 [DONE] 主动断开会被误判为 cancelled）
                    await _finalize_stream_record(
                        record_id, RequestState.COMPLETED, api_key_id, breaker,
                        breaker_outcome="success",
                        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                        status_code=200, error_message=None,
                    )
                    return

    except (asyncio.CancelledError, GeneratorExit):
        # Starlette 监听到底层连接断开时取消任务组，会在这里抛 CancelledError
        await _finalize_stream_record(
            record_id, RequestState.CANCELLED, api_key_id, breaker,
            breaker_outcome="success",
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
            status_code=200, error_message="client disconnected (cancelled)",
        )
        raise
    except Exception as exc:
        # 上游中途断流（httpx.RemoteProtocolError 等）或流式空闲超时：不重试，按已发送结算
        logger.warning("stream failed mid-way for record %s provider %s: %r", record_id, provider_id, exc)
        await _finalize_stream_record(
            record_id, RequestState.FAILED, api_key_id, breaker,
            breaker_outcome="failure",
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
            status_code=200, error_message=f"stream interrupted: {type(exc).__name__}: {exc}",
        )
        # HTTP 200 头已经发出，只能通过 SSE error 帧告知调用方流异常终止
        err_payload = json.dumps(_openai_error(f"upstream stream interrupted: {type(exc).__name__}", "upstream_stream_error"))
        yield f"data: {err_payload}\n\ndata: [DONE]\n\n".encode("utf-8")
    finally:
        # 在已取消的作用域里也要保证关闭上游响应、归还连接池连接
        with anyio.CancelScope(shield=True):
            await upstream_resp.aclose()


def _safe_json(resp: httpx.Response) -> dict:
    try:
        return resp.json()
    except ValueError:
        return {"error": {"message": resp.text[:200], "type": "upstream_error"}}
