"""SQLite 连接管理、建表与旧库原地升级。

金额一律使用整数分（INTEGER），应用层不接受小数。
写事务统一使用 BEGIN IMMEDIATE，配合 busy_timeout 串行化并发写入。

增量配捐（schema_version=1）
---------------------------
旧实现（v0）每次登记/退款都删除并重建活动全部待拨，登记开销随历史笔数 O(N) 增长。
v1 在 campaign / donor / donation / project 上直接维护 pending_amount /
disbursed_amount 两类额度列，由所有写操作在同一事务内增量维护：

- 登记只算本笔待拨，读取行数与历史笔数无关；
- 退款后按登记顺序对后续有效捐款贪心补位，已有待拨行保留原 allocation.id；
- 旧库通过 PRAGMA user_version 识别，ALTER TABLE 加列 + 聚合回填，原地升级。
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator

import fastapi

SCHEMA_VERSION = 1


def get_db_path() -> str:
    return os.environ.get("MATCH_DB_PATH", os.path.join("data", "finance.db"))


SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS campaign (
        id               INTEGER PRIMARY KEY,
        name             TEXT NOT NULL UNIQUE,
        total_budget     INTEGER NOT NULL CHECK (total_budget >= 0),
        pending_amount   INTEGER NOT NULL DEFAULT 0 CHECK (pending_amount >= 0),
        disbursed_amount INTEGER NOT NULL DEFAULT 0 CHECK (disbursed_amount >= 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS donor (
        id               INTEGER PRIMARY KEY,
        campaign_id      INTEGER NOT NULL REFERENCES campaign(id),
        name             TEXT NOT NULL,
        personal_cap     INTEGER NOT NULL CHECK (personal_cap > 0),
        pending_amount   INTEGER NOT NULL DEFAULT 0 CHECK (pending_amount >= 0),
        disbursed_amount INTEGER NOT NULL DEFAULT 0 CHECK (disbursed_amount >= 0),
        UNIQUE (campaign_id, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS project (
        id               INTEGER PRIMARY KEY,
        campaign_id      INTEGER NOT NULL REFERENCES campaign(id),
        name             TEXT NOT NULL,
        pending_amount   INTEGER NOT NULL DEFAULT 0 CHECK (pending_amount >= 0),
        disbursed_amount INTEGER NOT NULL DEFAULT 0 CHECK (disbursed_amount >= 0),
        UNIQUE (campaign_id, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS donation (
        id               INTEGER PRIMARY KEY,
        campaign_id      INTEGER NOT NULL REFERENCES campaign(id),
        donor_id         INTEGER NOT NULL REFERENCES donor(id),
        project_id       INTEGER NOT NULL REFERENCES project(id),
        amount           INTEGER NOT NULL CHECK (amount > 0),
        refunded         INTEGER NOT NULL DEFAULT 0 CHECK (refunded IN (0, 1)),
        pending_amount   INTEGER NOT NULL DEFAULT 0 CHECK (pending_amount >= 0),
        disbursed_amount INTEGER NOT NULL DEFAULT 0 CHECK (disbursed_amount >= 0),
        created_at       TEXT NOT NULL DEFAULT (datetime('now')),
        refunded_at      TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_donation_order
        ON donation(campaign_id, id)
    """,
    """
    CREATE TABLE IF NOT EXISTS donation_refund (
        id          INTEGER PRIMARY KEY,
        donation_id INTEGER NOT NULL REFERENCES donation(id),
        amount      INTEGER NOT NULL CHECK (amount > 0),
        created_at  TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS allocation (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id   INTEGER NOT NULL REFERENCES campaign(id),
        donation_id   INTEGER NOT NULL REFERENCES donation(id),
        project_id    INTEGER NOT NULL REFERENCES project(id),
        amount        INTEGER NOT NULL CHECK (amount > 0),
        status        TEXT NOT NULL CHECK (status IN ('pending', 'disbursed')),
        created_at    TEXT NOT NULL DEFAULT (datetime('now')),
        disbursed_at TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_allocation_lookup
        ON allocation(campaign_id, project_id, status)
    """,
    # 一笔捐款同一时刻至多一条待拨行（退款补位走 UPDATE 原行，保留原 id）
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_allocation_one_pending
        ON allocation(donation_id) WHERE status = 'pending'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_allocation_donation
        ON allocation(donation_id, status)
    """,
    """
    CREATE TABLE IF NOT EXISTS disbursement (
        id           INTEGER PRIMARY KEY,
        campaign_id  INTEGER NOT NULL REFERENCES campaign(id),
        project_id   INTEGER NOT NULL REFERENCES project(id),
        item_count   INTEGER NOT NULL CHECK (item_count > 0),
        total_amount INTEGER NOT NULL CHECK (total_amount > 0),
        created_at   TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS disbursement_item (
        id              INTEGER PRIMARY KEY,
        disbursement_id INTEGER NOT NULL REFERENCES disbursement(id),
        allocation_id   INTEGER NOT NULL REFERENCES allocation(id),
        amount          INTEGER NOT NULL CHECK (amount > 0)
    )
    """,
]

# v0 -> v1 需要追加的额度列（旧表不存在这些列）
_ADDED_COLUMNS: dict[str, tuple[str, ...]] = {
    "campaign": ("pending_amount", "disbursed_amount"),
    "donor": ("pending_amount", "disbursed_amount"),
    "project": ("pending_amount", "disbursed_amount"),
    "donation": ("pending_amount", "disbursed_amount"),
}

# 从 allocation 聚合回填各表额度列（同一事务内执行）
_BACKFILL_STATEMENTS = [
    # 活动：赞助总额的待拨/已拨占用
    """
    UPDATE campaign
       SET pending_amount = COALESCE((
               SELECT SUM(amount) FROM allocation
                WHERE allocation.campaign_id = campaign.id AND status = 'pending'
           ), 0),
           disbursed_amount = COALESCE((
               SELECT SUM(amount) FROM allocation
                WHERE allocation.campaign_id = campaign.id AND status = 'disbursed'
           ), 0)
    """,
    # 捐款人：跨项目共用的个人上限占用（经 donation 关联到捐款人）
    """
    UPDATE donor
       SET pending_amount = COALESCE((
               SELECT SUM(a.amount)
                 FROM allocation a JOIN donation d ON d.id = a.donation_id
                WHERE d.donor_id = donor.id AND a.status = 'pending'
           ), 0),
           disbursed_amount = COALESCE((
               SELECT SUM(a.amount)
                 FROM allocation a JOIN donation d ON d.id = a.donation_id
                WHERE d.donor_id = donor.id AND a.status = 'disbursed'
           ), 0)
    """,
    # 项目：按项目汇总
    """
    UPDATE project
       SET pending_amount = COALESCE((
               SELECT SUM(amount) FROM allocation
                WHERE allocation.project_id = project.id AND status = 'pending'
           ), 0),
           disbursed_amount = COALESCE((
               SELECT SUM(amount) FROM allocation
                WHERE allocation.project_id = project.id AND status = 'disbursed'
           ), 0)
    """,
    # 单笔捐款：待拨 + 已拨 <= 捐款金额 的不变量依据
    """
    UPDATE donation
       SET pending_amount = COALESCE((
               SELECT SUM(amount) FROM allocation
                WHERE allocation.donation_id = donation.id AND status = 'pending'
           ), 0),
           disbursed_amount = COALESCE((
               SELECT SUM(amount) FROM allocation
                WHERE allocation.donation_id = donation.id AND status = 'disbursed'
           ), 0)
    """,
]


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }


def _existing_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _upgrade_v0_to_v1(conn: sqlite3.Connection) -> None:
    """旧库（无额度列）原地升级：加列、建索引、按 allocation 聚合回填、写版本号。

    整段在一个写事务内完成，失败整体回滚，旧库保持原样。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        tables = _table_names(conn)
        for table, columns in _ADDED_COLUMNS.items():
            if table not in tables:
                # 异常的半成品旧库：交给后续 CREATE TABLE IF NOT EXISTS 补齐
                continue
            present = _existing_columns(conn, table)
            for column in columns:
                if column not in present:
                    conn.execute(
                        f"ALTER TABLE {table} "
                        f"ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
                    )
        for statement in SCHEMA_STATEMENTS:
            conn.execute(statement)
        for statement in _BACKFILL_STATEMENTS:
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def init_schema(conn: sqlite3.Connection) -> None:
    """建表并把旧库升级到当前 schema 版本。

    - user_version=0 且已存在旧表（v0 库）：原地升级并回填额度；
    - 空库 / 新库：直接按 v1 建表并设置版本号。
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    tables = _table_names(conn)
    has_legacy_data = "campaign" in tables and version < SCHEMA_VERSION

    if has_legacy_data:
        _upgrade_v0_to_v1(conn)
        return

    for statement in SCHEMA_STATEMENTS:
        conn.execute(statement)
    if version < SCHEMA_VERSION:
        # autocommit 模式下 PRAGMA 立即生效，无需事务
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def connect() -> sqlite3.Connection:
    """打开一个开启外键、WAL、行工厂的连接（autocommit 模式）。

    check_same_thread=False：FastAPI 的同步依赖在事件循环线程创建连接、
    在线程池工作线程中使用。每个请求独占自己的连接，不存在跨线程共享，
    因此关闭该检查是安全的；写入并发由 BEGIN IMMEDIATE + busy_timeout 串行化。
    """
    db_path = get_db_path()
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(
        db_path, timeout=30, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def get_conn() -> Iterator[sqlite3.Connection]:
    """FastAPI 依赖：每请求一个连接。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


DbDep = fastapi.Depends(get_conn)
