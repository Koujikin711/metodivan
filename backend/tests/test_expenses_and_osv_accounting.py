"""Учёт расходов, возвратов и корректировок выручки KPI в ОСВ / ДДС / ОПиУ / /expenses."""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.deps import get_current_company_id, get_current_user
from app.database import get_db
from app.models import Base, Company, FinanceOsvRow, User, UserRole
from app.routers import finance as finance_router
from app.services import ensure_crm_dn_drop_marked_refund_rows as drop_marked
from app.services import ensure_crm_dn_drop_unused_expenses as drop_unused
from app.services import ensure_crm_dn_osv_negative_expenses_to_revenue as migrator
from app.services.finance_report_build import build_dds_report, build_opiu_report, load_osv_summary
from app.services.google_sheets_osv_push import sheet_row_values


def _app(session_maker, company_id: int, user_id: int) -> FastAPI:
    app = FastAPI()
    app.include_router(finance_router.router, prefix="/api")

    async def _override_db():
        async with session_maker() as session:
            yield session

    async def _override_user():
        return User(
            id=user_id,
            email="owner@test.local",
            hashed_password="x",
            role=UserRole.owner,
            company_id=company_id,
            full_name="Владелец",
            is_active=True,
        )

    async def _override_company_id():
        return company_id

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_current_company_id] = _override_company_id
    return app


