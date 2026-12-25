import httpx

from app.main import app


async def test_healthz_ok():
    """健康检查在 MySQL 与 Redis 均可用时返回 200 和 ok。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/healthz")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["checks"] == {"mysql": "ok", "redis": "ok"}
