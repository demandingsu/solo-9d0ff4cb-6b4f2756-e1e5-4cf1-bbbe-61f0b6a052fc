"""领域服务：增量配捐引擎、退款补位、拨付确认。

核心规则
--------
1. 金额全部为整数分。
2. 配捐按捐款登记顺序（donation.id 递增）逐笔处理，只给未退款捐款配捐。
3. 每笔捐款的配捐额 = min(该捐款人剩余个人上限, 赞助总额剩余, 该笔捐款金额 − 已拨)，
   因此可能少配或不配；每笔待拨 + 已拨不会超过该笔捐款金额。
4. 已拨金额始终占用「个人上限」和「赞助总额」两类额度，原捐款退款也不释放。

增量实现（schema_version=1，应用 v2）
------------------------------------
各表的 pending_amount / disbursed_amount 额度列在每个写事务内同步维护：

- **登记捐款（O(1)）**：活动起始额度在迁移/建表时核算一次，登记只读取
  campaign / donor / donation 三行状态计算本笔待拨，插入至多一条待拨行，
  读取与写入的行数都不随历史笔数增长。
- **退款补位（O(后续有效捐款)）**：退款作废旧待拨后，按登记顺序扫描该活动
  后续未退款捐款贪心补位。补位只增加已有待拨行的金额或插入新行，
  **从不删除或重建已有待拨**，因此已有待拨沿用原 allocation.id。
- 并发登记由 BEGIN IMMEDIATE 串行化；写事务按 donation.id 递增取得，
  后入事务读到的是前面所有登记后的最新额度，天然按入账顺序共用两类额度。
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


# 测试用故障注入点：置为异常实例时，下一次待拨写入前抛出，验证整事务回滚。
_WRITE_FAILURE_HOOK: Exception | None = None


def arm_write_failure(exc: Exception | None) -> None:
    """仅供自测：安排下一次配捐写入失败。"""
    global _WRITE_FAILURE_HOOK
    _WRITE_FAILURE_HOOK = exc


def _maybe_fail_write() -> None:
    global _WRITE_FAILURE_HOOK
    if _WRITE_FAILURE_HOOK is not None:
        exc, _WRITE_FAILURE_HOOK = _WRITE_FAILURE_HOOK, None
        raise exc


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
        "SELECT id, name, total_budget, pending_amount, disbursed_amount "
        "FROM campaign WHERE id=?",
        (campaign_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"活动 {campaign_id} 不存在")
    return row


def require_project(conn: sqlite3.Connection, campaign_id: int, project_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, name, pending_amount, disbursed_amount "
        "FROM project WHERE id=? AND campaign_id=?",
        (project_id, campaign_id),
    ).fetchone()
    if row is None:
        raise NotFound(f"项目 {project_id} 不存在或不属于活动 {campaign_id}")
    return row


def require_donor(conn: sqlite3.Connection, campaign_id: int, donor_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, name, personal_cap, pending_amount, disbursed_amount "
        "FROM donor WHERE id=? AND campaign_id=?",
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


# ---------------------------------------------------------------- 待拨行原语


def _upsert_pending_allocation(
    conn: sqlite3.Connection,
    campaign_id: int,
    donation: sqlite3.Row,
    total_amount: int,
) -> None:
    """把某笔捐款的待拨置为 total_amount，沿用已有待拨行的 allocation.id。

    一笔捐款至多一条 pending 行（部分唯一索引保证）：
    - 已有待拨行 -> 只 UPDATE 金额（补位增加额度，id 不变）；
    - 尚无待拨行 -> INSERT 新行。
    同时增量维护 donation / donor / project / campaign 四类额度。
    调用方需已持有写事务，且 total_amount >= 该捐款当前待拨金额。
    """
    existing = conn.execute(
        "SELECT id, amount FROM allocation "
        "WHERE donation_id=? AND status='pending'",
        (donation["id"],),
    ).fetchone()

    if existing is not None:
        delta = total_amount - existing["amount"]
        if delta <= 0:
            return
        _maybe_fail_write()
        conn.execute(
            "UPDATE allocation SET amount=? WHERE id=?",
            (total_amount, existing["id"]),
        )
    else:
        delta = total_amount
        if delta <= 0:
            return
        _maybe_fail_write()
        conn.execute(
            """
            INSERT INTO allocation
                (campaign_id, donation_id, project_id, amount, status)
            VALUES (?, ?, ?, ?, 'pending')
            """,
            (campaign_id, donation["id"], donation["project_id"], total_amount),
        )

    conn.execute(
        "UPDATE donation SET pending_amount = pending_amount + ? WHERE id=?",
        (delta, donation["id"]),
    )
    conn.execute(
        "UPDATE donor SET pending_amount = pending_amount + ? WHERE id=?",
        (delta, donation["donor_id"]),
    )
    conn.execute(
        "UPDATE project SET pending_amount = pending_amount + ? WHERE id=?",
        (delta, donation["project_id"]),
    )
    conn.execute(
        "UPDATE campaign SET pending_amount = pending_amount + ? WHERE id=?",
        (delta, campaign_id),
    )


def _delete_pending_allocation(
    conn: sqlite3.Connection, campaign_id: int, donation: sqlite3.Row
) -> int:
    """作废旧笔捐款的待拨行，同步释放四类 pending 额度，返回释放的金额。"""
    row = conn.execute(
        "SELECT id, amount FROM allocation "
        "WHERE donation_id=? AND status='pending'",
        (donation["id"],),
    ).fetchone()
    if row is None:
        return 0
    amount = row["amount"]
    conn.execute("DELETE FROM allocation WHERE id=?", (row["id"],))
    conn.execute(
        "UPDATE donation SET pending_amount = pending_amount - ? WHERE id=?",
        (amount, donation["id"]),
    )
    conn.execute(
        "UPDATE donor SET pending_amount = pending_amount - ? WHERE id=?",
        (amount, donation["donor_id"]),
    )
    conn.execute(
        "UPDATE project SET pending_amount = pending_amount - ? WHERE id=?",
        (amount, donation["project_id"]),
    )
    conn.execute(
        "UPDATE campaign SET pending_amount = pending_amount - ? WHERE id=?",
        (amount, campaign_id),
    )
    return amount


# ---------------------------------------------------------------- 配捐计算


def _allocate_for_donation(
    campaign: sqlite3.Row, donor: sqlite3.Row, donation: sqlite3.Row
) -> int:
    """按三类余量计算一笔**全新**捐款的待拨总额（其当前待拨为 0，登记路径）。

    待拨总额 = min(个人上限 − 个人已占用, 赞助总额 − 全局已占用, 捐款金额 − 本笔已拨)
    其中「已占用」= 待拨 + 已拨；已拨永不释放。
    """
    room_personal = (
        donor["personal_cap"] - donor["pending_amount"] - donor["disbursed_amount"]
    )
    room_global = (
        campaign["total_budget"]
        - campaign["pending_amount"]
        - campaign["disbursed_amount"]
    )
    room_donation = donation["amount"] - donation["disbursed_amount"]
    amount = min(room_personal, room_global, room_donation)
    return max(amount, 0)


def _backfill_target(
    campaign: dict, donor: dict, donation: sqlite3.Row
) -> int:
    """补位路径：计算某笔**已有待拨**的捐款在当前余量下应达到的待拨总额。

    与登记路径不同，本笔当前 pending_amount 可能 > 0。可新增额度受三类余量约束，
    但任一余量都不得把已有的待拨挤掉（补位只增不减）：
        目标总额 = 现有待拨 + min(个人余量, 全局余量, 本笔捐款剩余空间)
    """
    room_personal = (
        donor["personal_cap"] - donor["pending_amount"] - donor["disbursed_amount"]
    )
    room_global = (
        campaign["total_budget"]
        - campaign["pending_amount"]
        - campaign["disbursed_amount"]
    )
    room_donation = (
        donation["amount"]
        - donation["pending_amount"]
        - donation["disbursed_amount"]
    )
    growth = max(min(room_personal, room_global, room_donation), 0)
    return donation["pending_amount"] + growth


def _backfill_after_refund(
    conn: sqlite3.Connection, campaign_id: int, after_donation_id: int
) -> None:
    """退款后按登记顺序对后续有效捐款贪心补位（含跨项目）。

    只处理 id > after_donation_id 的未退款捐款。补位只增不减：
    已有待拨行则 UPDATE 原行（id 不变），没有则 INSERT。
    赞助总额重新吃满即可提前结束。调用方需已持有写事务。
    """
    # 补位在内存中维护活动与各捐款人的最新额度快照，避免每补一笔就重查整表
    campaign: dict = dict(require_campaign(conn, campaign_id))
    if (
        campaign["pending_amount"] + campaign["disbursed_amount"]
        >= campaign["total_budget"]
    ):
        # 退款只释放待拨、不释放已拨；若预算仍被占满则无额度可补
        return

    donors: dict[int, dict] = {
        r["id"]: dict(r)
        for r in conn.execute(
            "SELECT id, personal_cap, pending_amount, disbursed_amount "
            "FROM donor WHERE campaign_id=?",
            (campaign_id,),
        ).fetchall()
    }

    donations = conn.execute(
        """
        SELECT id, donor_id, project_id, amount, pending_amount, disbursed_amount
          FROM donation
         WHERE campaign_id=? AND refunded=0 AND id > ?
         ORDER BY id ASC
        """,
        (campaign_id, after_donation_id),
    ).fetchall()

    for donation in donations:
        donor = donors[donation["donor_id"]]
        target = _backfill_target(campaign, donor, donation)
        if target > donation["pending_amount"]:
            _upsert_pending_allocation(conn, campaign_id, donation, target)
            # 同步内存快照，供后续捐款继续按最新额度计算
            delta = target - donation["pending_amount"]
            donor["pending_amount"] += delta
            campaign["pending_amount"] += delta
            if (
                campaign["pending_amount"] + campaign["disbursed_amount"]
                >= campaign["total_budget"]
            ):
                break


# ---------------------------------------------------------------- 写操作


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

        # 登记只读本笔相关的三个状态行，与历史笔数无关
        campaign = require_campaign(conn, campaign_id)
        donor = require_donor(conn, campaign_id, donor_id)
        donation = require_donation(conn, campaign_id, donation_id)

        target = _allocate_for_donation(campaign, donor, donation)
        if target > 0:
            _upsert_pending_allocation(conn, campaign_id, donation, target)
    return require_donation(conn, campaign_id, donation_id)


def refund_donation(conn: sqlite3.Connection, campaign_id: int, donation_id: int) -> sqlite3.Row:
    """整笔退款：作废旧待拨（已拨保留并继续占用两类额度），随后按顺序补位。"""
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
        # 待拨随退款作废；已拨不动，继续占用个人上限与赞助总额
        _delete_pending_allocation(conn, campaign_id, donation)
        # 腾出的待拨额度按登记顺序给后续有效捐款补位（含跨项目）
        _backfill_after_refund(conn, campaign_id, donation_id)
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
            row = conn.execute(
                "SELECT donation_id FROM allocation WHERE id=? AND status='pending'",
                (aid,),
            ).fetchone()
            if row is None:
                # 理论上前面的快照比对已排除此情况，兜底保证原子性
                raise Conflict("待拨明细在确认过程中发生变化，整单退回")
            donation_id = row["donation_id"]
            conn.execute(
                """
                UPDATE allocation
                   SET status='disbursed', disbursed_at=datetime('now')
                 WHERE id=? AND campaign_id=? AND project_id=? AND status='pending'
                """,
                (aid, campaign_id, project_id),
            )
            # 待拨 -> 已拨：四类额度的 pending 减、disbursed 增，总额度占用不变
            conn.execute(
                "UPDATE donation SET pending_amount = pending_amount - ?, "
                "disbursed_amount = disbursed_amount + ? WHERE id=?",
                (amt, amt, donation_id),
            )
            conn.execute(
                "UPDATE donor SET pending_amount = pending_amount - ?, "
                "disbursed_amount = disbursed_amount + ? "
                "WHERE id = (SELECT donor_id FROM donation WHERE id=?)",
                (amt, amt, donation_id),
            )
            conn.execute(
                "UPDATE project SET pending_amount = pending_amount - ?, "
                "disbursed_amount = disbursed_amount + ? WHERE id=?",
                (amt, amt, project_id),
            )
            conn.execute(
                "UPDATE campaign SET pending_amount = pending_amount - ?, "
                "disbursed_amount = disbursed_amount + ? WHERE id=?",
                (amt, amt, campaign_id),
            )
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
    # 总额度直接读活动状态行，无需扫描 allocation
    used = campaign["pending_amount"] + campaign["disbursed_amount"]

    donors = conn.execute(
        """
        SELECT id AS donor_id, name AS donor_name, personal_cap AS personal_cap,
               pending_amount, disbursed_amount
          FROM donor
         WHERE campaign_id=?
         ORDER BY id
        """,
        (campaign_id,),
    ).fetchall()

    projects = conn.execute(
        """
        SELECT id AS project_id, name AS project_name,
               pending_amount AS pending_amount,
               disbursed_amount AS disbursed_amount
          FROM project
         WHERE campaign_id=?
         ORDER BY id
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
                "used_amount": r["pending_amount"] + r["disbursed_amount"],
                "remaining": r["personal_cap"]
                - r["pending_amount"]
                - r["disbursed_amount"],
            }
            for r in donors
        ],
        "projects": [dict(r) for r in projects],
        "donation_count": counts["total"],
        "refunded_count": counts["refunded"] or 0,
    }
