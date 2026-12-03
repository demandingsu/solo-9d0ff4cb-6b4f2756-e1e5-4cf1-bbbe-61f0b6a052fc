# 公益活动配捐平台

一笔赞助款为多个项目配捐的 FastAPI + SQLite 服务。金额一律使用**整数分**，
覆盖捐款登记、整笔退款、自动配捐（含补位）、财务待拨/已拨查询与整单确认。

## 一、业务规则

1. 登记捐款人（含个人配捐上限）、项目和捐款金额；同一捐款人**跨项目共用个人上限**。
2. 所有项目**共用一笔赞助总额**。
3. 剩余额度按捐款**登记顺序**（`donation.id` 升序）给未退款的捐款逐笔配足：
   `本笔配捐 = min(个人上限剩余, 赞助总额剩余, 本笔捐款金额 − 本笔已拨)`。
   额度不足时少配，甚至不配；任何时刻每笔捐款的「待拨 + 已拨」不超过其捐款金额。
4. 支持捐款**整笔退款**。即使原捐款已退，其对应的**已拨金额仍占用**个人上限与赞助总额；
   退款作废旧待拨后，腾出的待拨额度按登记顺序自动**补位**（含跨项目补位）。
5. 财务按项目查询待拨/已拨明细，凭查询到的待拨明细确认拨付。
   确认时提交的明细与该项目**当前待拨明细逐笔对不上**（数量、id、金额任一不一致）则
   **整单退回**（HTTP 409，事务回滚，零改动），响应体同时回传当前最新待拨快照。

### 配捐的实现方式

每次登记捐款或退款都在一个 `BEGIN IMMEDIATE` 写事务内**全量重算待拨**：
已拨记录永不删除/修改，待拨记录删除后按上述贪心规则重建。
`allocation.id` 使用 `AUTOINCREMENT`，重算产生的待拨永远使用新 id，旧确认单不可能撞 id 误匹配。

## 二、启动方式（Docker Compose）

```bash
docker compose up --build
# 打开交互式文档与示例活动：
#   http://localhost:8000/docs
```

SQLite 数据文件位于容器内 `/data/finance.db`，通过命名卷 `matching-data` 持久化。
可用环境变量 `MATCH_DB_PATH` 覆盖数据库路径。

本地无 Docker 时的运行方式：

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 三、接口一览（前缀均在某个活动下：`/campaigns/{campaign_id}`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/campaigns` | 创建活动（名称、赞助总额，单位分） |
| GET | `/campaigns/{id}` | 活动总览：赞助总额占用、每位捐款人额度、各项目待拨/已拨汇总 |
| POST | `/campaigns/{id}/donors` | 登记捐款人（姓名、个人上限，单位分） |
| GET | `/campaigns/{id}/donors` | 捐款人列表 |
| POST | `/campaigns/{id}/projects` | 登记项目 |
| GET | `/campaigns/{id}/projects` | 项目列表 |
| POST | `/campaigns/{id}/donations` | 登记一笔捐款（整数分，>0），登记后立即重算配捐 |
| GET | `/campaigns/{id}/donations` | 捐款列表，可用 `?include_refunded=false` 只看有效捐款 |
| POST | `/campaigns/{id}/donations/{donation_id}/refund` | 整笔退款（重复退款返回 409） |
| GET | `/campaigns/{id}/projects/{pid}/allocations` | 按项目查明细，`?status_filter=pending|disbursed` |
| POST | `/campaigns/{id}/projects/{pid}/disbursements` | 凭待拨明细确认拨付，对不上则整单退回（409） |
| GET | `/campaigns/{id}/projects/{pid}/disbursements` | 拨付单据列表 |

金额字段全部为 `int`（分）；传小数、0、负数会被 Pydantic 拒绝（422）。

## 四、/docs 示例活动演示脚本

服务启动时若数据库为空，自动播种示例活动（`campaign_id = 1`）：
赞助总额 **100000 分（1000 元）**，4 位捐款人、3 个项目、6 笔捐款。

初始状态（个人上限合计 80000，先于预算成为瓶颈）：

| 项目 | 待拨 | 说明 |
| --- | --- | --- |
| 山区午餐计划 | 70000 | 张三 30000、李四 20000、赵六 20000 |
| 乡村图书室 | 0 | 张三、赵六的个人上限已在午餐用尽 |
| 助学奖学金 | 10000 | 孙七吃满本人上限 |

在 /docs 或用 curl 体验完整流程：

```bash
# 1. 查看活动总览
curl -s http://localhost:8000/campaigns/1

# 2. 财务查询午餐项目当前待拨明细（确认拨付的凭据）
curl -s "http://localhost:8000/campaigns/1/projects/1/allocations?status_filter=pending"

# 3. 整笔退掉第一笔捐款（张三/午餐 50000），观察跨项目补位
curl -s -X POST http://localhost:8000/campaigns/1/donations/1/refund
curl -s http://localhost:8000/campaigns/1
#    -> 午餐 40000、图书室 20000（补位）、奖学金 10000

# 4. 拿退款前查到的旧待拨明细去确认拨付 -> 409 整单退回，响应带回当前待拨快照
curl -s -X POST http://localhost:8000/campaigns/1/projects/1/disbursements \
  -H 'Content-Type: application/json' \
  -d '{"lines":[{"allocation_id":1,"amount":30000},{"allocation_id":2,"amount":20000},{"allocation_id":3,"amount":20000}]}'

# 5. 重新查询最新待拨，按最新明细确认 -> 201
curl -s "http://localhost:8000/campaigns/1/projects/1/allocations?status_filter=pending"
```

## 五、自测

```bash
python3 tests/run_tests.py
```

不依赖 pytest，使用 FastAPI TestClient + 临时 SQLite 库，共 68 项断言，覆盖：
示例播种、登记顺序配捐、少配/不配、跨项目补位、已拨在退款后仍占两类额度、
部分已拨后重算的不变量（待拨+已拨 ≤ 捐款金额）、旧单/篡改金额/重复 id 整单退回、
20 并发写无锁错误、整数分校验、404/409 与 /docs 可用性。

## 六、数据模型

- `campaign` 活动（赞助总额）
- `donor` 捐款人（个人上限，活动内姓名唯一）
- `project` 项目
- `donation` 捐款（金额、退款标记与退款时间）
- `donation_refund` 退款流水（整笔）
- `allocation` 配捐明细（`pending` 待拨 / `disbursed` 已拨）
- `disbursement` / `disbursement_item` 拨付单据及其明细（审计留存）
