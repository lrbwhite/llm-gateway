# LLM 推理网关

面向多供应商的 OpenAI 兼容 LLM 推理网关：提供 API Key 鉴权、主备选路与故障切换、SSE 流式转发、三态熔断、请求状态机与 token 用量计量；后续扩展配额原子预扣、RPM/TPM 限流、缓存与异步计量对账。

- 当前进度：已完成鉴权与 Key 管理、非流式与 SSE 流式转发、上游响应头返回前故障切换、三态熔断、超时/断连/断流状态与结算（pytest 16 项通过），下一步为并发配额与幂等。
- 技术栈：FastAPI、httpx、SQLAlchemy 2.0 async、Alembic、MySQL 8、Redis 7、tiktoken、pytest + httpx、Locust、Docker Compose。
- 压测打仓库内 mock 上游（支持 500、慢响应、流中途断流故障注入），零外部 API 成本；性能数据全部实测，不预填。
- 需求与接口清单见 `docs/requirements.md`。

## 快速开始

本机 3306、3307（其他 MySQL）和 8000（其他服务）已被占用，因此宿主端口做了偏移：

| 服务 | 宿主机端口 | 容器内端口 |
| --- | --- | --- |
| API | 18000 | 8000 |
| mock 上游 | 8001 | 8001 |
| MySQL | 13306 | 3306 |
| Redis | 6379 | 6379 |

```powershell
# 1. 创建虚拟环境并安装依赖（运行依赖 + 开发测试依赖）
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt

# 2. 启动全部服务（MySQL、Redis、mock 上游、API），api 启动时自动执行 alembic upgrade head
docker compose up -d --build

# 3. 验证健康检查
curl.exe http://127.0.0.1:18000/healthz
# 期望：{"status":"ok","checks":{"mysql":"ok","redis":"ok"}}

# 4. 本机侧运行测试与迁移（连 compose 暴露到宿主机的端口）
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\alembic.exe upgrade head
```

本地开发直连宿主机端口跑 API：`.\.venv\Scripts\uvicorn.exe app.main:app --reload`（配置默认值见 `app/config.py`，可复制 `.env.example` 为 `.env` 覆盖）。

## 已知限制

（M4 起随功能逐步补充到此处；需求层面的限制清单见 `docs/requirements.md` 第 8 节。）
