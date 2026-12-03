"""Удалить две лишние ручные строки журнала расходов CRM-DN.

- 28.11.2026, 1000, «Возврат», основание «нафрушен чс» — не расход.
- 25.11.2026, 100, «Расход», уже отклонена (×) — в журнале не нужна.

Совпадение по внешнему ключу и полям строки, чтобы не задеть другие записи.
"""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal

from sqlalchemy import and_, delete, or_

from app.database import AsyncSessionLocal
from app.models.finance_osv import FinanceOsvRow

logger = logging.getLogger(__name__)


def _unused_expense_filter():
    refund = and_(
        FinanceOsvRow.external_key == "crm:expense:81",
        FinanceOsvRow.source == "manual",
        FinanceOsvRow.txn_date == date(2026, 11, 28),
        FinanceOsvRow.expense == Decimal("1000.00"),
        FinanceOsvRow.brief_category == "Возврат",
        FinanceOsvRow.basis == "нафрушен чс",
        FinanceOsvRow.counterparty == "Назаров Начиб",
    )
    rejected = and_(
        FinanceOsvRow.external_key == "crm:expense:22",
        FinanceOsvRow.source == "manual",
        FinanceOsvRow.txn_date == date(2026, 11, 25),
        FinanceOsvRow.expense == Decimal("100.00"),
        FinanceOsvRow.brief_category == "Расход",
        FinanceOsvRow.bank == "Касса",
        FinanceOsvRow.article == "ФОТ",
        FinanceOsvRow.expense_confirm == "rejected",
        FinanceOsvRow.basis.is_(None),
        FinanceOsvRow.counterparty.is_(None),
    )
    return or_(refund, rejected)


async def ensure_crm_dn_drop_unused_expenses() -> int:
    """Удалить лишние строки. Повторный запуск ничего не меняет."""
    async with AsyncSessionLocal() as session:
        result = await session.execute(delete(FinanceOsvRow).where(_unused_expense_filter()))
        removed = int(result.rowcount or 0)
        if removed:
            await session.commit()
            logger.info("CRM-DN dropped unused expense rows: %s", removed)
        return removed
