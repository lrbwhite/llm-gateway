# M1 复习与面试问答记录

整理时间：2026-12-23。对应里程碑 M1（用户与 JWT、API Key 管理、供应商管理、非流式转发、同步计量、请求状态机）。按「问题、讲解、面试一句话版、自测」组织，方便日后复习与模拟面试。

---

## 1. 鉴权设计：为什么 JWT 和 API Key 分开

### 问题
管理面用 JWT、推理接口 `/v1/chat/completions` 用 API Key，为什么不合并成一套？停用 API Key 立刻生效，而泄露的 JWT 在过期前为什么很难作废？

### 讲解
- **服务对象不同**：
  - JWT 给「人」用（浏览器/管理后台），登录后调用 `/api/keys`、`/api/usage` 等管理接口。适合短时效（项目设 120 分钟），泄露后的暴露窗口小。
  - API Key 给「程序」用（你的 Agent、curl、压测脚本），长期有效，可建多个、单独命名、单独设配额、单独停用。程序不用处理两小时刷新一次 token 的逻辑。
- **吊销（作废）机制不同**，对应代码在 `app/deps.py`：
  - `get_caller_api_key` 每次请求都把传来的 Key 做 SHA-256，去 MySQL 按 `key_hash` 查行并检查 `is_active`。停用就是把数据库里的 `is_active` 改成 False，下一次查询立刻查到 False，当场返回 401。**状态在库里，吊销就是改库**。
  - `get_current_user` 只做两步：验 JWT 签名与 `exp`（PyJWT `decode`），再按 `sub` 里的 `user_id` 查一次 `users` 表确认用户存在。**没有查 token 黑名单**。JWT 是自包含签名凭证，签发后只要签名对、没过期、用户没被删，就会一直有效。改密码也不会让已签发的 JWT 失效。
- **JWT 想立即吊销怎么办**：得额外引入有状态存储，例如：
  - 用 Redis 存 token 黑名单（按 `jti` 或 token 哈希，TTL 设为剩余有效期），验签后多查一次 Redis；
  - 或在用户表存 `password_changed_at` / `token_version`，JWT payload 里带签发时间或版本号，比对不一致则拒绝。
  - 代价：丢掉了 JWT「验签不用查外部状态、易水平扩展」的优势，所以通常只对管理面这种低频场景做，或者干脆靠缩短 JWT 有效期兜底。

### 面试一句话版
JWT 靠签名自证身份，验签不查凭证状态，优点是省存储查询、易水平扩展，代价是难单独吊销、所以寿命必须短；API Key 只存哈希、每次查库校验启用状态，换来的是随时停用立即生效、配额独立可控。两者爆炸半径（blast radius）不同，分开能精准止损。

---

## 2. 密码哈希 vs API Key 哈希

### 问题
为什么用户密码用 bcrypt（慢哈希），API Key 却只用 SHA-256（快哈希）？

### 讲解
- **密码是人选的，熵低**：常见密码容易被字典攻击和 GPU 暴力破解。bcrypt 计算成本高（自带盐、可调 cost 因子），把每次猜测的成本拉高几个数量级。
- **API Key 是系统生成的 32 字节随机串**（`secrets.token_urlsafe(32)`），熵约 256 位，暴力穷举在算力上不可行。此时哈希的唯一目的是**防拖库后直接拿到明文 Key**，SHA-256 足够快且安全，高并发每个请求算一次哈希几乎没有开销；用 bcrypt 反而会白白拖慢每一次推理请求。
- **共同点**：两者落库的都不是明文。API Key 明文只在创建接口响应里返回一次，列表接口只给 `key_prefix`（前 10 位展示用，不能反推全文）。

### 面试一句话版
慢哈希防的是低熵秘密被字典爆破；高熵随机 Key 不需要防穷举，只需要防拖库泄露明文，快哈希更安全也更省延迟。

---

## 3. 状态机的边界：纯函数管规则，管不了并发

### 问题
`transition(current, target)` 是纯函数，能拦截 `completed` 到 `streaming` 这类非法迁移。如果两个进程同时处理同一行 `request_records`，各自把状态改成 `completed` 并给 `quota_used` 加一次值，状态机能防住重复加配额吗？

### 讲解
不能。时间线如下：

```text
进程 A 读出记录状态 = upstream_calling      进程 B 读出记录状态 = upstream_calling
A 调 transition 校验通过                   B 调 transition 校验通过（同一个纯函数）
A 执行 quota_used += 100 并 commit         B 执行 quota_used += 100 并 commit
```

`transition` 只看传进来的参数，不知道数据库里这行当前的真实值，纯函数本身也没有互斥能力。

**正确做法：把「条件判断 + 修改」合并成数据库里一条原子语句（CAS / 条件更新）**：

```sql
UPDATE request_records
SET state = 'completed'
WHERE id = :request_id AND state = 'upstream_calling';
```