def test_expenses_list_excludes_negative_and_migration_moves_legacy_rows(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "expenses.sqlite3"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    session_maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _seed() -> dict[str, int]:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_maker() as session:
            company = Company(name="CRM-DN", is_active=True, crm_mode="clinic")
            session.add(company)
            await session.flush()
            owner = User(
                email="owner@test.local",
                hashed_password="x",
                role=UserRole.owner,
                company_id=company.id,
                full_name="Владелец",
                is_active=True,
            )
            session.add(owner)
            await session.flush()
            session.add_all(
                [
                    FinanceOsvRow(
                        company_id=company.id,
                        txn_date=date(2026, 12, 1),
                        revenue=Decimal("20000"),
                        expense=Decimal("0"),
                        article="Поступления",
                        brief_category="Выручка",
                        source="kpi_payment",
                    ),
                    FinanceOsvRow(
                        company_id=company.id,
                        txn_date=date(2026, 12, 3),
                        revenue=Decimal("0"),
                        expense=Decimal("5000"),
                        article="Маркетинг и реклама",
                        brief_category="Расход",
                        basis="камерачи",
                        source="manual",
                    ),
                    FinanceOsvRow(
                        company_id=company.id,
                        txn_date=date(2026, 12, 2),
                        revenue=Decimal("0"),
                        expense=Decimal("500"),
                        article="ФОТ",
                        brief_category="Зарплата",
                        basis="Самир аванс",
                        source="manual",
                    ),
                    # Legacy negative rows (before fix):
                    FinanceOsvRow(
                        company_id=company.id,
                        txn_date=date(2026, 12, 1),
                        revenue=Decimal("0"),
                        expense=Decimal("-100"),
                        article="Поступления",
                        brief_category="Выручка",
                        basis="Админ",
                        source="kpi_payment_adjust",
                    ),
                    FinanceOsvRow(
                        company_id=company.id,
                        txn_date=date(2026, 12, 1),
                        revenue=Decimal("0"),
                        expense=Decimal("-300"),
                        article="Поступления",
                        brief_category="Выручка",
                        basis="Возврат клиент",
                        source="booking_refund",
                    ),
                    # Edited positive row with legacy source — MUST remain a positive expense!
                    FinanceOsvRow(
                        company_id=company.id,
                        txn_date=date(2026, 12, 1),
                        revenue=Decimal("0"),
                        expense=Decimal("412"),
                        brief_category="Расход",
                        product_service="НАЛОГ",
                        source="kpi_payment_adjust",
                    ),
                    # Manual positive refund row
                    FinanceOsvRow(
                        company_id=company.id,
                        txn_date=date(2026, 12, 2),
                        revenue=Decimal("0"),
                        expense=Decimal("1000"),
                        article="ФОТ",
                        brief_category="Возврат",
                        basis="ручной возврат",
                        source="manual",
                    ),
                ]
            )
            await session.commit()
            return {"company": int(company.id), "owner": int(owner.id)}

    try:
        ids = asyncio.run(_seed())

        # Run startup migration against our isolated session_maker
        monkeypatch.setattr(migrator, "AsyncSessionLocal", session_maker)
        moved_first = asyncio.run(migrator.ensure_crm_dn_osv_negative_expenses_to_revenue())
        assert moved_first == 2
        moved_second = asyncio.run(migrator.ensure_crm_dn_osv_negative_expenses_to_revenue())
        assert moved_second == 0

        # Verify /api/finance/expenses returns ONLY positive expenses
        client = TestClient(_app(session_maker, ids["company"], ids["owner"]))
        resp = client.get("/api/finance/expenses", params={"year": 2026, "month": 12})
        assert resp.status_code == 200, resp.text
        listed = resp.json()
        assert len(listed) == 6
        positive = [r for r in listed if Decimal(str(r["expense"])) > 0]
        assert len(positive) == 4
        assert sum(Decimal(str(r["expense"])) for r in positive) == Decimal("6912.00")
        assert sorted(Decimal(str(r["revenue"])) for r in listed if Decimal(str(r["revenue"])) < 0) == [
            Decimal("-300.00"),
            Decimal("-100.00"),
        ]

        refunds = client.get("/api/finance/expenses/refunds", params={"year": 2026, "month": 12})
        assert refunds.status_code == 200, refunds.text
        refund_rows = refunds.json()
        assert sorted(Decimal(str(r["revenue"])) for r in refund_rows) == [
            Decimal("-300.00"),
            Decimal("-100.00"),
        ]
        assert all(Decimal(str(r["expense"])) == 0 for r in refund_rows)

        # Negative expense creation is rejected
        bad = client.post(
            "/api/finance/expenses",
            json={"txn_date": "2026-12-03", "expense": "-100", "brief_category": "Расход"},
        )
        assert bad.status_code == 422

        missing_service = client.post(
            "/api/finance/expenses",
            json={"txn_date": "2026-12-03", "expense": "100", "brief_category": "Возврат", "detail_category": "Обучение"},
        )
        assert missing_service.status_code == 400
        refund = client.post(
            "/api/finance/expenses",
            json={
                "txn_date": "2026-12-03",
                "expense": "100",
                "brief_category": "Возврат",
                "product_service": "Интенсив",
                "detail_category": "Обучение",
            },
        )
        assert refund.status_code == 201, refund.text
        assert refund.json()["detail_category"] == "Интенсив"

        async def _verify_reports() -> None:
            async with session_maker() as session:
                # Positive kpi_payment_adjust row was untouched
                pos_adj = (
                    await session.execute(
                        select(FinanceOsvRow).where(
                            FinanceOsvRow.company_id == ids["company"],
                            FinanceOsvRow.product_service == "НАЛОГ",
                        )
                    )
                ).scalar_one()
                assert Decimal(str(pos_adj.expense)) == Decimal("412.00")
                assert Decimal(str(pos_adj.revenue)) == Decimal("0.00")

                # Выручка: 20000 - 100 - 300 - 1000 (ручной Возврат). Расход без этого возврата: 5912.
                osv = await load_osv_summary(session, company_id=ids["company"], year=2026, month=12)
                assert osv.revenue_total == Decimal("18600.00")
                assert osv.expense_total == Decimal("5912.00")
                assert osv.balance == Decimal("12688.00")

                # DDS closing balance for Dec (idx 11): 20000 - 100 - 300 - 5000 - 500 - 412 - 1000 = 12688
                dds = await build_dds_report(session, company_id=ids["company"], year=2026)
                assert dds.closing_balance[11] == Decimal("12688.00")

                # OPIU revenue_total for Dec: 20000 - 100 - 300 - 1000 (manual Возврат) = 18600
                opiu = await build_opiu_report(session, company_id=ids["company"], year=2026)
                by_key = {r.key: r.values[11] for r in opiu.rows}
                assert by_key["revenue_total"] == Decimal("18600.00")
                assert by_key["fixed_marketing"] == Decimal("5000.00")

        asyncio.run(_verify_reports())
    finally:
        asyncio.run(engine.dispose())


def test_drop_unused_expenses_removes_only_the_two_marked_rows(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "drop.sqlite3"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    session_maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _seed() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_maker() as session:
            company = Company(name="CRM-DN", is_active=True, crm_mode="clinic")
            session.add(company)
            await session.flush()
            session.add_all(
                [
                    FinanceOsvRow(
                        company_id=company.id,
                        txn_date=date(2026, 11, 28),
                        revenue=Decimal("0"),
                        expense=Decimal("1000"),
                        bank="дс",
                        basis="нафрушен чс",
                        counterparty="Назаров Начиб",
                        article="ФОТ",
                        brief_category="Возврат",
                        source="manual",
                        external_key="crm:expense:81",
                    ),
                    FinanceOsvRow(
                        company_id=company.id,
                        txn_date=date(2026, 11, 25),
                        revenue=Decimal("0"),
                        expense=Decimal("100"),
                        bank="Касса",
                        article="ФОТ",
                        brief_category="Расход",
                        source="manual",
                        external_key="crm:expense:22",
                        expense_confirm="rejected",
                    ),
                    FinanceOsvRow(
                        company_id=company.id,
                        txn_date=date(2026, 11, 25),
                        revenue=Decimal("0"),
                        expense=Decimal("3000"),
                        bank="дс",
                        basis="барнома",
                        brief_category="Расход",
                        source="manual",
                        external_key="crm:expense:20",
                        expense_confirm="confirmed",
                    ),
                ]
            )
            await session.commit()

    try:
        asyncio.run(_seed())
        monkeypatch.setattr(drop_unused, "AsyncSessionLocal", session_maker)
        assert asyncio.run(drop_unused.ensure_crm_dn_drop_unused_expenses()) == 2
        assert asyncio.run(drop_unused.ensure_crm_dn_drop_unused_expenses()) == 0

        async def _left() -> list[str]:
            async with session_maker() as session:
                rows = (await session.execute(select(FinanceOsvRow))).scalars().all()
                return [str(row.external_key) for row in rows]

        assert asyncio.run(_left()) == ["crm:expense:20"]
    finally:
        asyncio.run(engine.dispose())


def test_drop_marked_refund_rows_removes_only_three(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _seed() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_maker() as session:
            company = Company(name="Test")
            session.add(company)
            await session.flush()
            session.add_all(
                [
                    FinanceOsvRow(
                        company_id=company.id,
                        txn_date=date(2026, 11, 30),
                        revenue=Decimal("-1000"),
                        expense=Decimal("0"),
                        counterparty="САНГИНОВА СОФИЯ",
                        phone="992918717278",
                        product_service="Интенсив",
                        source="kpi_payment_adjust",
                        external_key="crm:kpi_pay:adjust:24:b8aaed24cf4f",
                    ),
                    FinanceOsvRow(
                        company_id=company.id,
                        txn_date=date(2026, 11, 28),
                        revenue=Decimal("-1000"),
                        expense=Decimal("0"),
                        counterparty="САНГИНОВА СОФИЯ",
                        phone="992918717278",
                        product_service="Интенсив",
                        source="kpi_payment_adjust",
                        external_key="crm:kpi_pay:adjust:24:b3fcc7c4ab8d",
                    ),
                    FinanceOsvRow(
                        company_id=company.id,
                        txn_date=date(2026, 11, 26),
                        revenue=Decimal("-16"),
                        expense=Decimal("0"),
                        counterparty="ЗОИРОВА БИБИОША",
                        phone="992931580081",
                        product_service="Интенсив",
                        source="kpi_payment_adjust",
                        external_key="crm:kpi_pay:adjust:8:e303b1665b21",
                    ),
                    FinanceOsvRow(
                        company_id=company.id,
                        txn_date=date(2026, 11, 30),
                        revenue=Decimal("-200"),
                        expense=Decimal("0"),
                        counterparty="ЗИЕВУДИНЗОДА МУНИСА",
                        phone="992836211111",
                        product_service="Интенсив",
                        source="kpi_payment_adjust",
                        external_key="crm:kpi_pay:adjust:6:79ed2169e530",
                    ),
                ]
            )
            await session.commit()

    try:
        asyncio.run(_seed())
        monkeypatch.setattr(drop_marked, "AsyncSessionLocal", session_maker)
        assert asyncio.run(drop_marked.ensure_crm_dn_drop_marked_refund_rows()) == 3
        assert asyncio.run(drop_marked.ensure_crm_dn_drop_marked_refund_rows()) == 0

        async def _left() -> list[str]:
            async with session_maker() as session:
                rows = (await session.execute(select(FinanceOsvRow))).scalars().all()
                return [str(row.external_key) for row in rows]

        assert asyncio.run(_left()) == ["crm:kpi_pay:adjust:6:79ed2169e530"]
    finally:
        asyncio.run(engine.dispose())


def test_sheet_row_places_negative_revenue_in_revenue_column():
    headers = ["Дата", "Договор", "Этап", "SOM", "SOM", "Банк", "Статья", "Кратко", "CRM ключ"]
    above = ["", "", "", "ВЫРУЧКА", "РАСХОД"]
    row = sheet_row_values(
        headers,
        {
            "txn_date": date(2026, 12, 1),
            "revenue": Decimal("-300"),
            "expense": Decimal("0"),
            "bank": "ДС",
            "article": "Поступления",
            "brief_category": "Выручка",
        },
        "crm:kpi_pay:adjust:50:abc",
        above=above,
    )
    assert row[3] == "-300,00"
    assert row[4] == ""
