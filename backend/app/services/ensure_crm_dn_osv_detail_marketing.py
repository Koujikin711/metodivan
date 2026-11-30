"""CRM-DN: Подробно ОСВ «Медицина*» → «Маркетинг*» (учётные подписи)."""

from __future__ import annotations

import logging

from sqlalchemy import select, update

from app.database import AsyncSessionLocal
from app.models.finance_osv import FinanceOsvRow

logger = logging.getLogger(__name__)

# Точные подписи detail_category (не трогаем произвольный текст с «медицина» внутри).
DETAIL_RENAMES: dict[str, str] = {
    "Медицина": "Маркетинг",
    "Медицина Возврат": "Маркетинг Возврат",
    "Медицина Расход": "Маркетинг Расход",
    "Медицина ЗП": "Маркетинг ЗП",
    "ОС Медицина": "ОС Маркетинг",
}


async def ensure_crm_dn_osv_detail_marketing() -> int:
    """Переименовать legacy detail_category в finance_osv_rows. Возвращает число строк."""
    async with AsyncSessionLocal() as session:
        total = 0
        for old, new in DETAIL_RENAMES.items():
            rows = (
                await session.execute(
                    select(FinanceOsvRow.id).where(FinanceOsvRow.detail_category == old)
                )
            ).all()
            ids = [int(r[0]) for r in rows]
            if not ids:
                continue
            await session.execute(
                update(FinanceOsvRow)
                .where(FinanceOsvRow.id.in_(ids))
                .values(detail_category=new)
            )
            total += len(ids)
            logger.info("CRM-DN OSV detail %r → %r: %s row(s)", old, new, len(ids))
        if total:
            await session.commit()
        return total
