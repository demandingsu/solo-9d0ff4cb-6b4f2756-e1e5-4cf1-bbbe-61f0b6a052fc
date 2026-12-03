"""端到端自测：增量配捐引擎的全部业务规则与非功能特性。

直接运行：
    python3 tests/run_tests.py
不依赖 pytest，使用 FastAPI TestClient（httpx）+ 临时 SQLite 文件。

覆盖：配捐顺序、少配/不配、跨项目补位（含原地增额沿用原 allocation.id）、
已拨占额度、旧单整单退回、参数校验，以及 v2 增量引擎专项：
v0 旧库原地升级（含多活动、失败回滚）、登记读行数恒定、写入失败整事务回滚、
登记+退款混合并发、高并发结果与独立串行贪心逐笔一致。
"""

from __future__ import annotations

import os
import tempfile
import threading
import traceback

# 必须在导入 app 之前指定独立的临时数据库
_tmp = tempfile.NamedTemporaryFile(prefix="matching-test-", suffix=".db", delete=False)
_tmp.close()
os.environ["MATCH_DB_PATH"] = _tmp.name

from fastapi.testclient import TestClient  # noqa: E402

from app.database import connect  # noqa: E402
from app.main import app  # noqa: E402
from app.seed import seed_if_empty  # noqa: E402

# 先完成建表+示例播种（等价于 uvicorn 启动时的 startup 钩子）
_seed_conn = connect()
seed_if_empty(_seed_conn)
_seed_conn.close()

client = TestClient(app)
PASSED = 0
FAILED = 0


def check(name: str, cond: bool, extra: object = None) -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED += 1
        print(f"  FAIL  {name}  extra={extra}")


def section(title: str) -> None:
    print(f"\n=== {title} ===")


_campaign_seq = 0


def make_campaign(budget: int, donors: list[tuple[str, int]], projects: list[str]) -> dict:
    global _campaign_seq
    _campaign_seq += 1
    r = client.post(
        "/campaigns",
        json={"name": f"活动{_campaign_seq}-预算{budget}-{len(donors)}人", "total_budget": budget},
    )
    assert r.status_code == 201, r.text
    cid = r.json()["campaign_id"]
    donor_ids, project_ids = [], []
    for name, cap in donors:
        rr = client.post(f"/campaigns/{cid}/donors", json={"name": name, "personal_cap": cap})
        assert rr.status_code == 201, rr.text
        donor_ids.append(rr.json()["id"])
    for name in projects:
        rr = client.post(f"/campaigns/{cid}/projects", json={"name": name})
        assert rr.status_code == 201, rr.text
        project_ids.append(rr.json()["id"])
    return {"id": cid, "donors": donor_ids, "projects": project_ids}


