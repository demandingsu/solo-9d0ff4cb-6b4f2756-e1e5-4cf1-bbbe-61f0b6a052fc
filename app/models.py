"""Pydantic 请求/响应模型。金额字段全部为整数分。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class CampaignCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100, examples=["2026 冬季助学公益活动"])
    total_budget: int = Field(
        gt=0,
        description="赞助总额，单位：分（所有项目共用）",
        examples=[100_000],
    )


class DonorCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100, examples=["张三"])
    personal_cap: int = Field(
        gt=0,
        description="个人配捐上限，单位：分；同一捐款人跨项目共用",
        examples=[30_000],
    )


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100, examples=["山区午餐计划"])


class DonationCreate(BaseModel):
    donor_id: int = Field(gt=0, examples=[1])
    project_id: int = Field(gt=0, examples=[1])
    amount: int = Field(gt=0, description="捐款金额，单位：分", examples=[50_000])


class DisbursementLine(BaseModel):
    """财务提交的一条待拨确认：必须与当前待拨明细逐笔一致。"""

    allocation_id: int = Field(gt=0, examples=[1])
    amount: int = Field(gt=0, description="确认拨付金额，单位：分", examples=[30_000])


class DisbursementCreate(BaseModel):
    lines: list[DisbursementLine] = Field(min_length=1)


class DonationOut(BaseModel):
    id: int
    donor_id: int
    project_id: int
    amount: int
    refunded: bool
    created_at: str


class RefundOut(BaseModel):
    donation_id: int
    amount: int
    refunded_at: str | None = None


class AllocationOut(BaseModel):
    allocation_id: int
    donation_id: int
    donor_id: int
    project_id: int
    amount: int
    status: Literal["pending", "disbursed"]
    created_at: str
    disbursed_at: str | None = None


class DisbursementOut(BaseModel):
    id: int
    project_id: int
    item_count: int
    total_amount: int
    created_at: str


class DonorUsage(BaseModel):
    donor_id: int
    donor_name: str
    personal_cap: int
    used_amount: int
    remaining: int


class ProjectAmount(BaseModel):
    project_id: int
    project_name: str
    pending_amount: int
    disbursed_amount: int


class CampaignStatus(BaseModel):
    campaign_id: int
    campaign_name: str
    total_budget: int
    used_amount: int
    remaining_budget: int
    donors: list[DonorUsage]
    projects: list[ProjectAmount]
    donation_count: int
    refunded_count: int
