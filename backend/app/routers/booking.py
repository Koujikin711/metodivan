from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
import re
import uuid
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.services.chief_expert_access import is_chief_expert
from app.services.payroll_rules import (
    payroll_profile,
    referral_procedure_line,
    referrer_change_blocked,
)
from app.services.booking_expert_sync import ensure_active_expert_booking_profiles
from app.services.google_sheets_osv_push import bank_label, booking_pay_key, push_pending_osv_rows, save_osv_movement
from app.core.deps import CurrentCompanyId, CurrentUser
from app.database import get_db
from app.models import (
    BookingAppointment,
    BookingDirection,
    BookingSpecialist,
    FinanceOsvRow,
    Lead,
    PatientServiceEnrollment,
    Pipeline,
    PipelineStage,
    SalesKpiManualSale,
    User,
    UserPipelineAssignment,
    UserRole,
)
from app.schemas.booking import (
    BookingAppointmentCreate,
    BookingAppointmentMove,
    BookingAppointmentPaymentUpdate,
    BookingAppointmentRead,
    BookingAppointmentDetailsUpdate,
    BookingAppointmentRefund,
    BookingAppointmentStatusUpdate,
    BookingReferrerUpdate,
    ReferringDoctorRead,
    BookingFreeConsultHint,
    BookingResponsibleOption,
    BookingPatientHistoryItem,
    BookingPatientSuggestItem,
    BookingPatientVisitRead,
    BookingDirectionCreate,
    BookingDirectionRead,
    BookingDirectionUpdate,
    BookingSpecialistCreate,
    BookingSpecialistRead,
    BookingSpecialistUpdate,
    BookingViewerContext,
    SpecialistReorderBody,
)
from app.schemas.booking_upcoming import (
    UpcomingServicesDailyBucket,
    UpcomingServicesDrillDown,
    UpcomingServicesDrillRow,
    UpcomingServicesReport,
    UpcomingServicesServiceRow,
    UpcomingServicesSummary,
    UpcomingServicesTodayBreakdown,
)
from app.schemas.lead import LeadRead
from app.services.audit import write_audit_event
from app.services.booking_responsible import can_be_booking_responsible
from app.services import booking_upcoming_services as upcoming_svc
from app.services.lead_assignment import assign_manager_for_new_lead
from app.services.lead_sales_stages import resolve_new_lead_stage_id
from app.services.lead_extra_phones import find_lead_by_any_phone, sync_lead_extra_phones
from app.services.sales_kpi import get_kpi_service_price
from app.services.whatsapp_automation import send_booking_confirmation_if_needed
from app.services.booking_directions import (
    absorb_direction,
    archived_direction_name,
    consolidate_duplicate_directions,
    direction_base_name,
    direction_name_key,
    find_direction_name_conflict,
    get_specialist_direction_ids,
    is_admin_only_booking_direction_name,
    is_consultation_direction_name,
    is_course_like_direction_name,
    is_ganchina_specialist_name,
    load_specialist_direction_ids_map,
    normalize_direction_name,
    prefer_direction_keeper,
    set_specialist_directions,
)

async def _reject_sales_space_booking(
    db: Annotated[AsyncSession, Depends(get_db)],
    company_id: CurrentCompanyId,
) -> None:
    """Раньше sales полностью блокировал booking; запись больше не двигает стадию в «Удачно»."""
    return


router = APIRouter(
    prefix="/booking",
    tags=["booking"],
)

MAX_BOOKINGS_PER_SPECIALIST_HOUR = 4


async def resolve_default_booking_direction_id(db: AsyncSession, company_id: int) -> int:
    """Первая активная строка booking_directions компании (внутренняя привязка специалиста без UI-справочника)."""
    r = await db.execute(
        select(BookingDirection.id)
        .where(BookingDirection.company_id == company_id, BookingDirection.is_active.is_(True))
        .order_by(BookingDirection.id.asc())
        .limit(1),
    )
    row = r.scalar_one_or_none()
    if row is not None:
        return int(row)
    r2 = await db.execute(
        select(BookingDirection.id)
        .where(BookingDirection.company_id == company_id)
        .order_by(BookingDirection.id.asc())
        .limit(1),
    )
    row2 = r2.scalar_one_or_none()
    if row2 is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Не настроены направления онлайн-записи — обратитесь к администратору",
        )
    return int(row2)


async def _user_assigned_pipeline_ids(db: AsyncSession, user_id: int) -> set[int]:
    user = await db.get(User, user_id)
    if user is None or user.company_id is None:
        return set()
    r = await db.execute(
        select(UserPipelineAssignment.pipeline_id).where(
            UserPipelineAssignment.user_id == user_id,
            UserPipelineAssignment.company_id == user.company_id,
        ),
    )
    return {row[0] for row in r.all()}


async def _expert_chief_pipeline_ids(db: AsyncSession, user: User) -> set[int]:
    """Воронки, где пользователь — главный эксперт (expert_user_id в настройках воронки)."""
    if user.company_id is None:
        return set()
    r = await db.execute(
        select(Pipeline.id).where(
            Pipeline.company_id == user.company_id,
            Pipeline.expert_user_id == user.id,
        ),
    )
    return {int(row[0]) for row in r.all()}


def _appointment_in_pipelines(*, pipeline_ids: set[int]) -> object:
    """Условие: запись относится к одной из воронок (снимок или направление календаря)."""
    if not pipeline_ids:
        return BookingAppointment.id == -1
    return or_(
        BookingAppointment.pipeline_id.in_(pipeline_ids),
        BookingDirection.pipeline_id.in_(pipeline_ids),
    )


def _specialists_visible_to_chief_expert(
    *,
    pipeline_ids: set[int],
    company_id: int,
) -> object:
    """Колонки всех экспертов воронки: направление или учётная запись эксперта в назначениях воронки."""
    assigned_expert_ids = (
        select(UserPipelineAssignment.user_id)
        .where(
            UserPipelineAssignment.company_id == company_id,
            UserPipelineAssignment.pipeline_id.in_(pipeline_ids),
        )
        .scalar_subquery()
    )
    return or_(
        BookingDirection.pipeline_id.in_(pipeline_ids),
        BookingSpecialist.crm_user_id.in_(assigned_expert_ids),
    )


async def _appointment_lead_pipeline_id(db: AsyncSession, appt: BookingAppointment) -> int | None:
    if getattr(appt, "pipeline_id", None) is not None:
        return int(appt.pipeline_id)
    if appt.lead_id is None:
        return None
    lead = await db.get(Lead, appt.lead_id)
    if lead is None:
        return None
    await db.refresh(lead, ["stage"])
    return lead.stage.pipeline_id if lead.stage else None


async def compute_can_manage_journal(db: AsyncSession, appt: BookingAppointment, viewer: User) -> bool:
    if viewer.role in (
        UserRole.owner,
        UserRole.super_owner,
        UserRole.administrator,
        UserRole.curator,
        UserRole.accountant,
    ):
        return True
    if viewer.role == UserRole.expert and await is_chief_expert(db, viewer):
        return True
    if viewer.role not in (UserRole.admin, UserRole.manager):
        return False
    pid = await _appointment_lead_pipeline_id(db, appt)
    if pid is None:
        return False
    allowed = await _user_assigned_pipeline_ids(db, viewer.id)
    return pid in allowed


async def _assert_can_manage_appointment_journal(
    db: AsyncSession,
    appt: BookingAppointment,
    current_user: User,
) -> None:
    if current_user.role in (
        UserRole.owner,
        UserRole.super_owner,
        UserRole.administrator,
        UserRole.curator,
        UserRole.accountant,
    ):
        return
    if current_user.role == UserRole.expert and await is_chief_expert(db, current_user):
        return
    if current_user.role not in (UserRole.admin, UserRole.manager):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Только владелец, админ, куратор или менеджер воронки по лиду записи",
        )
    if not await compute_can_manage_journal(db, appt, current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Запись относится к воронке, к которой у вас нет прав",
        )


async def _assert_expert_specialist_access(
    db: AsyncSession,
    current_user: User,
    specialist: BookingSpecialist,
) -> None:
    if current_user.role != UserRole.expert:
        return
    if await is_chief_expert(db, current_user):
        return
    if specialist.crm_user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Эксперт может работать только со своими записями",
        )


_REFERRER_ROLES = {
    UserRole.expert,
    UserRole.administrator,
    UserRole.admin,
    UserRole.owner,
    UserRole.super_owner,
    UserRole.manager,
}


async def _referring_doctors(db: AsyncSession, company_id: int) -> dict[int, tuple[str, str]]:
    """user_id → (ФИО, специализация). Только невролог и эндокринолог."""
    rows = (
        await db.execute(
            select(BookingSpecialist, User)
            .join(User, User.id == BookingSpecialist.crm_user_id)
            .where(
                BookingSpecialist.company_id == company_id,
                BookingSpecialist.is_active.is_(True),
                BookingSpecialist.crm_user_id.is_not(None),
                User.company_id == company_id,
                User.is_active.is_(True),
            )
        )
    ).all()
    out: dict[int, tuple[str, str]] = {}
    for spec, user in rows:
        profile = payroll_profile("expert", spec.specialization)
        if profile not in ("neurologist", "endocrinologist", "neurologist_referral"):
            continue
        title = (spec.specialization or "").strip() or "Врач"
        out[int(user.id)] = ((user.full_name or spec.full_name or "").strip(), title)
    return out


async def _referrer_name(db: AsyncSession, user_id: int | None) -> str | None:
    if user_id is None:
        return None
    user = await db.get(User, int(user_id))
    if user is None:
        return None
    name = (user.full_name or "").strip()
    return name or None


async def _set_referrer(
    db: AsyncSession,
    appt: BookingAppointment,
    *,
    user_id: int,
    current_user: User,
    company_id: int,
    direction_name: str | None,
    service_title: str | None,
) -> None:
    if referral_procedure_line(direction_name, service_title) is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Направившего указывают для остеопатии, ТМС, анализов и массажа",
        )
    doctors = await _referring_doctors(db, company_id)
    if int(user_id) not in doctors:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Направить может только невролог или эндокринолог",
        )
    role = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)
    if role == "expert" and int(user_id) != int(current_user.id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Врач указывает только себя",
        )
    if current_user.role not in _REFERRER_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Направившего врача указывает врач или администратор",
        )
    blocked = referrer_change_blocked(appt.referred_by_user_id, int(user_id), role)
    if blocked:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=blocked)
    appt.referred_by_user_id = int(user_id)


async def _assert_expert_readonly_for_booking(db: AsyncSession, current_user: User) -> None:
    if current_user.role != UserRole.expert:
        return
    if await is_chief_expert(db, current_user):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Эксперт может только просматривать свои записи (изменения в онлайн-записи недоступны)",
    )


def _appointment_duration_minutes(
    specialist: BookingSpecialist | None,
    direction: BookingDirection | None = None,
    *,
    override_min: int | None = None,
    fallback_min: int | None = None,
) -> int:
    """Длительность приёма: явный override → услуга (direction) → fallback → слот специалиста.

    У услуги (direction.duration_min) приоритет; если нет — слот эксперта. Минимум 10 мин.
    """
    if override_min is not None and int(override_min) >= 10:
        return int(override_min)
    if direction is not None:
        dir_slot = int(direction.duration_min or 0)
        if dir_slot >= 10:
            return dir_slot
    if fallback_min is not None and int(fallback_min) >= 10:
        return int(fallback_min)
    if specialist is not None:
        spec_slot = int(specialist.slot_duration_min or 0)
        if spec_slot >= 10:
            return spec_slot
    return 30


def _visit_group_key(phone: str | None, specialist_id: int | None) -> tuple[str, int]:
    digits = _norm_phone(phone) or ""
    if len(digits) >= 9:
        digits = digits[-9:]
    elif not digits:
        digits = (phone or "").strip().lower()
    return (digits, int(specialist_id or 0))


async def _visit_labels_for_ids(
    db: AsyncSession,
    *,
    company_id: int,
    appointment_ids: list[int],
):
    from app.services.booking_visit_labels import visit_labels_for_ids

    return await visit_labels_for_ids(
        db,
        company_id=company_id,
        appointment_ids=appointment_ids,
        norm_phone=_norm_phone,
    )


async def _visit_numbers_for_ids(
    db: AsyncSession,
    *,
    company_id: int,
    appointment_ids: list[int],
) -> dict[int, int]:
    """Порядковый номер визита или день в потоке."""
    labels = await _visit_labels_for_ids(db, company_id=company_id, appointment_ids=appointment_ids)
    return {int(aid): int(info.visit_number or 1) for aid, info in labels.items()}


def _appointment_pipeline_id(
    appt: BookingAppointment,
    direction_pipeline_id: int | None = None,
) -> int | None:
    if appt.pipeline_id is not None:
        return int(appt.pipeline_id)
    if direction_pipeline_id is not None:
        return int(direction_pipeline_id)
    return None


def _chief_expert_may_see_visit_numbers(viewer: User, pipeline_id: int | None, chief_pipeline_ids: set[int]) -> bool:
    """Номер сеанса только у эксперта, назначенного главным на воронку."""
    if viewer.role != UserRole.expert or not chief_pipeline_ids:
        return False
    if pipeline_id is None:
        return False
    return int(pipeline_id) in chief_pipeline_ids


async def _visit_numbers_for_chief_expert_view(
    db: AsyncSession,
    *,
    company_id: int,
    viewer: User,
    rows: list[tuple[BookingAppointment, str, int | None, str]],
) -> dict[int, int]:
    """Считает visit_number только для записей воронок, где viewer — главный эксперт."""
    chief_pids = await _expert_chief_pipeline_ids(db, viewer)
    if not chief_pids:
        return {}
    chief_appt_ids = [
        int(a.id)
        for a, _dname, dir_pid, _sname in rows
        if _chief_expert_may_see_visit_numbers(viewer, _appointment_pipeline_id(a, dir_pid), chief_pids)
    ]
    if not chief_appt_ids:
        return {}
    return await _visit_numbers_for_ids(db, company_id=company_id, appointment_ids=chief_appt_ids)


async def _booking_appointment_read(
    db: AsyncSession,
    a: BookingAppointment,
    *,
    direction_name: str,
    specialist_name: str,
    viewer: User | None,
    visit_number: int | None = None,
    visit_label: str | None = None,
    visit_stream: int | None = None,
    visit_stream_day: int | None = None,
    whatsapp_confirmation_sent: bool = False,
) -> BookingAppointmentRead:
    can = False
    if viewer is not None:
        can = await compute_can_manage_journal(db, a, viewer)
    st = (a.service_title or "").strip() or None
    if not whatsapp_confirmation_sent:
        from app.services.whatsapp_automation import booking_whatsapp_confirmation_sent

        whatsapp_confirmation_sent = await booking_whatsapp_confirmation_sent(db, int(a.id))
    from app.services.patient_phone_visibility import resolve_phone_fields

    pipeline_id = a.pipeline_id
    if pipeline_id is None and viewer is not None:
        pipeline_id = None
    phone_raw = a.patient_phone
    phone_val, phone_display, can_view = (
        await resolve_phone_fields(db, viewer, pipeline_id, phone_raw)
        if viewer is not None
        else (phone_raw, phone_raw, True)
    )
    return BookingAppointmentRead(
        id=a.id,
        lead_id=a.lead_id,
        specialist_id=a.specialist_id,
        direction_id=a.direction_id,
        patient_name=a.patient_name,
        patient_phone=phone_val if phone_val is not None else (phone_display or ""),
        patient_phone_display=phone_display,
        patient_phone_can_view_full=can_view,
        patient_birth_date=getattr(a, "patient_birth_date", None),
        start_at=_ensure_utc(a.start_at),
        end_at=_ensure_utc(a.end_at),
        status=a.status,
        service_amount=float(a.service_amount or 0),
        paid_amount=float(a.paid_amount or 0),
        payment_method=(str(a.payment_method).strip().lower() if getattr(a, "payment_method", None) else None),
        responsible_manager_id=a.responsible_manager_id,
        service_title=st,
        direction_name=direction_name,
        specialist_name=specialist_name,
        comment=a.comment,
        referred_by_user_id=getattr(a, "referred_by_user_id", None),
        referred_by_name=await _referrer_name(db, getattr(a, "referred_by_user_id", None)),
        can_manage_journal=can,
        visit_number=visit_number,
        visit_label=visit_label,
        visit_stream=visit_stream,
        visit_stream_day=visit_stream_day,
        whatsapp_confirmation_sent=whatsapp_confirmation_sent,
    )


