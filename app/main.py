"""FastAPI 应用入口：启动时建表并写入示例活动（库为空时）。"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import RedirectResponse

from . import __version__
from .database import connect, get_db_path
from .routers import root_router, router
from .seed import seed_if_empty

DESCRIPTION = """
公益活动配捐平台
================

一笔赞助款为多个项目配捐。金额一律使用**整数分**，SQLite 持久化捐款、退款与拨付记录。

## 业务规则

1. 登记捐款人（含个人配捐上限）、项目和捐款金额；同一捐款人跨项目**共用个人上限**。
2. 所有项目**共用一笔赞助总额**。
3. 剩余额度按捐款**登记顺序**逐笔给未退款的捐款配足；额度不足时可少配，
   每笔「待拨 + 已拨」最多等于该笔捐款金额。
4. 支持捐款**整笔退款**。即使原捐款已退，该捐款对应的**已拨金额仍占用**个人上限和赞助总额；
   退款腾出的待拨额度会按登记顺序自动**补位**（含跨项目补位）。
5. 财务按项目查询待拨/已拨明细，并凭查询到的待拨明细确认拨付；
   提交的明细与项目当前待拨明细对不上时，**整单退回**（HTTP 409，不产生任何改动）。

## 增量配捐引擎

捐款登记为 O(1)：活动起始额度只核算一次（建表或旧库迁移时），登记只计算本笔待拨，
读取的明细行数不随历史笔数增长；退款补位沿用已有待拨的原编号。
存量 SQLite 库（`PRAGMA user_version=0`）启动时在单个事务内原地升级，无需导库。

## 示例活动（启动自动创建，campaign_id = 1）

「2026 冬季助学公益活动」，赞助总额 100000 分（1000 元），4 位捐款人、3 个项目、6 笔捐款。
先 `GET /campaigns/1` 看初始配捐，再按 README 中的演示脚本体验退款补位与整单退回。

更多接口说明见仓库 README.md。
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = connect()
    try:
        seeded = seed_if_empty(conn)
    finally:
        conn.close()
    # 仅记录到进程日志，不影响接口
    print(f"[startup] db={get_db_path()} seeded_demo={seeded}")
    yield


def create_app() -> FastAPI:
    app = FastAPI(
        title="公益活动配捐平台",
        version=__version__,
        description=DESCRIPTION,
        lifespan=lifespan,
        openapi_tags=[
            {"name": "活动", "description": "活动创建与总览（额度占用、项目汇总）"},
            {"name": "活动内资源", "description": "捐款人、项目、捐款、退款、待拨/已拨与拨付确认"},
        ],
    )

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse(url="/docs")

    app.include_router(root_router)
    app.include_router(router)
    return app


app = create_app()
