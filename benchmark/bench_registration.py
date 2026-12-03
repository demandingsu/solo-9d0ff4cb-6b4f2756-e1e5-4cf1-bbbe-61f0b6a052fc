"""登记开销基准：旧「全量重算」引擎 vs 新「增量」引擎。

用法：
    PYTHONPATH=/workspace .venv/bin/python benchmark/bench_registration.py
    PYTHONPATH=/workspace .venv/bin/python benchmark/bench_registration.py 100 1000 10000

脚本在独立临时目录内生成两种引擎各自的 SQLite 库（互不覆盖），对同一组
捐款序列分别计时，并断言两引擎产出的待拨明细逐笔等价。旧引擎完整内联在
本文件中，仅用于基准对照，应用运行路径不引用它。

对照指标（每个规模各跑一次完整登记序列）：
- 总耗时与单笔平均耗时；
- 单笔登记执行的 SQL 语句条数（旧引擎随 N 线性增长，新引擎恒定）；
- 待拨明细逐笔一致性（donation_id -> amount 完全相同）。
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import services  # noqa: E402
from app.database import SCHEMA_STATEMENTS, connect, init_schema  # noqa: E402

SCALES = [int(x) for x in sys.argv[1:]] or [100, 1_000, 10_000]
BUDGET = 1_000_000_000  # 预算给足，保证每笔都能配捐（放大旧引擎的重算工作量）
DONOR_CAP = 1_000_000_000
DONATION_AMOUNT = 1_000
WARMUP = 50


# ---------------------------------------------------------------- 旧引擎（v0 复刻）


def _legacy_recompute(conn: sqlite3.Connection, campaign_id: int) -> None:
    """旧实现：删除活动全部 pending，按登记顺序全量重建（复刻自改造前 services）。"""
    total_budget = conn.execute(
        "SELECT total_budget FROM campaign WHERE id=?", (campaign_id,)
    ).fetchone()[0]
    used_global = conn.execute(
        "SELECT COALESCE(SUM(amount),0) FROM allocation "
        "WHERE campaign_id=? AND status='disbursed'",
        (campaign_id,),
    ).fetchone()[0]
    donor_used: dict[int, int] = {}
    for row in conn.execute(
        "SELECT d.donor_id, COALESCE(SUM(a.amount),0) AS s FROM allocation a "
        "JOIN donation d ON d.id=a.donation_id "
        "WHERE a.campaign_id=? AND a.status='disbursed' GROUP BY d.donor_id",
        (campaign_id,),
    ):
        donor_used[row[0]] = row[1]
    donation_disbursed: dict[int, int] = {}
    for row in conn.execute(
        "SELECT donation_id, COALESCE(SUM(amount),0) FROM allocation "
        "WHERE campaign_id=? AND status='disbursed' GROUP BY donation_id",
        (campaign_id,),
    ):
        donation_disbursed[row[0]] = row[1]
    conn.execute(
        "DELETE FROM allocation WHERE campaign_id=? AND status='pending'",
        (campaign_id,),
    )
    caps = {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT id, personal_cap FROM donor WHERE campaign_id=?", (campaign_id,)
        )
    }
    donations = conn.execute(
        "SELECT id, donor_id, project_id, amount FROM donation "
        "WHERE campaign_id=? AND refunded=0 ORDER BY id ASC",
        (campaign_id,),
    ).fetchall()
    remaining = total_budget - used_global
    for did, donor_id, project_id, amount in donations:
        room_personal = caps[donor_id] - donor_used.get(donor_id, 0)
        room_donation = amount - donation_disbursed.get(did, 0)
        alloc = min(room_personal, remaining, room_donation)
        if alloc <= 0:
            continue
        conn.execute(
            "INSERT INTO allocation (campaign_id, donation_id, project_id, amount, status) "
            "VALUES (?,?,?,?,'pending')",
            (campaign_id, did, project_id, alloc),
        )
        donor_used[donor_id] = donor_used.get(donor_id, 0) + alloc
        remaining -= alloc


def _legacy_register(conn: sqlite3.Connection, campaign_id: int, donor_id: int, project_id: int) -> int:
    conn.execute("BEGIN IMMEDIATE")
    cur = conn.execute(
        "INSERT INTO donation (campaign_id, donor_id, project_id, amount) VALUES (?,?,?,?)",
        (campaign_id, donor_id, project_id, DONATION_AMOUNT),
    )
    did = cur.lastrowid
    _legacy_recompute(conn, campaign_id)
    conn.execute("COMMIT")
    return did


# ---------------------------------------------------------------- 库构造与计数


class _CountingConn:
    """统计每次 create_donation / 旧登记期间执行的 SQL 语句条数。"""

    def __init__(self, real: sqlite3.Connection):
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "stmts", 0)

    def execute(self, sql, params=()):
        real = object.__getattribute__(self, "_real")
        object.__setattr__(self, "stmts", object.__getattribute__(self, "stmts") + 1)
        return real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_real"), name)


def _new_db(path: str) -> sqlite3.Connection:
    os.environ["MATCH_DB_PATH"] = path
    conn = connect()
    init_schema(conn)
    return conn


def _seed_base(conn: sqlite3.Connection) -> tuple[int, int, int]:
    cur = conn.execute(
        "INSERT INTO campaign (name, total_budget) VALUES (?, ?)",
        (f"基准-{os.path.basename(conn.execute('PRAGMA database_list').fetchone()[2])}", BUDGET),
    )
    cid = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO donor (campaign_id, name, personal_cap) VALUES (?, '基准大户', ?)",
        (cid, DONOR_CAP),
    )
    donor_id = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO project (campaign_id, name) VALUES (?, '基准项目')", (cid,)
    )
    project_id = cur.lastrowid
    conn.commit()
    return cid, donor_id, project_id


def _pending_by_donation(conn: sqlite3.Connection, cid: int) -> dict[int, int]:
    return {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT donation_id, amount FROM allocation "
            "WHERE campaign_id=? AND status='pending' ORDER BY donation_id",
            (cid,),
        )
    }


def run_scale(n: int) -> dict:
    workdir = tempfile.mkdtemp(prefix="bench-")
    old_path = os.path.join(workdir, "legacy.db")
    new_path = os.path.join(workdir, "incremental.db")

    old_conn = _new_db(old_path)
    cid_o, donor_o, proj_o = _seed_base(old_conn)
    new_conn = _new_db(new_path)
    cid_n, donor_n, proj_n = _seed_base(new_conn)

    # 预热，摊薄首次连接/计划缓存影响
    for _ in range(WARMUP):
        _legacy_register(old_conn, cid_o, donor_o, proj_o)
        services.create_donation(new_conn, cid_n, donor_n, proj_n, DONATION_AMOUNT)

    # ---- 旧引擎：再登记 n 笔，全量重算
    old_counter = _CountingConn(old_conn)
    t0 = time.perf_counter()
    for _ in range(n):
        before = old_counter.stmts
        _legacy_register(old_counter, cid_o, donor_o, proj_o)
        stmts_last = old_counter.stmts - before
    old_total = time.perf_counter() - t0
    old_stmts_final = stmts_last  # 最后一笔（规模最大时）的语句数

    # ---- 新引擎：同序列 n 笔，增量登记
    new_counter = _CountingConn(new_conn)
    t0 = time.perf_counter()
    for _ in range(n):
        before = new_counter.stmts
        services.create_donation(new_counter, cid_n, donor_n, proj_n, DONATION_AMOUNT)
        new_stmts_last = new_counter.stmts - before
    new_total = time.perf_counter() - t0

    # ---- 等价性：两库待拨明细逐笔一致（都含预热的 WARMUP 笔）
    old_map = _pending_by_donation(old_conn, cid_o)
    new_map = _pending_by_donation(new_conn, cid_n)
    equivalent = old_map == new_map

    old_conn.close()
    new_conn.close()
    return {
        "n": n,
        "old_total_ms": old_total * 1000,
        "old_per_reg_us": old_total / n * 1_000_000,
        "old_stmts_last": old_stmts_final,
        "new_total_ms": new_total * 1000,
        "new_per_reg_us": new_total / n * 1_000_000,
        "new_stmts_last": new_stmts_last,
        "speedup": old_total / new_total if new_total else float("inf"),
        "equivalent": equivalent,
        "alloc_rows": len(new_map),
    }


def main() -> int:
    print(f"SQLite {sqlite3.sqlite_version}  预热 {WARMUP} 笔/引擎  单笔捐款 {DONATION_AMOUNT} 分")
    print(
        f"{'规模 N':>8} | {'旧总耗时(ms)':>13} {'旧单笔(us)':>11} {'旧末笔SQL':>9} | "
        f"{'新总耗时(ms)':>13} {'新单笔(us)':>11} {'新每笔SQL':>9} | {'加速比':>7} 等价"
    )
    print("-" * 112)
    all_ok = True
    for n in SCALES:
        r = run_scale(n)
        all_ok &= r["equivalent"]
        print(
            f"{r['n']:>8} | {r['old_total_ms']:>13.2f} {r['old_per_reg_us']:>11.1f} "
            f"{r['old_stmts_last']:>9} | {r['new_total_ms']:>13.2f} {r['new_per_reg_us']:>11.1f} "
            f"{r['new_stmts_last']:>9} | {r['speedup']:>6.1f}x "
            f"{'OK' if r['equivalent'] else 'MISMATCH'}"
        )
    print("-" * 112)
    print("旧末笔 SQL 随 N 增长（全量重算扫描全部历史捐款）；新每笔 SQL 恒定（只点查本笔状态行）。")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