def _norm_work_weekdays(raw: list | None) -> list[int]:
    if raw is None or len(raw) == 0:
        return [0, 1, 2, 3, 4]
    return sorted({int(x) for x in raw if 0 <= int(x) <= 6})


def _apply_course_stream_fields(s: BookingSpecialist, data: dict) -> None:
    if "course_streams_enabled" in data and data["course_streams_enabled"] is not None:
        s.course_streams_enabled = bool(data["course_streams_enabled"])
    if "course_stream_max_days" in data and data["course_stream_max_days"] is not None:
        s.course_stream_max_days = int(data["course_stream_max_days"])
    if "course_stream_min_day_for_next" in data and data["course_stream_min_day_for_next"] is not None:
        s.course_stream_min_day_for_next = int(data["course_stream_min_day_for_next"])
    if "course_stream_gap_days" in data and data["course_stream_gap_days"] is not None:
        s.course_stream_gap_days = int(data["course_stream_gap_days"])


def _apply_direction_course_stream_fields(d: BookingDirection, data: dict) -> None:
    if "course_streams_enabled" in data and data["course_streams_enabled"] is not None:
        d.course_streams_enabled = bool(data["course_streams_enabled"])
    if "course_stream_max_days" in data and data["course_stream_max_days"] is not None:
        d.course_stream_max_days = int(data["course_stream_max_days"])
    if "course_stream_min_day_for_next" in data and data["course_stream_min_day_for_next"] is not None:
        d.course_stream_min_day_for_next = int(data["course_stream_min_day_for_next"])
    if "course_stream_gap_days" in data and data["course_stream_gap_days"] is not None:
        d.course_stream_gap_days = int(data["course_stream_gap_days"])


def _direction_read(d: BookingDirection, pipeline_name: str | None) -> BookingDirectionRead:
    return BookingDirectionRead(
        id=d.id,
        name=d.name,
        duration_min=d.duration_min,
        is_active=d.is_active,
        pipeline_id=d.pipeline_id,
        pipeline_name=pipeline_name,
        course_streams_enabled=bool(getattr(d, "course_streams_enabled", False)),
        course_stream_max_days=int(getattr(d, "course_stream_max_days", 15) or 15),
        course_stream_min_day_for_next=int(getattr(d, "course_stream_min_day_for_next", 10) or 10),
        course_stream_gap_days=int(getattr(d, "course_stream_gap_days", 10) or 10),
    )


def _specialist_read(
    s: BookingSpecialist,
    direction_name: str | None,
    direction_ids: list[int] | None = None,
) -> BookingSpecialistRead:
    ids = list(direction_ids) if direction_ids is not None else []
    if not ids:
        ids = [int(s.direction_id)]
    elif int(s.direction_id) not in ids:
        ids = [int(s.direction_id), *ids]
    return BookingSpecialistRead(
        id=s.id,
        full_name=s.full_name,
        direction_id=s.direction_id,
        direction_ids=ids,
        direction_name=direction_name,
        phone=s.phone,
        specialization=s.specialization,
        is_active=s.is_active,
        sort_order=s.sort_order,
        slot_duration_min=s.slot_duration_min,
        work_start_hour=s.work_start_hour,
        work_end_hour=s.work_end_hour,
        work_weekdays=_norm_work_weekdays(s.work_weekdays),
        course_streams_enabled=bool(getattr(s, "course_streams_enabled", False)),
        course_stream_max_days=int(getattr(s, "course_stream_max_days", 15) or 15),
        course_stream_min_day_for_next=int(getattr(s, "course_stream_min_day_for_next", 10) or 10),
        course_stream_gap_days=int(getattr(s, "course_stream_gap_days", 10) or 10),
    )


def _course_streams_enabled_for_booking(
    specialist: BookingSpecialist | None,
    direction: BookingDirection,
) -> bool:
    if bool(getattr(direction, "course_streams_enabled", False)):
        return True
    if specialist is None:
        return False
    return bool(getattr(specialist, "course_streams_enabled", False))


def _can_book_admin_package(role: UserRole) -> bool:
    """«Курс» / «Протокол» в онлайн-записи — admin/owner/administrator (не «Курс 15»)."""
    return role in (UserRole.owner, UserRole.super_owner, UserRole.admin, UserRole.administrator)


def _split_prepaid_across_days(total_paid: float, day_prices: list[float]) -> list[float]:
    """Размазать предоплату по сеансам (каждый день ≤ своей стоимости)."""
    remaining = max(0.0, float(total_paid or 0))
    out: list[float] = []
    for price in day_prices:
        p = max(0.0, float(price or 0))
        pay = min(remaining, p) if p > 0 else 0.0
        out.append(round(pay, 2))
        remaining = max(0.0, remaining - pay)
    if remaining > 0.009 and out:
        # остаток сверх пакета — на первый день
        out[0] = round(out[0] + remaining, 2)
    return out


async def _find_direction_by_name_key(
    db: AsyncSession,
    *,
    company_id: int,
    name: str,
) -> BookingDirection | None:
    key = direction_name_key(name)
    if not key:
        return None
    rows = (
        await db.execute(
            select(BookingDirection).where(
                BookingDirection.company_id == company_id,
                BookingDirection.is_active.is_(True),
            )
        )
    ).scalars().all()
    exact = [d for d in rows if direction_name_key(d.name) == key]
    if exact:
        return exact[0]
    # мягкий матч: «Курс 15» / «15 руза» / «курс15»
    soft = []
    for d in rows:
        dk = direction_name_key(d.name)
        if key in dk or dk in key:
            soft.append(d)
        elif is_course_like_direction_name(key) and is_course_like_direction_name(dk):
            if ("15" in key and "15" in dk) or ("90" in key and "90" in dk) or ("протокол" in key and "протокол" in dk):
                soft.append(d)
    return soft[0] if soft else None


async def _patient_has_course_or_protocol(
    db: AsyncSession,
    *,
    company_id: int,
    patient_phone: str,
    lead_id: int | None,
) -> bool:
    digits = "".join(ch for ch in (patient_phone or "") if ch.isdigit())
    phone_tail = digits[-9:] if len(digits) >= 9 else ""

    appt_filters = [
        BookingAppointment.company_id == company_id,
        BookingAppointment.status.in_(("booked", "completed")),
    ]
    identity = []
    if lead_id is not None:
        identity.append(BookingAppointment.lead_id == lead_id)
    if phone_tail:
        identity.append(BookingAppointment.patient_phone.ilike(f"%{phone_tail}"))
    if identity:
        rows = (
            await db.execute(
                select(BookingAppointment.id, BookingAppointment.service_title, BookingDirection.name)
                .join(BookingDirection, BookingDirection.id == BookingAppointment.direction_id)
                .where(*appt_filters, or_(*identity))
                .limit(120)
            )
        ).all()
        for _aid, service_title, dir_name in rows:
            if is_course_like_direction_name(dir_name) or is_course_like_direction_name(service_title):
                return True

    # Активные enrollment с направлением-курсом/протоколом.
    if lead_id is not None:
        enr_rows = (
            await db.execute(
                select(BookingDirection.name)
                .join(
                    PatientServiceEnrollment,
                    PatientServiceEnrollment.direction_id == BookingDirection.id,
                )
                .where(
                    PatientServiceEnrollment.company_id == company_id,
                    PatientServiceEnrollment.lead_id == lead_id,
                    PatientServiceEnrollment.status == "active",
                )
                .limit(40)
            )
        ).all()
        for (dir_name,) in enr_rows:
            if is_course_like_direction_name(dir_name):
                return True

    # Ручные продажи курсов/протоколов в KPI (без онлайн-записи).
    if phone_tail:
        sale = (
            await db.execute(
                select(SalesKpiManualSale.id)
                .where(
                    SalesKpiManualSale.company_id == company_id,
                    SalesKpiManualSale.status == "active",
                    SalesKpiManualSale.client_phone.ilike(f"%{phone_tail}"),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if sale is not None:
            return True
    return False


def _date_ymd_in_booking_tz(dt: datetime) -> str:
    tz = ZoneInfo(settings.booking_timezone)
    return dt.astimezone(tz).strftime("%Y-%m-%d")


def _hour_bounds_utc_for_booking_tz(start_at: datetime) -> tuple[datetime, datetime]:
    """Час начала записи по часам клиники: 10:15 и 10:45 — один час."""
    start_at = _ensure_utc(start_at)
    tz = ZoneInfo(settings.booking_timezone)
    local = start_at.astimezone(tz)
    hour_start = local.replace(minute=0, second=0, microsecond=0)
    hour_end = hour_start + timedelta(hours=1)
    return hour_start.astimezone(UTC), hour_end.astimezone(UTC)


def _add_booking_calendar_days(start_at: datetime, days: int) -> datetime:
    tz = ZoneInfo(settings.booking_timezone)
    local = start_at.astimezone(tz)
    return (local + timedelta(days=days)).astimezone(UTC)


async def _count_booked_in_hour(
    db: AsyncSession,
    specialist_id: int,
    start_at: datetime,
    *,
    exclude_appointment_id: int | None = None,
) -> int:
    hour_start, hour_end = _hour_bounds_utc_for_booking_tz(start_at)
    filters = [
        BookingAppointment.specialist_id == specialist_id,
        BookingAppointment.status == "booked",
        BookingAppointment.start_at >= hour_start,
        BookingAppointment.start_at < hour_end,
    ]
    if exclude_appointment_id is not None:
        filters.append(BookingAppointment.id != exclude_appointment_id)
    r = await db.execute(
        select(func.count()).select_from(BookingAppointment).where(*filters),
    )
    return int(r.scalar_one())


async def _assert_hour_has_room(
    db: AsyncSession,
    specialist_id: int,
    start_at: datetime,
    *,
    exclude_appointment_id: int | None = None,
) -> None:
    booked_in_hour = await _count_booked_in_hour(
        db,
        specialist_id,
        start_at,
        exclude_appointment_id=exclude_appointment_id,
    )
    if booked_in_hour >= MAX_BOOKINGS_PER_SPECIALIST_HOUR:
        date_ymd = _date_ymd_in_booking_tz(start_at)
        local = start_at.astimezone(ZoneInfo(settings.booking_timezone))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"В этот час уже {MAX_BOOKINGS_PER_SPECIALIST_HOUR} записи: "
                f"{date_ymd} {local.strftime('%H')}:00"
            ),
        )


async def _assert_slot_available(
    db: AsyncSession,
    specialist: BookingSpecialist,
    specialist_id: int,
    start_at: datetime,
) -> None:
    _assert_slot_in_specialist_schedule(specialist, start_at)
    await _assert_hour_has_room(db, specialist_id, start_at)


def _assert_slot_in_specialist_schedule(s: BookingSpecialist, start_at: datetime) -> None:
    tz = ZoneInfo(settings.booking_timezone)
    local = start_at.astimezone(tz)
    wd = local.weekday()
    days = _norm_work_weekdays(s.work_weekdays)
    if wd not in days:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="В выбранный день специалист не ведёт приём",
        )
    h = local.hour
    if h < s.work_start_hour or h >= s.work_end_hour:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Вне графика специалиста: приём с {s.work_start_hour}:00 до {s.work_end_hour}:00 "
                f"({settings.booking_timezone})"
            ),
        )


async def _stage_id_by_name(db: AsyncSession, name: str, pipeline_id: int | None = None) -> int | None:
    from app.services.lead_sales_stages import resolve_stage_name_aliases

    for alias in resolve_stage_name_aliases(name):
        q = select(PipelineStage.id).where(PipelineStage.name == alias)
        if pipeline_id is not None:
            q = q.where(PipelineStage.pipeline_id == pipeline_id)
        r = await db.execute(q.limit(1))
        sid = r.scalar_one_or_none()
        if sid is not None:
            return int(sid)
    return None


async def _sync_lead_after_booking_event(
    db: AsyncSession,
    *,
    company_id: int,
    lead_id: int,
    event: Literal["booked", "completed", "lost"],
) -> None:
    """Тот же пересчёт стадии, что входящий WhatsApp и старт сервера.

    Неявка / отмена / явка сами «Удачно» и «Отказ» не ставят — исход только
    кнопкой менеджера. Старый авто-отказ без причины может сняться, если визит
    вернули в «записан» / «пришёл». Ручной «Статус → Отказ» не откатывается.
    """
    if event not in ("booked", "completed", "lost"):
        return
    from app.services.lead_sales_stages import reclassify_lead_by_activity

    await reclassify_lead_by_activity(db, company_id=company_id, lead_id=lead_id)


@router.get("/queue", response_model=list[LeadRead])
async def booking_queue(
    db: Annotated[AsyncSession, Depends(get_db)],
    _: CurrentUser,
    company_id: CurrentCompanyId,
) -> list[LeadRead]:
    # Не привязываемся к “зашитому” pipeline — берём первую найденную стадию по имени.
    q_sid = await _stage_id_by_name(db, settings.booking_queue_stage_name)
    if q_sid is None:
        return []

    booked_subq = select(BookingAppointment.lead_id).where(
        BookingAppointment.lead_id.is_not(None),
        BookingAppointment.status == "booked",
    )
    result = await db.execute(
        select(Lead)
        .options(selectinload(Lead.stage))
        .where(Lead.company_id == company_id, Lead.status_id == q_sid)
        .where(Lead.id.not_in(booked_subq))
        .order_by(Lead.id.desc())
        .limit(200),
    )
    leads = result.scalars().unique().all()
    return [
        LeadRead(
            id=lead.id,
            name=lead.name,
            phone=lead.phone,
            email=lead.email,
            source=lead.source,
            status_id=lead.status_id,
            stage_name=lead.stage.name if lead.stage else None,
            manager_id=lead.manager_id,
        )
        for lead in leads
    ]


class BookingQueueLeadCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    phone: str | None = Field(None, max_length=64)
    email: str | None = Field(None, max_length=320)
    source: str | None = Field(None, max_length=120)


