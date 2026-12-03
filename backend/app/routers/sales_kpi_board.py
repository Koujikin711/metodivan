"""Взвешенный KPI: план владельца, отчёт ПРОДАЖИ, курсы/протоколы, дебиторка."""

from __future__ import annotations

import asyncio
import calendar
import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, delete, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.config import settings
from app.core.deps import CurrentCompanyId, CurrentUser
from app.database import AsyncSessionLocal, get_db

logger = logging.getLogger(__name__)
from app.models import (
    BookingAppointment,
    BookingDirection,
    BookingSpecialist,
    DebtorCollectionNote,
    DebtorDismissal,
    SystemAuditEvent,
    FinanceOsvRow,
    Lead,
    ManagerDeskSale,
    Pipeline,
    PipelineStage,
    SalesKpiManualSale,
    SalesKpiManualSalePayment,
    SalesKpiPlanItem,
    SalesKpiPlanItemService,
    SalesKpiPlanItemSpecialist,
    SalesKpiServicePrice,
    SalesKpiWeightedSettings,
    User,
    UserPipelineAssignment,
    UserRole,
)
from app.services.company_month_compare import (
    build_month_compare,
    kpi_sale_unit_as_visit,
    kpi_payment_as_visit,
    month_starts,
)
from app.services.crm_space import company_is_sales_mode
from app.services.debtor_collection import (
    booking_debtor_receipts,
    clinic_today,
    manual_debtor_receipts,
    promise_is_overdue,
    sort_debtors_for_calls,
)
from app.schemas.sales_kpi import (
    SalesKpiBoardLine,
    SalesKpiBoardManager,
    SalesKpiCompanyExpertStat,
    SalesKpiCompanyPlanLine,
    SalesKpiCompanyReport,
    SalesKpiCompanyServiceStat,
    SalesKpiReferralDoctorRow,
    SalesKpiDebtorCorrectIn,
    SalesKpiDebtorDismissIn,
    SalesKpiDebtorNoteOut,
    SalesKpiDebtorNotePut,
    SalesKpiDebtorPayment,
    SalesKpiDebtorRow,
    SalesKpiDebtorsReport,
    SalesKpiDirectionMeta,
    SalesKpiManualSaleCreate,
    SalesKpiManualSaleFlowPatch,
    SalesKpiManualSaleLinkLeadPatch,
    SalesKpiManualSaleManagerPatch,
    SalesKpiManualSalePlanItemPatch,
    SalesKpiMonthCompare,
    SalesKpiMonthCompareService,
    SalesKpiManualSaleOut,
    SalesKpiManualSalePaymentOut,
    SalesKpiManualSalePaymentPatch,
    SalesKpiOwnerPaidAdjust,
    SalesKpiManualSaleServiceAmountPatch,
    SalesKpiPaymentConfirmIn,
    SalesKpiManualPaymentJournalRow,
    SalesKpiManualSaleSoldAtPatch,
    SalesKpiManualSaleStatusPatch,
    SalesKpiPlanItemOut,
    SalesKpiLeadSearchItem,
    SalesKpiLeadSearchOut,
    SalesKpiSalesReport,
    SalesKpiEarningDetailOut,
    SalesKpiEarningDetailRow,
    SalesKpiServiceEarningLine,
    SalesKpiServiceEarningManager,
    SalesKpiServiceEarningsReport,
    SalesKpiServiceRate,
    SalesKpiServiceRatesOut,
    SalesKpiServiceRatesPut,
    SalesKpiSpecialistMeta,
    SalesKpiWeightedPlanOut,
    SalesKpiWeightedPlanPut,
)
from app.services.sales_kpi_weighted import (
    manual_sale_counts_in_kpi,
    manual_sale_threshold_crossed_at,
    _as_utc,
    _labels_same_service,
    _manual_sale_fio_product_kinds,
    _norm_kpi_label,
    booking_client_owner_manager_id,
    build_manager_lines,
    brought_booking_manager_id,
    completion_ratio,
    contribution,
    course_brought_force_entry,
    resolve_course_brought_force_manager_id,
    course_brought_from_gross,
    course_brought_month_override,
    course_stage_credits_for_payments,
    ensure_plan_carried_forward,
    fio_key,
    is_full_payment,
    is_main_course_product,
    kpi_client_excluded_from_brought,
    kpi_client_owner_manager_id,
    payment_manager_on_board,
    sale_board_manager_id,
    load_fio_crm_owner_managers,
    protocol_full_pay_credits_for_payments,
    load_bonus_fund,
    load_desk_sale_facts_full_paid,
    load_direction_facts_full_paid,
    load_kpi_unit_prices_by_label,
    load_managers,
    load_manual_facts,
    load_booking_service_facts,
    load_brought_paid_detail,
    load_booking_brought_refunds,
    load_booking_direction_names,
    load_manual_brought_by_label,
    load_manual_new_sales_by_label,
    load_manual_refunds_by_label,
    brought_for_plan_item,
    new_sales_for_plan_item,
    earning_from_brought,
    load_plan_item_services,
    load_plan_item_specialists,
    load_plan_items,
    load_specialist_facts_company_full_paid,
    load_specialist_facts_full_paid,
    month_bounds,
    paid_at_from_input,
    BOOKING_EXCLUDED_FROM_KPI_STATUSES,
    BOOKING_OPEN_DEBT_STATUSES,
    booking_debt_cutoff,
    booking_status_is_creditor_prepay,
    booking_status_is_open_debt,
    course_debt_is_due,
    first_course_payment_at,
    parse_year_month,
    protocol_brought_waits_for_full_price,
    service_direction_ids,
    shift_year_month,
    sum_service_facts_company,
    sum_specialist_facts_company,
)

router = APIRouter(prefix="/sales-kpi", tags=["sales-kpi"])


def _assert_kpi_access(current_user: CurrentUser) -> None:
    from app.services.clinic_roles import can_access_company_report, can_access_debtors, can_access_kpi, expert_also_curator

    if current_user.role == UserRole.finance_analyst or (
        current_user.role == UserRole.expert and not expert_also_curator(current_user)
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Раздел KPI недоступен для этой роли")
    if can_access_kpi(current_user.role) or can_access_company_report(current_user.role) or can_access_debtors(current_user.role):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Нет доступа к KPI")


def _assert_owner(current_user: CurrentUser) -> None:
    if current_user.role not in (UserRole.owner, UserRole.super_owner, UserRole.rop):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Только владелец компании")


def _assert_company_owner(current_user: CurrentUser) -> None:
    """Правка уже внесённой оплаты — только владелец, не РОП и не админ."""
    if current_user.role not in (UserRole.owner, UserRole.super_owner):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Сумму оплаты может править только владелец",
        )


def _assert_debtor_correct_access(current_user: CurrentUser) -> None:
    """Снять ложный долг / поправить цену-оплату в дебиторке — владелец, админ или бухгалтер."""
    if current_user.role not in (
        UserRole.owner,
        UserRole.super_owner,
        UserRole.admin,
        UserRole.accountant,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Снять или поправить долг может владелец, админ или бухгалтер",
        )


def _assert_can_record_own_payment(current_user: CurrentUser, sale: SalesKpiManualSale) -> None:
    """Админ вносит любую оплату. Менеджер — только по своей продаже."""
    if current_user.role == UserRole.manager:
        if int(sale.manager_user_id) != int(current_user.id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Это не ваша продажа")
        return
    _assert_admin_or_owner(current_user)


def _is_course_product(name: str | None) -> bool:
    from app.services.patient_ltv import classify_product_kind

    return classify_product_kind(name) in ("main_course", "course_15")


def _assert_admin_or_owner(current_user: CurrentUser) -> None:
    if current_user.role not in (
        UserRole.owner,
        UserRole.super_owner,
        UserRole.admin,
        UserRole.accountant,
        UserRole.rop,
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Только владелец или админ")


def _assert_payment_confirm_access(current_user: CurrentUser) -> None:
    """Подтверждение доплат менеджера — бухгалтер или владелец (не админ)."""
    if current_user.role not in (
        UserRole.owner,
        UserRole.super_owner,
        UserRole.accountant,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Подтвердить оплату может бухгалтер или владелец",
        )


def _assert_debtors_access(current_user: CurrentUser) -> None:
    from app.services.clinic_roles import can_access_debtors, expert_also_curator

    if can_access_debtors(current_user.role) or expert_also_curator(current_user):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Дебиторка недоступна")


def _assert_company_report_access(current_user: CurrentUser) -> None:
    from app.services.clinic_roles import can_access_company_report

    if can_access_company_report(current_user.role):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Отчёт компании недоступен")


async def _load_pipeline(db: AsyncSession, company_id: int, pipeline_id: int) -> Pipeline:
    pipe = await db.get(Pipeline, pipeline_id)
    if pipe is None or pipe.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Воронка не найдена")
    return pipe


async def _is_user_assigned_pipeline(db: AsyncSession, company_id: int, user_id: int, pipeline_id: int) -> bool:
    from sqlalchemy import func

    n = await db.scalar(
        select(func.count(UserPipelineAssignment.id)).where(
            UserPipelineAssignment.company_id == company_id,
            UserPipelineAssignment.user_id == user_id,
            UserPipelineAssignment.pipeline_id == pipeline_id,
        ),
    )
    return int(n or 0) > 0


async def _load_directions_meta(
    db: AsyncSession,
    company_id: int,
    pipeline_id: int,
    ym,
) -> list[SalesKpiDirectionMeta]:
    all_dir_rows = (
        await db.execute(
            select(BookingDirection.id, BookingDirection.name)
            .where(
                BookingDirection.company_id == company_id,
                BookingDirection.is_active.is_(True),
                BookingDirection.pipeline_id == pipeline_id,
            )
            .order_by(BookingDirection.name.asc()),
        )
    ).all()
    prices = (
        await db.execute(
            select(SalesKpiServicePrice.direction_id, SalesKpiServicePrice.unit_price).where(
                SalesKpiServicePrice.company_id == company_id,
                SalesKpiServicePrice.pipeline_id == pipeline_id,
                SalesKpiServicePrice.year_month == ym,
            ),
        )
    ).all()
    price_map = {int(direction_id): Decimal(str(unit_price or 0)) for direction_id, unit_price in prices}
    return [
        SalesKpiDirectionMeta(
            direction_id=int(direction_id),
            direction_name=str(direction_name),
            unit_price=price_map.get(int(direction_id), Decimal("0")),
        )
        for direction_id, direction_name in all_dir_rows
    ]


def _item_out(
    item: SalesKpiPlanItem,
    specialist_ids: list[int] | None = None,
    direction_ids: list[int] | None = None,
) -> SalesKpiPlanItemOut:
    return SalesKpiPlanItemOut(
        id=int(item.id),
        name=item.name,
        plan_qty=int(item.plan_qty or 0),
        weight_percent=Decimal(str(item.weight_percent or 0)),
        source_type=item.source_type,
        direction_id=int(item.direction_id) if item.direction_id is not None else None,
        specialist_ids=list(specialist_ids or []),
        direction_ids=list(direction_ids or []),
        sort_order=int(item.sort_order or 0),
    )


async def _load_specialists_meta(
    db: AsyncSession,
    company_id: int,
    pipeline_id: int,
) -> list[SalesKpiSpecialistMeta]:
    rows = (
        await db.execute(
            select(BookingSpecialist, BookingDirection.name)
            .join(BookingDirection, BookingDirection.id == BookingSpecialist.direction_id)
            .where(
                BookingSpecialist.company_id == company_id,
                BookingDirection.pipeline_id == pipeline_id,
            )
            .order_by(BookingSpecialist.sort_order.asc(), BookingSpecialist.full_name.asc()),
        )
    ).all()
    return [
        SalesKpiSpecialistMeta(
            id=int(s.id),
            full_name=s.full_name,
            direction_id=int(s.direction_id),
            direction_name=str(dname) if dname else None,
            is_active=bool(s.is_active),
        )
        for s, dname in rows
    ]


async def _replace_item_specialists(
    db: AsyncSession,
    *,
    plan_item_id: int,
    specialist_ids: list[int],
) -> None:
    await db.execute(
        delete(SalesKpiPlanItemSpecialist).where(SalesKpiPlanItemSpecialist.plan_item_id == plan_item_id),
    )
    for sid in sorted({int(x) for x in specialist_ids if int(x) > 0}):
        db.add(SalesKpiPlanItemSpecialist(plan_item_id=plan_item_id, specialist_id=sid))


async def _replace_item_services(
    db: AsyncSession,
    *,
    plan_item_id: int,
    direction_ids: list[int],
) -> None:
    await db.execute(
        delete(SalesKpiPlanItemService).where(SalesKpiPlanItemService.plan_item_id == plan_item_id),
    )
    for did in sorted({int(x) for x in direction_ids if int(x) > 0}):
        db.add(SalesKpiPlanItemService(plan_item_id=plan_item_id, direction_id=did))


def _date_noon(value: date | None) -> datetime | None:
    if value is None:
        return None
    return datetime(value.year, value.month, value.day, 12, 0, tzinfo=UTC)


def _payment_paid_at(value: datetime | None) -> datetime:
    when = value or datetime.now(UTC)
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when


def _manual_open_debt(status: str, service_amount: Decimal, paid_amount: Decimal) -> Decimal:
    """Отказ, завершение и возврат закрывают остаток. Это уже не долг клиента."""
    if (status or "") in ("returned", "refused", "cancelled", "completed"):
        return Decimal("0")
    return max(service_amount - paid_amount, Decimal("0"))


def _manual_counts_in_kpi(service_amount: Decimal, paid_amount: Decimal, status: str) -> bool:
    """В KPI продажа встаёт один раз, когда накопленная оплата дошла до 25%."""
    return manual_sale_counts_in_kpi(service_amount, paid_amount, status)


async def _mark_lead_won_after_kpi_sale(
    db: AsyncSession,
    *,
    company_id: int,
    lead_id: int,
    pipeline_id: int,
    current_user: CurrentUser,
) -> None:
    """После оплаты KPI: лид → «Удачно» и stub в чатах (единый счётчик с канбаном)."""
    lead = await db.get(Lead, lead_id)
    if lead is None or lead.company_id != company_id:
        return
    await db.refresh(lead, ["stage"])
    cur = (lead.stage.name if lead.stage else "") or ""
    if cur.strip() == "Удачно":
        try:
            from app.routers.chat import _ensure_whatsapp_thread_for_lead

            await _ensure_whatsapp_thread_for_lead(db, company_id=company_id, lead=lead)
        except Exception:
            logger.exception("whatsapp stub for already-Удачно lead=%s", lead_id)
        return
    won = (
        await db.execute(
            select(PipelineStage)
            .where(
                PipelineStage.company_id == company_id,
                PipelineStage.pipeline_id == pipeline_id,
                PipelineStage.name == "Удачно",
            )
            .order_by(PipelineStage.id.asc())
            .limit(1),
        )
    ).scalars().first()
    if won is None:
        return
    before = cur
    lead.status_id = int(won.id)
    lead.archived_from_stage = None
    await db.flush()
    from app.services.audit import write_audit_event

    await write_audit_event(
        db,
        entity_type="lead",
        entity_id=int(lead.id),
        action="status_changed",
        current_user=current_user,
        details=f"Смена стадии: {before} -> Удачно (KPI-продажа)",
    )
    try:
        from app.routers.chat import _ensure_whatsapp_thread_for_lead

        await _ensure_whatsapp_thread_for_lead(db, company_id=company_id, lead=lead)
    except Exception:
        logger.exception("whatsapp stub after KPI→Удачно lead=%s", lead_id)


def _paid_at_from_input(raw: date | datetime | None, *, fallback: datetime | None = None) -> datetime:
    return paid_at_from_input(raw, fallback=fallback)


def _booking_debt_cutoff(month_end: datetime, *, now: datetime | None = None) -> datetime:
    return booking_debt_cutoff(month_end, now=now)


def _parse_booking_refund_appointment_id(external_key: str | None) -> int | None:
    """external_key вида booking_refund:{appointment_id}:{uuid}."""
    key = (external_key or "").strip()
    if not key.startswith("booking_refund:"):
        return None
    parts = key.split(":")
    if len(parts) < 2:
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


def _booking_open_debt(service_amount: Decimal, paid_amount: Decimal, refunded: Decimal) -> Decimal:
    """Остаток долга по визиту: возврат не превращается в дебиторку.

    Канон — ``patient_ltv.obligation_open_debt`` (REFUND ≠ AUTOMATIC DEBT).
    """
    from app.services.patient_ltv import obligation_open_debt

    return obligation_open_debt(service_amount, paid_amount, refunded)


async def _booking_refund_totals_by_appointment(
    db: AsyncSession,
    company_id: int,
    appointment_ids: list[int] | set[int],
) -> dict[int, Decimal]:
    ids = {int(i) for i in appointment_ids if i is not None}
    if not ids:
        return {}
    rows = (
        await db.execute(
            select(FinanceOsvRow.revenue, FinanceOsvRow.expense, FinanceOsvRow.external_key).where(
                FinanceOsvRow.company_id == company_id,
                FinanceOsvRow.source == "booking_refund",
            )
        )
    ).all()
    out: dict[int, Decimal] = {}
    for rev, exp, ext in rows:
        aid = _parse_booking_refund_appointment_id(ext)
        if aid is None or aid not in ids:
            continue
        amt = abs(Decimal(str(rev or 0))) or abs(Decimal(str(exp or 0)))
        if amt <= 0:
            continue
        out[aid] = out.get(aid, Decimal("0")) + amt
    return out


def _payment_confirmation(row: SalesKpiManualSalePayment) -> str:
    if getattr(row, "rejected_at", None) is not None:
        return "rejected"
    if getattr(row, "confirmed_at", None) is not None:
        return "confirmed"
    return "pending"


def _payment_out(
    row: SalesKpiManualSalePayment,
    *,
    recorded_by_name: str | None = None,
) -> SalesKpiManualSalePaymentOut:
    return SalesKpiManualSalePaymentOut(
        id=int(row.id),
        amount=Decimal(str(row.amount or 0)),
        is_first=bool(row.is_first),
        note=row.note,
        paid_at=row.paid_at,
        recorded_by_name=recorded_by_name,
        confirmation=_payment_confirmation(row),  # type: ignore[arg-type]
    )


def _manual_sale_out(
    sale: SalesKpiManualSale,
    *,
    plan_item_name: str,
    manager_name: str,
    payments: list[SalesKpiManualSalePayment] | None = None,
    lead_manager_user_id: int | None = None,
    lead_manager_name: str | None = None,
) -> SalesKpiManualSaleOut:
    sa = Decimal(str(sale.service_amount or 0))
    pa = Decimal(str(sale.paid_amount or 0))
    first = Decimal(str(getattr(sale, "first_paid_amount", None) or pa or 0))
    stream_raw = getattr(sale, "stream_no", None)
    group_raw = getattr(sale, "group_no", None)
    pay_rows = payments if payments is not None else []
    return SalesKpiManualSaleOut(
        id=int(sale.id),
        pipeline_id=int(sale.pipeline_id),
        plan_item_id=int(sale.plan_item_id),
        plan_item_name=plan_item_name,
        manager_user_id=int(sale.manager_user_id),
        manager_name=manager_name,
        client_name=sale.client_name,
        client_phone=sale.client_phone,
        lead_id=int(sale.lead_id) if getattr(sale, "lead_id", None) is not None else None,
        lead_manager_user_id=lead_manager_user_id,
        lead_manager_name=lead_manager_name,
        stream_no=int(stream_raw) if stream_raw is not None else None,
        group_no=int(group_raw) if group_raw is not None else None,
        service_amount=sa,
        paid_amount=pa,
        first_paid_amount=first,
        debt_amount=_manual_open_debt(sale.status or "", sa, pa),
        sold_at=sale.sold_at,
        status=sale.status,
        returned_at=sale.returned_at,
        note=sale.note,
        status_reason=getattr(sale, "status_reason", None),
        counts_in_kpi=_manual_counts_in_kpi(sa, pa, sale.status),
        payments=[_payment_out(p) for p in pay_rows],
    )


async def _load_sale_payments(
    db: AsyncSession,
    sale_ids: list[int],
) -> dict[int, list[SalesKpiManualSalePayment]]:
    if not sale_ids:
        return {}
    rows = (
        await db.execute(
            select(SalesKpiManualSalePayment)
            .where(SalesKpiManualSalePayment.sale_id.in_(sale_ids))
            .order_by(SalesKpiManualSalePayment.id.asc()),
        )
    ).scalars().all()
    out: dict[int, list[SalesKpiManualSalePayment]] = {int(i): [] for i in sale_ids}
    for row in rows:
        out.setdefault(int(row.sale_id), []).append(row)
    return out


def _debtor_payment_models(
    rows: list[tuple[datetime, Decimal, str]],
) -> list[SalesKpiDebtorPayment]:
    return [
        SalesKpiDebtorPayment(paid_at=paid_at, amount=amount, kind=kind)
        for paid_at, amount, kind in rows
    ]


async def _booking_payment_events(
    db: AsyncSession,
    *,
    company_id: int,
    appointment_ids: list[int],
) -> dict[int, list[tuple[datetime, str | None]]]:
    if not appointment_ids:
        return {}
    events = (
        await db.execute(
            select(SystemAuditEvent)
            .where(
                SystemAuditEvent.company_id == company_id,
                SystemAuditEvent.entity_type == "booking_appointment",
                SystemAuditEvent.entity_id.in_(appointment_ids),
                SystemAuditEvent.action == "appointment_payment_updated",
            )
            .order_by(SystemAuditEvent.id.asc()),
        )
    ).scalars().all()
    out: dict[int, list[tuple[datetime, str | None]]] = {int(i): [] for i in appointment_ids}
    for event in events:
        if event.entity_id is None:
            continue
        out.setdefault(int(event.entity_id), []).append((event.created_at, event.details))
    return out


async def _build_sales_report(
    db: AsyncSession,
    *,
    company_id: int,
    pipe: Pipeline,
    ym,
    only_manager_id: int | None = None,
) -> SalesKpiSalesReport:
    items = await load_plan_items(db, company_id=company_id, pipeline_id=pipe.id, ym=ym)
    plan_ids = [int(i.id) for i in items]
    item_specialists = await load_plan_item_specialists(db, plan_item_ids=plan_ids)
    item_services = await load_plan_item_services(db, plan_item_ids=plan_ids)
    bonus_fund = await load_bonus_fund(db, company_id=company_id, pipeline_id=pipe.id, ym=ym)
    managers = await load_managers(db, company_id=company_id, pipeline_id=pipe.id)
    if only_manager_id is not None:
        managers = [m for m in managers if m[0] == only_manager_id]
    direction_facts = await load_direction_facts_full_paid(
        db, company_id=company_id, pipeline_id=pipe.id, ym=ym,
    )
    specialist_facts = await load_specialist_facts_full_paid(
        db, company_id=company_id, pipeline_id=pipe.id, ym=ym,
    )
    service_facts = await load_booking_service_facts(
        db, company_id=company_id, pipeline_id=pipe.id, ym=ym,
    )
    manual_facts = await load_manual_facts(db, company_id=company_id, pipeline_id=pipe.id, ym=ym)
    desk_facts = await load_desk_sale_facts_full_paid(
        db,
        company_id=company_id,
        pipeline_id=pipe.id,
        ym=ym,
        plan_items=items,
    )
    unit_prices = await load_kpi_unit_prices_by_label(
        db, company_id=company_id, pipeline_id=pipe.id, ym=ym,
    )

    board: list[SalesKpiBoardManager] = []
    for mid, mname in managers:
        raw = build_manager_lines(
            manager_id=mid,
            manager_name=mname,
            items=items,
            direction_facts=direction_facts,
            specialist_facts=specialist_facts,
            item_specialists=item_specialists,
            manual_facts=manual_facts,
            desk_facts=desk_facts,
            bonus_fund=bonus_fund,
            unit_price_by_label=unit_prices,
            item_direction_ids=item_services,
            service_facts=service_facts,
        )
        board.append(
            SalesKpiBoardManager(
                manager_id=raw["manager_id"],
                manager_name=raw["manager_name"],
                lines=[SalesKpiBoardLine(**line) for line in raw["lines"]],
                total_contribution=raw["total_contribution"],
                bonus=raw["bonus"],
                bonus_fund=raw["bonus_fund"],
            ),
        )

    return SalesKpiSalesReport(
        pipeline_id=pipe.id,
        pipeline_name=pipe.name,
        year_month=ym.isoformat()[:7],
        bonus_fund=bonus_fund,
        items=[_item_out(i, item_specialists.get(int(i.id), [])) for i in items],
        managers=board,
    )


@router.get("/weighted-plan", response_model=SalesKpiWeightedPlanOut)
async def get_weighted_plan(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    pipeline_id: int = Query(..., ge=1),
    year_month: str = Query(..., description="YYYY-MM"),
) -> SalesKpiWeightedPlanOut:
    _assert_kpi_access(current_user)
    pipe = await _load_pipeline(db, company_id, pipeline_id)
    try:
        ym = parse_year_month(year_month)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    if current_user.role in (UserRole.manager, UserRole.admin):
        if not await _is_user_assigned_pipeline(db, company_id, current_user.id, pipeline_id):
            raise HTTPException(status_code=403, detail="Вы не назначены на эту воронку")

    # Пустой месяц ← копируем последний сохранённый план (показатели, веса, эксперты, фонд).
    items, _carried = await ensure_plan_carried_forward(
        db,
        company_id=company_id,
        pipeline_id=pipeline_id,
        ym=ym,
    )
    plan_ids = [int(i.id) for i in items]
    item_specialists = await load_plan_item_specialists(db, plan_item_ids=plan_ids)
    item_services = await load_plan_item_services(db, plan_item_ids=plan_ids)
    bonus_fund = await load_bonus_fund(db, company_id=company_id, pipeline_id=pipeline_id, ym=ym)
    directions = await _load_directions_meta(db, company_id, pipeline_id, ym)
    specialists = await _load_specialists_meta(db, company_id, pipeline_id)
    managers = await load_managers(db, company_id=company_id, pipeline_id=pipeline_id)
    return SalesKpiWeightedPlanOut(
        pipeline_id=pipe.id,
        pipeline_name=pipe.name,
        year_month=ym.isoformat()[:7],
        bonus_fund=bonus_fund,
        items=[
            _item_out(i, item_specialists.get(int(i.id), []), item_services.get(int(i.id), []))
            for i in items
        ],
        directions=directions,
        specialists=specialists,
        managers=[{"id": mid, "name": name} for mid, name in managers],
    )


@router.put("/weighted-plan", status_code=status.HTTP_204_NO_CONTENT)
async def put_weighted_plan(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    body: SalesKpiWeightedPlanPut,
) -> None:
    _assert_kpi_access(current_user)
    _assert_owner(current_user)
    await _load_pipeline(db, company_id, body.pipeline_id)
    try:
        ym = parse_year_month(body.year_month)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    sales_space = await company_is_sales_mode(db, company_id)
    specialists_meta = await _load_specialists_meta(db, company_id, body.pipeline_id)
    allowed_specialist_ids = {s.id for s in specialists_meta}
    directions_meta = await _load_directions_meta(db, company_id, body.pipeline_id, ym)
    allowed_direction_ids = {d.direction_id for d in directions_meta}
    seen_specialists: dict[int, str] = {}
    seen_services: dict[int, str] = {}

    for raw in body.items:
        st = (raw.source_type or "manual").strip().lower()
        if sales_space:
            # В продажах факт KPI — из окна «Продажи» / manual; онлайн-запись не обязательна.
            st = "manual"
            raw.source_type = "manual"
            raw.direction_id = None
            raw.specialist_ids = []
            raw.direction_ids = []
        if st not in ("direction", "manual"):
            raise HTTPException(status_code=400, detail=f"Неверный source_type: {raw.source_type}")
        if st == "direction":
            sids = [int(x) for x in (raw.specialist_ids or []) if int(x) > 0]
            if not sids and not raw.direction_id and not raw.direction_ids:
                raise HTTPException(
                    status_code=400,
                    detail=f"Для «{raw.name}» привяжите хотя бы одного эксперта онлайн-записи (или направление)",
                )
            for sid in sids:
                if sid not in allowed_specialist_ids:
                    raise HTTPException(status_code=400, detail=f"Эксперт #{sid} не найден в этой воронке")
                if sid in seen_specialists:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Эксперт уже привязан к «{seen_specialists[sid]}» — один эксперт = одна услуга KPI",
                    )
                seen_specialists[sid] = raw.name.strip()
            if raw.direction_id:
                d = await db.get(BookingDirection, raw.direction_id)
                if d is None or d.company_id != company_id or d.pipeline_id != body.pipeline_id:
                    raise HTTPException(status_code=400, detail=f"Направление не найдено: {raw.direction_id}")
            for did in [int(x) for x in (raw.direction_ids or []) if int(x) > 0]:
                if did not in allowed_direction_ids:
                    raise HTTPException(status_code=400, detail=f"Услуга #{did} не найдена в этой воронке")
                if did in seen_services:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Услуга уже входит в «{seen_services[did]}» — одна услуга = один продукт",
                    )
                seen_services[did] = raw.name.strip()

    settings = (
        await db.execute(
            select(SalesKpiWeightedSettings).where(
                SalesKpiWeightedSettings.company_id == company_id,
                SalesKpiWeightedSettings.pipeline_id == body.pipeline_id,
                SalesKpiWeightedSettings.year_month == ym,
            ),
        )
    ).scalar_one_or_none()
    if settings is None:
        db.add(
            SalesKpiWeightedSettings(
                company_id=company_id,
                pipeline_id=body.pipeline_id,
                year_month=ym,
                bonus_fund=body.bonus_fund,
            ),
        )
    else:
        settings.bonus_fund = body.bonus_fund

    existing_items = await load_plan_items(db, company_id=company_id, pipeline_id=body.pipeline_id, ym=ym)
    kept_names = {(x.name or "").strip() for x in body.items}
    for old in existing_items:
        if old.name.strip() not in kept_names:
            sale_n = await db.scalar(
                select(SalesKpiManualSale.id).where(SalesKpiManualSale.plan_item_id == old.id).limit(1),
            )
            if sale_n is not None:
                raise HTTPException(
                    status_code=400,
                    detail=f"Нельзя удалить продукт «{old.name}»: есть продажи. Сначала оформите возвраты/удалите продажи.",
                )
            await db.delete(old)

    await db.flush()
    current = {
        i.name.strip(): i
        for i in await load_plan_items(db, company_id=company_id, pipeline_id=body.pipeline_id, ym=ym)
    }
    for idx, raw in enumerate(body.items):
        name = raw.name.strip()
        st = (raw.source_type or "manual").strip().lower()
        sids = [int(x) for x in (raw.specialist_ids or []) if int(x) > 0] if st == "direction" else []
        dids = [int(x) for x in (raw.direction_ids or []) if int(x) > 0] if st == "direction" else []
        # Если эксперты выбраны, направление подставим с первого эксперта (для цен записи).
        direction_id = raw.direction_id if st == "direction" else None
        if st == "direction" and sids and not direction_id:
            spec = await db.get(BookingSpecialist, sids[0])
            if spec is not None:
                direction_id = int(spec.direction_id)
        row = current.get(name)
        if row is None:
            row = SalesKpiPlanItem(
                company_id=company_id,
                pipeline_id=body.pipeline_id,
                year_month=ym,
                name=name,
                plan_qty=raw.plan_qty,
                weight_percent=raw.weight_percent,
                source_type=st,
                direction_id=direction_id,
                sort_order=raw.sort_order if raw.sort_order else idx,
            )
            db.add(row)
            await db.flush()
        else:
            row.plan_qty = raw.plan_qty
            row.weight_percent = raw.weight_percent
            row.source_type = st
            row.direction_id = direction_id
            row.sort_order = raw.sort_order if raw.sort_order else idx
            await db.flush()
        await _replace_item_specialists(db, plan_item_id=int(row.id), specialist_ids=sids)
        await _replace_item_services(db, plan_item_id=int(row.id), direction_ids=dids)

    await db.execute(
        delete(SalesKpiServicePrice).where(
            SalesKpiServicePrice.company_id == company_id,
            SalesKpiServicePrice.pipeline_id == body.pipeline_id,
            SalesKpiServicePrice.year_month == ym,
        ),
    )
    for p in body.prices:
        if p.unit_price <= 0:
            continue
        d = await db.get(BookingDirection, p.direction_id)
        if d is None or d.company_id != company_id:
            raise HTTPException(status_code=400, detail=f"Неизвестное направление: {p.direction_id}")
        db.add(
            SalesKpiServicePrice(
                company_id=company_id,
                pipeline_id=body.pipeline_id,
                year_month=ym,
                direction_id=p.direction_id,
                unit_price=p.unit_price,
            ),
        )

    await db.commit()


