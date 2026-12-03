"""SQLite 连接管理与建表脚本。

金额一律使用整数分（INTEGER），应用层不接受小数。
写事务统一使用 BEGIN IMMEDIATE，配合 busy_timeout 串行化并发写入。
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator

import fastapi


def get_db_path() -> str:
    return os.environ.get("MATCH_DB_PATH", os.path.join("data", "finance.db"))


SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS campaign (
        id           INTEGER PRIMARY KEY,
        name         TEXT NOT NULL UNIQUE,
        total_budget INTEGER NOT NULL CHECK (total_budget >= 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS donor (
        id           INTEGER PRIMARY KEY,
        campaign_id  INTEGER NOT NULL REFERENCES campaign(id),
        name         TEXT NOT NULL,
        personal_cap INTEGER NOT NULL CHECK (personal_cap > 0),
        UNIQUE (campaign_id, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS project (
        id          INTEGER PRIMARY KEY,
        campaign_id INTEGER NOT NULL REFERENCES campaign(id),
        name        TEXT NOT NULL,
        UNIQUE (campaign_id, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS donation (
        id          INTEGER PRIMARY KEY,
        campaign_id INTEGER NOT NULL REFERENCES campaign(id),
        donor_id    INTEGER NOT NULL REFERENCES donor(id),
        project_id  INTEGER NOT NULL REFERENCES project(id),
        amount      INTEGER NOT NULL CHECK (amount > 0),
        refunded    INTEGER NOT NULL DEFAULT 0 CHECK (refunded IN (0, 1)),
        created_at  TEXT NOT NULL DEFAULT (datetime('now')),
        refunded_at TEXT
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


def init_schema(conn: sqlite3.Connection) -> None:
    for statement in SCHEMA_STATEMENTS:
        conn.execute(statement)


def get_conn() -> Iterator[sqlite3.Connection]:
    """FastAPI 依赖：每请求一个连接。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


DbDep = fastapi.Depends(get_conn)