@router.post("/queue", response_model=LeadRead, status_code=status.HTTP_201_CREATED)
async def booking_queue_add(
    body: BookingQueueLeadCreate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> LeadRead:
    await _assert_expert_readonly_for_booking(db, current_user)
    q_sid = await _stage_id_by_name(db, settings.booking_queue_stage_name)
    if q_sid is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Stage '{settings.booking_queue_stage_name}' not found",
        )

    stage_row = await db.get(PipelineStage, q_sid)
    if stage_row is not None and stage_row.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Stage belongs to another company")
    pipeline_id = stage_row.pipeline_id if stage_row else None
    manager_id: int | None = None
    if pipeline_id is not None:
        pipe = await db.get(Pipeline, int(pipeline_id))
        exclude_id = int(pipe.intake_manager_user_id) if pipe and pipe.intake_manager_user_id is not None else None
        assigned = await assign_manager_for_new_lead(db, pipeline_id=pipeline_id, exclude_user_id=exclude_id)
        if assigned is not None:
            manager_id = assigned
    if manager_id is None and current_user.role == UserRole.manager:
        # Только менеджер может стать ответственным; owner/admin — никогда.
        manager_id = current_user.id

    phone_digits = "".join(ch for ch in (body.phone or "") if ch.isdigit()) or None
    if phone_digits and len(phone_digits) >= 9:
        existing = await find_lead_by_any_phone(
            db,
            company_id=company_id,
            phone=phone_digits,
            pipeline_id=pipeline_id,
        )
        if existing is not None:
            await db.refresh(existing, ["stage"])
            return LeadRead(
                id=existing.id,
                name=existing.name,
                phone=existing.phone,
                email=existing.email,
                source=existing.source,
                status_id=existing.status_id,
                stage_name=existing.stage.name if existing.stage else None,
                manager_id=existing.manager_id,
            )

    lead = Lead(
        company_id=company_id,
        name=body.name.strip(),
        phone=phone_digits or ((body.phone or "").strip() or None),
        email=(body.email or "").strip() or None,
        source=(body.source or "").strip() or None,
        status_id=q_sid,
        manager_id=manager_id,
    )
    db.add(lead)
    await db.flush()
    await db.refresh(lead, ["stage"])
    return LeadRead(
        id=lead.id,
        name=lead.name,
        phone=lead.phone,
        email=lead.email,
        source=lead.source,
        status_id=lead.status_id,
        stage_name=lead.stage.name if lead.stage else None,
        manager_id=lead.manager_id,
    )


@router.get("/directions", response_model=list[BookingDirectionRead])
async def list_directions(
    db: Annotated[AsyncSession, Depends(get_db)],
    _: CurrentUser,
    company_id: CurrentCompanyId,
    pipeline_id: int | None = None,
) -> list[BookingDirectionRead]:
    # Heal accidental case-duplicates (e.g. «Консультация» + «консультация») and
    # move specialists back onto the canonical active direction.
    try:
        await consolidate_duplicate_directions(db, company_id)
    except Exception:  # noqa: BLE001 — listing must stay available even if heal fails
        pass
    q = (
        select(BookingDirection, Pipeline.name)
        .join(Pipeline, Pipeline.id == BookingDirection.pipeline_id, isouter=True)
        .where(BookingDirection.company_id == company_id)
        # Active first, then stable name order so «Консультация» is easy to find.
        .order_by(BookingDirection.is_active.desc(), BookingDirection.name.asc(), BookingDirection.id.asc())
    )
    if pipeline_id is not None:
        q = q.where(BookingDirection.pipeline_id == pipeline_id)
    result = await db.execute(q)
    rows = result.all()
    return [_direction_read(d, pname) for d, pname in rows]


@router.post("/directions", response_model=BookingDirectionRead, status_code=status.HTTP_201_CREATED)
async def create_direction(
    body: BookingDirectionCreate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    response: Response,
) -> BookingDirectionRead:
    await _assert_expert_readonly_for_booking(db, current_user)
    pipe = await db.get(Pipeline, body.pipeline_id)
    if pipe is None or pipe.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Неизвестная воронка")
    name = normalize_direction_name(body.name)
    if not name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Укажите название направления")
    if is_admin_only_booking_direction_name(name) and not _can_book_admin_package(current_user.role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="«Курс» и «Протокол» может добавлять только администратор / владелец",
        )

    existing = await find_direction_name_conflict(db, company_id=company_id, name=name)
    if existing is not None and existing.is_active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Направление «{direction_base_name(existing.name) or name}» уже есть. Откройте его в списке вместо создания второго.",
        )
    if existing is not None:
        # Restore archived / case-variant row instead of inserting a colliding name.
        existing.name = name
        existing.duration_min = body.duration_min
        existing.pipeline_id = body.pipeline_id
        existing.is_active = True
        try:
            await db.flush()
            await write_audit_event(
                db,
                entity_type="booking_direction",
                entity_id=existing.id,
                action="booking_direction_restored_on_create",
                current_user=current_user,
                details=f"name={existing.name}, duration_min={existing.duration_min}",
            )
        except IntegrityError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Уже есть направление с таким названием (без учёта регистра)",
            ) from exc
        response.status_code = status.HTTP_200_OK
        response.headers["X-Direction-Reuse"] = "1"
        return _direction_read(existing, pipe.name)

    row = BookingDirection(
        name=name,
        duration_min=body.duration_min,
        is_active=True,
        company_id=company_id,
        pipeline_id=body.pipeline_id,
    )
    db.add(row)
    try:
        await db.flush()
        await db.refresh(row)
        await write_audit_event(
            db,
            entity_type="booking_direction",
            entity_id=row.id,
            action="booking_direction_created",
            current_user=current_user,
            details=f"name={row.name}, duration_min={row.duration_min}",
        )
    except IntegrityError as exc:
        # Race: another request created the same name — surface as 409, never 500.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Уже есть направление с таким названием (без учёта регистра)",
        ) from exc
    return _direction_read(row, pipe.name)


@router.patch("/directions/{direction_id}", response_model=BookingDirectionRead)
async def patch_direction(
    direction_id: int,
    body: BookingDirectionUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> BookingDirectionRead:
    await _assert_expert_readonly_for_booking(db, current_user)
    d = await db.get(BookingDirection, direction_id)
    if d is None or d.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Направление не найдено")
    if is_admin_only_booking_direction_name(d.name) and not _can_book_admin_package(current_user.role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="«Курс» и «Протокол» может изменять только администратор / владелец",
        )
    patch = body.model_dump(exclude_unset=True)
    if not patch:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Нет полей для обновления")

    target_name: str | None = None
    if "name" in patch and body.name is not None:
        target_name = normalize_direction_name(body.name)
        if not target_name:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Укажите название направления")
    elif body.is_active is True:
        # Restore path often sends only is_active + cleaned name from UI.
        target_name = direction_base_name(d.name)

    if target_name is not None:
        if is_admin_only_booking_direction_name(target_name) and not _can_book_admin_package(current_user.role):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="«Курс» и «Протокол» может добавлять только администратор / владелец",
            )
        conflict = await find_direction_name_conflict(
            db,
            company_id=company_id,
            name=target_name,
            exclude_id=d.id,
        )
        if conflict is not None:
            # Two active directions with the same title: never auto-merge
            # (that would silently eat «Невролог» into «Консультация»).
            if conflict.is_active and d.is_active:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Направление «{direction_base_name(conflict.name) or target_name}» уже есть. "
                        "Укажите другое название или отредактируйте существующее."
                    ),
                )
            # Active + archived duplicate: fold the archive into the active row.
            keeper = prefer_direction_keeper([d, conflict])
            donor = conflict if keeper.id == d.id else d
            if "duration_min" in patch and body.duration_min is not None:
                keeper.duration_min = body.duration_min
            if "pipeline_id" in patch and body.pipeline_id is not None:
                p = await db.get(Pipeline, body.pipeline_id)
                if p is None or p.company_id != company_id:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Неизвестная воронка")
                keeper.pipeline_id = body.pipeline_id
            _apply_direction_course_stream_fields(keeper, patch)
            try:
                await absorb_direction(db, donor=donor, keeper=keeper, keeper_name=target_name)
                await write_audit_event(
                    db,
                    entity_type="booking_direction",
                    entity_id=keeper.id,
                    action="booking_direction_merged",
                    current_user=current_user,
                    details=f"donor_id={donor.id}, keeper_id={keeper.id}, name={keeper.name}",
                )
            except IntegrityError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Уже есть направление с таким названием — не удалось объединить дубликаты",
                ) from exc
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Не удалось объединить направления: {type(exc).__name__}",
                ) from exc
            p_name: str | None = None
            if keeper.pipeline_id is not None:
                p = await db.get(Pipeline, keeper.pipeline_id)
                p_name = p.name if p is not None else None
            return _direction_read(keeper, p_name)
        d.name = target_name

    if "duration_min" in patch and body.duration_min is not None:
        d.duration_min = body.duration_min
    if "is_active" in patch and body.is_active is not None:
        d.is_active = body.is_active
        if d.is_active:
            d.name = direction_base_name(d.name) or d.name
    if "pipeline_id" in patch and body.pipeline_id is not None:
        p = await db.get(Pipeline, body.pipeline_id)
        if p is None or p.company_id != company_id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Неизвестная воронка")
        d.pipeline_id = body.pipeline_id
    _apply_direction_course_stream_fields(d, patch)
    try:
        await db.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Уже есть направление с таким названием (без учёта регистра)",
        ) from exc
    p_name = None
    if d.pipeline_id is not None:
        p = await db.get(Pipeline, d.pipeline_id)
        p_name = p.name if p is not None else None
    return _direction_read(d, p_name)


@router.delete("/directions/{direction_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_direction(
    direction_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> Response:
    await _assert_expert_readonly_for_booking(db, current_user)
    d = await db.get(BookingDirection, direction_id)
    if d is None or d.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Направление не найдено")
    if is_admin_only_booking_direction_name(d.name) and not _can_book_admin_package(current_user.role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="«Курс» и «Протокол» может изменять только администратор / владелец",
        )
    # Soft archive: hide from new bookings, keep history + FK rows.
    if not d.is_active:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    d.name = archived_direction_name(d.name, int(d.id))
    d.is_active = False
    try:
        await db.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Не удалось архивировать направление из‑за конфликта имени",
        ) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/specialists", response_model=list[BookingSpecialistRead])