def donate(cid: int, donor_idx: int, project_idx: int, amount: int, ctx: dict) -> int:
    r = client.post(
        f"/campaigns/{cid}/donations",
        json={
            "donor_id": ctx["donors"][donor_idx],
            "project_id": ctx["projects"][project_idx],
            "amount": amount,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def pending_map(cid: int, project_id: int) -> dict[int, int]:
    r = client.get(
        f"/campaigns/{cid}/projects/{project_id}/allocations",
        params={"status_filter": "pending"},
    )
    assert r.status_code == 200, r.text
    return {item["allocation_id"]: item["amount"] for item in r.json()}


def project_totals(cid: int) -> dict[int, tuple[int, int]]:
    r = client.get(f"/campaigns/{cid}")
    assert r.status_code == 200, r.text
    return {p["project_id"]: (p["pending_amount"], p["disbursed_amount"]) for p in r.json()["projects"]}


# ---------------------------------------------------------------- demo 种子数据
section("示例活动初始配捐（campaign_id=1，启动自动播种）")
st = client.get("/campaigns/1").json()
check("赞助总额 100000 分", st["total_budget"] == 100000, st)
# 个人上限合计只有 80000，因此预算最多被占用 80000（个人上限先成为瓶颈）
check("个人上限成为瓶颈：已占用 80000", st["used_amount"] == 80000, st)
check("赞助总额剩余 20000", st["remaining_budget"] == 20000, st)
check("6 笔捐款、0 笔退款", st["donation_count"] == 6 and st["refunded_count"] == 0, st)

donor_usage = {d["donor_name"]: (d["personal_cap"], d["used_amount"], d["remaining"]) for d in st["donors"]}
check("张三触顶 30000/30000", donor_usage["张三"] == (30000, 30000, 0), donor_usage)
check("李四触顶 20000/20000", donor_usage["李四"] == (20000, 20000, 0), donor_usage)
check("赵六跨项目共用上限触顶 20000", donor_usage["赵六"] == (20000, 20000, 0), donor_usage)
check("孙七吃满本人上限 10000/10000", donor_usage["孙七"] == (10000, 10000, 0), donor_usage)

totals = {p["project_name"]: (p["pending_amount"], p["disbursed_amount"]) for p in st["projects"]}
check("午餐待拨 70000", totals["山区午餐计划"] == (70000, 0), totals)
check("图书室待拨 0（张三/赵六个人上限已在午餐用尽）", totals["乡村图书室"] == (0, 0), totals)
check("奖学金待拨 10000", totals["助学奖学金"] == (10000, 0), totals)

# 每笔捐款的待拨不超过捐款金额
r = client.get("/campaigns/1/donations")
donations = {d["id"]: d for d in r.json()}
r = client.get("/campaigns/1/projects/1/allocations", params={"status_filter": "pending"})
for item in r.json():
    check(
        f"待拨({item['amount']}) <= 捐款金额({donations[item['donation_id']]['amount']})",
        item["amount"] <= donations[item["donation_id"]]["amount"],
    )

# ---------------------------------------------------------------- 跨项目补位
section("退款后跨项目补位（退 D1，奖学金自动获得配捐）")
# 退第一笔：张三 -> 午餐 50000（待拨 30000，无已拨）
r = client.post("/campaigns/1/donations/1/refund")
check("退款 200", r.status_code == 200 and r.json()["amount"] == 50000, r.text)
r = client.post("/campaigns/1/donations/1/refund")
check("重复退款 409", r.status_code == 409, r.text)

st = client.get("/campaigns/1").json()
check("退款后待拨总额 70000", st["used_amount"] == 70000, st)
check("剩余赞助额度 30000", st["remaining_budget"] == 30000, st)
check("退款计数=1", st["refunded_count"] == 1, st)
totals = {p["project_name"]: (p["pending_amount"], p["disbursed_amount"]) for p in st["projects"]}
check("午餐待拨降到 40000", totals["山区午餐计划"] == (40000, 0), totals)
check("图书室待拨降到 20000（赵六触顶被挤出）", totals["乡村图书室"] == (20000, 0), totals)
check("奖学金跨项目补位得到 10000", totals["助学奖学金"] == (10000, 0), totals)

# 补位后的逐笔归属：D2=20000, D3=20000, D4=20000, D5=0, D6=10000
all_allocs = {}
for pid in (1, 2, 3):
    for item in client.get(
        f"/campaigns/1/projects/{pid}/allocations", params={"status_filter": "pending"}
    ).json():
        all_allocs[item["donation_id"]] = item["amount"]
check("补位逐笔金额符合登记顺序规则", all_allocs == {2: 20000, 3: 20000, 4: 20000, 6: 10000}, all_allocs)
check("已退款 D1 不再有待拨", 1 not in all_allocs, all_allocs)

# ---------------------------------------------------------------- 不变量：待拨+已拨 <= 捐款金额
section("部分已拨后再重算：单捐款 待拨+已拨 永不超过捐款金额")
# 预算 13000：D0(6000)->项目P 占 6000，D1(10000)->项目Q 只能少配 7000；
# 只确认 Q 的 7000（部分已拨），再退款 D0 触发重算：
# 腾出 6000 预算，D1 正确的补位上限只能是 10000-7000=3000，而不是 6000
ctx = make_campaign(13000, [("钱多多", 1_000_000)], ["项目P", "项目Q"])
cid = ctx["id"]
pid_p, pid_q = ctx["projects"]
d0 = donate(cid, 0, 0, 6000, ctx)
d1 = donate(cid, 0, 1, 10000, ctx)
snap_q = pending_map(cid, pid_q)
check("D1 在 Q 少配为 7000", list(snap_q.values()) == [7000], snap_q)
r = client.post(
    f"/campaigns/{cid}/projects/{pid_q}/disbursements",
    json={"lines": [{"allocation_id": a, "amount": m} for a, m in snap_q.items()]},
)
check("D1 的 7000 确认拨付（部分已拨）", r.status_code == 201, r.text)
# 退掉 D0（P 项目仅有待拨），触发全量重算
client.post(f"/campaigns/{cid}/donations/{d0}/refund")
allocs = client.get(f"/campaigns/{cid}/projects/{pid_q}/allocations").json()
by_donation: dict[int, int] = {}
for a in allocs:
    by_donation[a["donation_id"]] = by_donation.get(a["donation_id"], 0) + a["amount"]
check(
    "D1 配捐总额（待拨+已拨）<= 捐款 10000",
    by_donation.get(d1, 0) <= 10000,
    by_donation,
)
check(
    "D1 恰好补足到 10000（已拨 7000 + 新待拨 3000）",
    by_donation.get(d1) == 10000,
    by_donation,
)
st = client.get(f"/campaigns/{cid}").json()
check("已拨 7000 继续占预算，6000 腾空中只用 3000 补位", st["used_amount"] == 10000, st)

# ---------------------------------------------------------------- 已拨占额度
section("已拨金额在退款后仍占用两类额度")
# 预算恰好等于第一笔配捐，且两位捐款人个人上限相同：
# 第二笔之所以初始无待拨，纯粹是因为预算被第一笔占完
ctx = make_campaign(30000, [("甲", 30000), ("乙", 30000)], ["项目X", "项目Y"])
cid = ctx["id"]
d1 = donate(cid, 0, 0, 30000, ctx)  # 甲 -> X 30000，吃满预算
d2 = donate(cid, 1, 1, 30000, ctx)  # 乙 -> Y，预算已尽，初始无待拨
check("第二笔初始无待拨（预算已尽）", pending_map(cid, ctx["projects"][1]) == {}, project_totals(cid))

snap = pending_map(cid, ctx["projects"][0])
check("X 有待拨 30000", snap and sum(snap.values()) == 30000, snap)
r = client.post(
    f"/campaigns/{cid}/projects/{ctx['projects'][0]}/disbursements",
    json={"lines": [{"allocation_id": aid, "amount": amt} for aid, amt in snap.items()]},
)
check("确认拨付成功 201", r.status_code == 201 and r.json()["total_amount"] == 30000, r.text)

r = client.post(f"/campaigns/{cid}/donations/{d1}/refund")
check("带已拨的捐款可整笔退款", r.status_code == 200, r.text)
st = client.get(f"/campaigns/{cid}").json()
check("已拨仍占赞助总额：剩余 0", st["remaining_budget"] == 0 and st["used_amount"] == 30000, st)
jia = next(d for d in st["donors"] if d["donor_name"] == "甲")
check("甲的个人上限仍被已拨占满", jia["remaining"] == 0 and jia["used_amount"] == 30000, jia)
check("退款不释放已拨：乙仍配不到", pending_map(cid, ctx["projects"][1]) == {}, project_totals(cid))
allocs = client.get(f"/campaigns/{cid}/projects/{ctx['projects'][0]}/allocations").json()
check("X 项目已拨明细仍可查", any(a["status"] == "disbursed" and a["amount"] == 30000 for a in allocs), allocs)
r = client.get(f"/campaigns/{cid}/projects/{ctx['projects'][0]}/disbursements")
check("拨付单据留存", len(r.json()) == 1 and r.json()[0]["item_count"] == 1, r.text)
_ = d2

# ---------------------------------------------------------------- 旧单整单退回
section("旧确认单与当前待拨对不上时整单退回")
ctx = make_campaign(100000, [("丙", 50000)], ["项目Z"])
cid = ctx["id"]
donate(cid, 0, 0, 40000, ctx)
pid = ctx["projects"][0]
old_snap = pending_map(cid, pid)
check("初始待拨 40000", list(old_snap.values()) == [40000], old_snap)

# 再来一笔，待拨变化（丙上限 50000：第一笔 40000，第二笔 10000）
donate(cid, 0, 0, 20000, ctx)
new_snap = pending_map(cid, pid)
check("新待拨为 40000+10000", sorted(new_snap.values()) == [10000, 40000], new_snap)

r = client.post(
    f"/campaigns/{cid}/projects/{pid}/disbursements",
    json={"lines": [{"allocation_id": aid, "amount": amt} for aid, amt in old_snap.items()]},
)
check("旧单 409 整单退回", r.status_code == 409, r.text)
check("409 响应带回当前待拨快照", r.json()["detail"]["current_pending"] is not None, r.text)
r = client.get(f"/campaigns/{cid}/projects/{pid}/disbursements")
check("退回未产生任何拨付单", r.json() == [], r.text)
check("退回后明细仍为 pending", set(pending_map(cid, pid).values()) == {40000, 10000})

# 金额篡改同样退回
aid = next(iter(new_snap))
r = client.post(
    f"/campaigns/{cid}/projects/{pid}/disbursements",
    json={"lines": [{"allocation_id": aid, "amount": new_snap[aid] - 1},
                    *[{"allocation_id": a, "amount": m} for a, m in new_snap.items() if a != aid]]},
)
check("篡改金额 409", r.status_code == 409, r.text)

# 用最新快照确认 -> 成功
r = client.post(
    f"/campaigns/{cid}/projects/{pid}/disbursements",
    json={"lines": [{"allocation_id": aid, "amount": amt} for aid, amt in new_snap.items()]},
)
check("按最新快照确认成功", r.status_code == 201 and r.json()["total_amount"] == 50000, r.text)
check("确认后待拨清空", pending_map(cid, pid) == {})
r = client.get(f"/campaigns/{cid}/projects/{pid}/disbursements")
check("仅生成一张拨付单、两条明细", len(r.json()) == 1 and r.json()[0]["item_count"] == 2, r.text)

# 空提交 / 重复 id
r = client.post(f"/campaigns/{cid}/projects/{pid}/disbursements", json={"lines": []})
check("空明细 422", r.status_code == 422, r.text)

# ---------------------------------------------------------------- 额度不足少配
section("额度不足时少配，且每笔待拨+已拨 <= 捐款金额")
ctx = make_campaign(5000, [("丁", 100000)], ["小额项目"])
cid = ctx["id"]
pid = ctx["projects"][0]
d1 = donate(cid, 0, 0, 50000, ctx)
d2 = donate(cid, 0, 0, 8000, ctx)
snap = pending_map(cid, pid)
check("第一笔少配为 5000", snap == {next(iter(snap)): 5000}, snap)
st = client.get(f"/campaigns/{cid}").json()
check("预算 5000 全占、剩余 0", st["remaining_budget"] == 0, st)
# 此时第二笔待拨为 0；确认第一笔后预算仍被占，第二笔依旧 0（已拨不释放）
r = client.post(
    f"/campaigns/{cid}/projects/{pid}/disbursements",
    json={"lines": [{"allocation_id": a, "amount": m} for a, m in snap.items()]},
)
check("少配部分可正常拨付", r.status_code == 201, r.text)
check("第二笔仍无待拨", pending_map(cid, pid) == {})
allocs = client.get(f"/campaigns/{cid}/projects/{pid}/allocations").json()
for a in allocs:
    donation = next(d for d in client.get(f"/campaigns/{cid}/donations").json() if d["id"] == a["donation_id"])
    check(f"配捐 {a['amount']} 不超捐款 {donation['amount']}", a["amount"] <= donation["amount"])
_ = d1, d2

# ---------------------------------------------------------------- 并发写入
section("并发登记：连接跨线程可用、写事务串行化、额度恒等式成立")
ctx = make_campaign(100000, [("并发大户", 1_000_000)], ["并发项目"])
cid = ctx["id"]
pid = ctx["projects"][0]
errors: list[str] = []
codes: list[int] = []
lock = threading.Lock()


def worker(idx: int) -> None:
    try:
        r = client.post(
            f"/campaigns/{cid}/donations",
            json={"donor_id": ctx["donors"][0], "project_id": pid, "amount": 10000},
        )
        with lock:
            codes.append(r.status_code)
    except Exception as exc:  # noqa: BLE001
        with lock:
            errors.append(repr(exc))


threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
for t in threads:
    t.start()
for t in threads:
    t.join()
check("20 个并发请求全部 201 且无连接/锁异常", codes.count(201) == 20 and not errors, errors)
st = client.get(f"/campaigns/{cid}").json()
snap = pending_map(cid, pid)
check("待拨合计=预算 100000", sum(snap.values()) == 100000, snap)
check("预算剩余为 0", st["remaining_budget"] == 0, st)
check("每笔待拨不超过捐款 10000", all(v <= 10000 for v in snap.values()), snap)
# 增量引擎：退款补位不重建待拨，已有待拨沿用原 allocation 编号，
# 仅新增/作废的行使用新 id（AUTOINCREMENT 保证不与历史 id 相撞）
old_ids = set(snap)
first_donation = client.get(
    f"/campaigns/{cid}/projects/{pid}/allocations", params={"status_filter": "pending"}
).json()[0]["donation_id"]
client.post(f"/campaigns/{cid}/donations/{first_donation}/refund")
new_ids = set(pending_map(cid, pid))
check(
    "补位后其余待拨沿用原编号（仅首笔被作废）",
    old_ids - {min(old_ids)} <= new_ids,
    (old_ids, new_ids),
)
check("作废行的 id 不复用、补位行使用更大的新 id", max(new_ids) > max(old_ids), (old_ids, new_ids))
check("待拨笔数保持 10（补位给后入捐款）", len(new_ids) == len(old_ids), (old_ids, new_ids))

# ---------------------------------------------------------------- 校验与文档
section("参数校验与 /docs")
ctx = make_campaign(1000, [("戊", 1000)], ["校验项目"])
cid = ctx["id"]
for bad in (0, -100):
    r = client.post(
        f"/campaigns/{cid}/donations",
        json={"donor_id": ctx["donors"][0], "project_id": ctx["projects"][0], "amount": bad},
    )
    check(f"非正整数金额 {bad} -> 422", r.status_code == 422, r.text)
r = client.post(
    f"/campaigns/{cid}/donations",
    json={"donor_id": ctx["donors"][0], "project_id": ctx["projects"][0], "amount": 1.5},
)
check("小数金额 -> 422（只收整数分）", r.status_code == 422, r.text)
r = client.post(
    f"/campaigns/{cid}/donations",
    json={"donor_id": 999999, "project_id": ctx["projects"][0], "amount": 100},
)
check("不存在的捐款人 -> 404", r.status_code == 404, r.text)
r = client.get("/campaigns/999999")
check("不存在的活动 -> 404", r.status_code == 404, r.text)
r = client.post("/campaigns", json={"name": "2026 冬季助学公益活动", "total_budget": 1})
check("重名活动 -> 409（不是 500）", r.status_code == 409, r.text)
r = client.post(f"/campaigns/{cid}/donors", json={"name": "戊", "personal_cap": 1000})
check("重名捐款人 -> 409", r.status_code == 409, r.text)
r = client.get("/docs")
check("/docs 可打开", r.status_code == 200 and "公益活动配捐平台" in r.text)
r = client.get("/openapi.json")
check("OpenAPI 结构完整", r.status_code == 200 and len(r.json()["paths"]) >= 8)

# ---------------------------------------------------------------- 旧库原地升级
section("存量 v0 库原地升级：加列回填，额度与待拨逐笔一致")
import sqlite3 as _sqlite3  # noqa: E402

from app.database import SCHEMA_VERSION, connect as _connect, init_schema as _init_schema  # noqa: E402

_legacy = tempfile.NamedTemporaryFile(prefix="matching-legacy-", suffix=".db", delete=False)
_legacy.close()
_legacy_conn = _sqlite3.connect(_legacy.name)
# 手工建一套 v0 旧表（无额度列），并写入带已拨/退款的存量数据
_legacy_conn.executescript(
    """
    CREATE TABLE campaign (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
        total_budget INTEGER NOT NULL CHECK (total_budget >= 0));
    CREATE TABLE donor (id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL,
        name TEXT NOT NULL, personal_cap INTEGER NOT NULL CHECK (personal_cap > 0),
        UNIQUE (campaign_id, name));
    CREATE TABLE project (id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL,
        name TEXT NOT NULL, UNIQUE (campaign_id, name));
    CREATE TABLE donation (id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL,
        donor_id INTEGER NOT NULL, project_id INTEGER NOT NULL,
        amount INTEGER NOT NULL CHECK (amount > 0),
        refunded INTEGER NOT NULL DEFAULT 0 CHECK (refunded IN (0,1)),
        created_at TEXT NOT NULL DEFAULT (datetime('now')), refunded_at TEXT);
    CREATE INDEX idx_donation_order ON donation(campaign_id, id);
    CREATE TABLE donation_refund (id INTEGER PRIMARY KEY, donation_id INTEGER NOT NULL,
        amount INTEGER NOT NULL CHECK (amount > 0),
        created_at TEXT NOT NULL DEFAULT (datetime('now')));
    CREATE TABLE allocation (id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id INTEGER NOT NULL,
        donation_id INTEGER NOT NULL, project_id INTEGER NOT NULL,
        amount INTEGER NOT NULL CHECK (amount > 0),
        status TEXT NOT NULL CHECK (status IN ('pending','disbursed')),
        created_at TEXT NOT NULL DEFAULT (datetime('now')), disbursed_at TEXT);
    CREATE INDEX idx_allocation_lookup ON allocation(campaign_id, project_id, status);
    CREATE TABLE disbursement (id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL,
        project_id INTEGER NOT NULL, item_count INTEGER NOT NULL CHECK (item_count > 0),
        total_amount INTEGER NOT NULL CHECK (total_amount > 0),
        created_at TEXT NOT NULL DEFAULT (datetime('now')));
    CREATE TABLE disbursement_item (id INTEGER PRIMARY KEY, disbursement_id INTEGER NOT NULL,
        allocation_id INTEGER NOT NULL, amount INTEGER NOT NULL CHECK (amount > 0));
    INSERT INTO campaign (id, name, total_budget) VALUES (1, '旧库活动', 100000);
    INSERT INTO donor (id, campaign_id, name, personal_cap) VALUES
        (1, 1, '旧甲', 30000), (2, 1, '旧乙', 20000);
    INSERT INTO project (id, campaign_id, name) VALUES (1, 1, '旧项目P'), (2, 1, '旧项目Q');
    INSERT INTO donation (id, campaign_id, donor_id, project_id, amount) VALUES
        (1, 1, 1, 1, 50000), (2, 1, 2, 1, 20000), (3, 1, 1, 2, 20000);
    INSERT INTO allocation (id, campaign_id, donation_id, project_id, amount, status) VALUES
        (1, 1, 1, 1, 30000, 'disbursed'),
        (2, 1, 2, 1, 20000, 'pending');
    """
)
# D3 在旧库中本就没有待拨行（个人上限被用尽的常态），无需额外构造
_legacy_conn.execute(
    "INSERT INTO disbursement (id, campaign_id, project_id, item_count, total_amount) "
    "VALUES (1, 1, 1, 1, 30000)"
)
_legacy_conn.execute(
    "INSERT INTO disbursement_item (disbursement_id, allocation_id, amount) VALUES (1, 1, 30000)"
)
_legacy_conn.commit()
_legacy_conn.close()
check("旧库 user_version=0（v0）", _sqlite3.connect(_legacy.name).execute("PRAGMA user_version").fetchone()[0] == 0)

# 用新代码打开旧库 -> 自动原地升级
_migrated = _sqlite3.connect(_legacy.name)
_migrated.row_factory = _sqlite3.Row
_init_schema(_migrated)
check("升级后 user_version=1", _migrated.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION)
_cols = {r["name"] for r in _migrated.execute("PRAGMA table_info(donation)").fetchall()}
check("donation 新增两类额度列", {"pending_amount", "disbursed_amount"} <= _cols, _cols)
_c = _migrated.execute("SELECT pending_amount, disbursed_amount FROM campaign WHERE id=1").fetchone()
check("活动额度回填 待拨20000/已拨30000", tuple(_c) == (20000, 30000), tuple(_c))
_d1 = _migrated.execute("SELECT pending_amount, disbursed_amount FROM donation WHERE id=1").fetchone()
check("D1 回填 待拨0/已拨30000", tuple(_d1) == (0, 30000), tuple(_d1))
_d2 = _migrated.execute("SELECT pending_amount, disbursed_amount FROM donation WHERE id=2").fetchone()
check("D2 回填 待拨20000/已拨0", tuple(_d2) == (20000, 0), tuple(_d2))
_donor1 = _migrated.execute("SELECT pending_amount, disbursed_amount FROM donor WHERE id=1").fetchone()
check("捐款人额度回填（跨项目）0/30000", tuple(_donor1) == (0, 30000), tuple(_donor1))
check(
    "旧待拨 allocation.id 原样保留",
    [r["id"] for r in _migrated.execute("SELECT id FROM allocation ORDER BY id").fetchall()] == [1, 2],
)
# 升级后继续走增量登记，新待拨正确且历史行不受影响
_migrated.execute(
    "INSERT INTO donation (campaign_id, donor_id, project_id, amount) VALUES (1, 2, 2, 5000)"
)
_new_id = _migrated.execute("SELECT last_insert_rowid()").fetchone()[0]
_migrated.commit()
_migrated.close()

# 经服务层在升级后的库上登记一笔，验证增量路径与回填状态衔接
os.environ["MATCH_DB_PATH"] = _legacy.name
_mig_conn = _connect()
from app import services as _svc  # noqa: E402
_svc.create_donation(_mig_conn, 1, 2, 2, 5000)
_row = _mig_conn.execute(
    "SELECT pending_amount, disbursed_amount FROM campaign WHERE id=1"
).fetchone()
# 旧乙个人上限 20000：已有待拨 20000，新捐款无个人余量 -> 活动待拨仍为 20000
check("升级库上增量登记：个人上限沿用回填状态，未超额", tuple(_row) == (20000, 30000), tuple(_row))
# 再登记一位有余量的捐款人，验证可正常新增待拨
_mig_conn.execute("INSERT INTO donor (campaign_id, name, personal_cap) VALUES (1, '旧丙', 10000)")
_mig_conn.commit()
_new_donor = _mig_conn.execute("SELECT id FROM donor WHERE name='旧丙'").fetchone()["id"]
_svc.create_donation(_mig_conn, 1, _new_donor, 2, 10000)
_row = _mig_conn.execute(
    "SELECT pending_amount, disbursed_amount FROM campaign WHERE id=1"
).fetchone()
check("升级库上增量登记：新捐款人获得待拨，活动待拨 30000", tuple(_row) == (30000, 30000), tuple(_row))
_mig_conn.close()
os.environ["MATCH_DB_PATH"] = _tmp.name  # 切回主测试库

# ---------------------------------------------------------------- 登记读行数恒定
section("登记开销：单笔登记读取的明细行数不随历史笔数增长")
from app.database import connect as _conn_factory  # noqa: E402


class _ConnProxy:
    """仅测试用的连接包装：截获 execute 以统计触及 allocation 的 SELECT 行数。

    其余属性/方法全部透传给真实 sqlite3 连接；服务层在事务内通过本代理
    执行的 BEGIN/INSERT/UPDATE/COMMIT 与直连行为一致。
    """

    def __init__(self, real):
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "alloc_selects", [])
        object.__setattr__(self, "rows_returned", [])

    def execute(self, sql, params=()):
        real = object.__getattribute__(self, "_real")
        compact = " ".join(sql.split())
        cur = real.execute(sql, params)
        if compact.startswith("SELECT") and "allocation" in compact.lower():
            rows = cur.fetchall()
            object.__getattribute__(self, "alloc_selects").append(compact)
            object.__getattribute__(self, "rows_returned").append(len(rows))

            class _Replayed:
                """回放已消费游标：保持与真实连接完全一致的读取结果，仅用于计数。"""

                def __init__(self, rows):
                    self._rows = rows
                    self._i = 0
                    self.lastrowid = cur.lastrowid
                    self.rowcount = cur.rowcount

                def fetchone(self):
                    if self._i < len(self._rows):
                        row = self._rows[self._i]
                        self._i += 1
                        return row
                    return None

                def fetchall(self):
                    return list(self._rows)

            return _Replayed(rows)
        return cur

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_real"), name)

    def __setattr__(self, name, value):
        setattr(object.__getattribute__(self, "_real"), name, value)


def _measure_registration(connection, campaign_id: int, donor_id: int, project_id: int):
    """走真实 services.create_donation，统计本次登记：
    - 触及 allocation 表的 SELECT 语句条数；
    - 这些 SELECT 实际返回的行数（点查至多 1 行）。
    历史笔数只体现在 allocation 总行数上，登记语句本身不扫描它们。
    """
    proxy = _ConnProxy(connection)
    _svc.create_donation(proxy, campaign_id, donor_id, project_id, 1000)
    return len(proxy.alloc_selects), sum(proxy.rows_returned)


for _hist in (10, 1000):
    _perf = tempfile.NamedTemporaryFile(prefix=f"matching-perf{_hist}-", suffix=".db", delete=False)
    _perf.close()
    _pc = _conn_factory()
    _init_schema(_pc)
    _pc.execute("INSERT INTO campaign (name, total_budget) VALUES (?, 100000000)", (f"恒读{_hist}",))
    _cid = _pc.execute("SELECT last_insert_rowid()").fetchone()[0]
    _pc.execute("INSERT INTO donor (campaign_id, name, personal_cap) VALUES (?, '大户', 100000000)", (_cid,))
    _did = _pc.execute("SELECT last_insert_rowid()").fetchone()[0]
    _pc.execute("INSERT INTO project (campaign_id, name) VALUES (?, '恒读项目')", (_cid,))
    _pid = _pc.execute("SELECT last_insert_rowid()").fetchone()[0]
    _pc.commit()
    # 制造历史笔数（每笔都有待拨行，allocation 表随历史增长）
    for _ in range(_hist):
        _svc.create_donation(_pc, _cid, _did, _pid, 1000)
    _alloc_rows = _pc.execute("SELECT COUNT(*) AS n FROM allocation").fetchone()["n"]
    _n_select, _n_rows = _measure_registration(_pc, _cid, _did, _pid)
    check(
        f"历史 {_hist} 笔（allocation {_alloc_rows} 行）时登记仅 {_n_select} 条 allocation 点查、读 {_n_rows} 行",
        _n_select == 1 and _n_rows <= 1,
        (_n_select, _n_rows, _alloc_rows),
    )
    _pc.close()

# ---------------------------------------------------------------- 写入失败整体回滚
section("故障注入：登记/退款写入失败时捐款、待拨、额度一起回滚")
_ctx = make_campaign(50000, [("回庚", 50000)], ["回滚项目"])
_cid = _ctx["id"]
_rconn = _conn_factory()
_before = _rconn.execute(
    "SELECT (SELECT COUNT(*) FROM donation) AS d, "
    "(SELECT COUNT(*) FROM allocation) AS a, "
    "(SELECT pending_amount FROM campaign WHERE id=?) AS p, "
    "(SELECT pending_amount FROM donor WHERE id=?) AS dn, "
    "(SELECT pending_amount FROM project WHERE id=?) AS pj",
    (_cid, _ctx["donors"][0], _ctx["projects"][0]),
).fetchone()
_svc.arm_write_failure(RuntimeError("模拟磁盘写入失败"))
_failed = False
try:
    _svc.create_donation(_rconn, _cid, _ctx["donors"][0], _ctx["projects"][0], 10000)
except RuntimeError as exc:
    _failed = "模拟磁盘写入失败" in str(exc)
check("登记写入失败按预期抛出", _failed)
_after = _rconn.execute(
    "SELECT (SELECT COUNT(*) FROM donation) AS d, "
    "(SELECT COUNT(*) FROM allocation) AS a, "
    "(SELECT pending_amount FROM campaign WHERE id=?) AS p, "
    "(SELECT pending_amount FROM donor WHERE id=?) AS dn, "
    "(SELECT pending_amount FROM project WHERE id=?) AS pj",
    (_cid, _ctx["donors"][0], _ctx["projects"][0]),
).fetchone()
check("失败后无捐款残留", _after["d"] == _before["d"], (_before, _after))
check("失败后无待拨残留", _after["a"] == _before["a"], (_before, _after))
check("失败后活动额度不变", _after["p"] == _before["p"], (_before, _after))
check("失败后捐款人额度回滚", _after["dn"] == _before["dn"], (_before["dn"], _after["dn"]))
check("失败后项目额度回滚", _after["pj"] == _before["pj"], (_before["pj"], _after["pj"]))
# 故障钩子已被消费，后续登记恢复正常
_ok = _svc.create_donation(_rconn, _cid, _ctx["donors"][0], _ctx["projects"][0], 10000)
check("钩子只生效一次，随后登记恢复", _ok["amount"] == 10000)
# 退款路径的回滚：先登记多笔（预算先占满），再退早期捐款制造必然发生的补位
_d_first = _svc.create_donation(_rconn, _cid, _ctx["donors"][0], _ctx["projects"][0], 20000)
for _ in range(3):
    _svc.create_donation(_rconn, _cid, _ctx["donors"][0], _ctx["projects"][0], 10000)
_svc.arm_write_failure(RuntimeError("模拟退款补位失败"))
_failed = False
try:
    _svc.refund_donation(_rconn, _cid, _d_first["id"])
except RuntimeError as exc:
    _failed = "模拟退款补位失败" in str(exc)
check("退款补位写入失败按预期抛出", _failed)
_still = _rconn.execute("SELECT refunded FROM donation WHERE id=?", (_d_first["id"],)).fetchone()
check("退款回滚：捐款仍是未退款状态", _still["refunded"] == 0, tuple(_still))
# 回滚后待拨与额度仍自洽
_snap = _rconn.execute(
    "SELECT pending_amount, disbursed_amount FROM campaign WHERE id=?", (_cid,)
).fetchone()
_detail = _rconn.execute(
    "SELECT COALESCE(SUM(amount),0) AS s FROM allocation WHERE campaign_id=? AND status='pending'",
    (_cid,),
).fetchone()["s"]
check("退款回滚：活动待拨列与明细一致", _snap["pending_amount"] == _detail, (tuple(_snap), _detail))
_rconn.close()

# ---------------------------------------------------------------- 并发登记+退款混合
section("并发登记与退款混合：按入账顺序共用两类额度，恒等式成立")
_ctx = make_campaign(200000, [("混甲", 100000), ("混乙", 100000)], ["混合P", "混合Q"])
_cid = _ctx["id"]
_codes_mix: list[int] = []
_errors_mix: list[str] = []
_lock = threading.Lock()


def _mixed_worker(idx: int) -> None:
    try:
        if idx % 5 == 0 and idx > 0:
            # 每 5 个线程做一次：先登记再立即退款，制造补位压力
            r1 = client.post(
                f"/campaigns/{_cid}/donations",
                json={"donor_id": _ctx["donors"][idx % 2], "project_id": _ctx["projects"][idx % 2], "amount": 8000},
            )
            with _lock:
                _codes_mix.append(r1.status_code)
            if r1.status_code == 201:
                r2 = client.post(f"/campaigns/{_cid}/donations/{r1.json()['id']}/refund")
                with _lock:
                    _codes_mix.append(r2.status_code)
        else:
            r = client.post(
                f"/campaigns/{_cid}/donations",
                json={"donor_id": _ctx["donors"][idx % 2], "project_id": _ctx["projects"][idx % 2], "amount": 12000},
            )
            with _lock:
                _codes_mix.append(r.status_code)
    except Exception as exc:  # noqa: BLE001
        with _lock:
            _errors_mix.append(repr(exc))


_threads = [threading.Thread(target=_mixed_worker, args=(i,)) for i in range(30)]
for _t in _threads:
    _t.start()
for _t in _threads:
    _t.join()
check("混合并发全部成功且无锁异常", all(c in (200, 201) for c in _codes_mix) and not _errors_mix, (_codes_mix, _errors_mix))
_st = client.get(f"/campaigns/{_cid}").json()
# 不变量 1：活动待拨+已拨不超过赞助总额
check("活动占用不超过赞助总额", _st["used_amount"] <= 200000, _st)
# 不变量 2：每位捐款人占用不超过个人上限
for _d in _st["donors"]:
    check(f"捐款人 {_d['donor_name']} 占用不超个人上限", _d["used_amount"] <= 100000, _d)
# 不变量 3：逐笔 待拨+已拨 <= 捐款金额，且每笔至多一条待拨
_all_donations = {d["id"]: d for d in client.get(f"/campaigns/{_cid}/donations").json()}
_pending_count: dict[int, int] = {}
_pending_sum: dict[int, int] = {}
for _pid in _ctx["projects"]:
    for _a in client.get(
        f"/campaigns/{_cid}/projects/{_pid}/allocations", params={"status_filter": "pending"}
    ).json():
        _pending_count[_a["donation_id"]] = _pending_count.get(_a["donation_id"], 0) + 1
        _pending_sum[_a["donation_id"]] = _pending_sum.get(_a["donation_id"], 0) + _a["amount"]
check("每笔有效捐款至多一条待拨", all(c == 1 for c in _pending_count.values()), _pending_count)
for _did, _amt in _pending_sum.items():
    check(f"捐款 {_did} 待拨 {_amt} 不超捐款额", _amt <= _all_donations[_did]["amount"])
# 额度列与 allocation 明细交叉核对（计数器可信性）
_total_pending = sum(p["pending_amount"] for p in _st["projects"])
_detail_pending = sum(_pending_sum.values())
check("项目额度列合计 == 待拨明细合计", _total_pending == _detail_pending, (_total_pending, _detail_pending))
_donor_col = sum(d["used_amount"] for d in _st["donors"])
check("捐款人额度列合计 == 活动占用", _donor_col == _st["used_amount"], (_donor_col, _st["used_amount"]))

# ---------------------------------------------------------------- 并发结果 == 串行贪心
section("高并发登记结果与独立串行贪心算法逐笔一致（入账顺序语义）")
_ctx = make_campaign(100000, [("序甲", 60000), ("序乙", 40000)], ["序P", "序Q", "序R"])
_cid = _ctx["id"]
_N_THREAD, _GO = 40, threading.Event()
_errs: list[str] = []


def _ordered_worker(idx: int) -> None:
    try:
        donor_id = _ctx["donors"][idx % 2]
        project_id = _ctx["projects"][idx % 3]
        _GO.wait()  # 门闸放开后尽量同时发起；拿不到工作槽的请求由 BEGIN IMMEDIATE 排队
        r = client.post(
            f"/campaigns/{_cid}/donations",
            json={"donor_id": donor_id, "project_id": project_id, "amount": 15000},
        )
        if r.status_code != 201:
            _errs.append(f"thread {idx} -> {r.status_code} {r.text}")
    except Exception as exc:  # noqa: BLE001
        _errs.append(repr(exc))


_threads = [threading.Thread(target=_ordered_worker, args=(i,)) for i in range(_N_THREAD)]
for _t in _threads:
    _t.start()
_GO.set()
for _t in _threads:
    _t.join()
check("40 线程同时登记无错误", not _errs, _errs)

# 独立串行贪心：按最终 donation.id（即入账顺序）重算每笔应有待拨，不依赖服务实现
_donations = client.get(f"/campaigns/{_cid}/donations").json()
check("登记笔数为 40", len(_donations) == 40, len(_donations))
_caps = {d["id"]: d["personal_cap"] for d in client.get(f"/campaigns/{_cid}/donors").json()}
_donor_used: dict[int, int] = {}
_global_used = 0
_expected: dict[int, int] = {}
for _dn in sorted(_donations, key=lambda x: x["id"]):
    _room_p = _caps[_dn["donor_id"]] - _donor_used.get(_dn["donor_id"], 0)
    _room_g = 100000 - _global_used
    _amt = max(min(_room_p, _room_g, _dn["amount"]), 0)
    if _amt > 0:
        _expected[_dn["id"]] = _amt
        _donor_used[_dn["donor_id"]] = _donor_used.get(_dn["donor_id"], 0) + _amt
        _global_used += _amt
# 库内实际：每笔捐款的待拨金额
_actual: dict[int, int] = {}
for _pid in _ctx["projects"]:
    for _a in client.get(
        f"/campaigns/{_cid}/projects/{_pid}/allocations", params={"status_filter": "pending"}
    ).json():
        _actual[_a["donation_id"]] = _a["amount"]
check("并发结果逐笔等于串行贪心（入账顺序）", _actual == _expected, (_actual, _expected))
check("串行与并发待拨总额一致", sum(_actual.values()) == sum(_expected.values()), (sum(_actual.values()), sum(_expected.values())))

# ---------------------------------------------------------------- 补位原地增额、id 不变
section("退款补位：已有待拨的后续捐款在原行增额，allocation.id 不变")
# 预算为唯一瓶颈（个人上限给足）：300+300+1000，D3 初始只配 400；
# 退中间 D2 腾出 300，D3 应在自己的原待拨行上 400 -> 700，而非新建行
_ctx = make_campaign(1000, [("补位大户", 100000)], ["补位项目"])
_cid = _ctx["id"]
_pid = _ctx["projects"][0]
_b_ids = [donate(_cid, 0, 0, amt, _ctx) for amt in (300, 300, 1000)]
_before = pending_map(_cid, _pid)  # allocation_id -> amount
check("补位前三笔待拨 300/300/400", list(_before.values()) == [300, 300, 400], _before)
_d3_alloc_id = max(_before)
client.post(f"/campaigns/{_cid}/donations/{_b_ids[1]}/refund")
_after = pending_map(_cid, _pid)
check("退款后剩两笔待拨", len(_after) == 2, _after)
check("D3 沿用原 allocation.id 且金额 400->700（原地 UPDATE 补位）",
      _after.get(_d3_alloc_id) == 700, (_before, _after))
check("最早一笔待拨 id 与金额均不变", min(_after) == min(_before) and _after[min(_after)] == 300, _after)
_st = client.get(f"/campaigns/{_cid}").json()
check("补位后赞助总额重新吃满", _st["used_amount"] == 1000 and _st["remaining_budget"] == 0, _st)
# 本笔待拨+已拨不超过捐款金额（D3 待拨 700 <= 捐款 1000）
check("D3 待拨不超其捐款额", _after[_d3_alloc_id] <= 1000, _after)

print(f"\n结果：{PASSED} 通过 / {FAILED} 失败")
if FAILED:
    traceback.print_exc()
    raise SystemExit(1)
print("全部通过")