async def _month_plan_items(
    db: AsyncSession,
    *,
    company_id: int,
    pipeline_id: int,
    ym: date,
) -> list[SalesKpiPlanItem]:
    items, _carried = await ensure_plan_carried_forward(
        db,
        company_id=company_id,
        pipeline_id=pipeline_id,
        ym=ym,
    )
    return items


async def _service_earnings_report(
    db: AsyncSession,
    *,
    company_id: int,
    pipeline_id: int,
    pipeline_name: str,
    ym: date,
    only_manager: int | None,
) -> SalesKpiServiceEarningsReport:
    """Те же услуги, что в плане месяца. Заработок = процент услуги × приведённая сумма."""
    items = await _month_plan_items(db, company_id=company_id, pipeline_id=pipeline_id, ym=ym)
    plan_ids = [int(item.id) for item in items]
    item_services = await load_plan_item_services(db, plan_item_ids=plan_ids)
    item_specialists = await load_plan_item_specialists(db, plan_item_ids=plan_ids)
    detail, sale_counts, package_brought, package_counts = await load_brought_paid_detail(
        db, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
    )
    direction_names = await load_booking_direction_names(db, company_id=company_id)
    unit_prices = await load_kpi_unit_prices_by_label(
        db, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
    )
    refund_detail = await load_booking_brought_refunds(
        db, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
    )
    manual = await load_manual_brought_by_label(
        db, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
    )
    manual_refunds = await load_manual_refunds_by_label(
        db, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
    )
    manual_new = await load_manual_new_sales_by_label(
        db, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
    )
    for pkey, pamount in package_brought.items():
        manual[pkey] = (manual.get(pkey, Decimal("0")) + pamount).quantize(Decimal("0.01"))
    for pkey, pcount in package_counts.items():
        manual_new[pkey] = manual_new.get(pkey, 0) + pcount
    managers = await load_managers(db, company_id=company_id, pipeline_id=pipeline_id)
    if only_manager is not None:
        managers = [(mid, name) for mid, name in managers if mid == only_manager]
    out_managers: list[SalesKpiServiceEarningManager] = []
    grand = Decimal("0")
    for mid, mname in managers:
        lines: list[SalesKpiServiceEarningLine] = []
        total_brought = Decimal("0")
        total_earning = Decimal("0")
        total_sales = 0
        for item in items:
            percent = Decimal(str(item.manager_percent or 0))
            sales_count = new_sales_for_plan_item(
                manager_id=mid,
                source_type=item.source_type or "manual",
                name=item.name,
                direction_id=int(item.direction_id) if item.direction_id is not None else None,
                direction_ids=item_services.get(int(item.id), []),
                specialist_ids=item_specialists.get(int(item.id), []),
                sale_counts=sale_counts,
                manual_counts=manual_new,
                direction_names=direction_names,
                unit_price=unit_prices.get(_norm_kpi_label(item.name)),
            )
            amount = brought_for_plan_item(
                manager_id=mid,
                source_type=item.source_type or "manual",
                name=item.name,
                direction_id=int(item.direction_id) if item.direction_id is not None else None,
                direction_ids=item_services.get(int(item.id), []),
                specialist_ids=item_specialists.get(int(item.id), []),
                detail=detail,
                manual=manual,
                direction_names=direction_names,
                unit_price=unit_prices.get(_norm_kpi_label(item.name)),
                refund_detail=refund_detail,
                manual_refunds=manual_refunds,
            )
            earn = earning_from_brought(amount, percent)
            total_brought += amount
            total_earning += earn
            total_sales += sales_count
            lines.append(
                SalesKpiServiceEarningLine(
                    service_key=f"p:{int(item.id)}",
                    name=item.name,
                    manager_percent=percent,
                    sales_count=sales_count,
                    brought=amount,
                    earning=earn,
                ),
            )
        grand += total_earning
        out_managers.append(
            SalesKpiServiceEarningManager(
                manager_id=mid,
                manager_name=mname,
                lines=lines,
                total_sales=total_sales,
                total_brought=total_brought.quantize(Decimal("0.01")),
                total_earning=total_earning.quantize(Decimal("0.01")),
            ),
        )
    return SalesKpiServiceEarningsReport(
        pipeline_id=pipeline_id,
        pipeline_name=pipeline_name,
        year_month=ym.isoformat()[:7],
        managers=out_managers,
        total_earning=grand.quantize(Decimal("0.01")),
    )


@router.get("/service-rates", response_model=SalesKpiServiceRatesOut)
async def get_service_rates(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    pipeline_id: int = Query(..., ge=1),
    year_month: str = Query(..., description="YYYY-MM"),
) -> SalesKpiServiceRatesOut:
    _assert_kpi_access(current_user)
    _assert_owner(current_user)
    await _load_pipeline(db, company_id, pipeline_id)
    try:
        ym = parse_year_month(year_month)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    items = await _month_plan_items(db, company_id=company_id, pipeline_id=pipeline_id, ym=ym)
    return SalesKpiServiceRatesOut(
        pipeline_id=pipeline_id,
        items=[
            SalesKpiServiceRate(
                service_key=f"p:{int(item.id)}",
                name=item.name,
                manager_percent=Decimal(str(item.manager_percent or 0)),
            )
            for item in items
        ],
    )


def _clean_service_name(raw: str | None) -> str:
    return " ".join((raw or "").split())


async def _retarget_renamed_service(
    db: AsyncSession,
    product: SalesKpiPlanItem,
    old_name: str,
) -> None:
    """После смены названия процент считается по новому имени, не по старым привязкам."""
    await db.execute(
        delete(SalesKpiPlanItemSpecialist).where(SalesKpiPlanItemSpecialist.plan_item_id == product.id),
    )
    await db.execute(
        delete(SalesKpiPlanItemService).where(SalesKpiPlanItemService.plan_item_id == product.id),
    )
    directions = (
        await db.execute(
            select(BookingDirection).where(BookingDirection.company_id == product.company_id),
        )
    ).scalars().all()
    match_id: int | None = None
    wanted = _norm_kpi_label(product.name)
    for direction in directions:
        label = _norm_kpi_label(direction.name)
        if "архив" in label:
            continue
        if label == wanted:
            match_id = int(direction.id)
            break
    if match_id is not None:
        product.direction_id = match_id
        return
    if product.direction_id is None:
        return
    old_direction = await db.get(BookingDirection, product.direction_id)
    if old_direction is not None and _labels_same_service(old_direction.name, old_name):
        product.direction_id = None


async def apply_service_rate_edits(
    db: AsyncSession,
    *,
    company_id: int,
    pipeline_id: int,
    year_month: str | None,
    items: list,
) -> None:
    ym = None
    if year_month:
        try:
            ym = parse_year_month(year_month)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if ym is None and any((it.service_key or "").strip().startswith("new:") for it in items):
        raise HTTPException(status_code=400, detail="Укажите месяц")

    products: list[tuple[SalesKpiPlanItem, object]] = []
    for item in items:
        key = (item.service_key or "").strip()
        if key.startswith("new:"):
            if ym is None:
                raise HTTPException(status_code=400, detail="Укажите месяц")
            new_name = _clean_service_name(item.name)
            if not new_name:
                raise HTTPException(status_code=400, detail="Укажите название новой услуги")
            # Дубль названия в этом месяце
            existing_month = await load_plan_items(
                db, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
            )
            wanted = _norm_kpi_label(new_name)
            if any(_norm_kpi_label(row.name) == wanted for row in existing_month):
                raise HTTPException(status_code=400, detail=f"Услуга «{new_name}» уже есть в этом месяце")
            sort_base = max((int(row.sort_order or 0) for row in existing_month), default=-1) + 1
            product = SalesKpiPlanItem(
                company_id=company_id,
                pipeline_id=pipeline_id,
                year_month=ym,
                name=new_name,
                plan_qty=0,
                weight_percent=Decimal("0"),
                manager_percent=Decimal(str(item.manager_percent or 0)).quantize(Decimal("0.01")),
                source_type="manual",
                direction_id=None,
                sort_order=sort_base,
            )
            db.add(product)
            await db.flush()
            await _retarget_renamed_service(db, product, new_name)
            if product.direction_id is not None:
                product.source_type = "direction"
                db.add(
                    SalesKpiPlanItemService(
                        plan_item_id=int(product.id),
                        direction_id=int(product.direction_id),
                    ),
                )
            products.append((product, item))
            continue
        if not key.startswith("p:"):
            raise HTTPException(status_code=400, detail=f"Неизвестная услуга: {key}")
        product = await db.get(SalesKpiPlanItem, int(key[2:]))
        if product is None or product.company_id != company_id or product.pipeline_id != pipeline_id:
            raise HTTPException(status_code=400, detail=f"Неизвестная услуга: {key}")
        products.append((product, item))

    renames: list[tuple[SalesKpiPlanItem, str, str]] = []
    for product, item in products:
        key = (item.service_key or "").strip()
        if key.startswith("new:"):
            continue  # уже создали с нужным именем
        if item.name is None:
            continue
        if ym is None:
            raise HTTPException(status_code=400, detail="Укажите месяц")
        if product.year_month != ym:
            raise HTTPException(status_code=400, detail="Услуга не из этого месяца")
        new_name = _clean_service_name(item.name)
        if not new_name:
            raise HTTPException(status_code=400, detail="Укажите название услуги")
        if _norm_kpi_label(new_name) == _norm_kpi_label(product.name):
            product.name = new_name
            continue
        renames.append((product, product.name, new_name))

    if renames:
        if ym is None:
            raise HTTPException(status_code=400, detail="Укажите месяц")
        month_rows = await load_plan_items(db, company_id=company_id, pipeline_id=pipeline_id, ym=ym)
        final_by_id = {int(row.id): _norm_kpi_label(row.name) for row in month_rows}
        for product, _old_name, new_name in renames:
            final_by_id[int(product.id)] = _norm_kpi_label(new_name)
        seen: dict[str, int] = {}
        for item_id, label in final_by_id.items():
            if not label:
                continue
            if label in seen:
                raise HTTPException(status_code=400, detail="Такая услуга уже есть в этом месяце")
            seen[label] = item_id
        for product, _old_name, _new_name in renames:
            product.name = f"~{int(product.id)}"
        await db.flush()
        for product, old_name, new_name in renames:
            product.name = new_name
            await _retarget_renamed_service(db, product, old_name)

    for product, item in products:
        percent = Decimal(str(item.manager_percent or 0)).quantize(Decimal("0.01"))
        label = _norm_kpi_label(product.name)
        siblings = (
            await db.execute(
                select(SalesKpiPlanItem).where(
                    SalesKpiPlanItem.company_id == company_id,
                    SalesKpiPlanItem.pipeline_id == pipeline_id,
                ),
            )
        ).scalars().all()
        for row in siblings:
            if _norm_kpi_label(row.name) == label:
                row.manager_percent = percent


