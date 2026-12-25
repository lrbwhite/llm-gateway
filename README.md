# LLM 推理网关

高并发 LLM 推理网关后端练习项目：OpenAI 兼容接口、Key 鉴权、RPM/TPM 限流、token 配额原子扣减、精确与语义缓存、多供应商熔断切换、SSE 流式转发、异步计量与对账。目标是为 Python 后端与 AI 应用求职补齐并发、缓存、消息队列、测试与压测证据。

- 状态：2026-12-25 M0、M1、M2 已完成（鉴权与 Key 管理、非流式与 SSE 流式转发、首字节前故障切换、三态熔断、超时/断连/断流状态与结算，pytest 16 passed），下一步 M3 并发与一致性。需求二稿见 `docs/requirements.md`。仓库目录名仍为 `seckill`，属历史原因。
- 技术栈：FastAPI、httpx、SQLAlchemy 2.0 async、Alembic、MySQL 8、Redis 7、tiktoken、pytest + httpx、Locust、Docker Compose。
- 高并发压测打仓库内 mock 上游，零 API 成本；数据全部实测，不预填。
- 接手说明见 `AGENTS.md`，需求与验收清单见 `docs/requirements.md`。
- 里程碑面试问答与复习资料：`docs/m1-review.md`、`docs/m2-review.md`（后续里程碑按此格式补充）。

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