async def list_specialists(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> list[BookingSpecialistRead]:
    await ensure_active_expert_booking_profiles(db, company_id)
    try:
        await consolidate_duplicate_directions(db, company_id)
    except Exception:  # noqa: BLE001 — specialists list must stay available
        pass
    q = (
        select(BookingSpecialist, BookingDirection.name)
        .join(BookingDirection, BookingSpecialist.direction_id == BookingDirection.id)
        .where(BookingSpecialist.company_id == company_id, BookingDirection.company_id == company_id)
    )
    if current_user.role == UserRole.expert:
        chief_pids = await _expert_chief_pipeline_ids(db, current_user)
        if chief_pids:
            q = q.where(_specialists_visible_to_chief_expert(pipeline_ids=chief_pids, company_id=company_id))
        else:
            q = q.where(BookingSpecialist.crm_user_id == current_user.id)
    q = q.order_by(BookingSpecialist.sort_order.asc(), BookingSpecialist.id.asc())
    result = await db.execute(q)
    rows = result.all()
    ids_map = await load_specialist_direction_ids_map(db, [int(s.id) for s, _ in rows])
    return [
        _specialist_read(s, dname, ids_map.get(int(s.id)) or [int(s.direction_id)])
        for s, dname in rows
    ]


async def create_booking_specialist(
    db: AsyncSession,
    *,
    company_id: int,
    current_user: User,
    body: BookingSpecialistCreate,
) -> BookingSpecialistRead:
    """Колонка в расписании, без логина. Вход в программу по-прежнему через «Сотрудники»."""
    await _assert_expert_readonly_for_booking(db, current_user)
    if body.direction_ids:
        direction_ids = [int(x) for x in body.direction_ids]
    elif body.direction_id is not None:
        direction_ids = [int(body.direction_id)]
    else:
        direction_ids = [await resolve_default_booking_direction_id(db, company_id)]
    dirs = (
        await db.execute(select(BookingDirection).where(BookingDirection.id.in_(direction_ids)))
    ).scalars().all()
    if any(is_admin_only_booking_direction_name(d.name) for d in dirs) and not _can_book_admin_package(
        current_user.role
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="«Курс» и «Протокол» может назначать только администратор / владелец",
        )
    mx = await db.scalar(
        select(func.coalesce(func.max(BookingSpecialist.sort_order), -1)).where(
            BookingSpecialist.company_id == company_id,
        ),
    )
    spec = BookingSpecialist(
        company_id=company_id,
        full_name=body.full_name.strip(),
        direction_id=direction_ids[0],
        phone=(body.phone or "").strip() or None,
        specialization=(body.specialization or "").strip() or None,
        is_active=True,
        sort_order=int(mx if mx is not None else -1) + 1,
        slot_duration_min=body.slot_duration_min,
        work_start_hour=body.work_start_hour,
        work_end_hour=body.work_end_hour,
        work_weekdays=list(body.work_weekdays),
        crm_user_id=None,
    )
    db.add(spec)
    await db.flush()
    _apply_course_stream_fields(spec, body.model_dump())
    try:
        saved_ids = await set_specialist_directions(
            db,
            specialist=spec,
            direction_ids=direction_ids,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    await write_audit_event(
        db,
        entity_type="specialist",
        entity_id=spec.id,
        action="specialist_created",
        current_user=current_user,
        details=f"full_name={spec.full_name}, direction_id={spec.direction_id}",
    )
    await db.refresh(spec)
    primary = await db.get(BookingDirection, spec.direction_id)
    return _specialist_read(spec, primary.name if primary else None, saved_ids or [int(spec.direction_id)])


@router.post("/specialists", response_model=BookingSpecialistRead, status_code=status.HTTP_201_CREATED)
async def create_specialist(
    body: BookingSpecialistCreate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> BookingSpecialistRead:
    return await create_booking_specialist(
        db,
        company_id=company_id,
        current_user=current_user,
        body=body,
    )


@router.patch("/specialists/{specialist_id}", response_model=BookingSpecialistRead)
async def patch_specialist(
    specialist_id: int,
    body: BookingSpecialistUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
) -> BookingSpecialistRead:
    await _assert_expert_readonly_for_booking(db, current_user)
    s = await db.get(BookingSpecialist, specialist_id)
    if s is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Специалист не найден")
    patch = body.model_dump(exclude_unset=True)
    if not patch:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Нет полей для обновления")
    if "full_name" in patch and body.full_name is not None:
        s.full_name = body.full_name.strip()
    if "phone" in patch:
        s.phone = (body.phone or "").strip() or None
    if "specialization" in patch:
        s.specialization = (body.specialization or "").strip() or None
    if "direction_ids" in patch and body.direction_ids is not None:
        if not _can_book_admin_package(current_user.role):
            dirs = (
                await db.execute(
                    select(BookingDirection).where(BookingDirection.id.in_(list(body.direction_ids)))
                )
            ).scalars().all()
            if any(is_admin_only_booking_direction_name(d.name) for d in dirs):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="«Курс» и «Протокол» может назначать только администратор / владелец",
                )
        try:
            await set_specialist_directions(
                db,
                specialist=s,
                direction_ids=list(body.direction_ids),
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    elif "direction_id" in patch and body.direction_id is not None:
        one_dir = await db.get(BookingDirection, int(body.direction_id))
        if (
            one_dir is not None
            and is_admin_only_booking_direction_name(one_dir.name)
            and not _can_book_admin_package(current_user.role)
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="«Курс» и «Протокол» может назначать только администратор / владелец",
            )
        try:
            await set_specialist_directions(
                db,
                specialist=s,
                direction_ids=[int(body.direction_id)],
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if "work_start_hour" in patch and body.work_start_hour is not None:
        s.work_start_hour = body.work_start_hour
    if "work_end_hour" in patch and body.work_end_hour is not None:
        s.work_end_hour = body.work_end_hour
    if "work_weekdays" in patch and body.work_weekdays is not None:
        s.work_weekdays = list(body.work_weekdays)
    if "slot_duration_min" in patch and body.slot_duration_min is not None:
        s.slot_duration_min = body.slot_duration_min
    _apply_course_stream_fields(s, patch)
    await db.flush()
    await write_audit_event(
        db,
        entity_type="specialist",
        entity_id=s.id,
        action="specialist_updated",
        current_user=current_user,
        details=f"full_name={s.full_name}, direction_id={s.direction_id}",
    )
    await db.refresh(s)
    if s.work_start_hour >= s.work_end_hour:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Конец приёма должен быть позже начала",
        )
    d = await db.get(BookingDirection, s.direction_id)
    dir_ids = await get_specialist_direction_ids(db, s.id)
    return _specialist_read(s, d.name if d else None, dir_ids or [int(s.direction_id)])


async def remove_booking_specialist(
    db: AsyncSession,
    *,
    specialist: BookingSpecialist,
    current_user: CurrentUser,
) -> None:
    """Удалить специалиста из онлайн-записи.

    Привязка к активному эксперту из «Сотрудники» — только через увольнение там:
    иначе ``ensure_active_expert_booking_profiles`` вернёт колонку в сетку.

    Без записей — полное удаление строки. Если есть записи (FK RESTRICT) —
    деактивируем, чтобы убрать из сетки и сохранить историю.
    """
    if specialist.crm_user_id is not None:
        linked = await db.get(User, specialist.crm_user_id)
        if (
            linked is not None
            and linked.is_active
            and linked.role == UserRole.expert
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Этот специалист привязан к активному сотруднику. "
                    "Увольте эксперта в «Сотрудники» — колонка исчезнет из сетки."
                ),
            )

    appt_count = await db.scalar(
        select(func.count())
        .select_from(BookingAppointment)
        .where(BookingAppointment.specialist_id == specialist.id),
    )
    name = specialist.full_name
    sid = specialist.id
    if int(appt_count or 0) > 0:
        specialist.is_active = False
        # Отвязать уволенного/чужого CRM-юзера, чтобы heal-sync не поднял колонку снова.
        specialist.crm_user_id = None
        await db.flush()
        await write_audit_event(
            db,
            entity_type="specialist",
            entity_id=sid,
            action="specialist_deactivated",
            current_user=current_user,
            details=f"full_name={name}, appointments={int(appt_count)}",
        )
        return

    await write_audit_event(
        db,
        entity_type="specialist",
        entity_id=sid,
        action="specialist_deleted",
        current_user=current_user,
        details=f"full_name={name}",
    )
    await db.delete(specialist)
    await db.flush()


@router.delete("/specialists/{specialist_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_specialist(
    specialist_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> Response:
    await _assert_expert_readonly_for_booking(db, current_user)
    s = await db.get(BookingSpecialist, specialist_id)
    if s is None or s.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Специалист не найден")
    await remove_booking_specialist(db, specialist=s, current_user=current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/specialists/reorder", status_code=status.HTTP_204_NO_CONTENT)
async def reorder_specialists(
    body: SpecialistReorderBody,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
) -> Response:
    await _assert_expert_readonly_for_booking(db, current_user)
    active_result = await db.execute(
        select(BookingSpecialist.id).where(BookingSpecialist.is_active.is_(True)),
    )
    active_ids = {row[0] for row in active_result.all()}
    if set(body.ordered_ids) != active_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Передайте всех активных специалистов в новом порядке, без пропусков и дубликатов",
        )
    for idx, sid in enumerate(body.ordered_ids):
        s = await db.get(BookingSpecialist, sid)
        if s is None or not s.is_active:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Некорректный id специалиста")
        s.sort_order = idx
    await db.flush()
    await write_audit_event(
        db,
        entity_type="specialist",
        action="specialists_reordered",
        current_user=current_user,
        details=f"ordered_ids={body.ordered_ids}",
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _day_bounds_utc_for_booking_tz(date_ymd: str) -> tuple[datetime, datetime]:
    day = datetime.strptime(date_ymd, "%Y-%m-%d").date()
    tz = ZoneInfo(settings.booking_timezone)
    local_start = datetime.combine(day, time.min, tzinfo=tz)
    local_end = local_start + timedelta(days=1)
    return local_start.astimezone(UTC), local_end.astimezone(UTC)


def _from_payload_to_utc(dt: datetime) -> datetime:
    # Для совместимости: если клиент прислал naive datetime,
    # трактуем его как локальное время онлайн-записи.
    if dt.tzinfo is None:
        tz = ZoneInfo(settings.booking_timezone)
        return dt.replace(tzinfo=tz).astimezone(UTC)
    return dt.astimezone(UTC)


def _norm_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    digits = re.sub(r"\D+", "", raw)
    return digits or None


def _norm_patient_name(name: str) -> str:
    return " ".join((name or "").strip().lower().split())


def booking_birth_date_required(role: UserRole) -> bool:
    """Менеджер может записать без даты рождения. Админ — нет."""
    return role != UserRole.manager


async def _lookup_previous_birth_date(
    db: AsyncSession,
    *,
    company_id: int,
    lead_id: int | None,
    phone: str | None,
    name: str | None,
) -> date | None:
    """Последняя известная дата рождения: карточка, телефон, затем точное имя."""
    if lead_id is not None:
        found = await db.scalar(
            select(BookingAppointment.patient_birth_date)
            .where(
                BookingAppointment.company_id == company_id,
                BookingAppointment.lead_id == int(lead_id),
                BookingAppointment.patient_birth_date.is_not(None),
            )
            .order_by(BookingAppointment.start_at.desc(), BookingAppointment.id.desc())
            .limit(1),
        )
        if found is not None:
            return found
    digits = _norm_phone(phone) or ""
    if len(digits) >= 7:
        tail = digits[-9:]
        found = await db.scalar(
            select(BookingAppointment.patient_birth_date)
            .where(
                BookingAppointment.company_id == company_id,
                BookingAppointment.patient_birth_date.is_not(None),
                BookingAppointment.patient_phone.ilike(f"%{tail}%"),
            )
            .order_by(BookingAppointment.start_at.desc(), BookingAppointment.id.desc())
            .limit(1),
        )
        if found is not None:
            return found
    key = _norm_patient_name(name or "")
    if len(key) < 3:
        return None
    rows = (
        await db.execute(
            select(BookingAppointment.patient_birth_date)
            .where(
                BookingAppointment.company_id == company_id,
                BookingAppointment.patient_birth_date.is_not(None),
                func.lower(BookingAppointment.patient_name) == key,
            )
            .distinct()
            .limit(2),
        )
    ).scalars().all()
    if len(rows) == 1:
        return rows[0]
    return None


def _can_be_booking_responsible(role: UserRole | None) -> bool:
    return can_be_booking_responsible(role)


def chooser_role(role: UserRole | None) -> bool:
    """Админ и владелец записывают без перевода оплаты на менеджера карточки."""
    return role in (
        UserRole.admin,
        UserRole.administrator,
        UserRole.owner,
        UserRole.super_owner,
    )


async def _find_lead_by_phone_for_booking(
    db: AsyncSession,
    *,
    company_id: int,
    phone_digits: str,
) -> Lead | None:
    return await find_lead_by_any_phone(db, company_id=company_id, phone=phone_digits)


async def _find_lead_by_name_for_booking(
    db: AsyncSession,
    *,
    company_id: int,
    patient_name: str,
) -> Lead | None:
    key = _norm_patient_name(patient_name)
    if len(key) < 4:
        return None
    first_token = key.split(" ", 1)[0]
    candidates = (
        await db.execute(
            select(Lead)
            .where(
                Lead.company_id == company_id,
                Lead.name.is_not(None),
                Lead.name.ilike(f"%{first_token}%"),
            )
            .order_by(Lead.id.desc())
            .limit(40),
        )
    ).scalars().all()
    for lead in candidates:
        if _norm_patient_name(lead.name or "") == key:
            return lead
    return None


async def _upsert_lead_for_appointment(
    db: AsyncSession,
    *,
    company_id: int,
    patient_name: str,
    patient_phone: str,
    responsible_manager_id: int | None,
    lead_pipeline_id: int | None,
    lead_stage_id: int | None,
) -> int | None:
    phone_digits = _norm_phone(patient_phone) or ""
    found: Lead | None = None
    if phone_digits:
        found = await _find_lead_by_phone_for_booking(db, company_id=company_id, phone_digits=phone_digits)
    if found is None and patient_name.strip():
        found = await _find_lead_by_name_for_booking(db, company_id=company_id, patient_name=patient_name)

    if found is not None:
        name_s = patient_name.strip()
        if name_s and (not (found.name or "").strip() or (found.name or "").strip() == "Клиент"):
            found.name = name_s
        if phone_digits and not _norm_phone(found.phone):
            found.phone = phone_digits
        await db.flush()
        return found.id

    if not phone_digits:
        return None

    stage_id = lead_stage_id
    if stage_id is not None and lead_pipeline_id is not None:
        stage = await db.get(PipelineStage, stage_id)
        if stage is None or stage.pipeline_id != lead_pipeline_id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Стадия не относится к выбранной воронке")
    if stage_id is None and lead_pipeline_id is not None:
        stage_id = await resolve_new_lead_stage_id(
            db,
            pipeline_id=lead_pipeline_id,
            preferred_stage_id=None,
            default_name="Новый",
        )
    if stage_id is None:
        stage_id = await _stage_id_by_name(db, settings.booking_stage_after_book)
    if stage_id is None:
        return None

    stage = await db.get(PipelineStage, stage_id)
    pipeline_id = stage.pipeline_id if stage else None
    manager_id = responsible_manager_id
    if manager_id is not None:
        resp_user = await db.get(User, int(manager_id))
        if (
            resp_user is None
            or resp_user.company_id != company_id
            or not _can_be_booking_responsible(resp_user.role)
        ):
            # Владелец / прочие роли не становятся ответственными; admin и manager — да.
            manager_id = None
    if manager_id is None and pipeline_id is not None:
        pipe = await db.get(Pipeline, int(pipeline_id))
        exclude_id = int(pipe.intake_manager_user_id) if pipe and pipe.intake_manager_user_id is not None else None
        manager_id = await assign_manager_for_new_lead(db, pipeline_id=pipeline_id, exclude_user_id=exclude_id)

    lead = Lead(
        company_id=company_id,
        name=patient_name.strip() or "Клиент",
        phone=phone_digits,
        source="Онлайн-запись",
        status_id=stage_id,
        manager_id=manager_id,
    )
    db.add(lead)
    await db.flush()
    return lead.id


@router.get("/viewer-context", response_model=BookingViewerContext)
async def booking_viewer_context(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
) -> BookingViewerContext:
    """Главный эксперт воронки видит номер сеанса вместо времени; остальные — у #ID MetodiOne на карточке."""
    from app.services.clinic_roles import admin_also_expert

    if admin_also_expert(current_user):
        return BookingViewerContext(is_chief_expert=False, show_session_instead_of_time=True)
    if current_user.role != UserRole.expert:
        return BookingViewerContext(is_chief_expert=False, show_session_instead_of_time=False)
    chief_pids = await _expert_chief_pipeline_ids(db, current_user)
    is_chief = bool(chief_pids)
    return BookingViewerContext(is_chief_expert=is_chief, show_session_instead_of_time=is_chief)


@router.get("/appointments", response_model=list[BookingAppointmentRead])
async def list_appointments(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    date: str | None = None,
    date_to: str | None = None,
    specialist_id: int | None = None,
    lead_id: int | None = None,
) -> list[BookingAppointmentRead]:
    q = (
        select(
            BookingAppointment,
            BookingDirection.name,
            BookingDirection.pipeline_id,
            BookingSpecialist.full_name,
        )
        .join(BookingDirection, BookingAppointment.direction_id == BookingDirection.id)
        .outerjoin(BookingSpecialist, BookingAppointment.specialist_id == BookingSpecialist.id)
        .where(BookingAppointment.company_id == company_id)
    )
    if lead_id is not None:
        q = q.where(BookingAppointment.lead_id == lead_id)
    if date:
        try:
            day_start, _ = _day_bounds_utc_for_booking_tz(date)
            if date_to:
                _, day_end = _day_bounds_utc_for_booking_tz(date_to)
            else:
                _, day_end = _day_bounds_utc_for_booking_tz(date)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Неверная дата")
        q = q.where(BookingAppointment.start_at >= day_start, BookingAppointment.start_at < day_end)
    if specialist_id is not None:
        q = q.where(BookingAppointment.specialist_id == specialist_id)
    if current_user.role == UserRole.expert:
        chief_pids = await _expert_chief_pipeline_ids(db, current_user)
        if chief_pids:
            q = q.where(_appointment_in_pipelines(pipeline_ids=chief_pids))
        else:
            q = q.where(BookingSpecialist.crm_user_id == current_user.id)
    q = q.order_by(BookingAppointment.start_at.asc())
    result = await db.execute(q)
    rows = result.all()
    all_ids = [int(r[0].id) for r in rows]
    labels_all = await _visit_labels_for_ids(db, company_id=company_id, appointment_ids=all_ids)
    from app.services.whatsapp_automation import booking_whatsapp_confirmation_sent

    out: list[BookingAppointmentRead] = []
    for a, dname, _dir_pid, sname in rows:
        li = labels_all.get(int(a.id))
        out.append(
            await _booking_appointment_read(
                db,
                a,
                direction_name=dname,
                specialist_name=sname,
                viewer=current_user,
                visit_number=li.visit_number if li else None,
                visit_label=li.visit_label if li else None,
                visit_stream=li.visit_stream if li else None,
                visit_stream_day=li.visit_stream_day if li else None,
                whatsapp_confirmation_sent=await booking_whatsapp_confirmation_sent(db, int(a.id)),
            ),
        )
    return out


@router.get("/patient-history", response_model=list[BookingPatientHistoryItem])
async def booking_patient_history(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    q: str = Query(..., min_length=2, max_length=120),
    limit: int = Query(20, ge=1, le=100),
) -> list[BookingPatientHistoryItem]:
    term = q.strip()
    if not term:
        return []

    like = f"%{term}%"
    match_conds = [
        BookingAppointment.patient_name.ilike(like),
        BookingAppointment.patient_phone.ilike(like),
    ]
    # Чистый номер — поиск по id лида (и запасной по id записи)
    if term.isdigit():
        num = int(term)
        match_conds.append(BookingAppointment.lead_id == num)
        match_conds.append(BookingAppointment.id == num)
    rows = (
        await db.execute(
            select(
                BookingAppointment.id,
                BookingAppointment.patient_name,
                BookingAppointment.patient_phone,
                BookingAppointment.start_at,
                BookingAppointment.status,
                BookingAppointment.service_title,
                BookingAppointment.service_amount,
                BookingAppointment.paid_amount,
                BookingSpecialist.full_name,
                BookingSpecialist.crm_user_id,
            )
            .select_from(BookingAppointment)
            .outerjoin(BookingSpecialist, BookingAppointment.specialist_id == BookingSpecialist.id)
            .where(
                BookingAppointment.company_id == company_id,
                or_(*match_conds),
            )
            .order_by(BookingAppointment.start_at.desc(), BookingAppointment.id.desc())
            .limit(limit * 20)
        )
    ).all()

    if current_user.role == UserRole.expert:
        chief_pids = await _expert_chief_pipeline_ids(db, current_user)
        if chief_pids:
            appt_ids = [int(r[0]) for r in rows]
            if appt_ids:
                pipe_rows = (
                    await db.execute(
                        select(BookingAppointment.id, BookingAppointment.pipeline_id, BookingDirection.pipeline_id)
                        .join(BookingDirection, BookingAppointment.direction_id == BookingDirection.id)
                        .where(BookingAppointment.id.in_(appt_ids))
                    )
                ).all()
                allowed_appt_ids: set[int] = set()
                for aid, appt_pid, dir_pid in pipe_rows:
                    if appt_pid is not None and int(appt_pid) in chief_pids:
                        allowed_appt_ids.add(int(aid))
                    elif dir_pid is not None and int(dir_pid) in chief_pids:
                        allowed_appt_ids.add(int(aid))
                rows = [r for r in rows if int(r[0]) in allowed_appt_ids]
            else:
                rows = []
        else:
            rows = [r for r in rows if r[9] and int(r[9]) == current_user.id]

    grouped: dict[tuple[str, str], BookingPatientHistoryItem] = {}
    for (
        appt_id,
        patient_name,
        patient_phone,
        start_at,
        status_value,
        service_title,
        service_amount,
        paid_amount,
        specialist_name,
        _specialist_crm_user_id,
    ) in rows:
        name = (patient_name or "").strip() or "Клиент"
        phone = (patient_phone or "").strip() or "—"
        key = (name.lower(), phone)
        item = grouped.get(key)
        if item is None:
            item = BookingPatientHistoryItem(
                patient_name=name,
                patient_phone=phone,
                total_visits=0,
                first_visit_at=None,
                last_visit_at=None,
                visits=[],
            )
            grouped[key] = item
        item.total_visits += 1
        if item.first_visit_at is None or start_at < item.first_visit_at:
            item.first_visit_at = start_at
        if item.last_visit_at is None or start_at > item.last_visit_at:
            item.last_visit_at = start_at
        item.visits.append(
            BookingPatientVisitRead(
                appointment_id=int(appt_id),
                start_at=start_at,
                specialist_name=specialist_name,
                status=str(status_value),
                service_title=(service_title or "").strip() or None,
                service_amount=float(service_amount or 0),
                paid_amount=float(paid_amount or 0),
            )
        )

    out = list(grouped.values())
    out.sort(key=lambda x: (x.last_visit_at or datetime.min.replace(tzinfo=UTC)), reverse=True)
    for item in out:
        item.visits.sort(key=lambda v: v.start_at, reverse=True)

    from app.services.patient_phone_visibility import resolve_phone_fields

    masked: list[BookingPatientHistoryItem] = []
    for item in out[:limit]:
        phone_val, phone_display, can_view = await resolve_phone_fields(
            db, current_user, None, item.patient_phone,
        )
        masked.append(
            item.model_copy(
                update={
                    "patient_phone": phone_val if phone_val is not None else (phone_display or "—"),
                    "patient_phone_display": phone_display,
                    "patient_phone_can_view_full": can_view,
                },
            ),
        )
    return masked


def _suggest_dedupe_key(phone: str, name: str) -> str:
    digits = _norm_phone(phone) or ""
    if len(digits) >= 7:
        return f"p:{digits[-9:]}"
    return f"n:{_norm_patient_name(name)}"


def _lead_matches_suggest_term(lead: Lead, term: str, phone_digits: str) -> bool:
    name_l = (lead.name or "").lower()
    phone_raw = (lead.phone or "").lower()
    if term.lower() in name_l:
        return True
    if term.lower() in phone_raw:
        return True
    ln = _norm_phone(lead.phone)
    if phone_digits and ln:
        if ln == phone_digits or (len(phone_digits) >= 9 and len(ln) >= 9 and ln[-9:] == phone_digits[-9:]):
            return True
    return False


@router.get("/patient-suggest", response_model=list[BookingPatientSuggestItem])
async def booking_patient_suggest(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    q: str = Query(..., min_length=2, max_length=120),
    limit: int = Query(12, ge=1, le=30),
) -> list[BookingPatientSuggestItem]:
    """Подсказки клиентов при заполнении формы записи (CRM + прошлые визиты)."""
    term = q.strip()
    if len(term) < 2:
        return []

    like = f"%{term}%"
    phone_digits = _norm_phone(term) or ""
    seen: set[str] = set()
    out: list[BookingPatientSuggestItem] = []

    def push(item: BookingPatientSuggestItem) -> None:
        key = _suggest_dedupe_key(item.patient_phone, item.patient_name)
        if key in seen:
            return
        seen.add(key)
        out.append(item)

    lead_filters = [Lead.name.ilike(like), Lead.phone.ilike(like)]
    if phone_digits and len(phone_digits) >= 4:
        lead_filters.append(Lead.phone.ilike(f"%{phone_digits[-9:]}%"))

    lead_rows = (
        await db.execute(
            select(Lead, User.full_name)
            .outerjoin(User, User.id == Lead.manager_id)
            .where(Lead.company_id == company_id, or_(*lead_filters))
            .order_by(Lead.id.desc())
            .limit(60),
        )
    ).all()

    from app.services.patient_phone_visibility import resolve_phone_fields

    birth_by_lead: dict[int, date] = {}
    crm_lead_ids = [int(lead.id) for lead, _mgr in lead_rows]
    if crm_lead_ids:
        born_rows = (
            await db.execute(
                select(BookingAppointment.lead_id, BookingAppointment.patient_birth_date)
                .where(
                    BookingAppointment.company_id == company_id,
                    BookingAppointment.lead_id.in_(crm_lead_ids),
                    BookingAppointment.patient_birth_date.is_not(None),
                )
                .order_by(BookingAppointment.start_at.desc(), BookingAppointment.id.desc()),
            )
        ).all()
        for lid, born in born_rows:
            if lid is None or born is None:
                continue
            birth_by_lead.setdefault(int(lid), born)

    for lead, mgr_name in lead_rows:
        if not _lead_matches_suggest_term(lead, term, phone_digits):
            continue
        await db.refresh(lead, ["stage"])
        pipeline_id = lead.stage.pipeline_id if lead.stage else None
        phone_val, phone_display, can_view = await resolve_phone_fields(
            db, current_user, pipeline_id, lead.phone,
        )
        push(
            BookingPatientSuggestItem(
                lead_id=int(lead.id),
                patient_name=(lead.name or "").strip() or "Клиент",
                patient_phone=phone_val if phone_val is not None else (phone_display or "—"),
                patient_phone_display=phone_display,
                patient_phone_can_view_full=can_view,
                manager_name=(mgr_name or "").strip() or None,
                patient_birth_date=birth_by_lead.get(int(lead.id)),
                source="crm",
            ),
        )
        if len(out) >= limit:
            return out[:limit]

    appt_filters = [
        BookingAppointment.patient_name.ilike(like),
        BookingAppointment.patient_phone.ilike(like),
    ]
    if phone_digits and len(phone_digits) >= 4:
        appt_filters.append(BookingAppointment.patient_phone.ilike(f"%{phone_digits[-9:]}%"))

    appt_rows = (
        await db.execute(
            select(
                BookingAppointment.lead_id,
                BookingAppointment.patient_name,
                BookingAppointment.patient_phone,
                BookingAppointment.patient_birth_date,
            )
            .where(BookingAppointment.company_id == company_id, or_(*appt_filters))
            .order_by(BookingAppointment.start_at.desc(), BookingAppointment.id.desc())
            .limit(80),
        )
    ).all()

    for row in appt_rows:
        lid, _name, _phone, born = row
        if lid is None or born is None:
            continue
        birth_by_lead.setdefault(int(lid), born)

    appt_lead_ids = {int(r[0]) for r in appt_rows if r[0] is not None}
    mgr_by_lead: dict[int, str | None] = {}
    if appt_lead_ids:
        mgr_rows = (
            await db.execute(
                select(Lead.id, User.full_name)
                .outerjoin(User, User.id == Lead.manager_id)
                .where(Lead.company_id == company_id, Lead.id.in_(appt_lead_ids)),
            )
        ).all()
        mgr_by_lead = {int(lid): (str(name).strip() if name else None) for lid, name in mgr_rows}

    for lead_id, patient_name, patient_phone, patient_birth_date in appt_rows:
        name = (patient_name or "").strip() or "Клиент"
        phone = (patient_phone or "").strip() or "—"
        if phone_digits:
            pn = _norm_phone(phone)
            if pn and pn != phone_digits and (len(phone_digits) < 9 or len(pn) < 9 or pn[-9:] != phone_digits[-9:]):
                if term.lower() not in name.lower():
                    continue
        mgr_name = mgr_by_lead.get(int(lead_id)) if lead_id is not None else None
        pipeline_id: int | None = None
        if lead_id is not None:
            lead_row = await db.get(Lead, int(lead_id))
            if lead_row is not None:
                await db.refresh(lead_row, ["stage"])
                pipeline_id = lead_row.stage.pipeline_id if lead_row.stage else None
        phone_val, phone_display, can_view = await resolve_phone_fields(
            db, current_user, pipeline_id, phone,
        )
        push(
            BookingPatientSuggestItem(
                lead_id=int(lead_id) if lead_id is not None else None,
                patient_name=name,
                patient_phone=phone_val if phone_val is not None else (phone_display or "—"),
                patient_phone_display=phone_display,
                patient_phone_can_view_full=can_view,
                manager_name=mgr_name,
                patient_birth_date=(
                    patient_birth_date
                    if patient_birth_date is not None
                    else (birth_by_lead.get(int(lead_id)) if lead_id is not None else None)
                ),
                source="visits",
            ),
        )
        if len(out) >= limit:
            break

    return out[:limit]


@router.get("/free-consult-hint", response_model=BookingFreeConsultHint)
async def free_consult_hint(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    specialist_id: Annotated[int, Query(ge=1)],
    direction_id: Annotated[int, Query(ge=1)],
    patient_phone: Annotated[str, Query()] = "",
    lead_id: Annotated[int | None, Query()] = None,
) -> BookingFreeConsultHint:
    """Подсказка для формы: консультация у Ганчины бесплатна при курсе/протоколе."""
    del current_user  # auth only
    specialist = await db.get(BookingSpecialist, specialist_id)
    direction = await db.get(BookingDirection, direction_id)
    if (
        specialist is None
        or specialist.company_id != company_id
        or direction is None
        or direction.company_id != company_id
    ):
        return BookingFreeConsultHint(eligible=False)
    if not is_ganchina_specialist_name(specialist.full_name):
        return BookingFreeConsultHint(eligible=False)
    if not is_consultation_direction_name(direction.name):
        return BookingFreeConsultHint(eligible=False)
    has_pkg = await _patient_has_course_or_protocol(
        db,
        company_id=company_id,
        patient_phone=patient_phone,
        lead_id=lead_id,
    )
    if not has_pkg:
        return BookingFreeConsultHint(
            eligible=False,
            reason="Если клиент уже на курсе или протоколе — консультация будет бесплатной",
        )
    return BookingFreeConsultHint(
        eligible=True,
        reason="Клиент уже на курсе/протоколе — консультация у Замири Ганчины бесплатно",
    )


@router.get("/responsible-options", response_model=list[BookingResponsibleOption])
async def list_booking_responsible_options(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> list[BookingResponsibleOption]:
    """Админ и владелец выбирают, на чей счёт встанет новая запись и её оплата."""
    if current_user.role not in (
        UserRole.admin,
        UserRole.administrator,
        UserRole.owner,
        UserRole.super_owner,
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Недостаточно прав")
    rows = (
        await db.execute(
            select(User)
            .where(User.company_id == company_id, User.is_active.is_(True))
            .order_by(User.full_name, User.id)
        )
    ).scalars().all()
    out: list[BookingResponsibleOption] = []
    for user in rows:
        if not _can_be_booking_responsible(user.role):
            continue
        out.append(
            BookingResponsibleOption(
                id=int(user.id),
                name=(user.full_name or "").strip() or user.email or f"#{user.id}",
            )
        )
    return out


@router.post("/appointments", response_model=BookingAppointmentRead, status_code=status.HTTP_201_CREATED)
async def create_appointment(
    body: BookingAppointmentCreate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> BookingAppointmentRead:
    await _assert_expert_readonly_for_booking(db, current_user)
    await ensure_active_expert_booking_profiles(db, company_id)
    specialist: BookingSpecialist | None = None
    allowed_direction_ids: list[int] = []
    if body.specialist_id is not None:
        specialist = await db.get(BookingSpecialist, body.specialist_id)
        if specialist is None or specialist.company_id != company_id or not specialist.is_active:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Специалист не найден")
        await _assert_expert_specialist_access(db, current_user, specialist)
        allowed_direction_ids = await get_specialist_direction_ids(db, specialist.id)
        if not allowed_direction_ids:
            allowed_direction_ids = [int(specialist.direction_id)]

    service_title_raw = (body.service_title or "").strip()
    resolved_direction_id: int | None = None

    # 1) Явно выбранное направление с формы.
    if body.direction_id is not None:
        resolved_direction_id = int(body.direction_id)
    # 2) Если в тексте услуги курс/протокол — ищем направление по имени (не молча «Консультация»).
    if service_title_raw and is_course_like_direction_name(service_title_raw):
        by_title = await _find_direction_by_name_key(
            db, company_id=company_id, name=service_title_raw
        )
        if by_title is not None:
            resolved_direction_id = int(by_title.id)
    # 3) Fallback — основное направление специалиста (если выбран).
    if resolved_direction_id is None and specialist is not None:
        resolved_direction_id = int(specialist.direction_id)
    if resolved_direction_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Выберите услугу (направление записи)",
        )

    direction = await db.get(BookingDirection, resolved_direction_id)
    if direction is None or direction.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Направление не найдено")

    # «Курс» / «Протокол» (KPI-пакеты) — только админ. «Курс 15» — обычная услуга записи.
    admin_package = is_admin_only_booking_direction_name(
        direction.name
    ) or is_admin_only_booking_direction_name(service_title_raw)
    course_like = is_course_like_direction_name(direction.name) or is_course_like_direction_name(
        service_title_raw
    )
    if admin_package and not _can_book_admin_package(current_user.role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="«Курс» и «Протокол» может записывать только администратор / владелец",
        )

    # Админ может записать на пакет даже если направление ещё не в списке специалиста —
    # привязываем, чтобы direction_id сохранился корректно.
    if specialist is not None and int(resolved_direction_id) not in allowed_direction_ids:
        if _can_book_admin_package(current_user.role) and course_like:
            new_ids = list(dict.fromkeys([*allowed_direction_ids, int(resolved_direction_id)]))
            await set_specialist_directions(
                db,
                specialist=specialist,
                direction_ids=new_ids,
            )
            allowed_direction_ids = new_ids
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Услуга не входит в направления выбранного специалиста",
            )

    start_at = _from_payload_to_utc(body.start_at)
    duration_min = _appointment_duration_minutes(
        specialist,
        direction,
        override_min=body.duration_min,
    )
    consecutive_days = int(body.consecutive_days or 1)
    session_billing = _course_streams_enabled_for_booking(specialist, direction)
    # Сеансы (массаж/логопед): каждый день = отдельная оплата.
    # Без сеансов: пакет — стоимость один раз, доплаты суммируются в первую запись.
    start_times = [_add_booking_calendar_days(start_at, offset) for offset in range(consecutive_days)]
    if specialist is not None and body.specialist_id is not None:
        for slot_start in start_times:
            await _assert_slot_available(db, specialist, body.specialist_id, slot_start)
    if (
        current_user.role == UserRole.manager
        and float(body.paid_amount or 0) > 0
        and body.responsible_manager_id is None
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Менеджер не может указать оплату без ответственного менеджера",
        )

    lead_id = body.lead_id
    appointment_pipeline_id: int | None = None
    chooser = current_user.role in (
        UserRole.admin,
        UserRole.administrator,
        UserRole.owner,
        UserRole.super_owner,
    )
    explicit_choice: int | None = None
    if chooser and body.responsible_manager_id is not None:
        explicit_choice = int(body.responsible_manager_id)
        chosen = await db.get(User, explicit_choice)
        if (
            chosen is None
            or chosen.company_id != company_id
            or not _can_be_booking_responsible(chosen.role)
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Ответственным может быть менеджер, администратор или админ",
            )
    # Без явного выбора админ не ставит себя: запись идёт на менеджера карточки.
    admin_auto = current_user.role == UserRole.admin and explicit_choice is None
    resolved_manager_id = (
        explicit_choice if explicit_choice is not None else (None if admin_auto else body.responsible_manager_id)
    )
    if resolved_manager_id is not None:
        resp_user = await db.get(User, int(resolved_manager_id))
        if (
            resp_user is None
            or resp_user.company_id != company_id
            or not _can_be_booking_responsible(resp_user.role)
        ):
            resolved_manager_id = None
            if current_user.role == UserRole.manager and float(body.paid_amount or 0) > 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Ответственным может быть только менеджер",
                )
    if lead_id is not None:
        lead = await db.get(Lead, lead_id)
        if lead is None or lead.company_id != company_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Лид не найден")
        await db.refresh(lead, ["stage"])
        appointment_pipeline_id = lead.stage.pipeline_id if lead.stage else None
        if explicit_choice is not None:
            resolved_manager_id = explicit_choice
            if lead.manager_id is None:
                lead.manager_id = explicit_choice
        elif chooser:
            # Карточка остаётся у своего менеджера. Оплата записи ему не идёт.
            resolved_manager_id = None
        elif lead.manager_id is not None:
            resolved_manager_id = lead.manager_id
        elif current_user.role == UserRole.manager:
            resolved_manager_id = current_user.id
            lead.manager_id = current_user.id
    else:
        upsert_responsible = explicit_choice if explicit_choice is not None else (
            None if chooser else body.responsible_manager_id
        )
        lead_id = await _upsert_lead_for_appointment(
            db,
            company_id=company_id,
            patient_name=body.patient_name,
            patient_phone=body.patient_phone,
            responsible_manager_id=upsert_responsible,
            lead_pipeline_id=body.lead_pipeline_id,
            lead_stage_id=body.lead_stage_id,
        )
        appointment_pipeline_id = body.lead_pipeline_id
        if lead_id is not None:
            lead = await db.get(Lead, lead_id)
            if lead is not None:
                await db.refresh(lead, ["stage"])
                if appointment_pipeline_id is None:
                    appointment_pipeline_id = lead.stage.pipeline_id if lead.stage else None
                if explicit_choice is not None:
                    resolved_manager_id = explicit_choice
                    if lead.manager_id is None:
                        lead.manager_id = explicit_choice
                elif chooser:
                    resolved_manager_id = None
                elif lead.manager_id is not None:
                    resolved_manager_id = lead.manager_id
                elif current_user.role == UserRole.manager:
                    resolved_manager_id = current_user.id
                    if lead.manager_id is None:
                        lead.manager_id = current_user.id

    service_amount_value = float(body.service_amount)
    paid_amount_value = float(body.paid_amount or 0)

    # Клиент уже на курсе/протоколе → консультация у Замири Ганчины бесплатно.
    if is_ganchina_specialist_name(specialist.full_name) and is_consultation_direction_name(
        direction.name
    ):
        has_pkg = await _patient_has_course_or_protocol(
            db,
            company_id=company_id,
            patient_phone=body.patient_phone,
            lead_id=lead_id,
        )
        if has_pkg:
            service_amount_value = 0.0
            paid_amount_value = 0.0

    # Менеджеры: цена из KPI. Админ клиники (admin/administrator) и владелец: факт = форма.
    can_override_kpi_price = current_user.role in (
        UserRole.admin,
        UserRole.administrator,
        UserRole.owner,
        UserRole.super_owner,
    )
    if (
        not can_override_kpi_price
        and appointment_pipeline_id is not None
        and service_amount_value > 0
    ):
        fixed_price = await get_kpi_service_price(
            db,
            company_id=company_id,
            pipeline_id=int(appointment_pipeline_id),
            direction_id=resolved_direction_id,
            at_datetime=start_at,
        )
        if fixed_price is not None:
            service_amount_value = float(fixed_price)
    # Сеансы на N дней: предоплата может покрывать всю серию (150×2=300).
    # Пакет без сеансов: оплата ≤ одной стоимости.
    max_paid_allowed = float(service_amount_value)
    if session_billing and consecutive_days > 1 and service_amount_value > 0:
        max_paid_allowed = float(service_amount_value) * consecutive_days
    if paid_amount_value > max_paid_allowed + 1e-9 and max_paid_allowed > 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Оплата не может быть больше стоимости услуги"
                if consecutive_days <= 1 or not session_billing
                else f"Оплата не может быть больше стоимости серии ({max_paid_allowed:g})"
            ),
        )

    if lead_id is not None and body.extra_phones:
        lead_for_extras = await db.get(Lead, lead_id)
        if lead_for_extras is not None:
            await sync_lead_extra_phones(
                db,
                company_id=company_id,
                lead_id=lead_id,
                extra_phones=body.extra_phones,
                primary_phone=lead_for_extras.phone or body.patient_phone,
            )

    now = datetime.now(UTC)
    service_title = service_title_raw or (direction.name or "").strip()
    stored_phone = body.patient_phone.strip()
    if lead_id is not None:
        lead_for_phone = await db.get(Lead, lead_id)
        if lead_for_phone is not None and (lead_for_phone.phone or "").strip():
            stored_phone = (lead_for_phone.phone or "").strip()
    phone_digits = _norm_phone(stored_phone) or ""
    birth_date = body.patient_birth_date
    if birth_date is None:
        birth_date = await _lookup_previous_birth_date(
            db,
            company_id=company_id,
            lead_id=lead_id,
            phone=stored_phone,
            name=body.patient_name,
        )
    if birth_date is None and booking_birth_date_required(current_user.role):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Укажите дату рождения",
        )
    if len(phone_digits) < 3:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Укажите телефон пациента (или выберите клиента из CRM с номером)",
        )

    if body.referred_by_user_id is not None:
        probe = BookingAppointment(company_id=company_id, referred_by_user_id=None)
        await _set_referrer(
            db,
            probe,
            user_id=int(body.referred_by_user_id),
            current_user=current_user,
            company_id=company_id,
            direction_name=direction.name,
            service_title=service_title,
        )
        referred_by_id = int(probe.referred_by_user_id) if probe.referred_by_user_id else None
    else:
        referred_by_id = None

    created_appts: list[BookingAppointment] = []
    wa_sent = False
    initial_paid = float(paid_amount_value or 0)

    # Предрасчёт сумм по дням (KPI-цена может отличаться по месяцу слота).
    day_prices: list[float] = []
    for idx, slot_start in enumerate(start_times):
        if session_billing:
            slot_service_amount = float(service_amount_value)
            if (
                not can_override_kpi_price
                and appointment_pipeline_id is not None
                and idx > 0
                and service_amount_value > 0
            ):
                fixed_price = await get_kpi_service_price(
                    db,
                    company_id=company_id,
                    pipeline_id=int(appointment_pipeline_id),
                    direction_id=resolved_direction_id,
                    at_datetime=slot_start,
                )
                if fixed_price is not None:
                    slot_service_amount = float(fixed_price)
            day_prices.append(slot_service_amount)
        else:
            day_prices.append(float(service_amount_value) if idx == 0 else 0.0)

    if session_billing and consecutive_days > 1:
        day_paids = _split_prepaid_across_days(initial_paid, day_prices)
    elif session_billing:
        day_paids = [initial_paid]
    else:
        day_paids = [initial_paid if i == 0 else 0.0 for i in range(consecutive_days)]

    for idx, slot_start in enumerate(start_times):
        slot_end = slot_start + timedelta(minutes=duration_min)
        slot_service_amount = day_prices[idx]
        slot_paid = day_paids[idx] if idx < len(day_paids) else 0.0
        appt = BookingAppointment(
            company_id=company_id,
            lead_id=lead_id,
            pipeline_id=appointment_pipeline_id,
            patient_name=body.patient_name.strip(),
            patient_phone=stored_phone,
            patient_birth_date=birth_date,
            direction_id=resolved_direction_id,
            specialist_id=body.specialist_id,
            start_at=slot_start,
            end_at=slot_end,
            status="booked",
            service_amount=slot_service_amount,
            paid_amount=slot_paid,
            payment_method=(body.payment_method if float(slot_paid or 0) > 0 else None),
            responsible_manager_id=resolved_manager_id,
            created_by_user_id=current_user.id,
            comment=((body.comment or "").strip() or None) if idx == 0 else None,
            service_title=service_title,
            referred_by_user_id=referred_by_id,
            created_at=now,
            updated_at=now,
        )
        db.add(appt)
        await db.flush()
        if slot_paid > 0:
            paid = Decimal(str(slot_paid)).quantize(Decimal("0.01"))
            patient = body.patient_name.strip()
            service = service_title or "Онлайн-запись"
            cashier = (current_user.full_name or current_user.email or "").strip() or None
            manager_name = cashier
            if resolved_manager_id is not None:
                mgr = await db.get(User, int(resolved_manager_id))
                if mgr is not None and (mgr.full_name or "").strip():
                    manager_name = mgr.full_name.strip()
            price = Decimal(str(slot_service_amount or 0)).quantize(Decimal("0.01"))
            await save_osv_movement(
                db,
                company_id=company_id,
                external_key=booking_pay_key(int(appt.id), 0, paid),
                source="booking_payment",
                txn_date=datetime.now(ZoneInfo(settings.booking_timezone)).date(),
                revenue=paid,
                partner_amount=price if price > 0 else None,
                bank=bank_label(body.payment_method),
                basis=cashier,
                counterparty=patient,
                phone=stored_phone,
                via_person=manager_name,
                product_service=service,
                article="Поступления",
                detail_category="Маркетинг",
                brief_category="Выручка",
            )
        await write_audit_event(
            db,
            entity_type="booking_appointment",
            entity_id=appt.id,
            action="appointment_created",
            current_user=current_user,
            details=(
                f"lead_id={appt.lead_id}, specialist_id={appt.specialist_id}, "
                f"start_at={appt.start_at.isoformat()}, series={idx + 1}/{consecutive_days}"
            ),
        )
        created_appts.append(appt)

    if lead_id is not None:
        await _sync_lead_after_booking_event(
            db, company_id=company_id, lead_id=lead_id, event="booked",
        )

    if created_appts:
        wa_sent = await send_booking_confirmation_if_needed(db, appointment=created_appts[0])

    appt = created_appts[0]
    await db.refresh(appt)

    dname = direction.name
    sname = specialist.full_name
    labels = await _visit_labels_for_ids(db, company_id=company_id, appointment_ids=[int(appt.id)])
    li = labels.get(int(appt.id))
    return await _booking_appointment_read(
        db,
        appt,
        direction_name=dname,
        specialist_name=sname,
        viewer=current_user,
        visit_number=li.visit_number if li else None,
        visit_label=li.visit_label if li else None,
        visit_stream=li.visit_stream if li else None,
        visit_stream_day=li.visit_stream_day if li else None,
        whatsapp_confirmation_sent=wa_sent,
    )