@router.put("/service-rates", status_code=status.HTTP_204_NO_CONTENT)
async def put_service_rates(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    body: SalesKpiServiceRatesPut,
) -> None:
    _assert_kpi_access(current_user)
    _assert_owner(current_user)
    await _load_pipeline(db, company_id, body.pipeline_id)
    await apply_service_rate_edits(
        db,
        company_id=company_id,
        pipeline_id=body.pipeline_id,
        year_month=body.year_month,
        items=body.items,
    )
    await db.commit()


@router.get("/service-earnings", response_model=SalesKpiServiceEarningsReport)
async def service_earnings(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    pipeline_id: int = Query(..., ge=1),
    year_month: str = Query(..., description="YYYY-MM"),
) -> SalesKpiServiceEarningsReport:
    _assert_kpi_access(current_user)
    pipe = await _load_pipeline(db, company_id, pipeline_id)
    try:
        ym = parse_year_month(year_month)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    only_manager: int | None = None
    if current_user.role == UserRole.manager:
        if not await _is_user_assigned_pipeline(db, company_id, current_user.id, pipeline_id):
            raise HTTPException(status_code=403, detail="Вы не назначены на эту воронку")
        only_manager = current_user.id
    elif current_user.role == UserRole.admin:
        if not await _is_user_assigned_pipeline(db, company_id, current_user.id, pipeline_id):
            raise HTTPException(status_code=403, detail="Вы не назначены на эту воронку")
    return await _service_earnings_report(
        db,
        company_id=company_id,
        pipeline_id=pipeline_id,
        pipeline_name=pipe.name,
        ym=ym,
        only_manager=only_manager,
    )


def _pay_status(price: Decimal, paid: Decimal) -> str:
    if paid <= 0:
        return "none"
    if is_full_payment(price, paid):
        return "full"
    return "partial"


async def _service_earning_detail(
    db: AsyncSession,
    *,
    company_id: int,
    pipeline_id: int,
    ym: date,
    manager_id: int,
    plan_item_id: int,
) -> SalesKpiEarningDetailOut:
    items = await _month_plan_items(db, company_id=company_id, pipeline_id=pipeline_id, ym=ym)
    item = next((x for x in items if int(x.id) == plan_item_id), None)
    if item is None:
        raise HTTPException(status_code=404, detail="Услуга плана не найдена")
    managers = await load_managers(db, company_id=company_id, pipeline_id=pipeline_id)
    active_manager_ids = {int(mid) for mid, _name in managers}
    manager_name = next((name for mid, name in managers if mid == manager_id), f"#{manager_id}")
    item_services = await load_plan_item_services(db, plan_item_ids=[plan_item_id])
    item_specialists = await load_plan_item_specialists(db, plan_item_ids=[plan_item_id])
    direction_names = await load_booking_direction_names(db, company_id=company_id)
    unit_prices = await load_kpi_unit_prices_by_label(
        db, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
    )
    detail, sale_counts, package_brought, package_counts = await load_brought_paid_detail(
        db, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
    )
    refund_detail = await load_booking_brought_refunds(
        db, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
    )
    manual = await load_manual_brought_by_label(
        db, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
    )
    manual_refunds = await load_manual_refunds_by_label(
        db, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
    )
    manual_new = await load_manual_new_sales_by_label(
        db, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
    )
    for pkey, pamount in package_brought.items():
        manual[pkey] = (manual.get(pkey, Decimal("0")) + pamount).quantize(Decimal("0.01"))
    for pkey, pcount in package_counts.items():
        manual_new[pkey] = manual_new.get(pkey, 0) + pcount
    label = _norm_kpi_label(item.name)
    unit_price = unit_prices.get(label)
    direction_ids = item_services.get(plan_item_id, [])
    specialist_ids = item_specialists.get(plan_item_id, [])
    source_type = item.source_type or "manual"
    sales_count = new_sales_for_plan_item(
        manager_id=manager_id,
        source_type=source_type,
        name=item.name,
        direction_id=int(item.direction_id) if item.direction_id is not None else None,
        direction_ids=direction_ids,
        specialist_ids=specialist_ids,
        sale_counts=sale_counts,
        manual_counts=manual_new,
        direction_names=direction_names,
        unit_price=unit_price,
    )
    brought = brought_for_plan_item(
        manager_id=manager_id,
        source_type=source_type,
        name=item.name,
        direction_id=int(item.direction_id) if item.direction_id is not None else None,
        direction_ids=direction_ids,
        specialist_ids=specialist_ids,
        detail=detail,
        manual=manual,
        direction_names=direction_names,
        unit_price=unit_price,
        refund_detail=refund_detail,
        manual_refunds=manual_refunds,
    )

    start, end = month_bounds(ym)
    rows: list[SalesKpiEarningDetailRow] = []
    named_dirs = set(service_direction_ids(item.name, direction_names))
    if direction_ids:
        named_dirs |= {int(d) for d in direction_ids}

    # KPI/пакетные продажи (в т.ч. Интенсив с source_type=direction):
    # список как у «Курс 15» — клиент, сумма, оплата, статус. Раньше direction
    # пропускал SalesKpiManualSale → модалка «Нет продаж» при ненулевом Привёл.
    fio_owners = await load_fio_crm_owner_managers(
        db, company_id=company_id, pipeline_id=pipeline_id,
    )
    sale_rows = (
        await db.execute(
            select(SalesKpiManualSale, SalesKpiPlanItem.name, Lead.manager_id)
            .join(SalesKpiPlanItem, SalesKpiPlanItem.id == SalesKpiManualSale.plan_item_id)
            .join(Lead, Lead.id == SalesKpiManualSale.lead_id, isouter=True)
            .where(
                SalesKpiManualSale.company_id == company_id,
                SalesKpiManualSale.pipeline_id == pipeline_id,
                SalesKpiManualSale.paid_amount > 0,
                SalesKpiManualSale.status != "refused",
            )
            .order_by(SalesKpiManualSale.sold_at.desc()),
        )
    ).all()
    sale_ids = [int(s.id) for s, pname, _lm in sale_rows if _norm_kpi_label(str(pname or "")) == label]
    pays_by_sale: dict[int, list[tuple[datetime, Decimal, int]]] = {}
    if sale_ids:
        pay_rows = (
            await db.execute(
                select(
                    SalesKpiManualSalePayment.sale_id,
                    SalesKpiManualSalePayment.amount,
                    SalesKpiManualSalePayment.paid_at,
                    SalesKpiManualSale.opened_manager_user_id,
                    SalesKpiManualSale.manager_user_id,
                    Lead.manager_id,
                    SalesKpiManualSale.client_name,
                )
                .join(SalesKpiManualSale, SalesKpiManualSale.id == SalesKpiManualSalePayment.sale_id)
                .join(Lead, Lead.id == SalesKpiManualSale.lead_id, isouter=True)
                .where(
                    SalesKpiManualSalePayment.sale_id.in_(sale_ids),
                    SalesKpiManualSalePayment.amount > 0,
                    SalesKpiManualSalePayment.confirmed_at.is_not(None),
                    SalesKpiManualSalePayment.rejected_at.is_(None),
                    SalesKpiManualSalePayment.paid_at.is_not(None),
                )
                .order_by(SalesKpiManualSalePayment.paid_at.asc(), SalesKpiManualSalePayment.id.asc()),
            )
        ).all()
        for sale_id, amount, paid_at, opened_mid, sale_mid, lead_mid, client_name in pay_rows:
            fk = fio_key(str(client_name or ""))
            mid = kpi_client_owner_manager_id(
                opened_manager_id=int(opened_mid) if opened_mid is not None else None,
                sale_manager_id=int(sale_mid) if sale_mid is not None else None,
                lead_manager_id=int(lead_mid) if lead_mid is not None else None,
                fio_crm_manager_id=fio_owners.get(fk) if fk else None,
                client_name=str(client_name or ""),
            )
            if sale_id is None or mid is None or paid_at is None:
                continue
            at = paid_at if paid_at.tzinfo else paid_at.replace(tzinfo=UTC)
            board_mid = payment_manager_on_board(
                owner_id=int(mid),
                sale_manager_id=int(sale_mid) if sale_mid is not None else None,
                paid_at=at,
                active_manager_ids=active_manager_ids,
            )
            pays_by_sale.setdefault(int(sale_id), []).append(
                (at, Decimal(str(amount or 0)).quantize(Decimal("0.01")), int(board_mid)),
            )

    for sale, pname, lead_mid in sale_rows:
        if _norm_kpi_label(str(pname or "")) != label:
            continue
        fk = fio_key(str(sale.client_name or ""))
        owner_mid = kpi_client_owner_manager_id(
            opened_manager_id=int(sale.opened_manager_user_id)
            if sale.opened_manager_user_id is not None
            else None,
            sale_manager_id=int(sale.manager_user_id) if sale.manager_user_id is not None else None,
            lead_manager_id=int(lead_mid) if lead_mid is not None else None,
            fio_crm_manager_id=fio_owners.get(fk) if fk else None,
            client_name=str(sale.client_name or ""),
        )
        if kpi_client_excluded_from_brought(str(sale.client_name or "")):
            continue
        price = Decimal(str(sale.service_amount or 0)).quantize(Decimal("0.01"))
        paid = Decimal(str(sale.paid_amount or 0)).quantize(Decimal("0.01"))
        force = course_brought_force_entry(ym=ym, client_name=str(sale.client_name or ""))
        force_mid: int | None = None
        if force is not None and is_main_course_product(item.name) and paid >= force[1]:
            force_mid = await resolve_course_brought_force_manager_id(
                db, company_id=company_id, spec=force[0],
            )
        force_for_me = force_mid is not None and int(force_mid) == int(manager_id)
        # Разовый зачёт другому менеджеру — строку у открывшего не показываем.
        if force_mid is not None and not force_for_me:
            continue
        board_owner = sale_board_manager_id(
            owner_id=owner_mid,
            sale_manager_id=int(sale.manager_user_id) if sale.manager_user_id is not None else None,
            ym=ym,
            active_manager_ids=active_manager_ids,
        )
        if board_owner != manager_id and not force_for_me:
            continue
        sold_at = _as_utc(sale.sold_at) if sale.sold_at is not None else None
        is_new = sold_at is not None and start <= sold_at < end and paid > 0
        payments = pays_by_sale.get(int(sale.id), [])
        brought_amt = Decimal("0.00")
        month_paid_amt = Decimal("0.00")
        for paid_at, amt, mid in payments:
            if mid != manager_id and not force_for_me:
                continue
            if paid_at < start or paid_at >= end:
                continue
            pay = Decimal(str(amt or 0)).quantize(Decimal("0.01"))
            if pay > 0:
                month_paid_amt = (month_paid_amt + pay).quantize(Decimal("0.01"))
        if is_main_course_product(item.name):
            for paid_at, mid, credit in course_stage_credits_for_payments(
                service_amount=price,
                payments=payments,
            ):
                if mid != manager_id:
                    continue
                if paid_at < start or paid_at >= end:
                    continue
                brought_amt += credit
            brought_amt = course_brought_month_override(
                ym=ym,
                client_name=str(sale.client_name or ""),
                computed=brought_amt,
            )
            if force_for_me and force is not None:
                # Разово: доплата в Привёл (не Новых). force=0 — строка видна, в зачёт не входит.
                brought_amt = force[1]
                if month_paid_amt < force[1]:
                    month_paid_amt = force[1]
                is_new = False
        elif protocol_brought_waits_for_full_price(item.name):
            for paid_at, mid, credit in protocol_full_pay_credits_for_payments(
                service_amount=price,
                payments=payments,
            ):
                if mid != manager_id:
                    continue
                if paid_at < start or paid_at >= end:
                    continue
                brought_amt += credit
        else:
            for paid_at, amt, mid in payments:
                if mid != manager_id:
                    continue
                if paid_at < start or paid_at >= end:
                    continue
                brought_amt += amt

        # Продажа без строк журнала: legacy — вся оплата в месяц sold_at у владельца
        if not payments and is_new and paid > 0:
            month_paid_amt = paid
            if is_main_course_product(item.name):
                brought_amt = course_brought_from_gross(price, paid)
            elif protocol_brought_waits_for_full_price(item.name):
                brought_amt = paid if is_full_payment(price, paid) else Decimal("0.00")
            else:
                brought_amt = paid if is_full_payment(price, paid) else Decimal("0.00")

        # Неполная / ниже мин. — в списке показываем, в Привёл не кладём.
        if not is_new and brought_amt <= 0 and month_paid_amt <= 0:
            continue
        if is_new and brought_amt <= 0 and month_paid_amt <= 0 and paid <= 0:
            continue
        if is_new:
            if brought_amt > 0:
                note = "открыт в месяце"
            elif is_main_course_product(item.name):
                note = "ниже мин. — показано, не в оплату"
            elif protocol_brought_waits_for_full_price(item.name):
                note = "неполная — показано, не в оплату"
            else:
                note = "неполная — показано, не в оплату"
        elif brought_amt > 0 and protocol_brought_waits_for_full_price(item.name) and brought_amt > month_paid_amt:
            note = "закрытие цены · вся накопленная сумма"
        elif brought_amt > 0:
            note = "этап / доплата в месяце"
        elif force_for_me and force is not None and force[1] <= 0:
            note = "не в оплату · не в зачёт"
        elif protocol_brought_waits_for_full_price(item.name) or is_main_course_product(item.name):
            note = (
                "ниже мин. — показано, не в оплату"
                if is_main_course_product(item.name)
                else "неполная — показано, не в оплату"
            )
        else:
            note = "показано, не в оплату менеджеру"
        rows.append(
            SalesKpiEarningDetailRow(
                source="kpi",
                source_id=int(sale.id),
                client_name=str(sale.client_name or ""),
                service_amount=price,
                paid_amount=paid,
                pay_status=_pay_status(price, paid),
                sold_at=sold_at,
                in_brought=brought_amt > 0,
                brought_amount=brought_amt.quantize(Decimal("0.01")),
                month_paid_amount=month_paid_amt.quantize(Decimal("0.01")),
                is_new=is_new,
                note=note,
            ),
        )

    # Запись месяца: владелец карточки CRM; если уже есть KPI на то же ФИО+услугу — визит не дублируем.
    if named_dirs or (source_type or "") == "direction":
        from app.services.patient_ltv import classify_product_kind

        kpi_fio_kinds = await _manual_sale_fio_product_kinds(
            db, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
        )
        creator = aliased(User)
        responsible = aliased(User)
        appt_q = (
            select(
                BookingAppointment,
                BookingDirection.name,
                creator.role,
                responsible.role,
                Lead.manager_id,
            )
            .join(BookingDirection, BookingDirection.id == BookingAppointment.direction_id)
            .join(Lead, Lead.id == BookingAppointment.lead_id, isouter=True)
            .join(PipelineStage, PipelineStage.id == Lead.status_id, isouter=True)
            .join(creator, creator.id == BookingAppointment.created_by_user_id, isouter=True)
            .join(responsible, responsible.id == BookingAppointment.responsible_manager_id, isouter=True)
            .where(
                BookingAppointment.company_id == company_id,
                BookingAppointment.start_at >= start,
                BookingAppointment.start_at < end,
                BookingAppointment.paid_amount > 0,
                BookingAppointment.status.notin_(tuple(BOOKING_EXCLUDED_FROM_KPI_STATUSES)),
                or_(
                    BookingAppointment.pipeline_id == pipeline_id,
                    PipelineStage.pipeline_id == pipeline_id,
                ),
            )
            .order_by(BookingAppointment.start_at.desc())
        )
        if named_dirs:
            appt_q = appt_q.where(BookingAppointment.direction_id.in_(named_dirs))
        appt_rows = (await db.execute(appt_q)).all()
        specs = {int(s) for s in specialist_ids} if specialist_ids else set()
        for appt, dname, created_role, responsible_role, lead_mid in appt_rows:
            mid = booking_client_owner_manager_id(
                lead_manager_id=int(lead_mid) if lead_mid is not None else None,
                created_by=appt.created_by_user_id,
                created_role=created_role,
                responsible_id=appt.responsible_manager_id,
                responsible_role=responsible_role,
            )
            if mid != manager_id:
                continue
            if kpi_client_excluded_from_brought(str(appt.patient_name or "")):
                continue
            if specs and int(appt.specialist_id or 0) not in specs:
                if (source_type or "") == "direction":
                    continue
            if not _labels_same_service(dname, item.name) and int(appt.direction_id) not in named_dirs:
                continue
            kind = classify_product_kind(str(dname or item.name or ""))
            fk = fio_key(str(appt.patient_name or ""))
            if fk and kind in {"main_course", "course_15", "protocol"} and (fk, kind) in kpi_fio_kinds:
                # Уже есть KPI-продажа (Курбонзода Хусейн / хусейн) — запись не дублируем.
                continue
            price = Decimal(str(appt.service_amount or 0)).quantize(Decimal("0.01"))
            paid = Decimal(str(appt.paid_amount or 0)).quantize(Decimal("0.01"))
            is_new = True  # визит месяца с оплатой = «Новых» по записи
            if is_main_course_product(item.name):
                brought_amt = course_brought_from_gross(price, paid)
            else:
                # Курс 15 / протокол / прочее: в Привёл только полная оплата
                brought_amt = paid if is_full_payment(price, paid) else Decimal("0.00")
            # Неполная видна в списке (серым), в Привёл / % не входит.
            if brought_amt > 0:
                note = str(dname or "запись")
            elif is_main_course_product(item.name):
                note = "ниже мин. — показано, не в оплату"
            else:
                note = "неполная — показано, не в оплату"
            rows.append(
                SalesKpiEarningDetailRow(
                    source="booking",
                    source_id=int(appt.id),
                    client_name=str(appt.patient_name or ""),
                    service_amount=price,
                    paid_amount=paid,
                    pay_status=_pay_status(price, paid),
                    sold_at=appt.start_at,
                    in_brought=brought_amt > 0,
                    brought_amount=brought_amt.quantize(Decimal("0.01")),
                    month_paid_amount=paid.quantize(Decimal("0.01")),
                    is_new=is_new,
                    note=note,
                ),
            )

    # Сначала зачтённые в Привёл, потом неполные «не в оплату»; внутри — по дате.
    rows.sort(
        key=lambda r: (
            0 if r.in_brought else 1,
            r.sold_at is None,
            -(r.sold_at.timestamp() if r.sold_at else 0),
        ),
    )
    rows_brought = sum((r.brought_amount for r in rows), Decimal("0")).quantize(Decimal("0.01"))
    return SalesKpiEarningDetailOut(
        pipeline_id=pipeline_id,
        year_month=ym.isoformat()[:7],
        manager_id=manager_id,
        manager_name=manager_name,
        service_key=f"p:{plan_item_id}",
        service_name=str(item.name or ""),
        sales_count=sales_count,
        brought=brought.quantize(Decimal("0.01")),
        rows_brought=rows_brought,
        rows=rows,
    )


@router.get("/service-earnings/detail", response_model=SalesKpiEarningDetailOut)
async def service_earnings_detail(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    pipeline_id: int = Query(..., ge=1),
    year_month: str = Query(..., description="YYYY-MM"),
    manager_id: int = Query(..., ge=1),
    plan_item_id: int = Query(..., ge=1),
) -> SalesKpiEarningDetailOut:
    """Короткий отчёт: кто и на сколько по услуге менеджера (клик по «Новых»)."""
    _assert_kpi_access(current_user)
    await _load_pipeline(db, company_id, pipeline_id)
    try:
        ym = parse_year_month(year_month)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if current_user.role == UserRole.manager:
        if not await _is_user_assigned_pipeline(db, company_id, current_user.id, pipeline_id):
            raise HTTPException(status_code=403, detail="Вы не назначены на эту воронку")
        if int(current_user.id) != manager_id:
            raise HTTPException(status_code=403, detail="Можно смотреть только свой отчёт")
    elif current_user.role == UserRole.admin:
        if not await _is_user_assigned_pipeline(db, company_id, current_user.id, pipeline_id):
            raise HTTPException(status_code=403, detail="Вы не назначены на эту воронку")
    return await _service_earning_detail(
        db,
        company_id=company_id,
        pipeline_id=pipeline_id,
        ym=ym,
        manager_id=manager_id,
        plan_item_id=plan_item_id,
    )


@router.get("/sales-report", response_model=SalesKpiSalesReport)
async def sales_report(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    pipeline_id: int = Query(..., ge=1),
    year_month: str = Query(..., description="YYYY-MM"),
) -> SalesKpiSalesReport:
    _assert_kpi_access(current_user)
    pipe = await _load_pipeline(db, company_id, pipeline_id)
    try:
        ym = parse_year_month(year_month)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    only_manager: int | None = None
    if current_user.role == UserRole.manager:
        if not await _is_user_assigned_pipeline(db, company_id, current_user.id, pipeline_id):
            raise HTTPException(status_code=403, detail="Вы не назначены на эту воронку")
        only_manager = current_user.id
    elif current_user.role == UserRole.admin:
        if not await _is_user_assigned_pipeline(db, company_id, current_user.id, pipeline_id):
            raise HTTPException(status_code=403, detail="Вы не назначены на эту воронку")

    return await _build_sales_report(
        db,
        company_id=company_id,
        pipe=pipe,
        ym=ym,
        only_manager_id=only_manager,
    )


@router.get("/managers", response_model=list[dict])
async def list_kpi_managers(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    pipeline_id: int = Query(..., ge=1),
) -> list[dict]:
    _assert_kpi_access(current_user)
    await _load_pipeline(db, company_id, pipeline_id)
    managers = await load_managers(db, company_id=company_id, pipeline_id=pipeline_id)
    return [{"id": mid, "name": name} for mid, name in managers]


