"""HTTP 路由层。"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, status

from . import services
from .database import DbDep
from .models import (
    AllocationOut,
    CampaignCreate,
    CampaignStatus,
    DisbursementCreate,
    DisbursementOut,
    DonationCreate,
    DonationOut,
    DonorCreate,
    ProjectCreate,
    RefundOut,
)

router = APIRouter(prefix="/campaigns/{campaign_id}", tags=["活动内资源"])
root_router = APIRouter(tags=["活动"])


def _donation_out(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "donor_id": row["donor_id"],
        "project_id": row["project_id"],
        "amount": row["amount"],
        "refunded": bool(row["refunded"]),
        "created_at": row["created_at"],
    }


# ---------- 活动 ----------

@root_router.post("/campaigns", response_model=CampaignStatus, status_code=status.HTTP_201_CREATED)
def create_campaign(body: CampaignCreate, conn: sqlite3.Connection = DbDep) -> dict:
    try:
        with services.immediate_tx(conn):
            cur = conn.execute(
                "INSERT INTO campaign (name, total_budget) VALUES (?, ?)",
                (body.name, body.total_budget),
            )
            campaign_id = cur.lastrowid
    except sqlite3.IntegrityError as exc:
        raise services.Conflict(f"活动「{body.name}」已存在") from exc
    return services.campaign_status(conn, campaign_id)


@root_router.get("/campaigns/{campaign_id}", response_model=CampaignStatus)
def get_campaign(campaign_id: int, conn: sqlite3.Connection = DbDep) -> dict:
    return services.campaign_status(conn, campaign_id)


# ---------- 捐款人 / 项目 ----------

@router.post("/donors", status_code=status.HTTP_201_CREATED)
def create_donor(campaign_id: int, body: DonorCreate, conn: sqlite3.Connection = DbDep) -> dict:
    services.require_campaign(conn, campaign_id)
    try:
        with services.immediate_tx(conn):
            cur = conn.execute(
                "INSERT INTO donor (campaign_id, name, personal_cap) VALUES (?, ?, ?)",
                (campaign_id, body.name, body.personal_cap),
            )
            donor_id = cur.lastrowid
    except sqlite3.IntegrityError as exc:  # 重名等唯一约束
        raise services.Conflict(f"捐款人「{body.name}」已存在") from exc
    return {
        "id": donor_id,
        "campaign_id": campaign_id,
        "name": body.name,
        "personal_cap": body.personal_cap,
    }


@router.get("/donors")
def list_donors(campaign_id: int, conn: sqlite3.Connection = DbDep) -> list[dict]:
    services.require_campaign(conn, campaign_id)
    rows = conn.execute(
        "SELECT id, name, personal_cap FROM donor WHERE campaign_id=? ORDER BY id",
        (campaign_id,),
    ).fetchall()
    return [dict(r) for r in rows]


@router.post("/projects", status_code=status.HTTP_201_CREATED)
def create_project(campaign_id: int, body: ProjectCreate, conn: sqlite3.Connection = DbDep) -> dict:
    services.require_campaign(conn, campaign_id)
    try:
        with services.immediate_tx(conn):
            cur = conn.execute(
                "INSERT INTO project (campaign_id, name) VALUES (?, ?)",
                (campaign_id, body.name),
            )
            project_id = cur.lastrowid
    except sqlite3.IntegrityError as exc:
        raise services.Conflict(f"项目「{body.name}」已存在") from exc
    return {"id": project_id, "campaign_id": campaign_id, "name": body.name}


@router.get("/projects")
def list_projects(campaign_id: int, conn: sqlite3.Connection = DbDep) -> list[dict]:
    services.require_campaign(conn, campaign_id)
    rows = conn.execute(
        "SELECT id, name FROM project WHERE campaign_id=? ORDER BY id",
        (campaign_id,),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------- 捐款 / 退款 ----------

@router.post("/donations", response_model=DonationOut, status_code=status.HTTP_201_CREATED)
def register_donation(campaign_id: int, body: DonationCreate, conn: sqlite3.Connection = DbDep) -> dict:
    row = services.create_donation(
        conn, campaign_id, body.donor_id, body.project_id, body.amount
    )
    return _donation_out(row)


@router.get("/donations", response_model=list[DonationOut])
def list_donations(
    campaign_id: int,
    include_refunded: bool = True,
    conn: sqlite3.Connection = DbDep,
) -> list[dict]:
    services.require_campaign(conn, campaign_id)
    sql = "SELECT * FROM donation WHERE campaign_id=?"
    params: list = [campaign_id]
    if not include_refunded:
        sql += " AND refunded=0"
    sql += " ORDER BY id"
    return [_donation_out(r) for r in conn.execute(sql, params).fetchall()]


@router.post("/donations/{donation_id}/refund", response_model=RefundOut)
def refund_donation(campaign_id: int, donation_id: int, conn: sqlite3.Connection = DbDep) -> dict:
    row = services.refund_donation(conn, campaign_id, donation_id)
    refund = conn.execute(
        "SELECT amount, created_at FROM donation_refund WHERE donation_id=? ORDER BY id DESC LIMIT 1",
        (donation_id,),
    ).fetchone()
    return {
        "donation_id": row["id"],
        "amount": refund["amount"],
        "refunded_at": refund["created_at"],
    }


# ---------- 财务：待拨 / 已拨查询与确认 ----------

@router.get("/projects/{project_id}/allocations", response_model=list[AllocationOut])
def list_project_allocations(
    campaign_id: int,
    project_id: int,
    status_filter: str | None = None,
    conn: sqlite3.Connection = DbDep,
) -> list[dict]:
    """按项目查待拨/已拨明细。默认返回全部，可用 ?status_filter=pending|disbursed 过滤。"""
    services.require_campaign(conn, campaign_id)
    services.require_project(conn, campaign_id, project_id)
    sql = (
        "SELECT a.id AS allocation_id, a.donation_id AS donation_id, "
        "       d.donor_id AS donor_id, a.project_id AS project_id, a.amount AS amount, "
        "       a.status AS status, a.created_at AS created_at, a.disbursed_at AS disbursed_at "
        "  FROM allocation a JOIN donation d ON d.id = a.donation_id "
        " WHERE a.campaign_id=? AND a.project_id=?"
    )
    params: list = [campaign_id, project_id]
    if status_filter is not None:
        if status_filter not in ("pending", "disbursed"):
            raise services.Conflict("status_filter 仅支持 pending 或 disbursed")
        sql += " AND a.status=?"
        params.append(status_filter)
    sql += " ORDER BY a.id"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


@router.post(
    "/projects/{project_id}/disbursements",
    response_model=DisbursementOut,
    status_code=status.HTTP_201_CREATED,
)
def confirm_disbursement(
    campaign_id: int,
    project_id: int,
    body: DisbursementCreate,
    conn: sqlite3.Connection = DbDep,
) -> dict:
    """凭查询到的待拨明细确认拨付；明细对不上则整单退回（HTTP 409，零改动）。"""
    disbursement_id = services.confirm_disbursement(
        conn, campaign_id, project_id, body.lines
    )
    row = conn.execute(
        "SELECT id, project_id, item_count, total_amount, created_at "
        "FROM disbursement WHERE id=?",
        (disbursement_id,),
    ).fetchone()
    return dict(row)


@router.get("/projects/{project_id}/disbursements", response_model=list[DisbursementOut])
def list_disbursements(campaign_id: int, project_id: int, conn: sqlite3.Connection = DbDep) -> list[dict]:
    services.require_campaign(conn, campaign_id)
    services.require_project(conn, campaign_id, project_id)
    rows = conn.execute(
        "SELECT id, project_id, item_count, total_amount, created_at "
        "FROM disbursement WHERE campaign_id=? AND project_id=? ORDER BY id",
        (campaign_id, project_id),
    ).fetchall()
    return [dict(r) for r in rows]