@router.patch("/appointments/{appointment_id}/move", response_model=BookingAppointmentRead)
async def move_appointment(
    appointment_id: int,
    body: BookingAppointmentMove,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> BookingAppointmentRead:
    await _assert_expert_readonly_for_booking(db, current_user)
    appt = await db.get(BookingAppointment, appointment_id)
    if appt is None or appt.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Запись не найдена")
    if current_user.role == UserRole.expert and appt.specialist_id is not None:
        current_spec = await db.get(BookingSpecialist, appt.specialist_id)
        if current_spec is not None:
            await _assert_expert_specialist_access(db, current_user, current_spec)
    if appt.status != "booked":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Перенос доступен только для активных записей")

    specialist = await db.get(BookingSpecialist, body.specialist_id)
    if specialist is None or specialist.company_id != company_id or not specialist.is_active:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Специалист не найден")
    await _assert_expert_specialist_access(db, current_user, specialist)

    allowed_direction_ids = await get_specialist_direction_ids(db, specialist.id)
    if not allowed_direction_ids:
        allowed_direction_ids = [int(specialist.direction_id)]
    if int(appt.direction_id) in allowed_direction_ids:
        move_direction_id = int(appt.direction_id)
    else:
        move_direction_id = int(specialist.direction_id)
    direction = await db.get(BookingDirection, move_direction_id)
    if direction is None or direction.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Направление не найдено")

    start_at = _from_payload_to_utc(body.start_at)
    _assert_slot_in_specialist_schedule(specialist, start_at)
    prev_start = _ensure_utc(appt.start_at)
    prev_end = _ensure_utc(appt.end_at)
    existing_min = max(10, int((prev_end - prev_start).total_seconds() // 60))
    # Перенос: явный duration_min (ужать до 30 и т.п.) или оставляем текущую длину.
    # Не сбрасываем на duration услуги — иначе час «возвращается» после дропа на :30.
    if body.duration_min is not None and int(body.duration_min) >= 10:
        duration_min = int(body.duration_min)
    else:
        duration_min = existing_min
    end_at = start_at + timedelta(minutes=duration_min)
    await _assert_hour_has_room(
        db,
        specialist.id,
        start_at,
        exclude_appointment_id=appt.id,
    )

    appt.specialist_id = specialist.id
    appt.direction_id = move_direction_id
    appt.start_at = start_at
    appt.end_at = end_at
    appt.updated_at = datetime.now(UTC)
    await db.flush()
    await write_audit_event(
        db,
        entity_type="booking_appointment",
        entity_id=appt.id,
        action="appointment_moved",
        current_user=current_user,
        details=f"specialist_id={appt.specialist_id}, start_at={appt.start_at.isoformat()}",
    )

    return await _booking_appointment_read(
        db,
        appt,
        direction_name=direction.name,
        specialist_name=specialist.full_name,
        viewer=current_user,
    )


@router.patch("/appointments/{appointment_id}/details", response_model=BookingAppointmentRead)
async def patch_appointment_details(
    appointment_id: int,
    body: BookingAppointmentDetailsUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> BookingAppointmentRead:
    await _assert_expert_readonly_for_booking(db, current_user)
    a = await db.get(BookingAppointment, appointment_id)
    if a is None or a.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Запись не найдена")
    if current_user.role == UserRole.expert and a.specialist_id is not None:
        specialist = await db.get(BookingSpecialist, a.specialist_id)
        if specialist is not None:
            await _assert_expert_specialist_access(db, current_user, specialist)

    if body.comment is not None:
        a.comment = (body.comment or "").strip() or None
    if body.service_title is not None:
        title = (body.service_title or "").strip()
        if not title:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Название услуги не может быть пустым")
        a.service_title = title
    details_bits: list[str] = []
    if body.comment is not None or body.service_title is not None:
        details_bits.append("comment/service_title")
    if body.patient_name is not None:
        new_name = (body.patient_name or "").strip()
        if not new_name:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Имя не может быть пустым")
        old_name = (a.patient_name or "").strip()
        a.patient_name = new_name
        details_bits.append(f"patient_name {old_name!r}->{new_name!r}")
        # Карточка CRM: то же ФИО, если визит привязан к лиду.
        if a.lead_id is not None:
            lead = await db.get(Lead, int(a.lead_id))
            if lead is not None and lead.company_id == company_id:
                lead.name = new_name
                details_bits.append(f"lead.name#{int(lead.id)}")
    if body.direction_id is not None:
        if current_user.role not in (
            UserRole.owner,
            UserRole.super_owner,
            UserRole.admin,
            UserRole.administrator,
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Смену услуги может сделать только владелец/админ",
            )
        new_dir = await db.get(BookingDirection, int(body.direction_id))
        if new_dir is None or new_dir.company_id != company_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Направление не найдено")
        if is_admin_only_booking_direction_name(new_dir.name) and not _can_book_admin_package(current_user.role):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Это направление доступно только админу",
            )
        specialist = await db.get(BookingSpecialist, a.specialist_id)
        if specialist is not None:
            allowed_direction_ids = await get_specialist_direction_ids(db, specialist.id)
            if not allowed_direction_ids:
                allowed_direction_ids = [int(specialist.direction_id)]
            if int(new_dir.id) not in allowed_direction_ids:
                if _can_book_admin_package(current_user.role):
                    new_ids = list(dict.fromkeys([*allowed_direction_ids, int(new_dir.id)]))
                    await set_specialist_directions(
                        db,
                        specialist=specialist,
                        direction_ids=new_ids,
                    )
                else:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Услуга не входит в направления выбранного специалиста",
                    )
        old_dir_id = int(a.direction_id)
        a.direction_id = int(new_dir.id)
        if body.service_title is None:
            a.service_title = new_dir.name
        details_bits.append(f"direction_id {old_dir_id}->{int(new_dir.id)}")
    if body.responsible_manager_id is not None:
        if current_user.role not in (
            UserRole.owner,
            UserRole.super_owner,
            UserRole.admin,
            UserRole.administrator,
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Смену ответственного может сделать только владелец/админ",
            )
        resp_user = await db.get(User, int(body.responsible_manager_id))
        if (
            resp_user is None
            or resp_user.company_id != company_id
            or not resp_user.is_active
            or not _can_be_booking_responsible(resp_user.role)
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Ответственный должен быть активным менеджером или администратором компании",
            )
        old_mid = a.responsible_manager_id
        a.responsible_manager_id = int(resp_user.id)
        details_bits.append(f"responsible_manager_id {old_mid}->{int(resp_user.id)}")
    a.updated_at = datetime.now(UTC)
    await write_audit_event(
        db,
        entity_type="booking_appointment",
        entity_id=a.id,
        action="appointment_details_updated",
        current_user=current_user,
        details=", ".join(details_bits) or "details",
    )

    direction = await db.get(BookingDirection, a.direction_id)
    specialist = await db.get(BookingSpecialist, a.specialist_id)
    return await _booking_appointment_read(
        db,
        a,
        direction_name=direction.name if direction else "",
        specialist_name=specialist.full_name if specialist else "",
        viewer=current_user,
    )


@router.get("/referring-doctors", response_model=list[ReferringDoctorRead])
async def list_referring_doctors(
    db: Annotated[AsyncSession, Depends(get_db)],
    _user: CurrentUser,
    company_id: CurrentCompanyId,
) -> list[ReferringDoctorRead]:
    doctors = await _referring_doctors(db, company_id)
    return [
        ReferringDoctorRead(user_id=uid, full_name=name or "Врач", title=title)
        for uid, (name, title) in sorted(doctors.items(), key=lambda item: item[1][0])
    ]


@router.patch("/appointments/{appointment_id}/referrer", response_model=BookingAppointmentRead)
async def patch_appointment_referrer(
    appointment_id: int,
    body: BookingReferrerUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> BookingAppointmentRead:
    a = await db.get(BookingAppointment, appointment_id)
    if a is None or a.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Запись не найдена")
    direction = await db.get(BookingDirection, a.direction_id)
    await _set_referrer(
        db,
        a,
        user_id=int(body.referred_by_user_id),
        current_user=current_user,
        company_id=company_id,
        direction_name=direction.name if direction else None,
        service_title=a.service_title,
    )
    a.updated_at = datetime.now(UTC)
    await write_audit_event(
        db,
        entity_type="booking_appointment",
        entity_id=a.id,
        action="appointment_referrer_updated",
        current_user=current_user,
        details=f"referred_by_user_id={a.referred_by_user_id}",
    )
    specialist = await db.get(BookingSpecialist, a.specialist_id)
    return await _booking_appointment_read(
        db,
        a,
        direction_name=direction.name if direction else "",
        specialist_name=specialist.full_name if specialist else "",
        viewer=current_user,
    )


@router.patch("/appointments/{appointment_id}/status", response_model=BookingAppointmentRead)
async def patch_appointment_status(
    appointment_id: int,
    body: BookingAppointmentStatusUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> BookingAppointmentRead:
    await _assert_expert_readonly_for_booking(db, current_user)
    if current_user.role == UserRole.manager and body.status in ("completed", "no_show"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Явку отмечает администратор или владелец",
        )
    a = await db.get(BookingAppointment, appointment_id)
    if a is None or a.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Запись не найдена")
    direction = await db.get(BookingDirection, a.direction_id)
    if body.referred_by_user_id is not None:
        await _set_referrer(
            db,
            a,
            user_id=int(body.referred_by_user_id),
            current_user=current_user,
            company_id=company_id,
            direction_name=direction.name if direction else None,
            service_title=a.service_title,
        )
    if current_user.role == UserRole.expert and a.specialist_id is not None:
        specialist = await db.get(BookingSpecialist, a.specialist_id)
        if specialist is not None:
            await _assert_expert_specialist_access(db, current_user, specialist)

    # «Пришёл»: доплата только если есть долг. Если на этой записи уже 100% — не трогаем.
    if body.status == "completed":
        this_service = float(a.service_amount or 0)
        this_paid = float(a.paid_amount or 0)
        if this_service > 0 and this_paid + 1e-9 >= this_service:
            bill_target = a
            service = this_service
            prev_paid = this_paid
            debt = 0.0
        else:
            bill_target = await _resolve_package_billing_appointment(
                db, company_id=company_id, appt=a,
            )
            service = float(bill_target.service_amount or 0)
            prev_paid = float(bill_target.paid_amount or 0)
            debt = max(0.0, service - prev_paid)
        if service > 0 and debt > 0.009:
            if body.add_payment is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Укажите сумму остатка к оплате при явке "
                        f"(долг {debt:g} из стоимости {service:g})"
                    ),
                )
            add = float(body.add_payment)
            if add + 1e-9 < debt:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Сумма остатка должна покрыть долг {debt:g}",
                )
            if add > 1e-9 and body.payment_method is None and not bill_target.payment_method:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Укажите способ оплаты: наличные, Алиф или DC",
                )
            new_paid = prev_paid + add
            if new_paid > service + 1e-9:
                new_paid = service
            bill_target.paid_amount = new_paid
            if body.payment_method is not None and new_paid > 0:
                bill_target.payment_method = body.payment_method
            bill_target.updated_at = datetime.now(UTC)
            if bill_target.responsible_manager_id is None and not chooser_role(current_user.role):
                mid: int | None = None
                if bill_target.lead_id is not None:
                    lead = await db.get(Lead, int(bill_target.lead_id))
                    if lead is not None and lead.manager_id is not None:
                        mgr = await db.get(User, int(lead.manager_id))
                        if (
                            mgr is not None
                            and mgr.company_id == company_id
                            and _can_be_booking_responsible(mgr.role)
                        ):
                            mid = int(lead.manager_id)
                if mid is None and current_user.role in (UserRole.manager, UserRole.admin):
                    mid = int(current_user.id)
                if mid is not None:
                    bill_target.responsible_manager_id = mid
            await write_audit_event(
                db,
                entity_type="booking_appointment",
                entity_id=bill_target.id,
                action="appointment_payment_updated",
                current_user=current_user,
                details=(
                    f"via=status_completed; from_appointment_id={a.id}; "
                    f"prev_paid={prev_paid}; add_payment={add}; new_paid={new_paid}; "
                    f"payment_method={bill_target.payment_method}; debt_was={debt}"
                ),
            )
        paid_now = float(a.paid_amount or 0) if bill_target.id != a.id else float(bill_target.paid_amount or 0)
        if (
            paid_now > 0
            and referral_procedure_line(direction.name if direction else None, a.service_title) is not None
            and a.referred_by_user_id is None
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Укажите направившего врача",
            )

    a.status = body.status
    a.updated_at = datetime.now(UTC)
    await write_audit_event(
        db,
        entity_type="booking_appointment",
        entity_id=a.id,
        action="appointment_status_updated",
        current_user=current_user,
        details=f"status={a.status}",
    )

    if a.lead_id is not None:
        if body.status == "completed":
            await _sync_lead_after_booking_event(
                db, company_id=company_id, lead_id=a.lead_id, event="completed",
            )
        elif body.status in ("no_show", "cancelled"):
            await _sync_lead_after_booking_event(
                db, company_id=company_id, lead_id=a.lead_id, event="lost",
            )

    direction = await db.get(BookingDirection, a.direction_id)
    specialist = await db.get(BookingSpecialist, a.specialist_id)
    return await _booking_appointment_read(
        db,
        a,
        direction_name=direction.name if direction else "",
        specialist_name=specialist.full_name if specialist else "",
        viewer=current_user,
    )