@router.get("/manual-sales", response_model=list[SalesKpiManualSaleOut])
async def list_manual_sales(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    pipeline_id: int = Query(..., ge=1),
    year_month: str = Query(..., description="YYYY-MM"),
) -> list[SalesKpiManualSaleOut]:
    _assert_kpi_access(current_user)
    if current_user.role != UserRole.manager:
        _assert_admin_or_owner(current_user)
    await _load_pipeline(db, company_id, pipeline_id)
    try:
        ym = parse_year_month(year_month)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    start, end = month_bounds(ym)
    # Окно лечения 3 месяца: июнь при просмотре сентября → sold_at >= June 1.
    horizon_start, _ = month_bounds(shift_year_month(ym, -3))

    lead_manager = aliased(User)
    rows = (
        await db.execute(
            select(
                SalesKpiManualSale,
                SalesKpiPlanItem.name,
                User.full_name,
                User.email,
                Lead.manager_id,
                lead_manager.full_name,
                lead_manager.email,
            )
            .join(SalesKpiPlanItem, SalesKpiPlanItem.id == SalesKpiManualSale.plan_item_id)
            .join(User, User.id == SalesKpiManualSale.manager_user_id)
            .outerjoin(
                Lead,
                and_(Lead.id == SalesKpiManualSale.lead_id, Lead.company_id == company_id),
            )
            .outerjoin(lead_manager, lead_manager.id == Lead.manager_id)
            .where(
                SalesKpiManualSale.company_id == company_id,
                SalesKpiManualSale.pipeline_id == pipeline_id,
                *([SalesKpiManualSale.manager_user_id == int(current_user.id)] if current_user.role == UserRole.manager else []),
                SalesKpiManualSale.sold_at < end,
                or_(
                    # В выбранном месяце — все записи (в т.ч. возврат / отказ / завершён).
                    and_(
                        SalesKpiManualSale.sold_at >= start,
                        SalesKpiManualSale.sold_at < end,
                    ),
                    # Активные курсы тянутся, пока есть долг или не прошли 3 месяца лечения.
                    and_(
                        SalesKpiManualSale.status == "active",
                        or_(
                            SalesKpiManualSale.paid_amount < SalesKpiManualSale.service_amount,
                            SalesKpiManualSale.sold_at >= horizon_start,
                        ),
                    ),
                ),
            )
            .order_by(SalesKpiManualSale.sold_at.desc(), SalesKpiManualSale.id.desc()),
        )
    ).all()

    sale_ids = [int(sale.id) for sale, *_ in rows]
    payments_by_sale = await _load_sale_payments(db, sale_ids)
    out: list[SalesKpiManualSaleOut] = []
    for sale, item_name, full_name, email, lead_mid, lead_name, lead_email in rows:
        out.append(
            _manual_sale_out(
                sale,
                plan_item_name=str(item_name),
                manager_name=str(full_name or email or f"#{sale.manager_user_id}"),
                payments=payments_by_sale.get(int(sale.id), []),
                lead_manager_user_id=int(lead_mid) if lead_mid is not None else None,
                lead_manager_name=(
                    str(lead_name or lead_email or f"#{lead_mid}") if lead_mid is not None else None
                ),
            ),
        )
    return out


