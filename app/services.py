"""领域服务：配捐引擎、退款、拨付确认。

核心规则
--------
1. 金额全部为整数分。
2. 配捐按捐款登记顺序（donation.id 递增）逐笔处理，只给未退款捐款配捐。
3. 每笔捐款的配捐额 = min(该捐款人剩余个人上限, 赞助总额剩余, 该笔捐款金额)，
   因此可能少配或不配；每笔待拨 + 已拨不会超过该笔捐款金额。
4. 已拨金额始终占用「个人上限」和「赞助总额」两类额度，原捐款退款也不释放。
5. 任何可能改变待拨的事件（登记捐款 / 整笔退款）都会全量重算待拨，
   保证退款腾出的待拨额度自动按登记顺序补位。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager

from fastapi import HTTPException

from .models import DisbursementLine


class NotFound(HTTPException):
    def __init__(self, message: str):
        super().__init__(status_code=404, detail=message)


class Conflict(HTTPException):
    def __init__(self, message: str):
        super().__init__(status_code=409, detail=message)


@contextmanager
def immediate_tx(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE 写事务，异常自动回滚。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def require_campaign(conn: sqlite3.Connection, campaign_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, name, total_budget FROM campaign WHERE id=?",
        (campaign_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"活动 {campaign_id} 不存在")
    return row


def require_project(conn: sqlite3.Connection, campaign_id: int, project_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, name FROM project WHERE id=? AND campaign_id=?",
        (project_id, campaign_id),
    ).fetchone()
    if row is None:
        raise NotFound(f"项目 {project_id} 不存在或不属于活动 {campaign_id}")
    return row


def require_donor(conn: sqlite3.Connection, campaign_id: int, donor_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, name, personal_cap FROM donor WHERE id=? AND campaign_id=?",
        (donor_id, campaign_id),
    ).fetchone()
    if row is None:
        raise NotFound(f"捐款人 {donor_id} 不存在或不属于活动 {campaign_id}")
    return row


def require_donation(conn: sqlite3.Connection, campaign_id: int, donation_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM donation WHERE id=? AND campaign_id=?",
        (donation_id, campaign_id),
    ).fetchone()
    if row is None:
        raise NotFound(f"捐款 {donation_id} 不存在或不属于活动 {campaign_id}")
    return row


def recompute_allocations(conn: sqlite3.Connection, campaign_id: int) -> None:
    """全量重算某活动的待拨（pending）配捐。

    调用方需已持有写事务。已拨（disbursed）记录永不删除。
    """
    campaign = require_campaign(conn, campaign_id)
    total_budget = campaign["total_budget"]

    # 已拨金额始终占用赞助总额（即便原捐款后来退款）
    used_global = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM allocation "
        "WHERE campaign_id=? AND status='disbursed'",
        (campaign_id,),
    ).fetchone()["s"]

    # 每个捐款人已被占用的额度（已拨部分；退款也不释放）
    donor_used: dict[int, int] = {}
    for row in conn.execute(
        """
        SELECT d.donor_id AS donor_id, COALESCE(SUM(a.amount), 0) AS s
          FROM allocation a
          JOIN donation d ON d.id = a.donation_id
         WHERE a.campaign_id = ? AND a.status = 'disbursed'
         GROUP BY d.donor_id
        """,
        (campaign_id,),
    ):
        donor_used[row["donor_id"]] = row["s"]

    # 每笔捐款已被确认拨付的金额：待拨+已拨 <= 捐款金额 的不变量要靠它兜底，
    # 尤其是少配后部分已拨、后续重算再补位的场景
    donation_disbursed: dict[int, int] = {}
    for row in conn.execute(
        """
        SELECT donation_id AS donation_id, COALESCE(SUM(amount), 0) AS s
          FROM allocation
         WHERE campaign_id = ? AND status = 'disbursed'
         GROUP BY donation_id
        """,
        (campaign_id,),
    ):
        donation_disbursed[row["donation_id"]] = row["s"]

    # 待拨全部推倒，按规则重建
    conn.execute(
        "DELETE FROM allocation WHERE campaign_id=? AND status='pending'",
        (campaign_id,),
    )

    caps = {
        row["id"]: row["personal_cap"]
        for row in conn.execute(
            "SELECT id, personal_cap FROM donor WHERE campaign_id=?",
            (campaign_id,),
        )
    }

    # 仅未退款捐款参与配捐，按登记顺序逐笔配足
    donations = conn.execute(
        """
        SELECT id, donor_id, project_id, amount
          FROM donation
         WHERE campaign_id=? AND refunded=0
         ORDER BY id ASC
        """,
        (campaign_id,),
    ).fetchall()

    remaining_global = total_budget - used_global
    for donation in donations:
        donor_id = donation["donor_id"]
        room_personal = caps[donor_id] - donor_used.get(donor_id, 0)
        room_global = remaining_global
        # 同一捐款的已拨部分要先扣除，保证 待拨+已拨 <= 捐款金额
        room_donation = donation["amount"] - donation_disbursed.get(donation["id"], 0)
        amount = min(room_personal, room_global, room_donation)
        if amount <= 0:
            continue
        conn.execute(
            """
            INSERT INTO allocation
                (campaign_id, donation_id, project_id, amount, status)
            VALUES (?, ?, ?, ?, 'pending')
            """,
            (campaign_id, donation["id"], donation["project_id"], amount),
        )
        donor_used[donor_id] = donor_used.get(donor_id, 0) + amount
        remaining_global -= amount


def create_donation(
    conn: sqlite3.Connection,
    campaign_id: int,
    donor_id: int,
    project_id: int,
    amount: int,
) -> sqlite3.Row:
    require_campaign(conn, campaign_id)
    require_donor(conn, campaign_id, donor_id)
    require_project(conn, campaign_id, project_id)
    with immediate_tx(conn):
        cur = conn.execute(
            """
            INSERT INTO donation (campaign_id, donor_id, project_id, amount)
            VALUES (?, ?, ?, ?)
            """,
            (campaign_id, donor_id, project_id, amount),
        )
        donation_id = cur.lastrowid
        recompute_allocations(conn, campaign_id)
    return require_donation(conn, campaign_id, donation_id)


def refund_donation(conn: sqlite3.Connection, campaign_id: int, donation_id: int) -> sqlite3.Row:
    """整笔退款：删除该笔捐款的待拨，已拨保留并继续占用两类额度，随后补位重算。"""
    donation = require_donation(conn, campaign_id, donation_id)
    if donation["refunded"]:
        raise Conflict(f"捐款 {donation_id} 已退款，不支持重复退款")
    with immediate_tx(conn):
        conn.execute(
            "UPDATE donation SET refunded=1, refunded_at=datetime('now') WHERE id=?",
            (donation_id,),
        )
        conn.execute(
            "INSERT INTO donation_refund (donation_id, amount) VALUES (?, ?)",
            (donation_id, donation["amount"]),
        )
        # 待拨随退款作废；已拨不动
        conn.execute(
            "DELETE FROM allocation WHERE donation_id=? AND status='pending'",
            (donation_id,),
        )
        recompute_allocations(conn, campaign_id)
    return require_donation(conn, campaign_id, donation_id)


def _snapshot_pending(
    conn: sqlite3.Connection, campaign_id: int, project_id: int
) -> list[dict[str, int]]:
    rows = conn.execute(
        """
        SELECT id, amount FROM allocation
         WHERE campaign_id=? AND project_id=? AND status='pending'
         ORDER BY id ASC
        """,
        (campaign_id, project_id),
    ).fetchall()
    return [{"allocation_id": r["id"], "amount": r["amount"]} for r in rows]


def confirm_disbursement(
    conn: sqlite3.Connection,
    campaign_id: int,
    project_id: int,
    lines: list[DisbursementLine],
) -> int:
    """凭待拨明细确认拨付；提交明细与当前待拨对不上则整单退回（409，不产生任何改动）。"""
    require_campaign(conn, campaign_id)
    require_project(conn, campaign_id, project_id)

    submitted = [(line.allocation_id, line.amount) for line in lines]
    if len({aid for aid, _ in submitted}) != len(submitted):
        # 提交的 allocation_id 有重复，必然与待拨明细对不上
        raise Conflict("提交的明细存在重复的 allocation_id，整单退回")

    with immediate_tx(conn):
        current = _snapshot_pending(conn, campaign_id, project_id)
        current_map = {item["allocation_id"]: item["amount"] for item in current}

        mismatched = (
            len(submitted) != len(current_map)
            or any(current_map.get(aid) != amt for aid, amt in submitted)
        )
        if mismatched:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "提交的明细与该项目当前待拨明细不一致，整单退回，未发生任何拨付",
                    "submitted": [
                        {"allocation_id": aid, "amount": amt} for aid, amt in submitted
                    ],
                    "current_pending": current,
                },
            )

        total = sum(amt for _, amt in submitted)
        cur = conn.execute(
            """
            INSERT INTO disbursement (campaign_id, project_id, item_count, total_amount)
            VALUES (?, ?, ?, ?)
            """,
            (campaign_id, project_id, len(submitted), total),
        )
        disbursement_id = cur.lastrowid
        for aid, amt in submitted:
            updated = conn.execute(
                """
                UPDATE allocation
                   SET status='disbursed', disbursed_at=datetime('now')
                 WHERE id=? AND campaign_id=? AND project_id=? AND status='pending'
                """,
                (aid, campaign_id, project_id),
            )
            if updated.rowcount != 1:
                # 理论上前面的快照比对已排除此情况，兜底保证原子性
                raise Conflict("待拨明细在确认过程中发生变化，整单退回")
            conn.execute(
                """
                INSERT INTO disbursement_item (disbursement_id, allocation_id, amount)
                VALUES (?, ?, ?)
                """,
                (disbursement_id, aid, amt),
            )
    return disbursement_id


def campaign_status(conn: sqlite3.Connection, campaign_id: int) -> dict:
    campaign = require_campaign(conn, campaign_id)
    totals = conn.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN status='pending'    THEN amount END), 0) AS pending_amount,
            COALESCE(SUM(CASE WHEN status='disbursed' THEN amount END), 0) AS disbursed_amount
          FROM allocation WHERE campaign_id=?
        """,
        (campaign_id,),
    ).fetchone()
    used = totals["pending_amount"] + totals["disbursed_amount"]

    donors = conn.execute(
        """
        SELECT d.id AS donor_id, d.name AS donor_name, d.personal_cap AS personal_cap,
               COALESCE((
                   SELECT SUM(a.amount)
                     FROM allocation a
                     JOIN donation dn ON dn.id = a.donation_id
                    WHERE dn.donor_id = d.id AND a.campaign_id = d.campaign_id
               ), 0) AS used_amount
          FROM donor d
         WHERE d.campaign_id=?
         ORDER BY d.id
        """,
        (campaign_id,),
    ).fetchall()

    projects = conn.execute(
        """
        SELECT p.id AS project_id, p.name AS project_name,
               COALESCE(SUM(CASE WHEN a.status='pending'    THEN a.amount END), 0) AS pending_amount,
               COALESCE(SUM(CASE WHEN a.status='disbursed' THEN a.amount END), 0) AS disbursed_amount
          FROM project p
          LEFT JOIN allocation a ON a.project_id = p.id AND a.campaign_id = p.campaign_id
         WHERE p.campaign_id=?
         GROUP BY p.id
         ORDER BY p.id
        """,
        (campaign_id,),
    ).fetchall()

    counts = conn.execute(
        "SELECT COUNT(*) AS total, SUM(refunded) AS refunded FROM donation WHERE campaign_id=?",
        (campaign_id,),
    ).fetchone()

    return {
        "campaign_id": campaign["id"],
        "campaign_name": campaign["name"],
        "total_budget": campaign["total_budget"],
        "used_amount": used,
        "remaining_budget": campaign["total_budget"] - used,
        "donors": [
            {
                "donor_id": r["donor_id"],
                "donor_name": r["donor_name"],
                "personal_cap": r["personal_cap"],
                "used_amount": r["used_amount"],
                "remaining": r["personal_cap"] - r["used_amount"],
            }
            for r in donors
        ],
        "projects": [dict(r) for r in projects],
        "donation_count": counts["total"],
        "refunded_count": counts["refunded"] or 0,
    }