async def _resolve_package_billing_appointment(
    db: AsyncSession,
    *,
    company_id: int,
    appt: BookingAppointment,
) -> BookingAppointment:
    """Без сеансов: доплаты пишем в запись с стоимостью (обычно первый день пакета)."""
    if float(appt.service_amount or 0) > 0:
        return appt
    if not appt.specialist_id:
        return appt
    start = _ensure_utc(appt.start_at) - timedelta(days=60)
    end = _ensure_utc(appt.start_at) + timedelta(days=60)
    candidates = (
        await db.execute(
            select(BookingAppointment)
            .where(
                BookingAppointment.company_id == company_id,
                BookingAppointment.specialist_id == appt.specialist_id,
                BookingAppointment.status != "cancelled",
                BookingAppointment.service_amount > 0,
                BookingAppointment.start_at >= start,
                BookingAppointment.start_at <= end,
            )
            .order_by(BookingAppointment.start_at.asc(), BookingAppointment.id.asc()),
        )
    ).scalars().all()
    group_key = _visit_group_key(appt.patient_phone, int(appt.specialist_id))
    for cand in candidates:
        if _visit_group_key(cand.patient_phone, int(cand.specialist_id)) != group_key:
            continue
        return cand
    return appt


@router.patch("/appointments/{appointment_id}/payment", response_model=BookingAppointmentRead)
async def patch_appointment_payment(
    appointment_id: int,
    body: BookingAppointmentPaymentUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> BookingAppointmentRead:
    """Оплата зависит от переключателя «сеансы» у специалиста/направления.

    - сеансы ВКЛ: каждый день — отдельный сеанс, доплата только в эту запись;
    - сеансы ВЫКЛ: пакет — доплаты суммируются в запись со стоимостью.
    """
    await _assert_expert_readonly_for_booking(db, current_user)
    appt = await db.get(BookingAppointment, appointment_id)
    if appt is None or appt.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Запись не найдена")
    await _assert_can_manage_appointment_journal(db, appt, current_user)

    direction = await db.get(BookingDirection, appt.direction_id)
    specialist = await db.get(BookingSpecialist, appt.specialist_id)
    if direction is None or specialist is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Направление или специалист не найдены")
    session_billing = _course_streams_enabled_for_booking(specialist, direction)
    if body.referred_by_user_id is not None:
        await _set_referrer(
            db,
            appt,
            user_id=int(body.referred_by_user_id),
            current_user=current_user,
            company_id=company_id,
            direction_name=direction.name,
            service_title=appt.service_title,
        )

    # Доплату можно вносить в любой день: кто уже прошёл journal-check
    # (owner / admin / менеджер воронки / главный эксперт).
    if body.bill_this_appointment and current_user.role not in (
        UserRole.owner,
        UserRole.super_owner,
        UserRole.admin,
        UserRole.administrator,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Оплату в конкретную запись может провести только администратор",
        )
    if session_billing or body.bill_this_appointment:
        target = appt
    else:
        target = await _resolve_package_billing_appointment(db, company_id=company_id, appt=appt)
        await _assert_can_manage_appointment_journal(db, target, current_user)

    if body.service_amount is not None:
        if current_user.role not in (
            UserRole.owner,
            UserRole.super_owner,
            UserRole.admin,
            UserRole.administrator,
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Стоимость услуги может менять только администратор / владелец",
            )
        target.service_amount = float(body.service_amount)

    service = float(target.service_amount or 0)
    prev_paid = float(target.paid_amount or 0)
    if body.add_payment is not None:
        new_paid = prev_paid + float(body.add_payment)
    else:
        new_paid = float(body.paid_amount or 0)
    if service <= 0 and new_paid > 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="У этой записи нет стоимости — доплату внесите в основной день пакета",
        )
    if new_paid > service + 1e-9:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Оплата не может быть больше стоимости ({service:g})",
        )
    if new_paid < 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Оплата не может быть отрицательной")

    if new_paid > prev_paid + 1e-9 and body.payment_method is None and not target.payment_method:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Укажите способ оплаты: наличные, Алиф или DC",
        )

    if (
        new_paid > 0
        and referral_procedure_line(direction.name, appt.service_title) is not None
    ):
        if appt.referred_by_user_id is not None and target.id != appt.id:
            target.referred_by_user_id = appt.referred_by_user_id
        if target.referred_by_user_id is None and appt.referred_by_user_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Укажите направившего врача",
            )

    target.paid_amount = new_paid
    paid_delta = (Decimal(str(new_paid)) - Decimal(str(prev_paid))).quantize(Decimal("0.01"))
    if body.paid_at is not None:
        raw = body.paid_at
        if isinstance(raw, datetime):
            target.paid_at = raw if raw.tzinfo else raw.replace(tzinfo=UTC)
        else:
            target.paid_at = datetime(raw.year, raw.month, raw.day, 12, 0, tzinfo=UTC)
    if body.payment_method is not None and new_paid > 0:
        target.payment_method = body.payment_method
    elif new_paid <= 0:
        target.payment_method = None
    target.updated_at = datetime.now(UTC)
    # Чтобы полная оплата попала в KPI — нужен responsible_manager_id.
    if target.responsible_manager_id is None and not chooser_role(current_user.role):
        mid: int | None = None
        lead = None
        if target.lead_id is not None:
            lead = await db.get(Lead, int(target.lead_id))
            if lead is not None and lead.manager_id is not None:
                mgr = await db.get(User, int(lead.manager_id))
                if (
                    mgr is not None
                    and mgr.company_id == company_id
                    and _can_be_booking_responsible(mgr.role)
                ):
                    mid = int(lead.manager_id)
        if mid is None and current_user.role in (UserRole.manager, UserRole.admin):
            mid = int(current_user.id)
            if lead is not None and lead.manager_id is None:
                lead.manager_id = mid
        if mid is not None:
            target.responsible_manager_id = mid
    if paid_delta > 0:
        txn_day = datetime.now(ZoneInfo(settings.booking_timezone)).date()
        patient = (target.patient_name or "").strip() or "Пациент"
        service = (target.service_title or "").strip() or "Онлайн-запись"
        cashier = (current_user.full_name or current_user.email or "").strip() or None
        manager_name = cashier
        if target.responsible_manager_id is not None:
            mgr = await db.get(User, int(target.responsible_manager_id))
            if mgr is not None and (mgr.full_name or "").strip():
                manager_name = mgr.full_name.strip()
        price = Decimal(str(target.service_amount or 0)).quantize(Decimal("0.01"))
        await save_osv_movement(
            db,
            company_id=company_id,
            external_key=booking_pay_key(int(target.id), prev_paid, new_paid),
            source="booking_payment",
            txn_date=txn_day,
            revenue=paid_delta,
            partner_amount=price if price > 0 else None,
            bank=bank_label(body.payment_method or target.payment_method),
            basis=cashier,
            counterparty=patient,
            phone=(target.patient_phone or "").strip() or None,
            via_person=manager_name,
            product_service=service,
            article="Поступления",
            detail_category="Маркетинг",
            brief_category="Выручка",
        )
    await db.flush()
    await write_audit_event(
        db,
        entity_type="booking_appointment",
        entity_id=target.id,
        action="appointment_payment_updated",
        current_user=current_user,
        details=(
            f"session_billing={session_billing}; from_appointment_id={appt.id}; "
            f"prev_paid={prev_paid}; add_payment={body.add_payment}; "
            f"paid_amount={body.paid_amount}; new_paid={new_paid}; "
            f"payment_method={target.payment_method}; "
            f"responsible_manager_id={target.responsible_manager_id}"
        ),
    )

    return await _booking_appointment_read(
        db,
        target,
        direction_name=direction.name,
        specialist_name=specialist.full_name,
        viewer=current_user,
    )


