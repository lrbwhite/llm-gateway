import uuid

import httpx
import pytest_asyncio

from app.config import get_settings
from app.main import app


@pytest_asyncio.fixture
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _unique(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


async def _register_and_login(client: httpx.AsyncClient, prefix: str = "user") -> tuple[str, str]:
    username = _unique(prefix)
    password = "pass123456"
    resp = await client.post(
        "/api/auth/register", json={"username": username, "password": password}
    )
    assert resp.status_code == 201, resp.text
    login = await client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert login.status_code == 200, login.text
    return login.json()["access_token"], username


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _admin_token(client: httpx.AsyncClient) -> str:
    settings = get_settings()
    # 测试通过 ASGITransport 不走 lifespan，显式确保管理员已初始化
    from app.main import _ensure_admin_exists

    await _ensure_admin_exists()
    resp = await client.post(
        "/api/auth/login",
        json={"username": settings.admin_username, "password": settings.admin_password},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


async def test_register_login_and_duplicate_username(client: httpx.AsyncClient):
    token, username = await _register_and_login(client)
    me = await client.get("/api/auth/me", headers=_bearer(token))
    assert me.status_code == 200
    assert me.json()["username"] == username
    assert me.json()["role"] == "user"

    dup = await client.post(
        "/api/auth/register",
        json={"username": username, "password": "pass123456"},
    )
    assert dup.status_code == 409


async def test_permissions_and_key_isolation(client: httpx.AsyncClient):
    # 未认证只能访问健康检查
    assert (await client.get("/api/keys")).status_code == 401
    assert (await client.get("/api/admin/usage")).status_code == 401

    token_a, _ = await _register_and_login(client, "alice")
    token_b, _ = await _register_and_login(client, "bob")

    # 普通用户不能访问管理接口（403 而非 401，区分「没登录」与「没权限」）
    forbidden = await client.post(
        "/api/admin/providers",
        json={"name": _unique("p"), "base_url": "http://x", "models": {"a": "b"}},
        headers=_bearer(token_a),
    )
    assert forbidden.status_code == 403

    created = await client.post(
        "/api/keys", json={"name": "alice-key"}, headers=_bearer(token_a)
    )
    assert created.status_code == 201
    body = created.json()
    assert body["api_key"].startswith("sk-")
    assert "key_hash" not in body

    # 列表只返回脱敏前缀，不返回完整 Key
    keys = await client.get("/api/keys", headers=_bearer(token_a))
    assert keys.status_code == 200
    assert all("api_key" not in item for item in keys.json())

    # 不能停掉别人的 Key
    other_del = await client.delete(
        f"/api/keys/{body['id']}", headers=_bearer(token_b)
    )
    assert other_del.status_code == 404

    # 本人停用后 Key 立即不能调用推理接口
    assert (await client.delete(f"/api/keys/{body['id']}", headers=_bearer(token_a))).status_code == 200
    chat = await client.post(
        "/v1/chat/completions",
        json={"model": "any", "messages": [{"role": "user", "content": "hi"}]},
        headers=_bearer(body["api_key"]),
    )
    assert chat.status_code == 401

    # JWT 也不能当 API Key 调推理接口
    chat_jwt = await client.post(
        "/v1/chat/completions",
        json={"model": "any", "messages": [{"role": "user", "content": "hi"}]},
        headers=_bearer(token_a),
    )
    assert chat_jwt.status_code == 401


async def test_non_stream_forwarding_and_metering(client: httpx.AsyncClient):
    settings = get_settings()
    admin_token = await _admin_token(client)
    mock_base_url = settings.mock_upstream_url

    # 两个模型映射：正常模型 + 故障注入模型（mock-fail 触发上游 500）
    model_ok = _unique("gw-model")
    model_fail = _unique("mock-fail")
    for model_name in (model_ok, model_fail):
        upstream_name = "mock-fail" if model_name.startswith("mock-fail") else "gpt-4o-mini"
        resp = await client.post(
            "/api/admin/providers",
            json={
                "name": _unique("prov"),
                "base_url": mock_base_url,
                "models": {model_name: upstream_name},
                "weight": 1,
            },
            headers=_bearer(admin_token),
        )
        assert resp.status_code == 201, resp.text

    token, _ = await _register_and_login(client)
    key_resp = await client.post("/api/keys", json={"name": "k1"}, headers=_bearer(token))
    api_key = key_resp.json()["api_key"]
    key_id = key_resp.json()["id"]

    # 管理员设置配额（M1 只记录不拦截）
    quota = await client.put(
        f"/api/admin/keys/{key_id}/quota",
        json={"quota_total": 50000},
        headers=_bearer(admin_token),
    )
    assert quota.status_code == 200

    # 正常非流式调用
    ok_resp = await client.post(
        "/v1/chat/completions",
        json={
            "model": model_ok,
            "messages": [{"role": "user", "content": "hello gateway metering"}],
        },
        headers=_bearer(api_key),
    )
    assert ok_resp.status_code == 200, ok_resp.text
    usage = ok_resp.json()["usage"]
    assert usage["total_tokens"] > 0

    # 查询请求详情与状态
    from sqlalchemy import select
    from app.db import SessionLocal
    from app.models import RequestRecord

    async with SessionLocal() as s:
        records = (
            (await s.execute(select(RequestRecord).where(RequestRecord.model == model_ok)))
            .scalars()
            .all()
        )
    mine = [r for r in records if r.response_json and r.api_key_id == key_id]
    assert len(mine) == 1
    record = mine[0]
    assert record.state == "completed"
    assert record.total_tokens == usage["total_tokens"]

    detail = await client.get(f"/api/requests/{record.id}", headers=_bearer(token))
    assert detail.status_code == 200
    assert detail.json()["state"] == "completed"

    # 他人不能查看我的请求详情
    other_token, _ = await _register_and_login(client, "stranger")
    other_detail = await client.get(
        f"/api/requests/{record.id}", headers=_bearer(other_token)
    )
    assert other_detail.status_code == 404

    # 管理员可以查看，并出现在管理员全量记录中
    admin_detail = await client.get(
        f"/api/requests/{record.id}", headers=_bearer(admin_token)
    )
    assert admin_detail.status_code == 200

    # 用量汇总与配额已用量
    my_usage = await client.get("/api/usage", headers=_bearer(token))
    assert my_usage.status_code == 200
    assert my_usage.json()["completed_requests"] >= 1
    assert my_usage.json()["total_tokens"] >= usage["total_tokens"]

    keys_after = await client.get("/api/keys", headers=_bearer(token))
    assert keys_after.json()[0]["quota_used"] == usage["total_tokens"]

    # 上游 500：请求进入 failed，配额不增加
    fail_resp = await client.post(
        "/v1/chat/completions",
        json={"model": model_fail, "messages": [{"role": "user", "content": "hi"}]},
        headers=_bearer(api_key),
    )
    assert fail_resp.status_code == 500
    keys_final = await client.get("/api/keys", headers=_bearer(token))
    assert keys_final.json()[0]["quota_used"] == usage["total_tokens"]

    # 无供应商支持的模型：created -> failed，返回 503
    no_prov = await client.post(
        "/v1/chat/completions",
        json={"model": _unique("unknown-model"), "messages": [{"role": "user", "content": "hi"}]},
        headers=_bearer(api_key),
    )
    assert no_prov.status_code == 503

    # 不支持模型映射返回非空字符串
    assert keys_final.json()[0]["quota_total"] == 50000