- InnoDB 对匹配行加行锁，并发事务串行执行。
- 第一个事务把状态改成 `completed` 提交后，第二个事务醒来再匹配 `state = 'upstream_calling'` 时已为假，影响行数为 0。
- 代码检查 `result.rowcount == 1` 才继续加配额/结算；为 0 说明别人已经结算过，直接放弃。

M1 在配额记账里已经用到了同类思想：`UPDATE api_keys SET quota_used = quota_used + n WHERE id = ...`，用 SQL 层原子加法替代「Python 先读再改再写」，避免读改写覆盖丢更新。M3 的配额乐观锁 `WHERE quota - used >= :n` 和防超扣也是同一个原理。

### 面试一句话版
应用层纯函数只能约束单次状态迁移的规则合法性，防并发竞争必须下沉到存储层做原子条件更新，靠行锁和受影响行数判断自己是否抢到状态变更权。

---

## 4. 异步与连接池：pytest 的 `Event loop is closed` 根因

### 问题
pytest 报 `'NoneType' object has no attribute 'send'` / `RuntimeError: Event loop is closed` 的根因是什么？把作用域改成 `session` 为什么能解决？

### 完整因果链（四环缺一不可）
1. `app/db.py` 里的 `AsyncEngine` 是模块级全局单例，内部维护连接池复用 TCP 连接。
2. 每个 async 数据库连接底层的 socket（asyncio transport）在创建时绑定**当时的事件循环**，只能在那个循环上读写。
3. pytest-asyncio 设为 `function` 作用域时：测试 1 在循环 1 中把连接用完后归还连接池，测试 1 结束循环 1 被关闭；测试 2 在新建的循环 2 中从池里取出连接 1，但它底层 socket 已随循环 1 销毁（`_sock` 变成 `None`），于是写数据时报错。
4. 改成 `asyncio_default_fixture_loop_scope = "session"` 与 `asyncio_default_test_loop_scope = "session"` 后，全测试会话共用一个事件循环，池里连接归属的循环一直存活，不会提前关闭。

### 延伸问答（面试加分）
- **线上 uvicorn 会不会有这个问题？** 正常不会。生产进程只有一个主事件循环活到进程退出，不存在「循环换了、池子还在用旧连接」的情况。前提是单进程内不要混用多个 loop（比如手动 `asyncio.run()` 嵌套调用）。
- **如果坚持每个测试独立循环怎么办？** 每个测试结束调用 `await engine.dispose()` 清空连接池（或把 engine 做成 function/session fixture 并在 teardown 中 `dispose`），下一个测试只会在新循环里新建连接。
- **另一个同类教训**：`_ensure_admin_exists` 里用宽泛的 `except Exception` 吞掉了上面这个报错，只打印异常类名（`AttributeError`），导致表面症状变成「管理员没建出来，登录 401」，增加了定位难度。**兜底捕获异常时日志一定要打完整异常信息（`%r`）和堆栈（`exc_info=True`），不能只打类型名。**

---

## 5. 测试踩坑：全绿不等于测到了（假阳性）

### 当时的错误写法
```python
with pytest.raises(InvalidTransitionError):
    for state in terminal_states:
        for next_state in RequestState:
            transition(state, next_state)
```

### 为什么错
`pytest.raises` 一旦捕获到块内第一次异常就立即结束退出。第一次迭代 `COMPLETED` 到 `CREATED` 抛异常后，整个 `with` 块直接结束，剩下 31 种组合根本没执行。结果测试绿了，但覆盖率是假的。

### 正确写法
```python
for state in terminal_states:
    for next_state in RequestState:
        with pytest.raises(InvalidTransitionError):
            transition(state, next_state)
```

### 验证测试是否真的有效：变异测试（mutation testing）
故意在被测代码里注入一个 bug（比如临时在 `ALLOWED_TRANSITIONS` 加一条坏边 `RequestState.COMPLETED: {RequestState.FAILED}`）：
- 好的测试必须变红（抓住坏边）；
- 如果还是绿，说明测试没覆盖到这条逻辑，是摆设。

---

## 6. M1 环境与其他小坑备忘

- **宿主端口偏移**：本机 3306/3307（其他 MySQL）和 8000（其他项目后端）被占用，compose 映射为 MySQL `13306`、API `18000`、mock 上游 `8001`、Redis `6379`。
- **`alembic.ini` 编码**：Windows 上 `configparser` 默认按 GBK 读 ini，中文 UTF-8 注释会触发 `UnicodeDecodeError`；`alembic.ini` 保持纯 ASCII，中文注释写在 `alembic/env.py`（Python 默认 UTF-8）。
- **枚举打印**：`(str, Enum)` 的 `str(member)` 在 Python 3.11+ 输出的是 `"RequestState.CREATED"` 而非值本身；日志里要可读值用 `member.value`。
- **IDE 自动 import 污染**：敲代码时编辑器补全可能自动加 `from os import WIFCONTINUED` 之类的行（该符号在 Windows 不存在，一 import 就 ImportError）。写完先扫一眼顶部 import。

---

## 7. 自测清单（能不看答案说出来才算过）

