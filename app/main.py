import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import select, text

from app.config import get_settings
from app.db import SessionLocal, engine
from app.models import User
from app.redis import redis_client
from app.routers import admin, auth, gateway, keys
from app.security import hash_password

logger = logging.getLogger(__name__)


async def _ensure_admin_exists() -> None:
    """启动时确保管理员存在。

    若迁移尚未跑完（表不存在）只记警告不崩溃，避免影响 /healthz 探测与排障。
    """
    settings = get_settings()
    try:
        async with SessionLocal() as session:
            result = await session.execute(
                select(User).where(User.username == settings.admin_username)
            )
            if result.scalar_one_or_none() is None:
                session.add(
                    User(
                        username=settings.admin_username,
                        password_hash=hash_password(settings.admin_password),
                        role="admin",
                    )
                )
                await session.commit()
                logger.info("bootstrap admin user created: %s", settings.admin_username)
    except Exception as exc:
        logger.warning("skip admin bootstrap: %r", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await _ensure_admin_exists()
    yield
    http_client = getattr(app.state, "http_client", None)
    if http_client is not None:
        await http_client.aclose()
    await engine.dispose()
    await redis_client.aclose()


app = FastAPI(title="LLM Gateway", version="0.1.0", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(keys.router)
app.include_router(admin.router)
app.include_router(gateway.router)


@app.get("/healthz")
async def healthz():
    """健康检查：同时探测 MySQL 与 Redis，任一不通返回 503。"""
    checks: dict[str, str] = {}
    ok = True

    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        checks["mysql"] = "ok"
    except Exception as exc:  # 只暴露异常类型，不泄露连接串等细节
        ok = False
        checks["mysql"] = f"error: {exc.__class__.__name__}"

    try:
        await redis_client.ping()
        checks["redis"] = "ok"
    except Exception as exc:
        ok = False
        checks["redis"] = f"error: {exc.__class__.__name__}"

    return JSONResponse(
        {"status": "ok" if ok else "degraded", "checks": checks},
        status_code=200 if ok else 503,
    )
