"""示例活动种子数据。仅在数据库中尚无任何活动时写入。

金额单位：分。初始状态（配捐按登记顺序贪心）：
- 赞助总额 100000，但四位捐款人个人上限合计仅 80000，个人上限先成为瓶颈；
- 午餐待拨 70000（张三 30000、李四 20000、赵六 20000），奖学金待拨 10000（孙七）；
- 张三、赵六的个人上限在午餐项目用尽，因此图书室两笔捐款（D4/D5）无待拨；
- 演示退款 D1（张三/午餐）后，待拨重算，图书室会按登记顺序获得跨项目补位（README 有步骤）。
"""

from __future__ import annotations

import sqlite3

from .database import init_schema
from .services import immediate_tx, recompute_allocations

DEMO_CAMPAIGN = {
    "name": "2026 冬季助学公益活动",
    "total_budget": 100_000,  # 1000 元
}

DEMO_DONORS = [
    ("张三", 30_000),  # 个人上限 300 元
    ("李四", 20_000),  # 200 元
    ("赵六", 20_000),  # 200 元，跨项目共用
    ("孙七", 10_000),  # 100 元
]

DEMO_PROJECTS = ["山区午餐计划", "乡村图书室", "助学奖学金"]

# (捐款人序号(1基), 项目序号(1基), 金额分) —— 登记顺序即列表顺序
DEMO_DONATIONS = [
    (1, 1, 50_000),  # D1 张三 -> 午餐 500
    (2, 1, 20_000),  # D2 李四 -> 午餐 200
    (3, 1, 20_000),  # D3 赵六 -> 午餐 200
    (1, 2, 20_000),  # D4 张三 -> 图书室 200
    (3, 2, 10_000),  # D5 赵六 -> 图书室 100
    (4, 3, 10_000),  # D6 孙七 -> 奖学金 100
]


def seed_if_empty(conn: sqlite3.Connection) -> bool:
    """数据库为空时写入示例活动，返回是否写入。"""
    init_schema(conn)
    existing = conn.execute("SELECT COUNT(*) AS n FROM campaign").fetchone()["n"]
    if existing:
        return False

    with immediate_tx(conn):
        cur = conn.execute(
            "INSERT INTO campaign (name, total_budget) VALUES (?, ?)",
            (DEMO_CAMPAIGN["name"], DEMO_CAMPAIGN["total_budget"]),
        )
        campaign_id = cur.lastrowid

        donor_ids: list[int] = []
        for name, cap in DEMO_DONORS:
            cur = conn.execute(
                "INSERT INTO donor (campaign_id, name, personal_cap) VALUES (?, ?, ?)",
                (campaign_id, name, cap),
            )
            donor_ids.append(cur.lastrowid)

        project_ids: list[int] = []
        for name in DEMO_PROJECTS:
            cur = conn.execute(
                "INSERT INTO project (campaign_id, name) VALUES (?, ?)",
                (campaign_id, name),
            )
            project_ids.append(cur.lastrowid)

        for donor_idx, project_idx, amount in DEMO_DONATIONS:
            conn.execute(
                """
                INSERT INTO donation (campaign_id, donor_id, project_id, amount)
                VALUES (?, ?, ?, ?)
                """,
                (
                    campaign_id,
                    donor_ids[donor_idx - 1],
                    project_ids[project_idx - 1],
                    amount,
                ),
            )

        recompute_allocations(conn, campaign_id)
    return True
