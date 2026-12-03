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

### 配捐的实现方式（v2：增量配捐引擎）

v1 版本每次登记/退款都删除并重建活动全部待拨，登记开销随历史笔数 O(N) 增长；
当前版本把额度占用状态化，**登记只算本笔待拨，读取行数与历史笔数无关**：

- `campaign / donor / project / donation` 四张表各维护 `pending_amount`
  （待拨占用）与 `disbursed_amount`（已拨占用）两列，由所有写操作在同一个
  `BEGIN IMMEDIATE` 事务内增量维护，是每个活动只核算一次的起始额度。
- **登记捐款（O(1)）**：插入本笔捐款后，只点查活动、捐款人、本笔捐款三个状态行，
  按 `min(个人上限余量, 赞助总额余量, 本笔捐款 − 本笔已拨)` 计算本笔待拨，
  至多插入一条待拨行；不扫描任何历史待拨/捐款明细。
- **退款补位**：作废旧捐款的待拨行（已拨保留、继续占用两类额度），随后按
  `donation.id` 顺序扫描该活动**后续**未退款捐款贪心补位（含跨项目）。
  补位只增加已有待拨行的金额（`UPDATE` 原行、**沿用原 allocation.id**）或插入新行，
  从不删除重建已有待拨；`allocation.id` 的 `AUTOINCREMENT` 保证新 id 不与历史相撞。
- **并发**：写事务由 `BEGIN IMMEDIATE` + `busy_timeout` 串行化，事务按
  `donation.id` 递增取得，后入事务读到的是前序登记后的最新额度，
  因此并发登记天然按入账顺序共用个人上限与赞助总额。
- **原子性**：登记/退款任一步骤写入失败，整个事务回滚，捐款记录、待拨行与
  四类额度列一起回到操作前状态。
- **存量库原地升级**：以 `PRAGMA user_version` 识别旧库（v0），在一个写事务内
  `ALTER TABLE` 追加额度列、按现有 `allocation` 聚合回填、建立部分唯一索引
  （一笔捐款至多一条 pending 待拨），升级后版本号置 1；旧待拨 `allocation.id`
  原样保留，无需导库。

> 旧的「全量重算」引擎仅保留在 `benchmark/bench_registration.py` 中作为基准对照，
> 应用运行路径不再引用。

登记路径的 SQL 全部是点查（`EXPLAIN QUERY PLAN` 实测）：
活动 / 捐款人 / 捐款走 `INTEGER PRIMARY KEY` 行键点查，本笔待拨走
`idx_allocation_donation(donation_id, status)` 索引点查，无任何全表扫描；
退款补位对后续捐款的遍历走 `idx_donation_order(campaign_id, id)` 范围扫描。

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
| POST | `/campaigns/{id}/donations` | 登记一笔捐款（整数分，>0），O(1) 增量计算本笔待拨 |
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

## 五、自测与基准

```bash
# 端到端自测（FastAPI TestClient + 临时 SQLite 库）
python3 tests/run_tests.py

# 登记开销基准：旧全量重算引擎 vs 新增量引擎（可传规模参数）
python3 benchmark/bench_registration.py 100 1000 10000
```

自测不依赖 pytest，共 127 项断言，覆盖：
示例播种、登记顺序配捐、少配/不配、跨项目补位（含已有待拨在原行原地增额、id 不变）、
已拨在退款后仍占两类额度、
部分已拨后重算的不变量（待拨+已拨 ≤ 捐款金额）、旧单/篡改金额/重复 id 整单退回、
20 并发写无锁错误、整数分校验、404/409 与 /docs 可用性，以及 v2 新增：

- **存量 v0 库原地升级**：加列、聚合回填（含多活动各自独立）、旧 `allocation.id` 保留，
  升级后增量登记衔接正确；病态库（同捐款两条待拨）升级失败时整事务回滚、库保持 v0；
- **登记读行数恒定**：历史 10 笔与 1000 笔时，一次登记都只发起 1 条 allocation 点查、读到 ≤1 行；
- **写入失败整体回滚**：故障注入下登记/退款失败后无捐款、无待拨残留，额度列不变；
- **30 线程登记+退款混合并发**：全部成功，活动占用 ≤ 赞助总额、个人占用 ≤ 个人上限、
  每笔捐款至多一条待拨、额度列与 allocation 明细交叉一致；
- **40 线程高并发登记结果 == 独立串行贪心**：按最终入账顺序逐笔重算，与库内配捐完全一致。

基准脚本在独立临时库上对同一捐款序列跑两种引擎，输出总耗时、单笔耗时、
单笔 SQL 条数与加速比，并断言两引擎待拨明细逐笔等价。

本机实测（SQLite 3.40.1，单笔捐款 1000 分，预算与个人上限给足以保证每笔都配捐）：

| 历史规模 N | 旧单笔耗时 | 旧末笔 SQL 条数 | 新单笔耗时 | 新每笔 SQL 条数 | 加速比 |
| --- | --- | --- | --- | --- | --- |
| 100 | 4.45 ms | 160 | 1.12 ms | 16 | 4.0× |
| 1,000 | 21.29 ms | 1,060 | 0.79 ms | 16 | 26.8× |
| 2,000 | 40.21 ms | 2,060 | 0.81 ms | 16 | 49.7× |
| 5,000 | 100.72 ms | 5,060 | 0.81 ms | 16 | 124.6× |
| 10,000 | 202.54 ms | 10,060 | 0.80 ms | 16 | 254.6× |

旧引擎单笔耗时与 SQL 条数都随 N 线性增长（整序列 O(N²)）；新引擎单笔稳定在
约 0.8ms、恒定 16 条 SQL（整序列 O(N)），各规模下两引擎配捐明细逐笔等价。

## 六、数据模型

- `campaign` 活动（赞助总额；`pending_amount` / `disbursed_amount` 两类额度占用）
- `donor` 捐款人（个人上限，活动内姓名唯一；含两类额度占用，跨项目共用）
- `project` 项目（含两类额度占用）
- `donation` 捐款（金额、退款标记与退款时间；含本笔两类额度占用）
- `donation_refund` 退款流水（整笔）
- `allocation` 配捐明细（`pending` 待拨 / `disbursed` 已拨；部分唯一索引保证
  一笔捐款至多一条 pending 行，补位走 UPDATE 保留原 id）
- `disbursement` / `disbursement_item` 拨付单据及其明细（审计留存）
- `PRAGMA user_version = 1` 标记增量配捐 schema；0 为待升级的旧库