def _refund_bank_from_payment_method(method: str | None) -> str:
    m = (method or "").strip().lower()
    if m == "cash":
        return "КАССА"
    if m == "alif":
        return "Алиф"
    return "ДС"


@router.post("/appointments/{appointment_id}/refund", response_model=BookingAppointmentRead)
async def refund_appointment(
    appointment_id: int,
    body: BookingAppointmentRefund,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> BookingAppointmentRead:
    """Возврат по онлайн-записи: уменьшает оплату и пишет −сумму в журнал «Расходы»
    (статья «Поступления»).
    """
    await _assert_expert_readonly_for_booking(db, current_user)
    if current_user.role not in (
        UserRole.owner,
        UserRole.super_owner,
        UserRole.admin,
        UserRole.administrator,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Возврат может оформить только администратор",
        )

    appt = await db.get(BookingAppointment, appointment_id)
    if appt is None or appt.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Запись не найдена")

    paid = Decimal(str(appt.paid_amount or 0))
    if paid <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="По этой записи нет оплаты для возврата",
        )

    if body.amount is not None:
        refund_amt = Decimal(str(body.amount)).quantize(Decimal("0.01"))
    else:
        refund_amt = paid.quantize(Decimal("0.01"))
    if refund_amt <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Сумма возврата должна быть больше 0")
    if refund_amt > paid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Сумма возврата ({refund_amt}) больше оплаченного ({paid})",
        )

    tz = ZoneInfo(settings.booking_timezone)
    txn_date = datetime.now(tz).date()
    new_paid = (paid - refund_amt).quantize(Decimal("0.01"))
    appt.paid_amount = float(new_paid)

    via = (current_user.full_name or current_user.email or "Администратор").strip()
    patient = (appt.patient_name or "").strip() or "Пациент"
    phone = (appt.patient_phone or "").strip() or None
    basis = f"Возврат {patient}"
    refund_key = f"booking_refund:{appointment_id}:{uuid.uuid4().hex[:12]}"
    direction = await db.get(BookingDirection, appt.direction_id) if appt.direction_id else None
    service = (getattr(appt, "service_title", None) or "").strip()
    if not service and direction is not None:
        service = (direction.name or "").strip()
    service = (service or "Онлайн-запись")[:128]

    db.add(
        FinanceOsvRow(
            company_id=company_id,
            txn_date=txn_date,
            revenue=(-refund_amt).quantize(Decimal("0.01")),
            expense=Decimal("0"),
            bank=_refund_bank_from_payment_method(getattr(appt, "payment_method", None)),
            basis=basis[:255],
            counterparty=patient[:255],
            phone=(phone[:64] if phone else None),
            via_person=via[:128],
            product_service="Возвраты",
            article="Поступления",
            detail_category=service,
            brief_category="Выручка",
            source="booking_refund",
            external_key=refund_key,
        )
    )
    await db.flush()
    try:
        await push_pending_osv_rows(db, company_id, only_key=refund_key)
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning("osv refund push failed: %s", exc)

    specialist = await db.get(BookingSpecialist, appt.specialist_id)
    await write_audit_event(
        db,
        entity_type="booking_appointment",
        entity_id=appt.id,
        action="appointment_refund",
        current_user=current_user,
        details=(
            f"refund={refund_amt}; prev_paid={paid}; new_paid={new_paid}; "
            f"txn_date={txn_date.isoformat()}; patient={patient}"
        ),
    )

    return await _booking_appointment_read(
        db,
        appt,
        direction_name=direction.name if direction else "",
        specialist_name=specialist.full_name if specialist else "",
        viewer=current_user,
    )


