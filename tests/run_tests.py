"""端到端自测：配捐顺序、跨项目补位、已拨占额度、旧单整单退回、少配、参数校验。

直接运行：
    python3 tests/run_tests.py
不依赖 pytest，使用 FastAPI TestClient（httpx）+ 临时 SQLite 文件。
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
# 退款后 allocation id 不复用（AUTOINCREMENT）
old_ids = set(snap)
first_donation = client.get(
    f"/campaigns/{cid}/projects/{pid}/allocations", params={"status_filter": "pending"}
).json()[0]["donation_id"]
client.post(f"/campaigns/{cid}/donations/{first_donation}/refund")
new_ids = set(pending_map(cid, pid))
check("重算后待拨 id 全部为新 id、不复用", not (old_ids & new_ids), (old_ids, new_ids))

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

print(f"\n结果：{PASSED} 通过 / {FAILED} 失败")
if FAILED:
    traceback.print_exc()
    raise SystemExit(1)
print("全部通过")
