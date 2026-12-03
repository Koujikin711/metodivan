"""У возвратов в ОСВ колонка «Подробно» = название услуги."""

from __future__ import annotations

import logging

from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models import BookingAppointment, BookingDirection, FinanceOsvRow

logger = logging.getLogger(__name__)


def _appointment_id(external_key: str | None) -> int | None:
    key = (external_key or "").strip()
    if not key.startswith("booking_refund:"):
        return None
    parts = key.split(":")
    if len(parts) < 2 or not parts[1].isdigit():
        return None
    return int(parts[1])


async def ensure_crm_dn_refund_detail_is_service() -> int:
    """Проставить название услуги в detail_category у уже записанных возвратов."""
    async with AsyncSessionLocal() as session:
        changed = 0
        booking_rows = (
            await session.execute(
                select(FinanceOsvRow).where(FinanceOsvRow.source == "booking_refund")
            )
        ).scalars().all()
        for row in booking_rows:
            appt_id = _appointment_id(row.external_key)
            if appt_id is None:
                continue
            appt = await session.get(BookingAppointment, appt_id)
            if appt is None or int(appt.company_id) != int(row.company_id):
                continue
            service = (appt.service_title or "").strip()
            if not service and appt.direction_id:
                direction = await session.get(BookingDirection, int(appt.direction_id))
                service = (direction.name or "").strip() if direction is not None else ""
            service = (service or "Онлайн-запись")[:128]
            if (row.detail_category or "") != service:
                row.detail_category = service
                changed += 1

        adjust_rows = (
            await session.execute(
                select(FinanceOsvRow).where(
                    FinanceOsvRow.source == "kpi_payment_adjust",
                    FinanceOsvRow.revenue < 0,
                )
            )
        ).scalars().all()
        for row in adjust_rows:
            service = (row.product_service or "").strip()[:128]
            if not service:
                continue
            if (row.detail_category or "") != service:
                row.detail_category = service
                changed += 1

        if changed:
            await session.commit()
            logger.info("CRM-DN refund detail → service name: %s row(s)", changed)
        return changed
