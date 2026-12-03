"""У возвратов в ОСВ колонка «Подробно» = название услуги."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import (
    BookingAppointment,
    BookingDirection,
    FinanceOsvRow,
    SalesKpiManualSale,
    SalesKpiPlanItem,
    User,
)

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

        # Полный возврат курса раньше не писал строку в ОСВ, выручка не уменьшалась.
        returned_sales = (
            await session.execute(
                select(SalesKpiManualSale).where(
                    SalesKpiManualSale.status == "returned",
                    SalesKpiManualSale.paid_amount > 0,
                )
            )
        ).scalars().all()
        existing_returns = {
            str(key)
            for (key,) in (
                await session.execute(
                    select(FinanceOsvRow.external_key).where(
                        FinanceOsvRow.external_key.like("crm:kpi_return:%")
                    )
                )
            ).all()
            if key
        }
        tz = ZoneInfo(settings.booking_timezone)
        for sale in returned_sales:
            key = f"crm:kpi_return:{int(sale.id)}"
            if key in existing_returns:
                continue
            paid_back = Decimal(str(sale.paid_amount or 0)).quantize(Decimal("0.01"))
            if paid_back <= 0:
                continue
            item = await session.get(SalesKpiPlanItem, sale.plan_item_id) if sale.plan_item_id else None
            manager = await session.get(User, sale.manager_user_id) if sale.manager_user_id else None
            service_name = ((item.name if item else "") or "Курс")[:128]
            moment = sale.returned_at or sale.sold_at or datetime.now(UTC)
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
            session.add(
                FinanceOsvRow(
                    company_id=int(sale.company_id),
                    txn_date=moment.astimezone(tz).date(),
                    revenue=-paid_back,
                    expense=Decimal("0"),
                    bank="ДС",
                    counterparty=(sale.client_name or "")[:255] or None,
                    phone=(sale.client_phone or "")[:64] or None,
                    via_person=((manager.full_name or "").strip()[:128] if manager else None) or None,
                    product_service=service_name,
                    article="Поступления",
                    detail_category=service_name,
                    brief_category="Выручка",
                    source="kpi_return",
                    external_key=key,
                )
            )
            existing_returns.add(key)
            changed += 1

        if changed:
            await session.commit()
            logger.info("CRM-DN refund detail → service name: %s row(s)", changed)
        return changed