@router.get("/my-courses", response_model=list[SalesKpiManualSaleOut])
async def list_my_course_sales(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> list[SalesKpiManualSaleOut]:
    """Курсы менеджера — только его продажи. Админ воронки и владелец видят курсы всех менеджеров."""
    if current_user.role not in (UserRole.manager, UserRole.admin, UserRole.owner):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Раздел для менеджера или админа")
    filters = [SalesKpiManualSale.company_id == company_id]
    if current_user.role == UserRole.manager:
        filters.append(SalesKpiManualSale.manager_user_id == int(current_user.id))
    rows = (
        await db.execute(
            select(SalesKpiManualSale, SalesKpiPlanItem.name, User.full_name, User.email)
            .join(SalesKpiPlanItem, SalesKpiPlanItem.id == SalesKpiManualSale.plan_item_id)
            .join(User, User.id == SalesKpiManualSale.manager_user_id)
            .where(*filters)
            .order_by(SalesKpiManualSale.sold_at.desc(), SalesKpiManualSale.id.desc())
        )
    ).all()
    course_rows = [(sale, item_name, full_name, email) for sale, item_name, full_name, email in rows if _is_course_product(str(item_name))]
    payments_by_sale = await _load_sale_payments(db, [int(sale.id) for sale, *_ in course_rows])
    return [
        _manual_sale_out(
            sale,
            plan_item_name=str(item_name),
            manager_name=str(full_name or email or f"#{sale.manager_user_id}"),
            payments=payments_by_sale.get(int(sale.id), []),
        )
        for sale, item_name, full_name, email in course_rows
    ]


@router.get("/manual-sales/payments", response_model=list[SalesKpiManualPaymentJournalRow])
async def manual_payment_journal(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    pipeline_id: int = Query(..., ge=1),
    q: str = Query(default="", max_length=120),
) -> list[SalesKpiManualPaymentJournalRow]:
    """Журнал оплат курсов и протоколов: когда, кто внёс, сколько."""
    _assert_kpi_access(current_user)
    _assert_admin_or_owner(current_user)
    await _load_pipeline(db, company_id, pipeline_id)
    rows = (
        await db.execute(
            select(SalesKpiManualSale, SalesKpiPlanItem.name, User.full_name, User.email)
            .join(SalesKpiPlanItem, SalesKpiPlanItem.id == SalesKpiManualSale.plan_item_id)
            .join(User, User.id == SalesKpiManualSale.manager_user_id)
            .where(
                SalesKpiManualSale.company_id == company_id,
                SalesKpiManualSale.pipeline_id == pipeline_id,
            )
            .order_by(SalesKpiManualSale.sold_at.desc(), SalesKpiManualSale.id.desc()),
        )
    ).all()
    sale_ids = [int(sale.id) for sale, *_ in rows]
    payments_by_sale = await _load_sale_payments(db, sale_ids)
    actor_ids: set[int] = set()
    for sale, *_ in rows:
        if sale.created_by_user_id:
            actor_ids.add(int(sale.created_by_user_id))
        for pay in payments_by_sale.get(int(sale.id), []):
            if pay.created_by_user_id:
                actor_ids.add(int(pay.created_by_user_id))
    actors: dict[int, str] = {}
    if actor_ids:
        urows = (
            await db.execute(select(User.id, User.full_name, User.email).where(User.id.in_(list(actor_ids))))
        ).all()
        for uid, full_name, email in urows:
            actors[int(uid)] = str(full_name or email or f"#{uid}")

    journal: list[SalesKpiManualPaymentJournalRow] = []
    for sale, item_name, mgr_name, mgr_email in rows:
        manager = str(mgr_name or mgr_email or f"#{sale.manager_user_id}")
        pays = payments_by_sale.get(int(sale.id), [])
        covered = Decimal("0")
        for pay in pays:
            if _payment_confirmation(pay) != "confirmed":
                continue
            covered += Decimal(str(pay.amount or 0))
            who = actors.get(int(pay.created_by_user_id)) if pay.created_by_user_id else None
            journal.append(
                SalesKpiManualPaymentJournalRow(
                    sale_id=int(sale.id),
                    payment_id=int(pay.id),
                    paid_at=pay.paid_at,
                    client_name=sale.client_name,
                    client_phone=sale.client_phone,
                    plan_item_name=str(item_name),
                    amount=Decimal(str(pay.amount or 0)),
                    is_first=bool(pay.is_first),
                    note=pay.note,
                    manager_name=manager,
                    recorded_by_name=who,
                ),
            )
        gap = Decimal(str(sale.paid_amount or 0)) - covered
        if gap > 0 and sale.sold_at is not None:
            who_id = int(sale.created_by_user_id) if sale.created_by_user_id else None
            journal.append(
                SalesKpiManualPaymentJournalRow(
                    sale_id=int(sale.id),
                    payment_id=None,
                    paid_at=sale.sold_at,
                    client_name=sale.client_name,
                    client_phone=sale.client_phone,
                    plan_item_name=str(item_name),
                    amount=gap,
                    is_first=True,
                    note="Первый платёж",
                    manager_name=manager,
                    recorded_by_name=actors.get(who_id) if who_id else None,
                ),
            )
    journal.sort(key=lambda r: r.paid_at, reverse=True)
    needle = " ".join((q or "").lower().split())
    if needle:
        journal = [
            row
            for row in journal
            if needle in " ".join(
                [
                    row.client_name,
                    row.client_phone,
                    row.plan_item_name,
                    row.manager_name,
                    row.recorded_by_name or "",
                    row.note or "",
                    f"{row.amount}",
                ],
            ).lower()
        ]
    return journal


@router.get("/leads/search", response_model=SalesKpiLeadSearchOut)
async def search_leads_for_manual_sale(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    q: str = Query(..., min_length=1, max_length=120, description="ФИО / телефон / Lead ID"),
    limit: int = Query(20, ge=1, le=40),
) -> SalesKpiLeadSearchOut:
    """Lead picker search for new KPI sales. Multiple Leads per phone → all shown, no auto-select."""
    _assert_kpi_access(current_user)
    if current_user.role != UserRole.manager:
        _assert_admin_or_owner(current_user)
    from app.services.kpi_lead_search import search_leads_for_kpi_sale

    items_raw = await search_leads_for_kpi_sale(db, company_id=company_id, q=q, limit=limit)
    items = [SalesKpiLeadSearchItem(**row) for row in items_raw]
    return SalesKpiLeadSearchOut(
        q=q.strip(),
        count=len(items),
        note=(
            "Каждый Lead — отдельный кандидат. Один телефон может относиться к нескольким "
            "детям — выберите явно. Без auto-select и без phone merge."
        ),
        items=items,
    )


@router.get("/program-requests")
async def list_curator_program_requests(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> list[dict]:
    """Заявки на курс/протокол. Менеджер заполняет запись, админ видит все."""
    _assert_kpi_access(current_user)
    if current_user.role != UserRole.manager:
        _assert_admin_or_owner(current_user)
    from app.services.curator_program_request import list_pending_requests

    rows = await list_pending_requests(db, company_id=company_id)
    if current_user.role == UserRole.manager:
        uid = int(current_user.id)
        rows = [row for row in rows if row.get("manager_user_id") == uid]
    return rows


@router.post("/program-requests/{request_id}/dismiss", status_code=status.HTTP_204_NO_CONTENT)
async def dismiss_curator_program_request(
    request_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> None:
    _assert_kpi_access(current_user)
    if current_user.role == UserRole.manager:
        from app.models import CuratorProgramRequest

        row = await db.get(CuratorProgramRequest, request_id)
        if row is None or row.company_id != company_id or row.manager_user_id != int(current_user.id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Это не ваша заявка")
    else:
        _assert_admin_or_owner(current_user)
    from app.services.curator_program_request import dismiss_program_request

    await dismiss_program_request(db, company_id=company_id, request_id=request_id)


@router.post("/manual-sales", response_model=SalesKpiManualSaleOut, status_code=status.HTTP_201_CREATED)
async def create_manual_sale(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    body: SalesKpiManualSaleCreate,
) -> SalesKpiManualSaleOut:
    _assert_kpi_access(current_user)
    manager_fills = current_user.role == UserRole.manager
    if manager_fills and int(body.manager_user_id) != int(current_user.id):
        raise HTTPException(status_code=400, detail="Менеджер записывает продажу только на себя")
    if not manager_fills:
        _assert_admin_or_owner(current_user)
    await _load_pipeline(db, company_id, body.pipeline_id)

    item = await db.get(SalesKpiPlanItem, body.plan_item_id)
    if item is None or item.company_id != company_id or item.pipeline_id != body.pipeline_id:
        raise HTTPException(status_code=400, detail="Продукт плана не найден")
    # CRM-DN: direction (услуги из онлайн-записи) тоже можно завести формой «Добавить продажу».
    if item.source_type not in ("manual", "direction"):
        raise HTTPException(status_code=400, detail="Нельзя выбрать этот тип продукта для продажи KPI")

    manager = await db.get(User, body.manager_user_id)
    if manager is None or manager.company_id != company_id or manager.role != UserRole.manager:
        raise HTTPException(status_code=400, detail="Укажите менеджера компании")
    if not await _is_user_assigned_pipeline(db, company_id, body.manager_user_id, body.pipeline_id):
        raise HTTPException(status_code=400, detail="Менеджер не назначен на воронку")

    if body.paid_amount > body.service_amount:
        raise HTTPException(status_code=400, detail="Оплата не может быть больше стоимости")
    second_paid = Decimal(str(body.second_paid_amount or 0))
    first_paid = Decimal(str(body.paid_amount or 0))
    if first_paid + second_paid > body.service_amount:
        raise HTTPException(status_code=400, detail="Сумма платежей не может быть больше стоимости")

    from app.services.audit import write_audit_event
    from app.services.kpi_lead_search import resolve_kpi_sale_lead_id

    # lead_id=None → unresolved (explicit); never infer from phone.
    link_lead_id = await resolve_kpi_sale_lead_id(db, company_id=company_id, lead_id=body.lead_id)

    total_paid = first_paid + second_paid
    # Сумма менеджера ждёт подтверждения и не входит в выручку, пока бухгалтер не скажет «оплата прошла».
    booked_paid = Decimal("0") if manager_fills else total_paid
    booked_first = Decimal("0") if manager_fills else first_paid
    first_at = _paid_at_from_input(body.first_paid_at if body.first_paid_at is not None else body.sold_at)
    second_at = _paid_at_from_input(body.second_paid_at)
    confirmed_at = None if manager_fills else datetime.now(UTC)

    sale = SalesKpiManualSale(
        company_id=company_id,
        pipeline_id=body.pipeline_id,
        plan_item_id=body.plan_item_id,
        manager_user_id=body.manager_user_id,
        opened_manager_user_id=body.manager_user_id,
        client_name=body.client_name.strip(),
        client_phone=body.client_phone.strip(),
        lead_id=link_lead_id,
        stream_no=int(body.stream_no) if body.stream_no is not None else None,
        group_no=int(body.group_no) if body.group_no is not None else None,
        service_amount=body.service_amount,
        paid_amount=booked_paid,
        first_paid_amount=booked_first,
        sold_at=first_at,
        status="active",
        note=body.note,
        created_by_user_id=current_user.id,
    )
    db.add(sale)
    await db.flush()
    payments: list[SalesKpiManualSalePayment] = []
    if first_paid > 0:
        pay = SalesKpiManualSalePayment(
            company_id=company_id,
            sale_id=int(sale.id),
            amount=first_paid,
            is_first=True,
            note="Первый платёж",
            paid_at=first_at,
            created_by_user_id=current_user.id,
            manager_user_id=int(sale.manager_user_id),
            confirmed_at=confirmed_at,
            confirmed_by_user_id=None if manager_fills else int(current_user.id),
        )
        db.add(pay)
        payments.append(pay)
    if second_paid > 0:
        pay2 = SalesKpiManualSalePayment(
            company_id=company_id,
            sale_id=int(sale.id),
            amount=second_paid,
            is_first=False,
            note="Второй платёж",
            paid_at=second_at,
            created_by_user_id=current_user.id,
            manager_user_id=int(sale.manager_user_id),
            confirmed_at=confirmed_at,
            confirmed_by_user_id=None if manager_fills else int(current_user.id),
        )
        db.add(pay2)
        payments.append(pay2)

    await write_audit_event(
        db,
        entity_type="kpi_manual_sale",
        entity_id=int(sale.id),
        action="create",
        current_user=current_user,
        details=(
            f"lead_id={link_lead_id!r}; client={sale.client_name!r}; "
            f"phone={sale.client_phone!r}; service={sale.service_amount}; paid={booked_paid}; claimed={total_paid}"
        ),
    )
    await db.flush()
    from app.services.curator_program_request import accept_requests_for_sale
    from app.services.patient_ltv import mirror_manual_sale_purchase

    await mirror_manual_sale_purchase(db, sale=sale, item_name=item.name)
    await accept_requests_for_sale(
        db,
        company_id=company_id,
        lead_id=link_lead_id,
        product_name=item.name,
        sale_id=int(sale.id),
        client_name=sale.client_name,
        client_phone=sale.client_phone,
    )
    # Продажа KPI с карточкой → «Удачно» + stub в чатах (KPI и канбан/чаты не расходятся).
    if link_lead_id is not None and total_paid > 0:
        await _mark_lead_won_after_kpi_sale(
            db,
            company_id=company_id,
            lead_id=int(link_lead_id),
            pipeline_id=int(body.pipeline_id),
            current_user=current_user,
        )
    from app.services.course_flow_from_kpi import sync_course_flows_from_kpi

    await sync_course_flows_from_kpi(db, company_id=company_id, sale_id=int(sale.id))
    from app.services.google_sheets_osv_push import bank_label, save_osv_movement

    await db.flush()
    cashier = (current_user.full_name or current_user.email or "").strip() or None
    manager_name = (manager.full_name or "").strip() or cashier
    for pay in payments if not manager_fills else []:
        amount = Decimal(str(pay.amount or 0))
        if amount <= 0:
            continue
        pay_day = datetime.now(ZoneInfo(settings.booking_timezone)).date()
        await save_osv_movement(
            db,
            company_id=company_id,
            external_key=f"crm:kpi_pay:{pay.id}",
            source="kpi_payment",
            txn_date=pay_day,
            revenue=amount,
            partner_amount=Decimal(str(sale.service_amount or 0)),
            bank=bank_label(None),
            basis=cashier,
            counterparty=sale.client_name,
            phone=sale.client_phone,
            via_person=manager_name,
            product_service=item.name,
            article="Поступления",
            detail_category="Маркетинг",
            brief_category="Выручка",
        )
    await db.commit()
    await db.refresh(sale)
    for p in payments:
        await db.refresh(p)

    return _manual_sale_out(
        sale,
        plan_item_name=item.name,
        manager_name=str(manager.full_name or manager.email or f"#{manager.id}"),
        payments=payments,
    )


@router.patch("/manual-sales/{sale_id}/payment", response_model=SalesKpiManualSaleOut)
async def patch_manual_sale_payment(
    sale_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    body: SalesKpiManualSalePaymentPatch,
) -> SalesKpiManualSaleOut:
    _assert_kpi_access(current_user)
    sale = await db.get(SalesKpiManualSale, sale_id)
    if sale is None or sale.company_id != company_id:
        raise HTTPException(status_code=404, detail="Продажа не найдена")
    _assert_can_record_own_payment(current_user, sale)
    if sale.status == "returned":
        raise HTTPException(status_code=400, detail="По возвращённой продаже нельзя менять оплату")
    if sale.status != "active":
        raise HTTPException(status_code=400, detail="Доплата только по активной продаже")

    add_amount = Decimal(str(body.add_amount))
    service_amount = Decimal(str(sale.service_amount or 0))
    current_paid = Decimal(str(sale.paid_amount or 0))
    manager_records = current_user.role == UserRole.manager
    if manager_records:
        pending = sum(
            (
                Decimal(str(row.amount or 0))
                for row in (await _load_sale_payments(db, [int(sale.id)])).get(int(sale.id), [])
                if _payment_confirmation(row) == "pending"
            ),
            Decimal("0"),
        )
        if current_paid + pending + add_amount > service_amount:
            raise HTTPException(
                status_code=400,
                detail=f"Доплата превышает долг: остаток {service_amount - current_paid - pending}",
            )
    else:
        new_paid = current_paid + add_amount
        if new_paid > service_amount:
            raise HTTPException(
                status_code=400,
                detail=f"Доплата превышает долг: остаток {service_amount - current_paid}",
            )
        sale.paid_amount = new_paid
        # first_paid_amount — сумма открытия. Порог KPI смотрит накопленную оплату.
        if getattr(sale, "first_paid_amount", None) is None:
            sale.first_paid_amount = current_paid
    sale.updated_at = datetime.now(UTC)
    if body.note is not None and body.note.strip():
        sale.note = body.note.strip()

    pay_at = _paid_at_from_input(body.paid_at)
    pay = SalesKpiManualSalePayment(
        company_id=company_id,
        sale_id=int(sale.id),
        amount=add_amount,
        is_first=False,
        note=(body.note.strip() if body.note else None) or "Доплата",
        paid_at=pay_at,
        created_by_user_id=current_user.id,
        manager_user_id=int(sale.manager_user_id),
        confirmed_at=None if manager_records else datetime.now(UTC),
        confirmed_by_user_id=None if manager_records else int(current_user.id),
    )
    db.add(pay)
    await db.flush()
    if manager_records:
        await db.commit()
        await db.refresh(sale)
        payments = (await _load_sale_payments(db, [int(sale.id)])).get(int(sale.id), [])
        item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
        manager = await db.get(User, sale.manager_user_id)
        return _manual_sale_out(
            sale,
            plan_item_name=item.name if item else "",
            manager_name=str(
                (manager.full_name if manager else None)
                or (manager.email if manager else None)
                or f"#{sale.manager_user_id}"
            ),
            payments=payments,
        )
    from app.services.google_sheets_osv_push import bank_label, save_osv_movement

    pay_day = datetime.now(ZoneInfo(settings.booking_timezone)).date()
    plan_item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
    sale_manager = await db.get(User, sale.manager_user_id)
    cashier = (current_user.full_name or current_user.email or "").strip() or None
    manager_name = ((sale_manager.full_name or "").strip() if sale_manager else "") or cashier
    await save_osv_movement(
        db,
        company_id=company_id,
        external_key=f"crm:kpi_pay:{pay.id}",
        source="kpi_payment",
        txn_date=pay_day,
        revenue=add_amount,
        partner_amount=Decimal(str(sale.service_amount or 0)),
        bank=bank_label(None),
        basis=cashier,
        counterparty=sale.client_name,
        phone=sale.client_phone,
        via_person=manager_name,
        product_service=plan_item.name if plan_item else None,
        article="Поступления",
        detail_category="Маркетинг",
        brief_category="Выручка",
    )
    await db.commit()
    await db.refresh(sale)
    await db.refresh(pay)

    payments = (await _load_sale_payments(db, [int(sale.id)])).get(int(sale.id), [])
    item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
    manager = await db.get(User, sale.manager_user_id)
    return _manual_sale_out(
        sale,
        plan_item_name=item.name if item else "",
        manager_name=str(
            (manager.full_name if manager else None)
            or (manager.email if manager else None)
            or f"#{sale.manager_user_id}"
        ),
        payments=payments,
    )


def _audit_plain(value: str | None) -> str:
    return " ".join((value or "").replace(",", " ").split())


@router.patch("/manual-sales/{sale_id}/service-amount", response_model=SalesKpiManualSaleOut)
async def patch_manual_sale_service_amount(
    sale_id: int,
    body: SalesKpiManualSaleServiceAmountPatch,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> SalesKpiManualSaleOut:
    """Владелец/админ меняет стоимость курса или протокола прямо в продажах."""
    _assert_kpi_access(current_user)
    _assert_debtor_correct_access(current_user)
    sale = await db.get(SalesKpiManualSale, sale_id)
    if sale is None or sale.company_id != company_id:
        raise HTTPException(status_code=404, detail="Продажа не найдена")
    if sale.status == "returned":
        raise HTTPException(status_code=400, detail="По возвращённой продаже цену не правят")
    if sale.status not in ("active", "completed"):
        raise HTTPException(status_code=400, detail="Цену правят у открытой или завершённой продажи")

    reason = " ".join((body.reason or "").split())
    before = Decimal(str(sale.service_amount or 0)).quantize(Decimal("0.01"))
    after = Decimal(str(body.service_amount)).quantize(Decimal("0.01"))
    paid = Decimal(str(sale.paid_amount or 0)).quantize(Decimal("0.01"))
    if after > 0 and paid > after:
        raise HTTPException(
            status_code=400,
            detail=f"Стоимость не может быть меньше уже оплаченного ({paid})",
        )
    if before != after:
        from app.services.audit import write_audit_event
        from app.services.patient_ltv import mirror_manual_sale_purchase

        sale.service_amount = after
        sale.updated_at = datetime.now(UTC)
        item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
        await write_audit_event(
            db,
            entity_type="kpi_manual_sale",
            entity_id=int(sale.id),
            action="service_amount_changed",
            current_user=current_user,
            details=(
                f"service {before}→{after}; paid={paid}; "
                f"client={sale.client_name!r}; reason={reason!r}"
            ),
        )
        await mirror_manual_sale_purchase(db, sale=sale, item_name=item.name if item else "")
        await db.commit()
        await db.refresh(sale)
    else:
        item = await db.get(SalesKpiPlanItem, sale.plan_item_id)

    manager = await db.get(User, sale.manager_user_id)
    payments = (await _load_sale_payments(db, [int(sale.id)])).get(int(sale.id), [])
    return _manual_sale_out(
        sale,
        plan_item_name=item.name if item else "",
        manager_name=str(
            (manager.full_name if manager else None)
            or (manager.email if manager else None)
            or f"#{sale.manager_user_id}"
        ),
        payments=payments,
    )


@router.patch("/manual-sales/{sale_id}/paid", response_model=SalesKpiManualSaleOut)
async def adjust_manual_sale_paid(
    sale_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    body: SalesKpiOwnerPaidAdjust,
) -> SalesKpiManualSaleOut:
    """Владелец ставит оплату или снимает лишнее. Старые строки листа не переписываются."""
    _assert_kpi_access(current_user)
    _assert_company_owner(current_user)
    sale = await db.get(SalesKpiManualSale, sale_id)
    if sale is None or sale.company_id != company_id:
        raise HTTPException(status_code=404, detail="Продажа не найдена")
    if sale.status == "returned":
        raise HTTPException(status_code=400, detail="По возвращённой продаже оплату не правят")
    if sale.status != "active":
        raise HTTPException(status_code=400, detail="Оплату правят только у открытой продажи")

    from uuid import uuid4

    from app.services.audit import write_audit_event
    from app.services.google_sheets_osv_push import bank_label, save_osv_movement
    from app.services.kpi_paid_adjust import PaidAdjustError, PaidAdjustLine, plan_paid_adjustment

    payments = (await _load_sale_payments(db, [int(sale.id)])).get(int(sale.id), [])
    confirmed = [
        PaidAdjustLine(
            id=int(row.id),
            amount=Decimal(str(row.amount or 0)),
            is_first=bool(row.is_first),
        )
        for row in payments
        if _payment_confirmation(row) == "confirmed"
    ]
    try:
        plan = plan_paid_adjustment(
            paid=Decimal(str(sale.paid_amount or 0)),
            service=Decimal(str(sale.service_amount or 0)),
            lines=confirmed,
            mode=body.mode,
            amount=Decimal(str(body.amount)),
        )
    except PaidAdjustError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    reason = " ".join((body.reason or "").split())
    prev_paid = Decimal(str(sale.paid_amount or 0)).quantize(Decimal("0.01"))
    by_id = {int(row.id): row for row in payments}
    for change in plan.changes:
        row = by_id.get(change.id)
        if row is None:
            raise HTTPException(status_code=400, detail="Строка оплаты не найдена")
        row.amount = change.new
    new_pay: SalesKpiManualSalePayment | None = None
    if plan.add_amount > 0:
        new_pay = SalesKpiManualSalePayment(
            company_id=company_id,
            sale_id=int(sale.id),
            amount=plan.add_amount,
            is_first=False,
            note=f"правка владельца: {reason}",
            paid_at=datetime.now(UTC),
            created_by_user_id=current_user.id,
            manager_user_id=int(sale.manager_user_id),
            confirmed_at=datetime.now(UTC),
            confirmed_by_user_id=int(current_user.id),
        )
        db.add(new_pay)
        await db.flush()

    sale.paid_amount = plan.target
    first_row = next((row for row in payments if row.is_first and _payment_confirmation(row) == "confirmed"), None)
    if first_row is not None:
        sale.first_paid_amount = Decimal(str(first_row.amount or 0))
    elif Decimal(str(sale.first_paid_amount or 0)) > plan.target:
        sale.first_paid_amount = plan.target
    sale.updated_at = datetime.now(UTC)

    item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
    sale_manager = await db.get(User, sale.manager_user_id)
    manager_name = ((sale_manager.full_name or "").strip() if sale_manager else "") or None
    owner_name = (current_user.full_name or current_user.email or "").strip() or None
    delta = (plan.target - prev_paid).quantize(Decimal("0.01"))
    price = Decimal(str(sale.service_amount or 0)).quantize(Decimal("0.01"))
    if delta > 0 and new_pay is not None:
        await save_osv_movement(
            db,
            company_id=company_id,
            external_key=f"crm:kpi_pay:{new_pay.id}",
            source="kpi_payment",
            txn_date=datetime.now(ZoneInfo(settings.booking_timezone)).date(),
            revenue=delta,
            partner_amount=price if price > 0 else None,
            bank=bank_label(None),
            basis=owner_name,
            counterparty=sale.client_name,
            phone=sale.client_phone,
            via_person=manager_name,
            product_service=item.name if item else None,
            article="Поступления",
            detail_category="Маркетинг",
            brief_category="Выручка",
        )
    elif delta < 0:
        await save_osv_movement(
            db,
            company_id=company_id,
            external_key=f"crm:kpi_pay:adjust:{sale.id}:{uuid4().hex[:12]}",
            source="kpi_payment_adjust",
            txn_date=datetime.now(ZoneInfo(settings.booking_timezone)).date(),
            revenue=delta,
            expense=Decimal("0"),
            partner_amount=price if price > 0 else None,
            bank=bank_label(None),
            basis=owner_name,
            counterparty=sale.client_name,
            phone=sale.client_phone,
            via_person=manager_name,
            product_service=item.name if item else "Курс",
            article="Поступления",
            detail_category=((item.name if item else "") or "Курс")[:128],
            brief_category="Выручка",
        )

    line_bits = " ".join(f"#{change.id}:{change.old}->{change.new}" for change in plan.changes)
    await write_audit_event(
        db,
        entity_type="kpi_manual_sale",
        entity_id=int(sale.id),
        action="payment_adjusted",
        current_user=current_user,
        details=(
            f"prev_paid={prev_paid}, new_paid={plan.target}, service_amount={price}, "
            f"client={_audit_plain(sale.client_name)}, phone={_audit_plain(sale.client_phone)}, "
            f"reason={_audit_plain(reason)}"
            + (f", lines={line_bits}" if line_bits else "")
        ),
    )
    await db.commit()
    await db.refresh(sale)
    payments = (await _load_sale_payments(db, [int(sale.id)])).get(int(sale.id), [])
    return _manual_sale_out(
        sale,
        plan_item_name=item.name if item else "",
        manager_name=str(
            (sale_manager.full_name if sale_manager else None)
            or (sale_manager.email if sale_manager else None)
            or f"#{sale.manager_user_id}"
        ),
        payments=payments,
    )


@router.post("/manual-sales/{sale_id}/payments/{payment_id}/confirm", response_model=SalesKpiManualSaleOut)
async def confirm_manual_sale_payment(
    sale_id: int,
    payment_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    body: SalesKpiPaymentConfirmIn,
) -> SalesKpiManualSaleOut:
    """Бухгалтер/владелец отмечает, прошла оплата менеджера или нет. В выручку входит только «прошла»."""
    _assert_kpi_access(current_user)
    _assert_payment_confirm_access(current_user)
    sale = await db.get(SalesKpiManualSale, sale_id)
    if sale is None or sale.company_id != company_id:
        raise HTTPException(status_code=404, detail="Продажа не найдена")
    pay = await db.get(SalesKpiManualSalePayment, payment_id)
    if pay is None or int(pay.sale_id) != int(sale.id) or pay.company_id != company_id:
        raise HTTPException(status_code=404, detail="Платёж не найден")
    if pay.confirmed_at is not None:
        raise HTTPException(status_code=400, detail="Оплата уже подтверждена")
    if pay.rejected_at is not None:
        raise HTTPException(status_code=400, detail="По этой сумме уже отмечено, что оплаты не было")
    now = datetime.now(UTC)
    if body.confirmed:
        add_amount = Decimal(str(pay.amount or 0))
        service_amount = Decimal(str(sale.service_amount or 0))
        current_paid = Decimal(str(sale.paid_amount or 0))
        if current_paid + add_amount > service_amount:
            raise HTTPException(status_code=400, detail="Подтверждённая сумма больше стоимости")
        sale.paid_amount = current_paid + add_amount
        if pay.is_first and Decimal(str(sale.first_paid_amount or 0)) == 0:
            sale.first_paid_amount = add_amount
        pay.confirmed_at = now
        pay.confirmed_by_user_id = int(current_user.id)
        sale.updated_at = now
        await db.flush()
        from app.services.google_sheets_osv_push import bank_label, save_osv_movement
        from app.services.patient_ltv import mirror_manual_sale_purchase

        plan_item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
        credit_id = int(pay.manager_user_id or sale.manager_user_id)
        sale_manager = await db.get(User, credit_id)
        cashier = (current_user.full_name or current_user.email or "").strip() or None
        manager_name = ((sale_manager.full_name or "").strip() if sale_manager else "") or cashier
        if add_amount > 0:
            await save_osv_movement(
                db,
                company_id=company_id,
                external_key=f"crm:kpi_pay:{pay.id}",
                source="kpi_payment",
                txn_date=datetime.now(ZoneInfo(settings.booking_timezone)).date(),
                revenue=add_amount,
                partner_amount=Decimal(str(sale.service_amount or 0)),
                bank=bank_label(None),
                basis=cashier,
                counterparty=sale.client_name,
                phone=sale.client_phone,
                via_person=manager_name,
                product_service=plan_item.name if plan_item else None,
                article="Поступления",
                detail_category="Маркетинг",
                brief_category="Выручка",
            )
        if plan_item is not None:
            await mirror_manual_sale_purchase(db, sale=sale, item_name=plan_item.name)
    else:
        pay.rejected_at = now
        sale.updated_at = now
    await db.commit()
    await db.refresh(sale)
    payments = (await _load_sale_payments(db, [int(sale.id)])).get(int(sale.id), [])
    item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
    manager = await db.get(User, sale.manager_user_id)
    return _manual_sale_out(
        sale,
        plan_item_name=item.name if item else "",
        manager_name=str(
            (manager.full_name if manager else None)
            or (manager.email if manager else None)
            or f"#{sale.manager_user_id}"
        ),
        payments=payments,
    )


@router.patch("/manual-sales/{sale_id}/sold-at", response_model=SalesKpiManualSaleOut)
async def patch_manual_sale_sold_at(
    sale_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    body: SalesKpiManualSaleSoldAtPatch,
) -> SalesKpiManualSaleOut:
    """Дата продажи. Первый платёж без строк журнала попадает в месяц sold_at."""
    _assert_kpi_access(current_user)
    _assert_admin_or_owner(current_user)
    sale = await db.get(SalesKpiManualSale, sale_id)
    if sale is None or sale.company_id != company_id:
        raise HTTPException(status_code=404, detail="Продажа не найдена")
    sale.sold_at = _paid_at_from_input(body.sold_at)
    sale.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(sale)
    payments = (await _load_sale_payments(db, [int(sale.id)])).get(int(sale.id), [])
    item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
    manager = await db.get(User, sale.manager_user_id)
    return _manual_sale_out(
        sale,
        plan_item_name=item.name if item else "",
        manager_name=str(
            (manager.full_name if manager else None)
            or (manager.email if manager else None)
            or f"#{sale.manager_user_id}"
        ),
        payments=payments,
    )


@router.patch("/manual-sales/{sale_id}/link-lead", response_model=SalesKpiManualSaleOut)
async def link_manual_sale_lead(
    sale_id: int,
    body: SalesKpiManualSaleLinkLeadPatch,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> SalesKpiManualSaleOut:
    """Owner: явная ручная привязка KPI-продажи к Lead. Без phone auto-merge."""
    _assert_kpi_access(current_user)
    if current_user.role not in (UserRole.owner, UserRole.super_owner):
        raise HTTPException(status_code=403, detail="Только владелец может привязать Lead")
    sale = await db.get(SalesKpiManualSale, sale_id)
    if sale is None or sale.company_id != company_id:
        raise HTTPException(status_code=404, detail="Продажа не найдена")
    lead = await db.get(Lead, int(body.lead_id))
    if lead is None or lead.company_id != company_id:
        raise HTTPException(status_code=400, detail="Lead не найден в компании")
    from app.services.audit import write_audit_event
    from app.services.kpi_lead_search import resolve_kpi_sale_lead_id

    before_lead = sale.lead_id
    sale.lead_id = await resolve_kpi_sale_lead_id(db, company_id=company_id, lead_id=int(body.lead_id))
    sale.updated_at = datetime.now(UTC)
    await write_audit_event(
        db,
        entity_type="kpi_manual_sale",
        entity_id=int(sale.id),
        action="link_lead",
        current_user=current_user,
        details=f"lead_id: {before_lead!r} → {int(lead.id)}; client={sale.client_name!r}",
    )
    item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
    await db.flush()
    from app.services.curator_program_request import accept_requests_for_sale
    from app.services.patient_ltv import mirror_manual_sale_purchase

    await mirror_manual_sale_purchase(db, sale=sale, item_name=item.name if item else "")
    from app.services.course_flow_from_kpi import sync_course_flows_from_kpi

    await sync_course_flows_from_kpi(db, company_id=company_id, sale_id=int(sale.id))
    await accept_requests_for_sale(
        db,
        company_id=company_id,
        lead_id=int(sale.lead_id) if sale.lead_id is not None else None,
        product_name=item.name if item else "",
        sale_id=int(sale.id),
        client_name=sale.client_name,
        client_phone=sale.client_phone,
    )
    await db.commit()
    await db.refresh(sale)
    payments = (await _load_sale_payments(db, [int(sale.id)])).get(int(sale.id), [])
    item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
    manager = await db.get(User, sale.manager_user_id)
    return _manual_sale_out(
        sale,
        plan_item_name=item.name if item else "",
        manager_name=str(
            (manager.full_name if manager else None)
            or (manager.email if manager else None)
            or f"#{sale.manager_user_id}"
        ),
        payments=payments,
    )


async def _retarget_course_flow(db: AsyncSession, *, company_id: int, sale_id: int) -> None:
    """Старый поток этой продажи закрывается, новый номер сажает курс заново."""
    from app.models.curator_journal import CuratorFlowMembership
    from app.services.course_flow_from_kpi import sync_course_flows_from_kpi

    today = datetime.now(UTC).date()
    members = list(
        (
            await db.execute(
                select(CuratorFlowMembership).where(
                    CuratorFlowMembership.company_id == company_id,
                    CuratorFlowMembership.kpi_sale_id == int(sale_id),
                    CuratorFlowMembership.left_on.is_(None),
                ),
            )
        ).scalars().all(),
    )
    for member in members:
        member.left_on = today
    if members:
        await db.flush()
    await sync_course_flows_from_kpi(db, company_id=company_id, sale_id=int(sale_id))


@router.patch("/manual-sales/{sale_id}/plan-item", response_model=SalesKpiManualSaleOut)
async def patch_manual_sale_plan_item(
    sale_id: int,
    body: SalesKpiManualSalePlanItemPatch,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> SalesKpiManualSaleOut:
    """Владелец / бухгалтер: сменить продукт продажи (Протокол ↔ Курс и т.п.). Оплаты не меняются."""
    _assert_kpi_access(current_user)
    _assert_admin_or_owner(current_user)
    sale = await db.get(SalesKpiManualSale, sale_id)
    if sale is None or sale.company_id != company_id:
        raise HTTPException(status_code=404, detail="Продажа не найдена")
    if sale.status in ("returned", "refused"):
        raise HTTPException(status_code=400, detail=f"Закрытую продажу нельзя менять: {sale.status}")

    item = await db.get(SalesKpiPlanItem, body.plan_item_id)
    if item is None or item.company_id != company_id or int(item.pipeline_id) != int(sale.pipeline_id):
        raise HTTPException(status_code=400, detail="Продукт плана не найден в этой воронке")
    if item.source_type not in ("manual", "direction"):
        raise HTTPException(status_code=400, detail="Можно выбрать продукт плана (услуга или курс/протокол)")

    before_id = int(sale.plan_item_id)
    next_id = int(body.plan_item_id)
    if before_id != next_id:
        from app.services.audit import write_audit_event
        from app.services.patient_ltv import mirror_manual_sale_purchase

        old_item = await db.get(SalesKpiPlanItem, before_id)
        sale.plan_item_id = next_id
        sale.updated_at = datetime.now(UTC)
        await write_audit_event(
            db,
            entity_type="kpi_manual_sale",
            entity_id=int(sale.id),
            action="plan_item_changed",
            current_user=current_user,
            details=(
                f"plan_item: {before_id} ({(old_item.name if old_item else '?')!r}) → "
                f"{next_id} ({item.name!r}); client={sale.client_name!r}"
            ),
        )
        await mirror_manual_sale_purchase(db, sale=sale, item_name=item.name)
        await _retarget_course_flow(db, company_id=company_id, sale_id=int(sale.id))
        await db.commit()
        await db.refresh(sale)

    out_item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
    manager = await db.get(User, sale.manager_user_id)
    payments = (await _load_sale_payments(db, [int(sale.id)])).get(int(sale.id), [])
    lead_mid: int | None = None
    lead_name: str | None = None
    if sale.lead_id is not None:
        lead = await db.get(Lead, int(sale.lead_id))
        if lead is not None and lead.company_id == company_id and lead.manager_id is not None:
            card = await db.get(User, int(lead.manager_id))
            lead_mid = int(lead.manager_id)
            if card is not None:
                lead_name = str(card.full_name or card.email or f"#{card.id}")
    return _manual_sale_out(
        sale,
        plan_item_name=out_item.name if out_item else (item.name if item else ""),
        manager_name=str(
            (manager.full_name if manager else None)
            or (manager.email if manager else None)
            or f"#{sale.manager_user_id}"
        ),
        payments=payments,
        lead_manager_user_id=lead_mid,
        lead_manager_name=lead_name,
    )


@router.patch("/manual-sales/{sale_id}/flow", response_model=SalesKpiManualSaleOut)
async def patch_manual_sale_flow(
    sale_id: int,
    body: SalesKpiManualSaleFlowPatch,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> SalesKpiManualSaleOut:
    """Владелец или админ меняет поток и этап уже открытой продажи."""
    _assert_kpi_access(current_user)
    _assert_admin_or_owner(current_user)
    sale = await db.get(SalesKpiManualSale, sale_id)
    if sale is None or sale.company_id != company_id:
        raise HTTPException(status_code=404, detail="Продажа не найдена")

    before_group = int(sale.group_no) if sale.group_no is not None else None
    before_stream = int(sale.stream_no) if sale.stream_no is not None else None
    next_group = int(body.group_no)
    next_stream = int(body.stream_no)
    if before_group != next_group or before_stream != next_stream:
        from app.services.audit import write_audit_event

        sale.group_no = next_group
        sale.stream_no = next_stream
        sale.updated_at = datetime.now(UTC)
        await write_audit_event(
            db,
            entity_type="kpi_manual_sale",
            entity_id=int(sale.id),
            action="flow_changed",
            current_user=current_user,
            details=(
                f"group_no: {before_group} → {next_group}; "
                f"stream_no: {before_stream} → {next_stream}; client={sale.client_name!r}"
            ),
        )
        if before_group != next_group:
            await _retarget_course_flow(db, company_id=company_id, sale_id=int(sale.id))
        await db.commit()
        await db.refresh(sale)

    item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
    manager = await db.get(User, sale.manager_user_id)
    payments = (await _load_sale_payments(db, [int(sale.id)])).get(int(sale.id), [])
    lead_mid: int | None = None
    lead_name: str | None = None
    if sale.lead_id is not None:
        lead = await db.get(Lead, int(sale.lead_id))
        if lead is not None and lead.company_id == company_id and lead.manager_id is not None:
            card = await db.get(User, int(lead.manager_id))
            lead_mid = int(lead.manager_id)
            if card is not None:
                lead_name = str(card.full_name or card.email or f"#{card.id}")
    return _manual_sale_out(
        sale,
        plan_item_name=item.name if item else "",
        manager_name=str(
            (manager.full_name if manager else None)
            or (manager.email if manager else None)
            or f"#{sale.manager_user_id}"
        ),
        payments=payments,
        lead_manager_user_id=lead_mid,
        lead_manager_name=lead_name,
    )


@router.patch("/manual-sales/{sale_id}/manager", response_model=SalesKpiManualSaleOut)
async def patch_manual_sale_manager(
    sale_id: int,
    body: SalesKpiManualSaleManagerPatch,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> SalesKpiManualSaleOut:
    """Админ меняет менеджера продажи KPI и, если есть связь, менеджера карточки CRM."""
    _assert_kpi_access(current_user)
    _assert_admin_or_owner(current_user)
    sale = await db.get(SalesKpiManualSale, sale_id)
    if sale is None or sale.company_id != company_id:
        raise HTTPException(status_code=404, detail="Продажа не найдена")

    target_id: int | None = None
    if body.use_lead_manager:
        if sale.lead_id is None:
            raise HTTPException(status_code=400, detail="У продажи нет карточки клиента")
        lead = await db.get(Lead, int(sale.lead_id))
        if lead is None or lead.company_id != company_id or lead.manager_id is None:
            raise HTTPException(status_code=400, detail="У карточки нет менеджера")
        target_id = int(lead.manager_id)
    elif body.manager_user_id is not None:
        target_id = int(body.manager_user_id)
    else:
        raise HTTPException(status_code=400, detail="Выберите менеджера")

    manager = await db.get(User, target_id)
    if (
        manager is None
        or manager.company_id != company_id
        or not manager.is_active
        or manager.role != UserRole.manager
    ):
        detail = (
            "Менеджер карточки уже не работает. Выберите нового в списке."
            if body.use_lead_manager
            else "Укажите действующего менеджера"
        )
        raise HTTPException(status_code=400, detail=detail)
    if not body.use_lead_manager and not await _is_user_assigned_pipeline(
        db, company_id, int(manager.id), int(sale.pipeline_id),
    ):
        raise HTTPException(status_code=400, detail="Менеджер не назначен на эту воронку")

    before = int(sale.manager_user_id)
    from app.services.audit import write_audit_event

    changed = False
    if before != int(manager.id):
        sale.manager_user_id = int(manager.id)
        sale.updated_at = datetime.now(UTC)
        changed = True
        await write_audit_event(
            db,
            entity_type="kpi_manual_sale",
            entity_id=int(sale.id),
            action="manager_changed",
            current_user=current_user,
            details=f"manager_user_id: {before} → {int(manager.id)}; client={sale.client_name!r}",
        )

    # Та же смена — в карточку CRM, иначе в списке KPI одно, в карточке другое.
    if sale.lead_id is not None and not body.use_lead_manager:
        lead = await db.get(Lead, int(sale.lead_id))
        if lead is not None and lead.company_id == company_id:
            lead_before = int(lead.manager_id) if lead.manager_id is not None else None
            if lead_before != int(manager.id):
                lead.manager_id = int(manager.id)
                changed = True
                await write_audit_event(
                    db,
                    entity_type="lead",
                    entity_id=int(lead.id),
                    action="manager_changed",
                    current_user=current_user,
                    details=(
                        f"from_kpi_sale={int(sale.id)}; "
                        f"manager_id: {lead_before} → {int(manager.id)}; name={lead.name!r}"
                    ),
                )

    if changed:
        await db.commit()
        await db.refresh(sale)

    item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
    payments = (await _load_sale_payments(db, [int(sale.id)])).get(int(sale.id), [])
    lead_mid: int | None = None
    lead_name: str | None = None
    if sale.lead_id is not None:
        lead = await db.get(Lead, int(sale.lead_id))
        if lead is not None and lead.company_id == company_id and lead.manager_id is not None:
            card = await db.get(User, int(lead.manager_id))
            lead_mid = int(lead.manager_id)
            if card is not None:
                lead_name = str(card.full_name or card.email or f"#{card.id}")
    return _manual_sale_out(
        sale,
        plan_item_name=item.name if item else "",
        manager_name=str(manager.full_name or manager.email or f"#{manager.id}"),
        payments=payments,
        lead_manager_user_id=lead_mid,
        lead_manager_name=lead_name,
    )


@router.post("/manual-sales/{sale_id}/return", response_model=SalesKpiManualSaleOut)
async def return_manual_sale(
    sale_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> SalesKpiManualSaleOut:
    _assert_kpi_access(current_user)
    _assert_admin_or_owner(current_user)
    sale = await db.get(SalesKpiManualSale, sale_id)
    if sale is None or sale.company_id != company_id:
        raise HTTPException(status_code=404, detail="Продажа не найдена")
    if sale.status == "returned":
        raise HTTPException(status_code=400, detail="Уже возврат")

    sale.status = "returned"
    sale.returned_at = datetime.now(UTC)
    sale.updated_at = sale.returned_at
    item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
    paid_back = Decimal(str(sale.paid_amount or 0)).quantize(Decimal("0.01"))
    if paid_back > 0:
        from app.services.google_sheets_osv_push import bank_label, save_osv_movement

        manager = await db.get(User, sale.manager_user_id)
        owner_name = (current_user.full_name or current_user.email or "").strip() or None
        manager_name = ((manager.full_name or "").strip() if manager else "") or None
        service_name = ((item.name if item else "") or "Курс")[:128]
        await save_osv_movement(
            db,
            company_id=company_id,
            external_key=f"crm:kpi_return:{sale.id}",
            source="kpi_return",
            txn_date=datetime.now(ZoneInfo(settings.booking_timezone)).date(),
            revenue=-paid_back,
            expense=Decimal("0"),
            bank=bank_label(None),
            basis=owner_name,
            counterparty=sale.client_name,
            phone=sale.client_phone,
            via_person=manager_name,
            product_service=service_name,
            article="Поступления",
            detail_category=service_name,
            brief_category="Выручка",
        )
    from app.services.patient_ltv import mirror_manual_sale_purchase

    await mirror_manual_sale_purchase(db, sale=sale, item_name=item.name if item else "")
    from app.services.course_flow_from_kpi import release_closed_sale_memberships

    await release_closed_sale_memberships(db, company_id=company_id, sale_id=int(sale.id))
    await db.commit()
    await db.refresh(sale)
    manager = await db.get(User, sale.manager_user_id)
    out = _manual_sale_out(
        sale,
        plan_item_name=item.name if item else "",
        manager_name=str(
            (manager.full_name if manager else None)
            or (manager.email if manager else None)
            or f"#{sale.manager_user_id}"
        ),
    )
    out.counts_in_kpi = False
    return out


@router.patch("/manual-sales/{sale_id}/status", response_model=SalesKpiManualSaleOut)
async def patch_manual_sale_status(
    sale_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    body: SalesKpiManualSaleStatusPatch,
) -> SalesKpiManualSaleOut:
    """Отказ или завершение курса/протокола с обязательной причиной."""
    _assert_kpi_access(current_user)
    _assert_admin_or_owner(current_user)
    sale = await db.get(SalesKpiManualSale, sale_id)
    if sale is None or sale.company_id != company_id:
        raise HTTPException(status_code=404, detail="Продажа не найдена")
    if sale.status in ("returned", "refused", "completed"):
        raise HTTPException(status_code=400, detail=f"Уже закрыто: {sale.status}")

    reason = (body.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Укажите причину")

    sale.status = body.status
    sale.status_reason = reason
    sale.updated_at = datetime.now(UTC)
    if not (sale.note or "").strip():
        sale.note = reason
    item = await db.get(SalesKpiPlanItem, sale.plan_item_id)
    from app.services.patient_ltv import mirror_manual_sale_purchase

    await mirror_manual_sale_purchase(db, sale=sale, item_name=item.name if item else "")
    from app.services.course_flow_from_kpi import release_closed_sale_memberships

    await release_closed_sale_memberships(db, company_id=company_id, sale_id=int(sale.id))
    await db.commit()
    await db.refresh(sale)
    manager = await db.get(User, sale.manager_user_id)
    return _manual_sale_out(
        sale,
        plan_item_name=item.name if item else "",
        manager_name=str(
            (manager.full_name if manager else None)
            or (manager.email if manager else None)
            or f"#{sale.manager_user_id}"
        ),
    )


@router.get("/debtors", response_model=SalesKpiDebtorsReport)
async def debtors_report(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    pipeline_id: int = Query(..., ge=1),
    year_month: str = Query(..., description="YYYY-MM"),
) -> SalesKpiDebtorsReport:
    from app.services.clinic_roles import expert_also_curator

    if not expert_also_curator(current_user):
        _assert_kpi_access(current_user)
    _assert_debtors_access(current_user)
    pipe = await _load_pipeline(db, company_id, pipeline_id)
    try:
        ym = parse_year_month(year_month)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    start, end = month_bounds(ym)

    rows_out: list[SalesKpiDebtorRow] = []
    sales_mode = await company_is_sales_mode(db, company_id)

    booking_q: list = []
    desk_q: list = []
    if sales_mode:
        # Открытые долги на конец выбранного месяца (включая прошлые месяцы).
        desk_q = (
            await db.execute(
                select(ManagerDeskSale).where(
                    ManagerDeskSale.company_id == company_id,
                    ManagerDeskSale.status == "active",
                    ManagerDeskSale.sold_at < end,
                    ManagerDeskSale.service_amount > ManagerDeskSale.paid_amount,
                    or_(
                        ManagerDeskSale.pipeline_id == pipeline_id,
                        ManagerDeskSale.pipeline_id.is_(None),
                    ),
                ).order_by(ManagerDeskSale.sold_at.desc()),
            )
        ).scalars().all()
    else:
        # Дебиторка записи: прошедшие визиты «Пришёл» с остатком.
        # Неявка / отмена / будущие «Запись» — не долг (услуга не оказана).
        debt_cutoff = _booking_debt_cutoff(end)
        booking_q = (
            await db.execute(
                select(BookingAppointment, BookingDirection.name, Lead.manager_id)
                .join(BookingDirection, BookingDirection.id == BookingAppointment.direction_id)
                .join(Lead, Lead.id == BookingAppointment.lead_id, isouter=True)
                .join(PipelineStage, PipelineStage.id == Lead.status_id, isouter=True)
                .where(
                    BookingAppointment.company_id == company_id,
                    BookingAppointment.start_at < debt_cutoff,
                    BookingAppointment.service_amount > BookingAppointment.paid_amount,
                    BookingAppointment.status.in_(tuple(BOOKING_OPEN_DEBT_STATUSES)),
                    or_(
                        BookingAppointment.pipeline_id == pipeline_id,
                        PipelineStage.pipeline_id == pipeline_id,
                        BookingDirection.pipeline_id == pipeline_id,
                    ),
                )
                .order_by(BookingAppointment.start_at.desc()),
            )
        ).all()

    manager_ids = set()
    for appt, _dname, lead_mgr in booking_q:
        mid = appt.responsible_manager_id or lead_mgr
        if mid:
            manager_ids.add(int(mid))
    for sale in desk_q:
        manager_ids.add(int(sale.manager_user_id))

    manual_q = (
        await db.execute(
            select(SalesKpiManualSale, SalesKpiPlanItem.name)
            .join(SalesKpiPlanItem, SalesKpiPlanItem.id == SalesKpiManualSale.plan_item_id)
            .where(
                SalesKpiManualSale.company_id == company_id,
                SalesKpiManualSale.pipeline_id == pipeline_id,
                SalesKpiManualSale.sold_at < end,
                SalesKpiManualSale.status == "active",
                SalesKpiManualSale.service_amount > SalesKpiManualSale.paid_amount,
            )
            .order_by(SalesKpiManualSale.sold_at.desc()),
        )
    ).all()
    for sale, _ in manual_q:
        manager_ids.add(int(sale.manager_user_id))

    name_map: dict[int, str] = {}
    if manager_ids:
        urows = (
            await db.execute(select(User.id, User.full_name, User.email).where(User.id.in_(list(manager_ids))))
        ).all()
        for uid, full_name, email in urows:
            name_map[int(uid)] = str(full_name or email or f"#{uid}")

    booking_ids = [int(appt.id) for appt, _dname, _lead_mgr in booking_q]
    booking_refunds = await _booking_refund_totals_by_appointment(
        db,
        company_id,
        booking_ids,
    )
    booking_events = await _booking_payment_events(
        db, company_id=company_id, appointment_ids=booking_ids,
    )
    for appt, dname, lead_mgr in booking_q:
        sa = Decimal(str(appt.service_amount or 0))
        pa = Decimal(str(appt.paid_amount or 0))
        refunded = booking_refunds.get(int(appt.id), Decimal("0"))
        debt = _booking_open_debt(sa, pa, refunded)
        if debt <= 0:
            continue
        mid = int(appt.responsible_manager_id or lead_mgr) if (appt.responsible_manager_id or lead_mgr) else None
        rows_out.append(
            SalesKpiDebtorRow(
                source="booking",
                source_id=int(appt.id),
                lead_id=int(appt.lead_id) if appt.lead_id is not None else None,
                sold_at=appt.start_at,
                client_name=appt.patient_name,
                client_phone=appt.patient_phone,
                indicator_name=str(dname),
                manager_id=mid,
                manager_name=name_map.get(mid) if mid else None,
                service_amount=sa,
                paid_amount=pa,
                debt_amount=debt,
                status="debt",
                payments=_debtor_payment_models(
                    booking_debtor_receipts(
                        booking_events.get(int(appt.id), []),
                        paid_amount=pa,
                        paid_at=appt.paid_at,
                        start_at=appt.start_at,
                    ),
                ),
            ),
        )

    for sale in desk_q:
        sa = Decimal(str(sale.service_amount or 0))
        pa = Decimal(str(sale.paid_amount or 0))
        mid = int(sale.manager_user_id)
        rows_out.append(
            SalesKpiDebtorRow(
                source="booking",
                source_id=int(sale.id),
                sold_at=sale.sold_at,
                client_name=sale.client_name,
                client_phone=sale.client_phone,
                indicator_name=sale.activity_sphere or "Продажа",
                manager_id=mid,
                manager_name=name_map.get(mid),
                service_amount=sa,
                paid_amount=pa,
                debt_amount=max(sa - pa, Decimal("0")),
                status="debt",
                payments=_debtor_payment_models(
                    booking_debtor_receipts(
                        [],
                        paid_amount=pa,
                        paid_at=sale.sold_at,
                        start_at=sale.sold_at,
                    ),
                ),
            ),
        )

    sale_ids_for_debt: list[int] = []
    manual_pairs: list[tuple] = []
    for sale, item_name in manual_q:
        payments = []  # filled below
        sale_ids_for_debt.append(int(sale.id))
        manual_pairs.append((sale, str(item_name)))

    payments_by_sale = await _load_sale_payments(db, sale_ids_for_debt)
    debt_cutoff = _booking_debt_cutoff(end)
    for sale, item_name in manual_pairs:
        payments = payments_by_sale.get(int(sale.id), [])
        first_at = first_course_payment_at(sale.sold_at, payments)
        if not course_debt_is_due(first_at, debt_cutoff):
            continue
        sa = Decimal(str(sale.service_amount or 0))
        pa = Decimal(str(sale.paid_amount or 0))
        mid = int(sale.manager_user_id)
        rows_out.append(
            SalesKpiDebtorRow(
                source="manual",
                source_id=int(sale.id),
                lead_id=int(sale.lead_id) if sale.lead_id is not None else None,
                sold_at=sale.sold_at,
                client_name=sale.client_name,
                client_phone=sale.client_phone,
                indicator_name=str(item_name),
                manager_id=mid,
                manager_name=name_map.get(mid),
                service_amount=sa,
                paid_amount=pa,
                debt_amount=max(sa - pa, Decimal("0")),
                status="debt",
                payments=_debtor_payment_models(
                    manual_debtor_receipts(
                        payments,
                        paid_amount=pa,
                        sold_at=sale.sold_at,
                    ),
                ),
            ),
        )

    from app.services.clinic_roles import (
        debtors_course_protocol_only,
        expert_also_curator,
        is_course_or_protocol_indicator,
    )

    if debtors_course_protocol_only(current_user.role) or expert_also_curator(current_user):
        rows_out = [r for r in rows_out if is_course_or_protocol_indicator(r.indicator_name)]
    rows_out = await _exclude_dismissed_debtors(db, company_id, rows_out)
    rows_out = await _attach_collection_notes(db, company_id, rows_out)
    total = sum((r.debt_amount for r in rows_out), Decimal("0"))
    return SalesKpiDebtorsReport(
        pipeline_id=pipe.id,
        pipeline_name=pipe.name,
        year_month=ym.isoformat()[:7],
        rows=rows_out,
        total_debt=total,
    )


async def _dismissed_debtor_keys(
    db: AsyncSession,
    company_id: int,
    *,
    sources: set[str] | None = None,
    source_ids: set[int] | None = None,
) -> set[tuple[str, int]]:
    """Ключи (source, source_id) снятых владельцем ложных долгов."""
    q = select(DebtorDismissal.source, DebtorDismissal.source_id).where(
        DebtorDismissal.company_id == company_id,
    )
    if sources:
        q = q.where(DebtorDismissal.source.in_(sources))
    if source_ids:
        q = q.where(DebtorDismissal.source_id.in_(source_ids))
    rows = (await db.execute(q)).all()
    return {(str(s), int(sid)) for s, sid in rows}


async def _exclude_dismissed_debtors(
    db: AsyncSession,
    company_id: int,
    rows: list[SalesKpiDebtorRow],
) -> list[SalesKpiDebtorRow]:
    if not rows:
        return rows
    skip = await _dismissed_debtor_keys(
        db,
        company_id,
        sources={r.source for r in rows},
        source_ids={int(r.source_id) for r in rows},
    )
    if not skip:
        return rows
    return [r for r in rows if (r.source, int(r.source_id)) not in skip]


async def _attach_collection_notes(
    db: AsyncSession,
    company_id: int,
    rows: list[SalesKpiDebtorRow],
) -> list[SalesKpiDebtorRow]:
    if not rows:
        return rows
    sources = {r.source for r in rows}
    ids = {int(r.source_id) for r in rows}
    found = (
        await db.execute(
            select(DebtorCollectionNote).where(
                DebtorCollectionNote.company_id == company_id,
                DebtorCollectionNote.source.in_(sources),
                DebtorCollectionNote.source_id.in_(ids),
            )
        )
    ).scalars().all()
    by_key = {(n.source, int(n.source_id)): n for n in found}
    today = clinic_today()
    enriched: list[SalesKpiDebtorRow] = []
    for row in rows:
        note = by_key.get((row.source, int(row.source_id)))
        promised = note.promised_on if note else None
        comment = ((note.comment or "").strip() or None) if note else None
        enriched.append(
            row.model_copy(
                update={
                    "comment": comment,
                    "promised_on": promised,
                    "promise_overdue": promise_is_overdue(promised, today),
                }
            )
        )
    return sort_debtors_for_calls(enriched, today)


async def _debtor_source_in_company(db: AsyncSession, company_id: int, source: str, source_id: int) -> bool:
    if source == "manual":
        sale = await db.get(SalesKpiManualSale, source_id)
        return sale is not None and int(sale.company_id) == company_id
    if source == "booking":
        appt = await db.get(BookingAppointment, source_id)
        if appt is not None and int(appt.company_id) == company_id:
            return True
        desk = await db.get(ManagerDeskSale, source_id)
        return desk is not None and int(desk.company_id) == company_id
    return False


@router.put("/debtors/note", response_model=SalesKpiDebtorNoteOut)
async def save_debtor_note(
    body: SalesKpiDebtorNotePut,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> SalesKpiDebtorNoteOut:
    """Комментарий и дата «обещал оплатить». Сумму долга не меняет."""
    from app.services.clinic_roles import expert_also_curator

    if not expert_also_curator(current_user):
        _assert_kpi_access(current_user)
    _assert_debtors_access(current_user)
    if not await _debtor_source_in_company(db, company_id, body.source, body.source_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Долг не найден")
    comment = (body.comment or "").strip() or None
    note = (
        await db.execute(
            select(DebtorCollectionNote).where(
                DebtorCollectionNote.company_id == company_id,
                DebtorCollectionNote.source == body.source,
                DebtorCollectionNote.source_id == body.source_id,
            )
        )
    ).scalar_one_or_none()
    if note is None:
        note = DebtorCollectionNote(
            company_id=company_id,
            source=body.source,
            source_id=body.source_id,
        )
        db.add(note)
    note.comment = comment
    note.promised_on = body.promised_on
    note.updated_by_user_id = int(current_user.id)
    await db.commit()
    today = clinic_today()
    return SalesKpiDebtorNoteOut(
        source=body.source,
        source_id=body.source_id,
        comment=comment,
        promised_on=body.promised_on,
        promise_overdue=promise_is_overdue(body.promised_on, today),
    )


@router.post("/debtors/dismiss", status_code=status.HTTP_204_NO_CONTENT)
async def dismiss_debtor_row(
    body: SalesKpiDebtorDismissIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> None:
    """Владелец/админ снимает ложный долг со списка. Запись/продажа KPI не удаляются."""
    _assert_debtor_correct_access(current_user)
    if not await _debtor_source_in_company(db, company_id, body.source, body.source_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Долг не найден")
    reason = " ".join((body.reason or "").split())
    existing = (
        await db.execute(
            select(DebtorDismissal).where(
                DebtorDismissal.company_id == company_id,
                DebtorDismissal.source == body.source,
                DebtorDismissal.source_id == body.source_id,
            ),
        )
    ).scalar_one_or_none()
    if existing is None:
        db.add(
            DebtorDismissal(
                company_id=company_id,
                source=body.source,
                source_id=body.source_id,
                reason=reason,
                dismissed_by_user_id=int(current_user.id),
                dismissed_at=datetime.now(UTC),
            ),
        )
    else:
        existing.reason = reason
        existing.dismissed_by_user_id = int(current_user.id)
        existing.dismissed_at = datetime.now(UTC)
    from app.services.audit import write_audit_event

    await write_audit_event(
        db,
        entity_type="debtor",
        entity_id=int(body.source_id),
        action="dismissed",
        current_user=current_user,
        details=f"source={body.source}; reason={reason!r}",
    )
    await db.commit()


@router.patch("/debtors/correct", status_code=status.HTTP_204_NO_CONTENT)
async def correct_debtor_amounts(
    body: SalesKpiDebtorCorrectIn,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> None:
    """Владелец/админ правит цену и/или оплату — чтобы убрать ошибочный долг."""
    _assert_debtor_correct_access(current_user)
    if body.service_amount is None and body.paid_amount is None:
        raise HTTPException(status_code=400, detail="Укажите цену или оплату")
    reason = " ".join((body.reason or "").split())
    if body.source == "manual":
        sale = await db.get(SalesKpiManualSale, body.source_id)
        if sale is None or int(sale.company_id) != company_id:
            raise HTTPException(status_code=404, detail="Продажа не найдена")
        if sale.status == "returned":
            raise HTTPException(status_code=400, detail="По возвращённой продаже не правят")
        before_sa = Decimal(str(sale.service_amount or 0))
        before_pa = Decimal(str(sale.paid_amount or 0))
        if body.service_amount is not None:
            sale.service_amount = Decimal(str(body.service_amount)).quantize(Decimal("0.01"))
        if body.paid_amount is not None:
            new_paid = Decimal(str(body.paid_amount)).quantize(Decimal("0.01"))
            price = Decimal(str(sale.service_amount or 0)).quantize(Decimal("0.01"))
            if price > 0 and new_paid > price:
                raise HTTPException(status_code=400, detail="Оплата не может быть больше цены")
            # Только итог на карточке: журнал не трогаем (разово для дебиторки).
            sale.paid_amount = new_paid
        after_sa = Decimal(str(sale.service_amount or 0))
        after_pa = Decimal(str(sale.paid_amount or 0))
        entity = "manual_sale"
    elif body.source == "booking":
        appt = await db.get(BookingAppointment, body.source_id)
        if appt is None or int(appt.company_id) != company_id:
            raise HTTPException(status_code=404, detail="Запись не найдена")
        before_sa = Decimal(str(appt.service_amount or 0))
        before_pa = Decimal(str(appt.paid_amount or 0))
        if body.service_amount is not None:
            appt.service_amount = Decimal(str(body.service_amount)).quantize(Decimal("0.01"))
        if body.paid_amount is not None:
            new_paid = Decimal(str(body.paid_amount)).quantize(Decimal("0.01"))
            price = Decimal(str(appt.service_amount or 0)).quantize(Decimal("0.01"))
            if price > 0 and new_paid > price:
                raise HTTPException(status_code=400, detail="Оплата не может быть больше цены")
            appt.paid_amount = new_paid
        after_sa = Decimal(str(appt.service_amount or 0))
        after_pa = Decimal(str(appt.paid_amount or 0))
        entity = "booking"
    else:
        raise HTTPException(status_code=400, detail="Неизвестный источник")
    from app.services.audit import write_audit_event

    await write_audit_event(
        db,
        entity_type=entity,
        entity_id=int(body.source_id),
        action="debtor_correct",
        current_user=current_user,
        details=(
            f"service {before_sa}→{after_sa}; paid {before_pa}→{after_pa}; reason={reason!r}"
        ),
    )
    await db.commit()


@router.get("/company-month-compare", response_model=SalesKpiMonthCompare)
async def company_month_compare(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    pipeline_id: int = Query(..., ge=1),
    year_month: str = Query(..., description="YYYY-MM"),
) -> SalesKpiMonthCompare:
    """Шесть месяцев: выручка = визиты + KPI-оплаты; количество = записи + KPI-продажи (порог 25%)."""
    _assert_kpi_access(current_user)
    _assert_company_report_access(current_user)
    await _load_pipeline(db, company_id, pipeline_id)
    try:
        ym = parse_year_month(year_month)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    months = month_starts(ym)
    window_start, _ = month_bounds(months[0])
    _, window_end = month_bounds(months[-1])
    sales_mode = await company_is_sales_mode(db, company_id)
    visits: list[tuple] = []
    if sales_mode:
        desk_rows = (
            await db.execute(
                select(
                    ManagerDeskSale.paid_amount,
                    ManagerDeskSale.sold_at,
                ).where(
                    ManagerDeskSale.company_id == company_id,
                    ManagerDeskSale.status == "active",
                    ManagerDeskSale.sold_at >= window_start,
                    ManagerDeskSale.sold_at < window_end,
                    or_(
                        ManagerDeskSale.pipeline_id == pipeline_id,
                        ManagerDeskSale.pipeline_id.is_(None),
                    ),
                ),
            )
        ).all()
        visits = [
            (paid, "completed", sold_at, sold_at, "Продажи стола")
            for paid, sold_at in desk_rows
        ]
    else:
        appt_rows = (
            await db.execute(
                select(
                    BookingAppointment.paid_amount,
                    BookingAppointment.status,
                    BookingAppointment.start_at,
                    BookingAppointment.paid_at,
                    BookingDirection.name,
                )
                .join(BookingDirection, BookingDirection.id == BookingAppointment.direction_id)
                .outerjoin(Lead, Lead.id == BookingAppointment.lead_id)
                .outerjoin(PipelineStage, PipelineStage.id == Lead.status_id)
                .where(
                    BookingAppointment.company_id == company_id,
                    or_(
                        and_(
                            BookingAppointment.start_at >= window_start,
                            BookingAppointment.start_at < window_end,
                        ),
                        and_(
                            BookingAppointment.paid_at.is_not(None),
                            BookingAppointment.paid_at >= window_start,
                            BookingAppointment.paid_at < window_end,
                        ),
                    ),
                    or_(
                        BookingAppointment.pipeline_id == pipeline_id,
                        PipelineStage.pipeline_id == pipeline_id,
                        BookingDirection.pipeline_id == pipeline_id,
                    ),
                ),
            )
        ).all()
        visits = list(appt_rows)

    # Курсы/протоколы из KPI-продаж — иначе «Протокол» на графике только из онлайн-записи.
    kpi_pay_rows = (
        await db.execute(
            select(
                SalesKpiManualSalePayment.amount,
                SalesKpiManualSalePayment.paid_at,
                SalesKpiPlanItem.name,
            )
            .join(SalesKpiManualSale, SalesKpiManualSale.id == SalesKpiManualSalePayment.sale_id)
            .join(SalesKpiPlanItem, SalesKpiPlanItem.id == SalesKpiManualSale.plan_item_id)
            .where(
                SalesKpiManualSalePayment.company_id == company_id,
                SalesKpiManualSale.company_id == company_id,
                SalesKpiManualSale.pipeline_id == pipeline_id,
                SalesKpiManualSale.status.in_(("active", "completed")),
                SalesKpiManualSalePayment.amount > 0,
                SalesKpiManualSalePayment.paid_at.is_not(None),
                SalesKpiManualSalePayment.paid_at >= window_start,
                SalesKpiManualSalePayment.paid_at < window_end,
                SalesKpiManualSalePayment.rejected_at.is_(None),
                # Только подтверждённые (владелец/бухгалтер); ожидание менеджера не в кассе.
                SalesKpiManualSalePayment.confirmed_at.is_not(None),
            ),
        )
    ).all()
    for amount, paid_at, pname in kpi_pay_rows:
        row = kpi_payment_as_visit(amount, paid_at, pname)
        if row is not None:
            visits.append(row)

    # Продажи без журнала платежей: paid_amount целиком в месяц sold_at.
    legacy_manual = (
        await db.execute(
            select(
                SalesKpiManualSale.paid_amount,
                SalesKpiManualSale.sold_at,
                SalesKpiPlanItem.name,
            )
            .join(SalesKpiPlanItem, SalesKpiPlanItem.id == SalesKpiManualSale.plan_item_id)
            .where(
                SalesKpiManualSale.company_id == company_id,
                SalesKpiManualSale.pipeline_id == pipeline_id,
                SalesKpiManualSale.status.in_(("active", "completed")),
                SalesKpiManualSale.paid_amount > 0,
                SalesKpiManualSale.sold_at >= window_start,
                SalesKpiManualSale.sold_at < window_end,
                ~exists(
                    select(SalesKpiManualSalePayment.id).where(
                        SalesKpiManualSalePayment.sale_id == SalesKpiManualSale.id,
                    ),
                ),
            ),
        )
    ).all()
    for amount, sold_at, pname in legacy_manual:
        row = kpi_payment_as_visit(amount, sold_at, pname)
        if row is not None:
            visits.append(row)

    # Штуки KPI (= fact_qty): +1 в месяц порога 25%, не по каждой доплате.
    kpi_sale_rows = (
        await db.execute(
            select(
                SalesKpiManualSale.id,
                SalesKpiManualSale.service_amount,
                SalesKpiManualSale.paid_amount,
                SalesKpiManualSale.sold_at,
                SalesKpiPlanItem.name,
            )
            .join(SalesKpiPlanItem, SalesKpiPlanItem.id == SalesKpiManualSale.plan_item_id)
            .where(
                SalesKpiManualSale.company_id == company_id,
                SalesKpiManualSale.pipeline_id == pipeline_id,
                SalesKpiManualSale.status.in_(("active", "completed")),
            ),
        )
    ).all()
    if kpi_sale_rows:
        sale_ids = [int(r[0]) for r in kpi_sale_rows]
        pay_for_count = (
            await db.execute(
                select(
                    SalesKpiManualSalePayment.sale_id,
                    SalesKpiManualSalePayment.paid_at,
                    SalesKpiManualSalePayment.amount,
                ).where(SalesKpiManualSalePayment.sale_id.in_(sale_ids)),
            )
        ).all()
        pays_by_sale: dict[int, list[tuple]] = {}
        for sid, paid_at, amount in pay_for_count:
            pays_by_sale.setdefault(int(sid), []).append((paid_at, Decimal(str(amount or 0))))
        for sale_id, service_amount, paid_amount, sold_at, pname in kpi_sale_rows:
            crossed = manual_sale_threshold_crossed_at(
                service_amount=Decimal(str(service_amount or 0)),
                paid_amount=Decimal(str(paid_amount or 0)),
                sold_at=sold_at,
                payments=pays_by_sale.get(int(sale_id), []),
            )
            if crossed is None:
                continue
            crossed_utc = _as_utc(crossed)
            if crossed_utc < window_start or crossed_utc >= window_end:
                continue
            unit = kpi_sale_unit_as_visit(crossed_utc, pname)
            if unit is not None:
                visits.append(unit)

    built = build_month_compare(ym, visits)
    return SalesKpiMonthCompare(
        year_month=ym.isoformat()[:7],
        labels=built["labels"],
        revenue=built["revenue"],
        sales=built["sales"],
        services=[SalesKpiMonthCompareService(**row) for row in built["services"]],
    )


@router.get("/company-report", response_model=SalesKpiCompanyReport)
async def company_report(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    pipeline_id: int = Query(..., ge=1),
    year_month: str = Query(..., description="YYYY-MM"),
) -> SalesKpiCompanyReport:
    """Сводный отчёт компании — владелец и бухгалтер."""
    _assert_kpi_access(current_user)
    _assert_company_report_access(current_user)
    pipe = await _load_pipeline(db, company_id, pipeline_id)
    try:
        ym = parse_year_month(year_month)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    start, end = month_bounds(ym)
    now = datetime.now(UTC)
    items = await load_plan_items(db, company_id=company_id, pipeline_id=pipeline_id, ym=ym)
    plan_item_ids = [int(i.id) for i in items]

    async def _q_specialists(session: AsyncSession):
        return await load_plan_item_specialists(session, plan_item_ids=plan_item_ids)

    async def _q_services(session: AsyncSession):
        return await load_plan_item_services(session, plan_item_ids=plan_item_ids)

    async def _q_service_facts(session: AsyncSession):
        return await load_booking_service_facts(
            session, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
        )

    async def _q_managers(session: AsyncSession):
        return await load_managers(session, company_id=company_id, pipeline_id=pipeline_id)

    async def _q_dir_facts(session: AsyncSession):
        return await load_direction_facts_full_paid(
            session, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
        )

    async def _q_spec_facts(session: AsyncSession):
        return await load_specialist_facts_full_paid(
            session, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
        )

    async def _q_spec_company(session: AsyncSession):
        return await load_specialist_facts_company_full_paid(
            session, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
        )

    async def _q_manual(session: AsyncSession):
        return await load_manual_facts(session, company_id=company_id, pipeline_id=pipeline_id, ym=ym)

    async def _q_bonus(session: AsyncSession):
        return await load_bonus_fund(session, company_id=company_id, pipeline_id=pipeline_id, ym=ym)

    async def _q_prices(session: AsyncSession):
        return await load_kpi_unit_prices_by_label(
            session, company_id=company_id, pipeline_id=pipeline_id, ym=ym,
        )

    async def _q_sales_mode(session: AsyncSession):
        return await company_is_sales_mode(session, company_id)

    async def _run(fn):
        async with AsyncSessionLocal() as session:
            return await fn(session)

    (
        item_specialists,
        item_services,
        managers,
        direction_facts,
        specialist_facts,
        specialist_company_facts,
        service_facts,
        manual_facts,
        bonus_fund,
        unit_prices,
        sales_mode,
    ) = await asyncio.gather(
        _run(_q_specialists),
        _run(_q_services),
        _run(_q_managers),
        _run(_q_dir_facts),
        _run(_q_spec_facts),
        _run(_q_spec_company),
        _run(_q_service_facts),
        _run(_q_manual),
        _run(_q_bonus),
        _run(_q_prices),
        _run(_q_sales_mode),
    )
    # plan_items из текущей сессии — не таскаем в другой AsyncSession
    desk_facts = await load_desk_sale_facts_full_paid(
        db,
        company_id=company_id,
        pipeline_id=pipeline_id,
        ym=ym,
        plan_items=items,
    )
    specialist_to_kpi: dict[int, str] = {}
    for item in items:
        for sid in item_specialists.get(int(item.id), []):
            specialist_to_kpi[sid] = item.name

    # План компании = сумма планов менеджеров (один план на менеджера × число менеджеров).
    n_managers = len(managers)
    plan_lines: list[SalesKpiCompanyPlanLine] = []
    total_contrib = Decimal("0")
    for item in items:
        sids = item_specialists.get(int(item.id), [])
        chosen_services = item_services.get(int(item.id), [])
        fact = 0
        if item.source_type == "direction" and chosen_services:
            fact = sum_service_facts_company(
                service_facts,
                specialist_ids=sids,
                direction_ids=chosen_services,
            )
            for mid, _ in managers:
                fact += manual_facts.get((mid, int(item.id)), 0)
        elif item.source_type == "direction":
            if sids:
                unit_price = unit_prices.get(_norm_kpi_label(item.name))
                fact = sum_specialist_facts_company(
                    specialist_company_facts,
                    specialist_ids=sids,
                    unit_price=unit_price,
                )
            elif item.direction_id is not None:
                for mid, _ in managers:
                    fact += direction_facts.get((mid, int(item.direction_id)), 0)
            for mid, _ in managers:
                fact += manual_facts.get((mid, int(item.id)), 0)
        else:
            for mid, _ in managers:
                fact += manual_facts.get((mid, int(item.id)), 0)
        for mid, _ in managers:
            fact += desk_facts.get((mid, int(item.id)), 0)
        per_manager_plan = int(item.plan_qty or 0)
        plan_qty = per_manager_plan * n_managers if n_managers > 0 else per_manager_plan
        weight = Decimal(str(item.weight_percent or 0))
        comp = completion_ratio(fact, plan_qty)
        contrib = contribution(comp, weight)
        total_contrib += contrib
        plan_lines.append(
            SalesKpiCompanyPlanLine(
                plan_item_id=int(item.id),
                name=item.name,
                source_type=item.source_type,
                plan_qty=plan_qty,
                weight_percent=weight,
                fact_qty=fact,
                completion=float(comp) if comp is not None else None,
                contribution=contrib,
            ),
        )

    commission = await _service_earnings_report(
        db,
        company_id=company_id,
        pipeline_id=pipeline_id,
        pipeline_name=pipe.name,
        ym=ym,
        only_manager=None,
    )
    managers_bonus = commission.total_earning

    revenue_booking = Decimal("0")
    debtor_booking = Decimal("0")
    creditor_total = Decimal("0")
    expert_acc: dict[tuple[int, int], dict] = {}
    # Снятые с дебиторки — не в остатке отчёта компании (как на вкладке Дебиторка).
    dismissed_debtors = await _dismissed_debtor_keys(db, company_id)

    if sales_mode:
        desk_rows = (
            await db.execute(
                select(ManagerDeskSale).where(
                    ManagerDeskSale.company_id == company_id,
                    ManagerDeskSale.status == "active",
                    ManagerDeskSale.sold_at >= start,
                    ManagerDeskSale.sold_at < end,
                    or_(
                        ManagerDeskSale.pipeline_id == pipeline_id,
                        ManagerDeskSale.pipeline_id.is_(None),
                    ),
                ),
            )
        ).scalars().all()
        for sale in desk_rows:
            sa = Decimal(str(sale.service_amount or 0))
            pa = Decimal(str(sale.paid_amount or 0))
            revenue_booking += pa
        # Дебиторка продаж — открытый остаток на конец месяца (с переносом прошлых).
        desk_debt_rows = (
            await db.execute(
                select(ManagerDeskSale).where(
                    ManagerDeskSale.company_id == company_id,
                    ManagerDeskSale.status == "active",
                    ManagerDeskSale.sold_at < end,
                    ManagerDeskSale.service_amount > ManagerDeskSale.paid_amount,
                    or_(
                        ManagerDeskSale.pipeline_id == pipeline_id,
                        ManagerDeskSale.pipeline_id.is_(None),
                    ),
                ),
            )
        ).scalars().all()
        for sale in desk_debt_rows:
            sa = Decimal(str(sale.service_amount or 0))
            pa = Decimal(str(sale.paid_amount or 0))
            debtor_booking += max(sa - pa, Decimal("0"))
    else:
        # Только нужные колонки — без полной ORM-сущности на каждую запись месяца.
        appt_rows = (
            await db.execute(
                select(
                    BookingAppointment.id,
                    BookingAppointment.specialist_id,
                    BookingAppointment.service_amount,
                    BookingAppointment.paid_amount,
                    BookingAppointment.status,
                    BookingAppointment.start_at,
                    BookingAppointment.paid_at,
                    BookingSpecialist.full_name,
                    BookingDirection.id,
                    BookingDirection.name,
                )
                .join(BookingSpecialist, BookingSpecialist.id == BookingAppointment.specialist_id)
                .join(BookingDirection, BookingDirection.id == BookingAppointment.direction_id)
                .outerjoin(Lead, Lead.id == BookingAppointment.lead_id)
                .outerjoin(PipelineStage, PipelineStage.id == Lead.status_id)
                .where(
                    BookingAppointment.company_id == company_id,
                    or_(
                        and_(
                            BookingAppointment.start_at >= start,
                            BookingAppointment.start_at < end,
                        ),
                        and_(
                            BookingAppointment.paid_at.is_not(None),
                            BookingAppointment.paid_at >= start,
                            BookingAppointment.paid_at < end,
                        ),
                    ),
                    or_(
                        BookingAppointment.pipeline_id == pipeline_id,
                        PipelineStage.pipeline_id == pipeline_id,
                        BookingDirection.pipeline_id == pipeline_id,
                    ),
                ),
            )
        ).all()

        month_refunds = await _booking_refund_totals_by_appointment(
            db,
            company_id,
            [int(aid) for aid, *_rest in appt_rows],
        )

        def _ts_in(dt: datetime | None) -> bool:
            if dt is None:
                return False
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return start <= dt < end

        for (
            appt_id_raw,
            sid_raw,
            sa_raw,
            pa_raw,
            status_raw,
            start_at,
            paid_at_raw,
            spec_name,
            dir_id,
            dir_name,
        ) in appt_rows:
            sid = int(sid_raw)
            did = int(dir_id) if dir_id is not None else 0
            sa = Decimal(str(sa_raw or 0))
            pa = Decimal(str(pa_raw or 0))
            st = (status_raw or "").strip()
            visit_here = _ts_in(start_at)
            cash_here = _ts_in(paid_at_raw or start_at)
            key = (sid, did)
            if key not in expert_acc:
                expert_acc[key] = {
                    "specialist_id": sid,
                    "specialist_name": str(spec_name or f"#{sid}"),
                    "direction_id": did if did else None,
                    "direction_name": str(dir_name) if dir_name else None,
                    # KPI-метка специалиста (план), не фильтр услуги строки
                    "kpi_service_name": specialist_to_kpi.get(sid),
                    "appointments_total": 0,
                    "appeared_count": 0,
                    "booked_future_count": 0,
                    "booked_count": 0,
                    "no_show_count": 0,
                    "cancelled_count": 0,
                    "revenue_paid": Decimal("0"),
                    "paid_full_amount": Decimal("0"),
                    "paid_no_show_amount": Decimal("0"),
                    "debtor_amount": Decimal("0"),
                    "creditor_amount": Decimal("0"),
                }
            bucket = expert_acc[key]
            if st == "cancelled":
                if visit_here:
                    bucket["cancelled_count"] += 1
                continue
            if visit_here:
                bucket["appointments_total"] += 1
            # Неявка: предоплата → кредиторка; остаток цены не долг (канон BOOKING_*).
            if booking_status_is_creditor_prepay(st):
                if visit_here:
                    bucket["no_show_count"] += 1
                if cash_here and pa > 0:
                    bucket["paid_no_show_amount"] += pa
                    bucket["creditor_amount"] += pa
                    creditor_total += pa
            else:
                if cash_here:
                    bucket["revenue_paid"] += pa
                    revenue_booking += pa
                if not visit_here:
                    continue
                # Долг только по явке; будущая «Запись» с оплатой — кредиторка.
                if booking_status_is_open_debt(st):
                    if ("booking", int(appt_id_raw)) not in dismissed_debtors:
                        debt = _booking_open_debt(
                            sa,
                            pa,
                            month_refunds.get(int(appt_id_raw), Decimal("0")),
                        )
                        if debt > 0:
                            bucket["debtor_amount"] += debt
                    bucket["appeared_count"] += 1
                    if cash_here and (sa <= 0 or pa + Decimal("0.01") >= sa):
                        bucket["paid_full_amount"] += pa
                elif st == "booked":
                    bucket["booked_count"] += 1
                    if start_at is not None and start_at.tzinfo is None:
                        start_at = start_at.replace(tzinfo=UTC)
                    if start_at is not None and start_at > now and pa > 0 and cash_here:
                        cred = pa
                        bucket["creditor_amount"] += cred
                        creditor_total += cred
                        bucket["booked_future_count"] += 1

        # Дебиторка записи: прошедшие «Пришёл» / «Неявка» с остатком (отмена и будущее — нет).
        # Возвраты (ОСВ booking_refund) вычитаем — иначе «оплачено 0» после возврата = ложный долг.
        debt_cutoff = _booking_debt_cutoff(end, now=now)
        open_booking_debt = (
            await db.execute(
                select(
                    BookingAppointment.id,
                    BookingAppointment.service_amount,
                    BookingAppointment.paid_amount,
                )
                .outerjoin(Lead, Lead.id == BookingAppointment.lead_id)
                .outerjoin(PipelineStage, PipelineStage.id == Lead.status_id)
                .outerjoin(BookingDirection, BookingDirection.id == BookingAppointment.direction_id)
                .where(
                    BookingAppointment.company_id == company_id,
                    BookingAppointment.start_at < debt_cutoff,
                    BookingAppointment.service_amount > BookingAppointment.paid_amount,
                    BookingAppointment.status.in_(tuple(BOOKING_OPEN_DEBT_STATUSES)),
                    or_(
                        BookingAppointment.pipeline_id == pipeline_id,
                        PipelineStage.pipeline_id == pipeline_id,
                        BookingDirection.pipeline_id == pipeline_id,
                    ),
                ),
            )
        ).all()
        open_refunds = await _booking_refund_totals_by_appointment(
            db,
            company_id,
            [int(aid) for aid, _sa, _pa in open_booking_debt],
        )
        debtor_booking = Decimal("0")
        for aid, sa_raw, pa_raw in open_booking_debt:
            if ("booking", int(aid)) in dismissed_debtors:
                continue
            sa = Decimal(str(sa_raw or 0))
            pa = Decimal(str(pa_raw or 0))
            debtor_booking += _booking_open_debt(sa, pa, open_refunds.get(int(aid), Decimal("0")))

    # Курсы/протоколы: платежи с paid_at в этом месяце → выручка месяца.
    # Новые = is_first; доплаты = остальное (сбор с дебиторки).
    manual_sale_ids = select(SalesKpiManualSale.id).where(
        SalesKpiManualSale.company_id == company_id,
        SalesKpiManualSale.pipeline_id == pipeline_id,
        SalesKpiManualSale.status.in_(("active", "completed")),
    )
    revenue_manual_paid = (
        await db.execute(
            select(func.coalesce(func.sum(SalesKpiManualSalePayment.amount), 0)).where(
                SalesKpiManualSalePayment.company_id == company_id,
                SalesKpiManualSalePayment.paid_at >= start,
                SalesKpiManualSalePayment.paid_at < end,
                SalesKpiManualSalePayment.rejected_at.is_(None),
                SalesKpiManualSalePayment.sale_id.in_(manual_sale_ids),
            ),
        )
    ).scalar_one()
    revenue_manual = Decimal(str(revenue_manual_paid or 0))

    revenue_manual_new_raw = (
        await db.execute(
            select(func.coalesce(func.sum(SalesKpiManualSalePayment.amount), 0)).where(
                SalesKpiManualSalePayment.company_id == company_id,
                SalesKpiManualSalePayment.paid_at >= start,
                SalesKpiManualSalePayment.paid_at < end,
                SalesKpiManualSalePayment.rejected_at.is_(None),
                SalesKpiManualSalePayment.is_first.is_(True),
                SalesKpiManualSalePayment.sale_id.in_(manual_sale_ids),
            ),
        )
    ).scalar_one()
    revenue_manual_new = Decimal(str(revenue_manual_new_raw or 0))

    revenue_manual_topup_raw = (
        await db.execute(
            select(func.coalesce(func.sum(SalesKpiManualSalePayment.amount), 0)).where(
                SalesKpiManualSalePayment.company_id == company_id,
                SalesKpiManualSalePayment.paid_at >= start,
                SalesKpiManualSalePayment.paid_at < end,
                SalesKpiManualSalePayment.rejected_at.is_(None),
                SalesKpiManualSalePayment.is_first.is_(False),
                SalesKpiManualSalePayment.sale_id.in_(manual_sale_ids),
            ),
        )
    ).scalar_one()
    revenue_manual_topup = Decimal(str(revenue_manual_topup_raw or 0))

    # Старые продажи без строк в журнале: один раз относим paid_amount к месяцу sold_at (как «новые»).
    legacy_manual_rows = (
        await db.execute(
            select(SalesKpiManualSale).where(
                SalesKpiManualSale.company_id == company_id,
                SalesKpiManualSale.pipeline_id == pipeline_id,
                SalesKpiManualSale.sold_at >= start,
                SalesKpiManualSale.sold_at < end,
                SalesKpiManualSale.status.in_(("active", "completed")),
                SalesKpiManualSale.paid_amount > 0,
                ~exists(
                    select(SalesKpiManualSalePayment.id).where(
                        SalesKpiManualSalePayment.sale_id == SalesKpiManualSale.id,
                    ),
                ),
            ),
        )
    ).scalars().all()
    for sale in legacy_manual_rows:
        amt = Decimal(str(sale.paid_amount or 0))
        revenue_manual += amt
        revenue_manual_new += amt

    manual_debt_sales = (
        await db.execute(
            select(SalesKpiManualSale).where(
                SalesKpiManualSale.company_id == company_id,
                SalesKpiManualSale.pipeline_id == pipeline_id,
                SalesKpiManualSale.sold_at < end,
                SalesKpiManualSale.status == "active",
                SalesKpiManualSale.service_amount > SalesKpiManualSale.paid_amount,
            ),
        )
    ).scalars().all()
    debt_pay = await _load_sale_payments(db, [int(s.id) for s in manual_debt_sales])
    debtor_manual = Decimal("0")
    for sale in manual_debt_sales:
        if ("manual", int(sale.id)) in dismissed_debtors:
            continue
        first_at = first_course_payment_at(sale.sold_at, debt_pay.get(int(sale.id), []))
        if not course_debt_is_due(first_at, _booking_debt_cutoff(end, now=now)):
            continue
        sa = Decimal(str(sale.service_amount or 0))
        pa = Decimal(str(sale.paid_amount or 0))
        debtor_manual += max(sa - pa, Decimal("0"))

    # Эксперты воронки без записей в месяце — тоже покажем 0 (только clinic)
    if not sales_mode:
        specialists_meta = await _load_specialists_meta(db, company_id, pipeline_id)
        seen_specialists = {int(k[0]) for k in expert_acc}
        for s in specialists_meta:
            if s.id not in seen_specialists and s.is_active:
                did = int(s.direction_id) if s.direction_id is not None else 0
                expert_acc[(int(s.id), did)] = {
                    "specialist_id": int(s.id),
                    "specialist_name": s.full_name,
                    "direction_id": did if did else None,
                    "direction_name": s.direction_name,
                    "kpi_service_name": specialist_to_kpi.get(int(s.id)),
                    "appointments_total": 0,
                    "appeared_count": 0,
                    "booked_future_count": 0,
                    "booked_count": 0,
                    "no_show_count": 0,
                    "cancelled_count": 0,
                    "revenue_paid": Decimal("0"),
                    "paid_full_amount": Decimal("0"),
                    "paid_no_show_amount": Decimal("0"),
                    "debtor_amount": Decimal("0"),
                    "creditor_amount": Decimal("0"),
                }

    # Отдельная сводка по услугам (Курс / Курс 15 / Протокол …) — не под экспертом.
    service_acc: dict[int, dict] = {}
    for row in expert_acc.values():
        did = int(row["direction_id"] or 0)
        if did not in service_acc:
            service_acc[did] = {
                "direction_id": row["direction_id"],
                "direction_name": str(row.get("direction_name") or "—"),
                "appointments_total": 0,
                "appeared_count": 0,
                "no_show_count": 0,
                "booked_count": 0,
                "cancelled_count": 0,
                "revenue_paid": Decimal("0"),
                "paid_full_amount": Decimal("0"),
                "paid_no_show_amount": Decimal("0"),
                "debtor_amount": Decimal("0"),
                "creditor_amount": Decimal("0"),
            }
        s = service_acc[did]
        s["appointments_total"] += int(row["appointments_total"])
        s["appeared_count"] += int(row["appeared_count"])
        s["no_show_count"] += int(row["no_show_count"])
        s["booked_count"] += int(row.get("booked_count") or 0)
        s["cancelled_count"] += int(row["cancelled_count"])
        s["revenue_paid"] += Decimal(str(row["revenue_paid"]))
        s["paid_full_amount"] += Decimal(str(row["paid_full_amount"]))
        s["paid_no_show_amount"] += Decimal(str(row["paid_no_show_amount"]))
        s["debtor_amount"] += Decimal(str(row["debtor_amount"]))
        s["creditor_amount"] += Decimal(str(row["creditor_amount"]))

    service_stats = [
        SalesKpiCompanyServiceStat(**row)
        for row in sorted(
            service_acc.values(),
            key=lambda x: (-int(x["appointments_total"]), str(x["direction_name"])),
        )
        if int(row["appointments_total"]) > 0 or int(row["cancelled_count"]) > 0
    ]

    # Сводка по эксперту (все услуги вместе) — без вложенных строк услуг.
    expert_roll: dict[int, dict] = {}
    for row in expert_acc.values():
        sid = int(row["specialist_id"])
        if sid not in expert_roll:
            expert_roll[sid] = {
                "specialist_id": sid,
                "specialist_name": row["specialist_name"],
                "direction_id": None,
                "direction_name": None,
                "kpi_service_name": row.get("kpi_service_name"),
                "appointments_total": 0,
                "appeared_count": 0,
                "booked_future_count": 0,
                "no_show_count": 0,
                "cancelled_count": 0,
                "revenue_paid": Decimal("0"),
                "paid_full_amount": Decimal("0"),
                "paid_no_show_amount": Decimal("0"),
                "debtor_amount": Decimal("0"),
                "creditor_amount": Decimal("0"),
            }
        e = expert_roll[sid]
        e["appointments_total"] += int(row["appointments_total"])
        e["appeared_count"] += int(row["appeared_count"])
        e["booked_future_count"] += int(row["booked_future_count"])
        e["no_show_count"] += int(row["no_show_count"])
        e["cancelled_count"] += int(row["cancelled_count"])
        e["revenue_paid"] += Decimal(str(row["revenue_paid"]))
        e["paid_full_amount"] += Decimal(str(row["paid_full_amount"]))
        e["paid_no_show_amount"] += Decimal(str(row["paid_no_show_amount"]))
        e["debtor_amount"] += Decimal(str(row["debtor_amount"]))
        e["creditor_amount"] += Decimal(str(row["creditor_amount"]))

    expert_stats = [
        SalesKpiCompanyExpertStat(**row)
        for row in sorted(
            expert_roll.values(),
            key=lambda x: (-int(x["appointments_total"]), str(x["specialist_name"])),
        )
    ]

    plan_pct = float((total_contrib * Decimal("100")).quantize(Decimal("0.01")))
    # CRM-DN: выручка = все продажи месяца (визиты + курсы/интенсив/пакеты KPI).
    # Не делим «касса визитов отдельно» — бизнес-модель одна сумма.
    # Возвраты в карточке отдельно — выручку не уменьшают.
    revenue_total = revenue_booking + revenue_manual
    # Дебиторка всегда = остаток визитов + открытые пакеты курсов/протоколов KPI.
    debtor_total = debtor_booking + debtor_manual

    # Возвраты за месяц: онлайн-запись (ОСВ booking_refund) + курсы KPI (status=returned).
    ym_day_from = date(ym.year, ym.month, 1)
    ym_day_to = date(ym.year, ym.month, calendar.monthrange(ym.year, ym.month)[1])
    refund_osv_rows = (
        await db.execute(
            select(FinanceOsvRow.revenue, FinanceOsvRow.expense, FinanceOsvRow.external_key).where(
                FinanceOsvRow.company_id == company_id,
                FinanceOsvRow.source == "booking_refund",
                FinanceOsvRow.txn_date >= ym_day_from,
                FinanceOsvRow.txn_date <= ym_day_to,
            )
        )
    ).all()
    refund_appt_ids: list[int] = []
    refund_by_key: list[tuple[Decimal, int | None]] = []
    for rev, exp, ext in refund_osv_rows:
        amt = abs(Decimal(str(rev or 0))) or abs(Decimal(str(exp or 0)))
        if amt <= 0:
            continue
        appt_id: int | None = None
        key = (ext or "").strip()
        if key.startswith("booking_refund:"):
            parts = key.split(":")
            if len(parts) >= 2 and parts[1].isdigit():
                appt_id = int(parts[1])
                refund_appt_ids.append(appt_id)
        refund_by_key.append((amt, appt_id))
    appt_pipeline: dict[int, int | None] = {}
    if refund_appt_ids:
        pid_rows = (
            await db.execute(
                select(BookingAppointment.id, BookingAppointment.pipeline_id).where(
                    BookingAppointment.company_id == company_id,
                    BookingAppointment.id.in_(refund_appt_ids),
                )
            )
        ).all()
        appt_pipeline = {int(aid): (int(pid) if pid is not None else None) for aid, pid in pid_rows}
    refunds_booking = Decimal("0")
    for amt, appt_id in refund_by_key:
        if appt_id is None:
            # Без привязки к записи — учитываем в выбранной воронке (обычно одна клиника).
            refunds_booking += amt
            continue
        ap_pipe = appt_pipeline.get(appt_id)
        if ap_pipe is None or ap_pipe == pipeline_id:
            refunds_booking += amt

    refunds_manual = Decimal(
        str(
            (
                await db.scalar(
                    select(func.coalesce(func.sum(SalesKpiManualSale.paid_amount), 0)).where(
                        SalesKpiManualSale.company_id == company_id,
                        SalesKpiManualSale.pipeline_id == pipeline_id,
                        SalesKpiManualSale.status == "returned",
                        SalesKpiManualSale.returned_at.is_not(None),
                        SalesKpiManualSale.returned_at >= start,
                        SalesKpiManualSale.returned_at < end,
                    )
                )
            )
            or 0
        )
    )
    # Снятие оплаты курса пишет минус в ОСВ, но статус продажи не «возврат» — карточка его не видела.
    adjust_rows = (
        await db.execute(
            select(FinanceOsvRow.revenue, FinanceOsvRow.expense, FinanceOsvRow.external_key).where(
                FinanceOsvRow.company_id == company_id,
                FinanceOsvRow.source == "kpi_payment_adjust",
                FinanceOsvRow.txn_date >= ym_day_from,
                FinanceOsvRow.txn_date <= ym_day_to,
                or_(FinanceOsvRow.revenue < 0, FinanceOsvRow.expense < 0),
            )
        )
    ).all()
    adjust_sale_ids: list[int] = []
    adjust_parsed: list[tuple[Decimal, int | None]] = []
    for rev, exp, ext in adjust_rows:
        rev_amt = Decimal(str(rev or 0))
        exp_amt = Decimal(str(exp or 0))
        amt = abs(rev_amt) if rev_amt < 0 else abs(exp_amt)
        if amt <= 0:
            continue
        parts = (ext or "").split(":")
        sale_id = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else None
        if sale_id is not None:
            adjust_sale_ids.append(sale_id)
        adjust_parsed.append((amt, sale_id))
    sale_pipeline: dict[int, int | None] = {}
    if adjust_sale_ids:
        sale_pipe_rows = (
            await db.execute(
                select(SalesKpiManualSale.id, SalesKpiManualSale.pipeline_id).where(
                    SalesKpiManualSale.company_id == company_id,
                    SalesKpiManualSale.id.in_(adjust_sale_ids),
                )
            )
        ).all()
        sale_pipeline = {int(sid): (int(pid) if pid is not None else None) for sid, pid in sale_pipe_rows}
    for amt, sale_id in adjust_parsed:
        if sale_id is not None and sale_pipeline.get(sale_id) == pipeline_id:
            refunds_manual += amt
    journal_refunds = (
        await db.execute(
            select(FinanceOsvRow.expense).where(
                FinanceOsvRow.company_id == company_id,
                FinanceOsvRow.txn_date >= ym_day_from,
                FinanceOsvRow.txn_date <= ym_day_to,
                FinanceOsvRow.expense > 0,
                FinanceOsvRow.brief_category == "Возврат",
                or_(FinanceOsvRow.revenue.is_(None), FinanceOsvRow.revenue == 0),
            )
        )
    ).all()
    for (exp,) in journal_refunds:
        refunds_manual += Decimal(str(exp or 0))
    # CRM-DN: блок «По направлениям» Metodi (остеопат/ТМС % врачам) не показываем.
    referral_rows: list[SalesKpiReferralDoctorRow] = []

    refunds_total = (refunds_booking + refunds_manual).quantize(Decimal("0.01"))
    refunds_booking = refunds_booking.quantize(Decimal("0.01"))
    refunds_manual = refunds_manual.quantize(Decimal("0.01"))

    # Дни месяца для прогноза (линейный run-rate)
    days_in_month = calendar.monthrange(ym.year, ym.month)[1]
    today = now.date()
    if today.year == ym.year and today.month == ym.month:
        days_elapsed = max(1, min(today.day, days_in_month))
        month_phase = "current"
    elif today > date(ym.year, ym.month, days_in_month):
        days_elapsed = days_in_month
        month_phase = "past"
    else:
        days_elapsed = 0
        month_phase = "future"
    month_progress = float(
        (Decimal(days_elapsed) / Decimal(days_in_month) * Decimal("100")).quantize(Decimal("0.1"))
    ) if days_in_month else 0.0

    def _revenue_at_plan_pct(target_pct: float) -> Decimal | None:
        """Грубая оценка: выручка × (target / текущий % плана). Не касса и не прогноз банка."""
        if plan_pct < 0.01 or revenue_total <= 0:
            return None
        # При низком % плана экстраполяция улетает в космос — не показываем.
        if plan_pct < 20 and target_pct >= 100:
            return None
        return (revenue_total * Decimal(str(target_pct)) / Decimal(str(plan_pct))).quantize(Decimal("0.01"))

    if month_phase == "past":
        forecast_pct: float | None = plan_pct
        forecast_rev: Decimal | None = revenue_total
        forecast_note = "Месяц завершён — прогноз равен факту."
    elif month_phase == "future":
        forecast_pct = None
        forecast_rev = None
        forecast_note = "Месяц ещё не начался — прогноз появится после первых продаж."
    else:
        # Линейный прогноз: факт / доля прошедшего месяца
        scale = Decimal(days_in_month) / Decimal(days_elapsed)
        forecast_pct = float((Decimal(str(plan_pct)) * scale).quantize(Decimal("0.01")))
        forecast_rev = (revenue_total * scale).quantize(Decimal("0.01"))
        forecast_note = (
            f"Прогноз до конца месяца: линейно от факта за {days_elapsed} из {days_in_month} дн. "
            f"(темп × {float(scale):.2f})."
        )

    return SalesKpiCompanyReport(
        pipeline_id=pipe.id,
        pipeline_name=pipe.name,
        year_month=ym.isoformat()[:7],
        plan_completion_percent=plan_pct,
        total_contribution=total_contrib,
        revenue_total=revenue_total,
        revenue_booking=revenue_booking,
        revenue_manual=revenue_manual,
        revenue_manual_new=revenue_manual_new,
        revenue_manual_topup=revenue_manual_topup,
        debtor_total=debtor_total,
        debtor_booking=debtor_booking,
        debtor_manual=debtor_manual,
        creditor_total=creditor_total,
        refunds_total=refunds_total,
        refunds_booking=refunds_booking,
        refunds_manual=refunds_manual,
        plan_lines=plan_lines,
        expert_stats=expert_stats,
        service_stats=service_stats,
        referral_rows=referral_rows,
        managers_sales_bonus_total=managers_bonus.quantize(Decimal("0.01")),
        days_elapsed=days_elapsed,
        days_in_month=days_in_month,
        month_progress_percent=month_progress,
        revenue_at_plan_10_percent=_revenue_at_plan_pct(10),
        revenue_at_plan_25_percent=_revenue_at_plan_pct(25),
        revenue_at_plan_50_percent=_revenue_at_plan_pct(50),
        revenue_at_plan_100_percent=_revenue_at_plan_pct(100),
        forecast_plan_completion_percent=forecast_pct,
        forecast_revenue=forecast_rev,
        forecast_note=forecast_note,
    )
