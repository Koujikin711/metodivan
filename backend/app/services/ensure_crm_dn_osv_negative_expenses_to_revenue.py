"""Перенос минусовых корректировок выручки (kpi_payment_adjust / booking_refund) из expense в revenue.

Раньше снятие оплаты KPI и возвраты онлайн-записи писались как revenue=0, expense=-N,
из-за чего они попадали в журнал «Расходы», занижали сумму расходов и искажали баланс ОСВ.
Этот идемпотентный патч переносит такие строки в revenue=-N, expense=0.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from sqlalchemy import select, update

from app.database import AsyncSessionLocal
from app.models.finance_osv import FinanceOsvRow

logger = logging.getLogger(__name__)

_REVENUE_ADJUST_SOURCES = ("kpi_payment_adjust", "booking_refund")


async def ensure_crm_dn_osv_negative_expenses_to_revenue() -> int:
    """Перенести legacy строки (expense < 0, revenue == 0) в revenue = expense, expense = 0."""
    async with AsyncSessionLocal() as session:
        rows = (
            await session.execute(
                select(FinanceOsvRow.id, FinanceOsvRow.expense).where(
                    FinanceOsvRow.source.in_(_REVENUE_ADJUST_SOURCES),
                    FinanceOsvRow.expense < 0,
                    FinanceOsvRow.revenue == 0,
                )
            )
        ).all()
        if not rows:
            return 0
        for row_id, exp in rows:
            neg = Decimal(str(exp)).quantize(Decimal("0.01"))
            await session.execute(
                update(FinanceOsvRow)
                .where(FinanceOsvRow.id == int(row_id))
                .values(revenue=neg, expense=Decimal("0"))
            )
        await session.commit()
        logger.info(
            "OSV negative expense → revenue migration: moved %s row(s)",
            len(rows),
        )
        return len(rows)