@router.delete("/appointments/{appointment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_appointment(
    appointment_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
) -> Response:
    await _assert_expert_readonly_for_booking(db, current_user)
    appt = await db.get(BookingAppointment, appointment_id)
    if appt is None or appt.company_id != company_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Запись не найдена")
    await db.delete(appt)
    await db.flush()
    await write_audit_event(
        db,
        entity_type="booking_appointment",
        entity_id=appointment_id,
        action="appointment_deleted",
        current_user=current_user,
        details=f"patient={appt.patient_name}, start_at={_ensure_utc(appt.start_at).isoformat()}",
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _upcoming_scope_filters(
    db: AsyncSession,
    current_user: User,
    *,
    specialist_id: int | None,
    direction_id: int | None,
):
    """Общие фильтры summary/drill-down (тот же scope, что list_appointments)."""
    filters: list = []
    if specialist_id is not None:
        filters.append(BookingAppointment.specialist_id == specialist_id)
    if direction_id is not None:
        filters.append(BookingAppointment.direction_id == direction_id)
    if current_user.role == UserRole.expert:
        chief_pids = await _expert_chief_pipeline_ids(db, current_user)
        if chief_pids:
            filters.append(_appointment_in_pipelines(pipeline_ids=chief_pids))
        else:
            filters.append(BookingSpecialist.crm_user_id == current_user.id)
    return filters


@router.get("/reports/upcoming-services", response_model=UpcomingServicesReport)
async def upcoming_services_report(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    specialist_id: int | None = Query(default=None, ge=1),
    direction_id: int | None = Query(default=None, ge=1),
) -> UpcomingServicesReport:
    """Сводка будущей загрузки: сегодня / завтра / 7 / 30 дней по услугам."""
    today = upcoming_svc.local_today()
    win_start, win_end = upcoming_svc.report_window_utc(today=today)
    scope = await _upcoming_scope_filters(
        db, current_user, specialist_id=specialist_id, direction_id=direction_id,
    )

    dir_q = (
        select(BookingDirection.id, BookingDirection.name)
        .where(BookingDirection.company_id == company_id)
        .order_by(BookingDirection.name.asc())
    )
    if direction_id is not None:
        dir_q = dir_q.where(BookingDirection.id == direction_id)
    else:
        dir_q = dir_q.where(BookingDirection.is_active.is_(True))
    directions = (await db.execute(dir_q)).all()
    direction_ids = [int(r[0]) for r in directions]
    name_by_id = {int(r[0]): str(r[1] or "—") for r in directions}

    appt_q = (
        select(
            BookingAppointment.id,
            BookingAppointment.direction_id,
            BookingAppointment.lead_id,
            BookingAppointment.start_at,
            BookingAppointment.status,
        )
        .join(BookingDirection, BookingDirection.id == BookingAppointment.direction_id)
        .outerjoin(BookingSpecialist, BookingSpecialist.id == BookingAppointment.specialist_id)
        .where(
            BookingAppointment.company_id == company_id,
            BookingAppointment.start_at >= win_start,
            BookingAppointment.start_at < win_end,
            *scope,
        )
    )
    raw = (await db.execute(appt_q)).all()
    lites = [
        upcoming_svc.ApptLite(
            id=int(rid),
            direction_id=int(did),
            lead_id=int(lid) if lid is not None else None,
            start_at=start_at,
            status=str(st or ""),
        )
        for rid, did, lid, start_at, st in raw
    ]

    for a in lites:
        if a.direction_id not in name_by_id:
            direction_ids.append(a.direction_id)
    if any(d not in name_by_id for d in direction_ids):
        missing = [d for d in direction_ids if d not in name_by_id]
        extra = (
            await db.execute(
                select(BookingDirection.id, BookingDirection.name).where(
                    BookingDirection.id.in_(missing),
                ),
            )
        ).all()
        for rid, rname in extra:
            name_by_id[int(rid)] = str(rname or "—")
        direction_ids = list(dict.fromkeys(direction_ids))

    by_dir = upcoming_svc.aggregate_by_direction(lites, direction_ids, today=today)
    zero = {
        "today_appointments": 0,
        "today_unique_patients": 0,
        "tomorrow_appointments": 0,
        "tomorrow_unique_patients": 0,
        "next_7_days_appointments": 0,
        "next_7_days_unique_patients": 0,
        "next_30_days_appointments": 0,
        "next_30_days_unique_patients": 0,
    }
    services = [
        UpcomingServicesServiceRow(
            direction_id=did,
            direction_name=name_by_id.get(did, "—"),
            **by_dir.get(did, zero),
        )
        for did in direction_ids
    ]
    services.sort(
        key=lambda s: (-s.next_7_days_appointments, s.direction_name.casefold()),
    )

    bd = upcoming_svc.today_status_breakdown(lites, today=today)
    summary = UpcomingServicesSummary(
        today=upcoming_svc.period_appointment_count(lites, "today", today=today),
        tomorrow=upcoming_svc.period_appointment_count(lites, "tomorrow", today=today),
        next_7_days=upcoming_svc.period_appointment_count(lites, "next_7_days", today=today),
        next_30_days=upcoming_svc.period_appointment_count(lites, "next_30_days", today=today),
        today_unique_patients=upcoming_svc.period_unique_count(lites, "today", today=today),
        tomorrow_unique_patients=upcoming_svc.period_unique_count(lites, "tomorrow", today=today),
        next_7_days_unique_patients=upcoming_svc.period_unique_count(lites, "next_7_days", today=today),
        next_30_days_unique_patients=upcoming_svc.period_unique_count(lites, "next_30_days", today=today),
        today_breakdown=UpcomingServicesTodayBreakdown(**bd),
    )

    tmr = today + timedelta(days=1)
    w_from, w_to = upcoming_svc.period_ymd_span("next_7_days", today=today)
    m_from, m_to = upcoming_svc.period_ymd_span("next_30_days", today=today)
    return UpcomingServicesReport(
        timezone=settings.booking_timezone or "Asia/Dushanbe",
        today_ymd=today.isoformat(),
        tomorrow_ymd=tmr.isoformat(),
        next_7_days_from=w_from,
        next_7_days_to=w_to,
        next_30_days_from=m_from,
        next_30_days_to=m_to,
        summary=summary,
        services=services,
    )


@router.get("/reports/upcoming-services/appointments", response_model=UpcomingServicesDrillDown)
async def upcoming_services_drilldown(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: CurrentUser,
    company_id: CurrentCompanyId,
    period: Literal["today", "tomorrow", "next_7_days", "next_30_days"] = Query(...),
    direction_id: int | None = Query(default=None, ge=1),
    specialist_id: int | None = Query(default=None, ge=1),
    status: str | None = Query(default=None, max_length=32),
    search: str | None = Query(default=None, max_length=120),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
) -> UpcomingServicesDrillDown:
    """Список записей периода — totals совпадают с summary при тех же фильтрах."""
    today = upcoming_svc.local_today()
    range_start, range_end = upcoming_svc.period_bounds_utc(period, today=today)
    scope = await _upcoming_scope_filters(
        db, current_user, specialist_id=specialist_id, direction_id=direction_id,
    )

    q = (
        select(
            BookingAppointment,
            BookingDirection.name,
            BookingSpecialist.full_name,
        )
        .join(BookingDirection, BookingDirection.id == BookingAppointment.direction_id)
        .outerjoin(BookingSpecialist, BookingSpecialist.id == BookingAppointment.specialist_id)
        .where(
            BookingAppointment.company_id == company_id,
            BookingAppointment.start_at >= range_start,
            BookingAppointment.start_at < range_end,
            *scope,
        )
        .order_by(BookingAppointment.start_at.asc(), BookingAppointment.id.asc())
    )
    if status:
        q = q.where(BookingAppointment.status == status.strip())
    else:
        q = q.where(BookingAppointment.status.in_(tuple(upcoming_svc.LOAD_STATUSES)))
    if search and search.strip():
        term = f"%{search.strip()}%"
        q = q.where(
            or_(
                BookingAppointment.patient_name.ilike(term),
                BookingAppointment.patient_phone.ilike(term),
            ),
        )

    rows = (await db.execute(q)).all()
    lites = [
        upcoming_svc.ApptLite(
            id=int(a.id),
            direction_id=int(a.direction_id),
            lead_id=int(a.lead_id) if a.lead_id is not None else None,
            start_at=a.start_at,
            status=str(a.status or ""),
        )
        for a, _dn, _sn in rows
    ]
    appointments_total = len(lites)
    unique_patients = upcoming_svc.unique_patient_count(lites)
    daily = [
        UpcomingServicesDailyBucket(date_ymd=ymd, appointments=n)
        for ymd, n in upcoming_svc.daily_breakdown(lites, period, today=today)
    ]

    offset = (page - 1) * page_size
    page_rows = rows[offset : offset + page_size]

    manager_ids = {
        int(a.responsible_manager_id)
        for a, _, _ in page_rows
        if a.responsible_manager_id is not None
    }
    name_map: dict[int, str] = {}
    if manager_ids:
        urows = (
            await db.execute(
                select(User.id, User.full_name, User.email).where(User.id.in_(list(manager_ids))),
            )
        ).all()
        for uid, full_name, email in urows:
            name_map[int(uid)] = str(full_name or email or f"#{uid}")

    direction_name: str | None = None
    if direction_id is not None:
        d = await db.get(BookingDirection, direction_id)
        direction_name = d.name if d else None

    drill_rows: list[UpcomingServicesDrillRow] = []
    for a, dname, sname in page_rows:
        sa = Decimal(str(a.service_amount or 0))
        pa = Decimal(str(a.paid_amount or 0))
        start_at = a.start_at
        if start_at.tzinfo is None:
            start_at = start_at.replace(tzinfo=UTC)
        local = start_at.astimezone(upcoming_svc.booking_tz())
        mid = int(a.responsible_manager_id) if a.responsible_manager_id is not None else None
        drill_rows.append(
            UpcomingServicesDrillRow(
                id=int(a.id),
                start_at=start_at,
                date_ymd=local.date().isoformat(),
                time_label=local.strftime("%H:%M"),
                patient_name=str(a.patient_name or ""),
                patient_phone=str(a.patient_phone or ""),
                lead_id=int(a.lead_id) if a.lead_id is not None else None,
                direction_id=int(a.direction_id),
                direction_name=str(dname or ""),
                specialist_id=int(a.specialist_id) if a.specialist_id is not None else None,
                specialist_name=str(sname or "") if sname else None,
                responsible_manager_id=mid,
                manager_name=name_map.get(mid) if mid else None,
                status=str(a.status or ""),
                service_amount=sa,
                paid_amount=pa,
                remainder_amount=upcoming_svc.money_remainder(sa, pa),
            ),
        )

    from_ymd, to_ymd = upcoming_svc.period_ymd_span(period, today=today)

    return UpcomingServicesDrillDown(
        period=period,
        direction_id=direction_id,
        direction_name=direction_name,
        from_ymd=from_ymd,
        to_ymd=to_ymd,
        appointments_total=appointments_total,
        unique_patients=unique_patients,
        page=page,
        page_size=page_size,
        daily=daily,
        rows=drill_rows,
    )
