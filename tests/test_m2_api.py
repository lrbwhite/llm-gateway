"""M2 集成测试：SSE 流式转发、首字节前切换、流中途断流不重试、超时状态与熔断切换。

依赖 Docker 的 MySQL（13306）与 mock-upstream（8001）。
使用前需完成用户侧任务：状态机 5 条新边 + app/circuit_breaker.py。
"""
import json
import uuid

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.config import get_settings
from app.db import SessionLocal
from app.main import app
from app.models import RequestRecord
from app.request_state import ALLOWED_TRANSITIONS, RequestState


@pytest_asyncio.fixture
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def settings_guard():
    settings = get_settings()
    old_timeout = settings.upstream_timeout_seconds
    old_threshold = settings.circuit_failure_threshold
    # 每个用例独立熔断器，避免共享 app.state 串状态
    app.state.circuit_breakers = {}
    yield settings
    settings.upstream_timeout_seconds = old_timeout
    settings.circuit_failure_threshold = old_threshold
    app.state.circuit_breakers = {}


def _unique(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _admin_token(client: httpx.AsyncClient) -> str:
    from app.main import _ensure_admin_exists

    settings = get_settings()
    await _ensure_admin_exists()
    resp = await client.post(
        "/api/auth/login",
        json={"username": settings.admin_username, "password": settings.admin_password},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


async def _user_key(client: httpx.AsyncClient) -> tuple[str, str, int]:
    username = _unique("m2user")
    password = "pass123456"
    await client.post("/api/auth/register", json={"username": username, "password": password})
    login = await client.post("/api/auth/login", json={"username": username, "password": password})
    jwt_token = login.json()["access_token"]
    key = await client.post("/api/keys", json={"name": "m2"}, headers=_bearer(jwt_token))
    body = key.json()
    return body["api_key"], jwt_token, body["id"]


async def _make_provider(client: httpx.AsyncClient, admin_token: str, base_url: str, model_map: dict, weight: int) -> int:
    resp = await client.post(
        "/api/admin/providers",
        json={
            "name": _unique("m2prov"),
            "base_url": base_url,
            "models": model_map,
            "weight": weight,
        },
        headers=_bearer(admin_token),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _latest_record(model: str, api_key_id: int) -> RequestRecord:
    async with SessionLocal() as s:
        result = await s.execute(
            select(RequestRecord)
            .where(RequestRecord.model == model, RequestRecord.api_key_id == api_key_id)
            .order_by(RequestRecord.created_at.desc())
        )
        records = result.scalars().all()
        assert records, f"no request_record for model={model}"
        s.expunge_all()
        return records[0]


def test_m2_required_edges_declared():
    """状态机契约检查：5 条 M2 新边已加入迁移表，且终态仍无出边。"""
    required = [
        (RequestState.UPSTREAM_CALLING, RequestState.STREAMING),
        (RequestState.UPSTREAM_CALLING, RequestState.TIMEOUT),
        (RequestState.STREAMING, RequestState.COMPLETED),
        (RequestState.STREAMING, RequestState.CANCELLED),
        (RequestState.STREAMING, RequestState.FAILED),
    ]
    for cur, target in required:
        assert target in ALLOWED_TRANSITIONS.get(cur, set()), f"missing edge {cur} -> {target}"
    for terminal in (RequestState.COMPLETED, RequestState.FAILED, RequestState.CANCELLED, RequestState.TIMEOUT):
        assert not ALLOWED_TRANSITIONS.get(terminal, set())


async def test_stream_completes_and_meters(client: httpx.AsyncClient, settings_guard):
    admin_token = await _admin_token(client)
    mock_url = get_settings().mock_upstream_url
    model = _unique("m2-stream")
    await _make_provider(client, admin_token, mock_url, {model: "gpt-4o-mini"}, weight=1)
    api_key, jwt_token, key_id = await _user_key(client)

    # 带 include_usage 验证上游精确 usage 解析
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        json={
            "model": model,
            "messages": [{"role": "user", "content": "hello stream"}],
            "stream": True,
            "stream_options": {"include_usage": True},
        },
        headers=_bearer(api_key),
    ) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        raw_body = ""
        async for chunk in resp.aiter_text():
            raw_body += chunk

    assert "data: [DONE]" in raw_body
    data_lines = [line[5:].strip() for line in raw_body.splitlines() if line.startswith("data:")]
    chunks = [json.loads(line) for line in data_lines if line != "[DONE]"]
    text_parts = [
        c["choices"][0]["delta"].get("content", "")
        for c in chunks
        if c.get("choices")
    ]
    content = "".join(text_parts)
    assert content == "echo: hello stream"
    # 确认确实是多片到达，而不是一整包
    assert len(text_parts) > 1

    rec = await _latest_record(model, key_id)
    assert rec.state == "completed"
    assert rec.total_tokens > 0
    assert rec.completion_tokens == chunks[-1]["usage"]["completion_tokens"]

    keys_after = await client.get("/api/keys", headers=_bearer(jwt_token))
    assert keys_after.json()[0]["quota_used"] == rec.total_tokens


async def test_stream_failover_before_first_byte(client: httpx.AsyncClient, settings_guard):
    admin_token = await _admin_token(client)
    mock_url = get_settings().mock_upstream_url
    model = _unique("m2-failover")
    # 高权重供应商返回 500（首字节前就失败），应切换到备用供应商正常流式输出
    await _make_provider(client, admin_token, mock_url, {model: "mock-fail"}, weight=100)
    backup_id = await _make_provider(client, admin_token, mock_url, {model: "gpt-4o-mini"}, weight=1)
    api_key, _, key_id = await _user_key(client)

    async with client.stream(
        "POST",
        "/v1/chat/completions",
        json={"model": model, "messages": [{"role": "user", "content": "hi"}], "stream": True},
        headers=_bearer(api_key),
    ) as resp:
        assert resp.status_code == 200
        body = ""
        async for chunk in resp.aiter_text():
            body += chunk
    data_lines = [line[5:].strip() for line in body.splitlines() if line.startswith("data:")]
    chunks = [json.loads(line) for line in data_lines if line != "[DONE]"]
    content = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c.get("choices"))
    assert content == "echo: hi"
    assert "[DONE]" in body

    rec = await _latest_record(model, key_id)
    assert rec.state == "completed"
    assert rec.provider_id == backup_id


async def test_stream_midway_cut_no_retry_and_settles(client: httpx.AsyncClient, settings_guard):
    admin_token = await _admin_token(client)
    mock_url = get_settings().mock_upstream_url
    # 网关对外模型用普通名，主供应商映射到 mock-cut，备用映射正常模型
    gw_model = _unique("m2-cut")
    primary_id = await _make_provider(client, admin_token, mock_url, {gw_model: "mock-cut"}, weight=100)
    backup_id = await _make_provider(client, admin_token, mock_url, {gw_model: "gpt-4o-mini"}, weight=1)
    api_key, _, key_id = await _user_key(client)

    async with client.stream(
        "POST",
        "/v1/chat/completions",
        json={"model": gw_model, "messages": [{"role": "user", "content": "abcdefghijklmnop"}], "stream": True},
        headers=_bearer(api_key),
    ) as resp:
        assert resp.status_code == 200  # 首字节已发出，状态码只能是 200
        body = ""
        async for chunk in resp.aiter_text():
            body += chunk

    # 不允许切换到备用供应商重发完整回复；应以错误帧收尾并保留已转发的分片
    assert "upstream_stream_error" in body
    assert primary_id != backup_id
    rec = await _latest_record(gw_model, key_id)
    assert rec.provider_id == primary_id, "流式开始后发生了重试/切换"
    assert rec.state == "failed"
    # mock-cut 发出 2 片（每片 4 字符）后断开，按已发送内容结算出 completion_tokens > 0
    assert rec.completion_tokens > 0
    assert rec.total_tokens > 0


async def test_non_stream_timeout_enters_timeout_state(client: httpx.AsyncClient, settings_guard):
    admin_token = await _admin_token(client)
    mock_url = get_settings().mock_upstream_url
    model = _unique("m2-timeout")
    await _make_provider(client, admin_token, mock_url, {model: "mock-slow"}, weight=1)
    api_key, _, key_id = await _user_key(client)

    settings_guard.upstream_timeout_seconds = 0.4
    resp = await client.post(
        "/v1/chat/completions",
        json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
        headers=_bearer(api_key),
    )
    assert resp.status_code == 504
    rec = await _latest_record(model, key_id)
    assert rec.state == "timeout"

    # 非流式超时没有任何产出 token，配额不增加
    from app.models import ApiKey
    async with SessionLocal() as s:
        used = await s.scalar(select(ApiKey.quota_used).where(ApiKey.id == key_id))
    assert used == 0


async def test_circuit_opens_and_skips_failing_provider(client: httpx.AsyncClient, settings_guard):
    admin_token = await _admin_token(client)
    mock_url = get_settings().mock_upstream_url
    settings_guard.circuit_failure_threshold = 2
    model = _unique("m2-breaker")
    failing_id = await _make_provider(client, admin_token, mock_url, {model: "mock-fail"}, weight=100)
    backup_id = await _make_provider(client, admin_token, mock_url, {model: "gpt-4o-mini"}, weight=1)
    api_key, _, key_id = await _user_key(client)

    # 前 2 次：主供应商失败计入熔断并切换备用成功
    for _ in range(2):
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
            headers=_bearer(api_key),
        )
        assert resp.status_code == 200, resp.text

    breaker = app.state.circuit_breakers[failing_id]
    assert breaker.state == "open"

    # 第 3 次：熔断器处于 open，直接跳过主供应商走备用
    resp3 = await client.post(
        "/v1/chat/completions",
        json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
        headers=_bearer(api_key),
    )
    assert resp3.status_code == 200
    rec = await _latest_record(model, key_id)
    assert rec.provider_id == backup_id
