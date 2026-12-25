from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """所有 ORM 模型的基类，Alembic 通过 Base.metadata 自动生成迁移。"""


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(128))
    # role: user / admin
    role: Mapped[str] = mapped_column(String(16), default="user", server_default="user")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(64), default="default")
    # 展示用前缀（如 sk-AbCdEfgh），不能反推出完整 Key
    key_prefix: Mapped[str] = mapped_column(String(16))
    # 只存 SHA-256 哈希（64 字符），明文只在创建时返回一次
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # M1 只做计量累加不拦截；M3 才用 quota_total - quota_used 做原子预扣
    quota_total: Mapped[int] = mapped_column(
        BigInteger, default=1_000_000, server_default="1000000"
    )
    quota_used: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Provider(Base):
    __tablename__ = "providers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    base_url: Mapped[str] = mapped_column(String(255))
    # 上游供应商的密钥，属于网关侧机密，接口响应不返回明文
    api_key: Mapped[str] = mapped_column(String(255), default="", server_default="")
    # 模型映射：{网关对外模型名: 上游真实模型名}
    models: Mapped[dict] = mapped_column(JSON)
    weight: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class RequestRecord(Base):
    __tablename__ = "request_records"
    __table_args__ = (Index("ix_request_records_user_created", "user_id", "created_at"),)

    # 主键即 request_id（uuid4 hex），M3 异步计量消费时用它做唯一约束防重
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id"), index=True)
    provider_id: Mapped[int | None] = mapped_column(
        ForeignKey("providers.id"), nullable=True
    )
    model: Mapped[str] = mapped_column(String(128))
    # 状态值与 app.request_state.RequestState 对齐，DB 层只存字符串
    state: Mapped[str] = mapped_column(String(32), default="created", server_default="created")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    completion_tokens: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0"
    )
    total_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # 保存上游成功响应体：M3 幂等键命中时直接重放，不用再打上游
    response_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