1. 用一条 SQL 说明如何在多进程并发下防「同一请求重复结算」，并说出它靠什么数据库机制保证只有一个事务成功？
2. 密码泄露后改了密码，为什么旧 JWT 还能继续用？给出两种让旧 JWT 立即失效的工程做法。
3. 密码为什么用 bcrypt 而 API Key 用 SHA-256？如果反过来各有什么后果？
4. `Event loop is closed` 的四环因果链是什么？除了改 `session` 作用域，另一种解法是什么？
5. `with pytest.raises(...)` 包住循环为什么会导致假阳性？怎么用变异测试验证自己的测试不是摆设？

---

## 8. M1 阶段性总结（2026-12-23 验收通过）

### 目标与定位
M1 是「正确性骨架」：用同步直写把「注册登录、建 Key、配供应商、非流式调用、记账、查用量」整条业务闭环跑通，故意把并发、性能、容错难题留给后续里程碑，让每个后续机制都能说清它在解决 M1 的哪个痛点。

### 交付清单
- **四张表与迁移**：`users`、`api_keys`、`providers`、`request_records`（Alembic 迁移 `4cd1702b8609`，已 upgrade head）。
- **两套鉴权**：JWT（PyJWT + bcrypt）管理面；`sk-` API Key（SHA-256 哈希存储，明文仅创建返回一次）推理面。401/403 分离，越权访问他人资源统一 404 防探测。
- **供应商管理**：base_url、上游 Key、模型映射（网关模型名到上游模型名）、权重、启停；管理员可设任意 Key 配额。
- **非流式转发与同步计量**：选供应商、落 `created` 记录、迁 `upstream_calling`、httpx 调上游、成功落 `completed` 并用 SQL 原子加法累加 `quota_used`；上游错误/超时落 `failed`（超时 M2 改走 `timeout` 边）；`response_json` 落库供 M3 幂等重放。
- **状态机**（使用者亲手写）：8 状态枚举、M1 四条合法边、`InvalidTransitionError`、纯函数 `transition`，全部状态变更收敛到 `_apply_transition` 单一入口。
- **mock 上游**：确定性 usage、`mock-fail*` 固定 500、`mock-slow*` 睡眠、环境变量延迟与错误率注入。
- **查询接口**：`/api/requests/{id}`（本人或管理员）、`/api/usage` 本人用量汇总、`/api/admin/usage` 全量记录。

### 验证证据（全部实测，非预填）
- pytest：6 passed（健康检查、注册登录与重复用户名、权限与 Key 隔离、非流式转发计量与失败路径、状态机合法/非法边、终态无出边）。
- Docker：四服务健康，`/healthz` 返回 mysql/redis 均 ok。
- 真实 HTTP 端到端（容器内 api 跨容器调 mock-upstream）：建供应商指向 `http://mock-upstream:8001`、用户建 Key、调 `/v1/chat/completions` 成功，模型映射为 `gpt-4o-mini`，usage 9 tokens，`quota_used` 正确累加。
- M1 面试追问三轮验收通过（含两处当场纠错：PyJWT decode 默认校验 exp；条件更新的第二个事务先等行锁、提交后重新匹配 WHERE 得 rowcount 0）。

### 过程中踩过的坑（详见上文各节）
1. pytest-asyncio function 作用域导致连接池跨事件循环断裂（改 session 作用域）。
2. `pytest.raises` 包住整个循环造成假阳性，31/32 用例未执行（with 移进内层循环 + 变异测试验证）。
3. IDE 自动补全混入 `os.WIFCONTINUED`（Windows 不存在）导致收集阶段 ImportError。
4. 兜底 except 只打异常类型名吞掉真实根因（改打 `%r`）。
5. Windows configparser 按 GBK 读 alembic.ini（ini 保持纯 ASCII）。
6. 宿主端口冲突（MySQL 13306、API 18000 偏移）。

### 已知限制与欠账（对应后续里程碑）
- 配额只记账不拦截，超 `quota_total` 也放行：M3 预扣防超扣 + 结算回补。
- 计量同步写库，高并发会拖慢响应、压垮 DB：M3 Redis Stream 异步落库 + 重试 + 死信 + 对账。
- 无幂等、缓存、限流：M3 幂等，M4 缓存与 RPM/TPM 限流。
- 纯函数状态机防不了跨进程并发重复结算：M3 条件 UPDATE（rowcount 判断）。
- JWT 无吊销黑名单，过期前旧 token 仍有效：已知限制，管理面低频场景靠短有效期兜底。
- 仅非流式，`stream=true` 返回 400：M2。

### 下一步（M2 已开工）
- 使用者任务 A：状态机加 5 条新边（upstream_calling 到 streaming/timeout；streaming 到 completed/cancelled/failed）并补测试。
- 使用者任务 B：`app/circuit_breaker.py` 三态熔断器（closed/open/half_open，可注入假时钟）+ 测试。
- agent 样板：mock 上游 SSE 分片与断流注入、httpx 流式转发、首字节前故障切换、断连/超时结算。
