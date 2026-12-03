"""Удалить три лишние строки снятия оплаты, которые владелец отметил на экране.

- 30.11.2026, −1000, Сангинова София, Интенсив
- 28.11.2026, −1000, Сангинова София, Интенсив
- 26.11.2026, −16, Зоирова Бибиоша, Интенсив

Совпадение по внешнему ключу и полям строки, чтобы не задеть другие возвраты.
"""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal

from sqlalchemy import and_, delete, or_

from app.database import AsyncSessionLocal
from app.models.finance_osv import FinanceOsvRow

logger = logging.getLogger(__name__)


def _marked_refund_filter():
    sanginova_30 = and_(
        FinanceOsvRow.external_key == "crm:kpi_pay:adjust:24:b8aaed24cf4f",
        FinanceOsvRow.source == "kpi_payment_adjust",
        FinanceOsvRow.txn_date == date(2026, 11, 30),
        FinanceOsvRow.revenue == Decimal("-1000.00"),
        FinanceOsvRow.counterparty == "САНГИНОВА СОФИЯ",
        FinanceOsvRow.phone == "992918717278",
        FinanceOsvRow.product_service == "Интенсив",
    )
    sanginova_28 = and_(
        FinanceOsvRow.external_key == "crm:kpi_pay:adjust:24:b3fcc7c4ab8d",
        FinanceOsvRow.source == "kpi_payment_adjust",
        FinanceOsvRow.txn_date == date(2026, 11, 28),
        FinanceOsvRow.revenue == Decimal("-1000.00"),
        FinanceOsvRow.counterparty == "САНГИНОВА СОФИЯ",
        FinanceOsvRow.phone == "992918717278",
        FinanceOsvRow.product_service == "Интенсив",
    )
    zoirova_26 = and_(
        FinanceOsvRow.external_key == "crm:kpi_pay:adjust:8:e303b1665b21",
        FinanceOsvRow.source == "kpi_payment_adjust",
        FinanceOsvRow.txn_date == date(2026, 11, 26),
        FinanceOsvRow.revenue == Decimal("-16.00"),
        FinanceOsvRow.counterparty == "ЗОИРОВА БИБИОША",
        FinanceOsvRow.phone == "992931580081",
        FinanceOsvRow.product_service == "Интенсив",
    )
    return or_(sanginova_30, sanginova_28, zoirova_26)


async def ensure_crm_dn_drop_marked_refund_rows() -> int:
    """Удалить отмеченные строки. Повторный запуск ничего не меняет."""
    async with AsyncSessionLocal() as session:
        result = await session.execute(delete(FinanceOsvRow).where(_marked_refund_filter()))
        removed = int(result.rowcount or 0)
        if removed:
            await session.commit()
            logger.info("CRM-DN dropped marked refund rows: %s", removed)
        return removed
