# 灌溉支线漏损筛查

柳汀市园林节水小组的纯后端工作流。结合停灌末端压差、夜间基流和表龄，将稀少的核实漏损工单用于支线核查排序。向养护班下发阀区优先序及漏损预测的召回和精确率。

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18241/healthz
curl --fail http://127.0.0.1:18241/api/workflow
```

直接访问 API 使用端口 19241，通过网关使用 18241，PostgreSQL 映射至 17741。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `greenway-valves-w32.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-irrigation-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/valve-zones` 定位 `greenway-valves-w32.csv`。自有批次通过 `POST /api/valve-zones` 以名称和 JSON 行导入。CSV 文件通过 `POST /api/valve-zones/csv?name=<文件名>` 上传，请求类型为 `text/csv`。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。通过 `GET /api/runs/{id}/triage` 分页取得待复核项。
5. 审核员检查 直方图梯度提升 指标 `average_precision`。门槛为 ≥ 0.6，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18241/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-irrigation-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 阀区签发与估数对账

在筛查排序之上，`src/domain/calibration.py` 用**留出样本**（带 `confirmed_loss` 的核实工单）做加权 PAVA 保序校准，把筛查分数映射为漏损概率（单调、同分同概率）；一个待查批次的概率之和即漏损支线数的初估。`src/domain/valve_signing.py` 实现阀区**分批签发**与晚到抽查估数的对账台账，HTTP 面挂在 `/api/valve-ledgers`（角色：analyst/reviewer 可写，reader 只读）：

1. `POST /api/valve-ledgers`：提交 `lines[{id,score,probability?}]`，并可带 `heldout[{score,confirmed_loss}]` 由服务端校准；也可直接给 `probability`。
2. `POST /api/valve-ledgers/{id}/issues`：`{"count": n}` 按分数优先序签前 n 条，或 `{"line_ids": [...]}` 指定；签发批次快照并**冻结**当时概率，返回 `batch`。`Idempotency-Key` 头与 `request_key` 体字段均支持。
3. 晚到抽查记录 `POST /api/valve-ledgers/{id}/estimates`：`{"estimate": T, "source", "record_ref", "correction_of?}` 入账全批估数。引擎只重调**未签**支线概率，使全批概率和精确等于 T，同时满足整批分数序约束（高分概率 ≥ 低分、同分同概率；已签冻结值作为硬锚点）。求解为带和等式的加权保序投影（tie 分组 + 锚点分段 PAVA + 二分/牛顿求乘子），调整量相对当前概率最小且确定。
4. 若 T 落在可行和区间 `[lower, upper]` 之外（含冻结锚点与 [0,1] 界），记录仍入账但台账置 `halted`，此后签发返回 `409 signing_halted`；用 `correction_of` 提交更正估数会自动重算，可平衡即恢复 `active`，也可 `POST .../recompute` 显式重算。
5. `GET .../issues` 与 `GET .../issues/{batch_id}` 回读历次旧签及其冻结概率；`GET .../events` 返回按生效顺序编号的事件流。引擎内单锁 + 单调 seq 把并发的入账/签发线性化，事件序号连续。

核心规则是纯标准库实现，可直接单测：

```bash
cd backend
python -m pytest tests/ -q
python scripts/valve_signing_demo.py
```

`migrations/003_valve_signing.sql` 提供台账状态的持久化表（跨进程并发以 `SELECT ... FOR UPDATE` 串行）；当前 HTTP 服务使用进程内线程安全注册表，同一 API 进程内即满足上述并发顺序语义。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `night_flow` | 0–50 |
| `pressure_drop` | 0–90 |
| `soil_delta` | -20–60 |
| `meter_age` | 0–20 |
| `confirmed_loss` | 0–1 |

调优字段为 `iterations`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
