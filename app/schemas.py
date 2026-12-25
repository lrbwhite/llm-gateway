from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    # 上限 72 字符对应 bcrypt 字节上限，避免静默截断引起误解
    password: str = Field(min_length=8, max_length=72)


class LoginRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    role: str


class KeyCreateRequest(BaseModel):
    name: str = Field(default="default", max_length=64)


class KeyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    key_prefix: str
    quota_total: int
    quota_used: int
    is_active: bool
    created_at: datetime


class KeyCreateResponse(BaseModel):
    id: int
    name: str
    key_prefix: str
    quota_total: int
    quota_used: int
    is_active: bool
    # 完整明文仅本次返回，之后只能看到 key_prefix
    api_key: str


class ProviderCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    base_url: str = Field(min_length=1, max_length=255)
    api_key: str = ""
    # 网关模型名到上游模型名的映射，例如 {"mock-gpt": "gpt-4o-mini"}
    models: dict[str, str] = Field(min_length=1)
    weight: int = Field(default=1, ge=1)
    is_active: bool = True

    @field_validator("base_url")
    @classmethod
    def strip_trailing_slash(cls, v: str) -> str:
        return v.rstrip("/")


class ProviderUpdateRequest(BaseModel):
    base_url: str | None = Field(default=None, max_length=255)
    api_key: str | None = None
    models: dict[str, str] | None = None
    weight: int | None = Field(default=None, ge=1)
    is_active: bool | None = None

    @field_validator("base_url")
    @classmethod
    def strip_trailing_slash(cls, v: str | None) -> str | None:
        return v.rstrip("/") if v is not None else None


class ProviderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    base_url: str
    models: dict[str, str]
    weight: int
    is_active: bool
    created_at: datetime


class QuotaUpdateRequest(BaseModel):
    quota_total: int = Field(ge=0)


class RequestOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    model: str
    provider_id: int | None
    state: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    status_code: int | None
    error_message: str | None
    response_json: dict | None
    created_at: datetime
    finished_at: datetime | None


class UsageSummary(BaseModel):
    total_requests: int
    completed_requests: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
