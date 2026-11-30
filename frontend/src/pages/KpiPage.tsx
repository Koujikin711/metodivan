import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";
import toast from "react-hot-toast";

import {
  clearAfterWonSaleStash,
  peekAfterWonSaleStash,
  shouldOpenSaleFormFromUrl,
  type AfterWonNavState,
} from "@/lib/afterWonNavigate";

import { AccessDenied } from "@/components/AccessDenied";
import { RefusalReasonModal } from "@/components/RefusalReasonModal";
import { DebtorPatientCard } from "@/components/DebtorPatientCard";
import { DateField } from "@/components/DateField";
import { KpiLeadPicker, type KpiLeadPick } from "@/components/KpiLeadPicker";
import { MonthYearPicker } from "@/components/MonthYearPicker";
import { CompanyMonthCompare } from "@/components/CompanyMonthCompare";
import { ServiceRevenueCharts } from "@/components/ServiceRevenueCharts";
import { OwnerPaidAdjust } from "@/components/OwnerPaidAdjust";
import { OwnerServiceAmountAdjust } from "@/components/OwnerServiceAmountAdjust";
import { ProtocolQueuePanel } from "@/components/ProtocolQueuePanel";
import { PrintButton } from "@/components/PrintButton";
import { PrintMasthead, PrintSign, printMonthLabel } from "@/components/PrintMasthead";
import { Settings } from "@/components/icons";
import { PageHeader } from "@/components/ui/PageHeader";
import { useCurrentUserMe } from "@/hooks/useCurrentUserMe";
import { apiFetch, getStoredToken } from "@/lib/api";
import { decodeRoleFromToken } from "@/lib/auth";
import { formatMoney } from "@/lib/money";
import { pipelineDisplayName } from "@/lib/pipelineDisplayName";
import type {
  Lead,
  SalesKpiCompanyReport,
  SalesKpiDebtorPayment,
  SalesKpiDebtorRow,
  SalesKpiDebtorsReport,
  SalesKpiManualSale,
  SalesKpiManualSalePayment,
  SalesKpiPaymentJournalRow,
  SalesKpiPipelineMeta,
  SalesKpiEarningDetailOut,
  SalesKpiServiceEarningsReport,
  SalesKpiServiceRates,
  SalesKpiWeightedPlan,
} from "@/lib/types";

type TabId = "plan" | "sales" | "company" | "manual" | "protocols" | "debtors";

function todayYmd(): string {
  const n = new Date();
  return `${n.getFullYear()}-${String(n.getMonth() + 1).padStart(2, "0")}-${String(n.getDate()).padStart(2, "0")}`;
}

function ManualPayPack({
  paid,
  draft,
  date,
  pending,
  onDraft,
  onDate,
  onOk,
  showPaid = true,
}: {
  paid: number;
  draft: string;
  date: string;
  pending: boolean;
  onDraft: (value: string) => void;
  onDate: (value: string) => void;
  onOk: () => void;
  showPaid?: boolean;
}) {
  return (
    <div className="kpi-pay-pack">
      {showPaid ? <span className="kpi-pay-pack__sum">{formatMoney(paid)}</span> : null}
      <input
        type="number"
        min={0}
        inputMode="decimal"
        className="mo-input kpi-pay-pack__input"
        placeholder="Доплата"
        aria-label="Доплата"
        value={draft}
        onChange={(e) => onDraft(e.target.value)}
      />
      <DateField value={date} onChange={onDate} allowClear={false} aria-label="Дата доплаты" />
      <button
        type="button"
        className="kpi-action kpi-action--ok"
        disabled={pending || !(Number(draft || 0) > 0)}
        onClick={onOk}
      >
        OK
      </button>
    </div>
  );
}

function PaymentDecisions({
  sale,
  canConfirm,
  pending,
  onDecide,
  dense = false,
}: {
  sale: SalesKpiManualSale;
  canConfirm: boolean;
  pending: boolean;
  onDecide: (saleId: number, paymentId: number, confirmed: boolean) => void;
  dense?: boolean;
}) {
  const rows = (sale.payments ?? []).filter((p) => (p.confirmation ?? "confirmed") !== "confirmed");
  if (!rows.length) return null;
  return (
    <div className={dense ? "kpi-pay-decisions" : "mt-1 space-y-1"}>
      {rows.map((p) =>
        p.confirmation === "rejected" ? (
          <p key={p.id} className="text-[10px] text-[var(--mo-text-muted)]">
            {dense ? "нет" : `Оплаты не было · ${formatMoney(num(p.amount))}`}
          </p>
        ) : canConfirm ? (
          <div key={p.id} className={dense ? "kpi-pay-decisions__row" : "flex flex-col items-start gap-1"}>
            <span className="kpi-pay-wait">{dense ? formatMoney(num(p.amount), { digits: 0 }) : `Ждёт: ${formatMoney(num(p.amount))}`}</span>
            <span className="flex flex-nowrap gap-1">
              <button
                type="button"
                className="btn-primary px-2 py-1 text-[10px]"
                disabled={pending}
                onClick={() => onDecide(sale.id, p.id, true)}
              >
                {dense ? "Да" : "Оплата прошла"}
              </button>
              <button
                type="button"
                className="btn-secondary px-2 py-1 text-[10px]"
                disabled={pending}
                onClick={() => onDecide(sale.id, p.id, false)}
              >
                {dense ? "Нет" : "Оплаты не было"}
              </button>
            </span>
          </div>
        ) : (
          <p key={p.id} className="kpi-pay-wait">
            Ждёт подтверждения бухгалтера · {formatMoney(num(p.amount))}
          </p>
        ),
      )}
    </div>
  );
}

function saleProductKind(name: string | null | undefined): "course" | "protocol" | "other" {
  const n = (name || "").toLowerCase().replace(/ё/g, "е");
  if (n.includes("протокол")) return "protocol";
  if (n.includes("курс")) return "course";
  return "other";
}

function SaleRowActionsMenu({
  onReturn,
  onRefuse,
  onComplete,
}: {
  onReturn: () => void;
  onRefuse: () => void;
  onComplete: () => void;
}) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const btnRef = useRef<HTMLButtonElement>(null);
  const [pos, setPos] = useState<{ top: number; left: number } | null>(null);

  useEffect(() => {
    if (!open) return;
    function onDoc(e: MouseEvent) {
      const t = e.target as Node;
      if (rootRef.current?.contains(t)) return;
      if ((e.target as Element | null)?.closest?.(".kpi-actions-menu")) return;
      setOpen(false);
    }
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") setOpen(false);
    }
    document.addEventListener("mousedown", onDoc);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDoc);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  useLayoutEffect(() => {
    if (!open) {
      setPos(null);
      return;
    }
    function place() {
      const el = btnRef.current;
      if (!el) return;
      const r = el.getBoundingClientRect();
      const w = 200;
      let left = r.right - w;
      left = Math.max(8, Math.min(left, window.innerWidth - w - 8));
      let top = r.bottom + 6;
      if (top + 200 > window.innerHeight - 8) top = Math.max(8, r.top - 200 - 6);
      setPos({ top, left });
    }
    place();
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [open]);

  const menu =
    open && pos && typeof document !== "undefined"
      ? createPortal(
          <div
            role="menu"
            aria-label="Действия по продаже"
            className="kpi-actions-menu"
            style={{ top: pos.top, left: pos.left, width: 168 }}
          >
            <button
              type="button"
              role="menuitem"
              className="kpi-actions-menu__item kpi-actions-menu__item--return"
              onClick={() => {
                setOpen(false);
                onReturn();
              }}
            >
              <span className="kpi-actions-menu__mark" aria-hidden />
              Возврат
            </button>
            <button
              type="button"
              role="menuitem"
              className="kpi-actions-menu__item kpi-actions-menu__item--refuse"
              onClick={() => {
                setOpen(false);
                onRefuse();
              }}
            >
              <span className="kpi-actions-menu__mark" aria-hidden />
              Отказ
            </button>
            <button
              type="button"
              role="menuitem"
              className="kpi-actions-menu__item kpi-actions-menu__item--done"
              onClick={() => {
                setOpen(false);
                onComplete();
              }}
            >
              <span className="kpi-actions-menu__mark" aria-hidden />
              Завершён
            </button>
          </div>,
          document.body,
        )
      : null;

  return (
    <div ref={rootRef} className="kpi-actions-wrap">
      <button
        ref={btnRef}
        type="button"
        className="kpi-actions-trigger"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label="Действия"
        onClick={() => setOpen((v) => !v)}
      >
        Действия
        <svg className="kpi-actions-trigger__chev" width="12" height="12" viewBox="0 0 20 20" fill="none" aria-hidden>
          <path
            d="M6 8l4 4 4-4"
            stroke="currentColor"
            strokeWidth="1.8"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </button>
      {menu}
    </div>
  );
}

function SaleManagerCell({
  sale,
  managers,
  pending,
  onPick,
  onUseLead,
  plain = false,
}: {
  sale: SalesKpiManualSale;
  managers: { id: number; name: string }[];
  pending: boolean;
  onPick: (managerId: number) => void;
  onUseLead: () => void;
  plain?: boolean;
}) {
  const known = managers.some((m) => m.id === sale.manager_user_id);
  const cardId = sale.lead_manager_user_id ?? null;
  const differs = cardId != null && cardId !== sale.manager_user_id;
  return (
    <div className={plain ? "kpi-manager-plain" : "kpi-course-manager-cell"}>
      <select
        className={plain ? "mo-input kpi-manager-plain__select" : "mo-input kpi-course-manager"}
        aria-label={`Менеджер продажи ${sale.client_name}`}
        title="Меняет менеджера продажи и карточки CRM (если продажа связана)."
        value={sale.manager_user_id}
        disabled={pending}
        onChange={(e) => {
          const next = Number(e.target.value);
          if (!next || next === sale.manager_user_id) return;
          onPick(next);
        }}
      >
        {managers.map((m) => (
          <option key={m.id} value={m.id}>
            {m.name}
          </option>
        ))}
        {!known ? <option value={sale.manager_user_id}>{sale.manager_name}</option> : null}
      </select>
      {differs ? (
        <button
          type="button"
          className="kpi-course-card-link"
          title={sale.lead_manager_name || "менеджер лида"}
          disabled={pending}
          onClick={onUseLead}
        >
          карточка
        </button>
      ) : null}
    </div>
  );
}

function SaleNumberSelect({
  value,
  options,
  label,
  pending,
  onPick,
  optionLabel,
}: {
  value: number | null | undefined;
  options: number[];
  label: string;
  pending: boolean;
  onPick: (next: number) => void;
  optionLabel?: (n: number) => string;
}) {
  const current = value != null && Number(value) > 0 ? Number(value) : "";
  const known = current !== "" && options.includes(Number(current));
  return (
    <select
      className={optionLabel ? "mo-input kpi-course-flow kpi-course-flow--wide" : "mo-input kpi-course-flow"}
      aria-label={label}
      value={current}
      disabled={pending}
      onChange={(e) => {
        const next = Number(e.target.value);
        if (!next || next === Number(current)) return;
        onPick(next);
      }}
    >
      {current === "" ? <option value="">—</option> : null}
      {options.map((n) => (
        <option key={n} value={n}>
          {optionLabel ? optionLabel(n) : n}
        </option>
      ))}
      {!known && current !== "" ? (
        <option value={current}>{optionLabel ? optionLabel(Number(current)) : current}</option>
      ) : null}
    </select>
  );
}

function defaultYearMonth(): string {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

function pctLabel(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return "—";
  return `${(v * 100).toFixed(1)}%`;
}

function contribLabel(v: string | number): string {
  const n = Number(v);
  if (Number.isNaN(n)) return "—";
  return `${(n * 100).toFixed(2)}%`;
}

function num(v: string | number | null | undefined): number {
  const n = Number(v ?? 0);
  return Number.isFinite(n) ? n : 0;
}

const KPI_GROUP_OPTIONS = Array.from({ length: 20 }, (_, i) => i + 1);

function groupLabel(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(Number(n)) || Number(n) < 1) return "—";
  return `Поток ${Number(n)}`;
}

function streamLabel(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(Number(n)) || Number(n) < 1) return "—";
  return `Этап ${Number(n)}`;
}

/** Поиск по ФИО, телефону, потоку/этапу, менеджеру (и др. полям строки). */
function matchesKpiListQuery(query: string, parts: Array<string | number | null | undefined>): boolean {
  const raw = query.trim().toLowerCase().replace(/\s+/g, " ");
  if (!raw) return true;
  const hay = parts
    .filter((x) => x != null && String(x).trim() !== "" && String(x) !== "—")
    .map((x) => String(x).toLowerCase())
    .join(" ");
  const tokens = raw.split(" ").filter(Boolean);
  if (tokens.every((t) => hay.includes(t))) return true;
  const digQ = raw.replace(/\D/g, "");
  if (digQ.length >= 2) {
    const digHay = parts
      .map((x) => String(x ?? "").replace(/\D/g, ""))
      .filter(Boolean)
      .join(" ");
    if (digHay.includes(digQ)) return true;
  }
  return false;
}

function formatSaleDtCompact(iso: string): string {
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    const dd = String(d.getDate()).padStart(2, "0");
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const yy = String(d.getFullYear()).slice(-2);
    return `${dd}.${mm}.${yy}`;
  } catch {
    return iso;
  }
}

function formatSaleDt(iso: string): string {
  try {
    return new Date(iso).toLocaleString("ru-RU", {
      day: "2-digit",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return iso;
  }
}

function paymentKindLabel(kind: string): string {
  if (kind === "first") return "первый";
  if (kind === "topup") return "доплата";
  return "оплата";
}

/** Карточка клиента из продажи курса/протокола — полная история оплат. */
function manualSaleToPatientCard(sale: SalesKpiManualSale): SalesKpiDebtorRow {
  return {
    source: "manual",
    source_id: sale.id,
    lead_id: sale.lead_id ?? null,
    sold_at: sale.sold_at ?? null,
    client_name: sale.client_name,
    client_phone: sale.client_phone || "",
    indicator_name: sale.plan_item_name,
    manager_id: sale.manager_user_id,
    manager_name: sale.manager_name,
    service_amount: sale.service_amount,
    paid_amount: sale.paid_amount,
    debt_amount: sale.debt_amount,
    status: sale.status,
    payments: (sale.payments ?? []).map((p) => ({
      paid_at: p.paid_at,
      amount: p.amount,
      kind: p.is_first ? "first" : "topup",
    })),
  };
}

function daysSincePayment(iso: string): number | null {
  const stamp = new Date(iso).getTime();
  if (Number.isNaN(stamp)) return null;
  return Math.max(0, Math.floor((Date.now() - stamp) / 86_400_000));
}

function DebtorReceipts({ payments }: { payments: SalesKpiDebtorPayment[] }) {
  if (!payments.length) {
    return <p className="text-[12px] mo-muted">Поступлений ещё нет.</p>;
  }
  const last = payments[0];
  const ago = daysSincePayment(last.paid_at);
  return (
    <div className="space-y-1">
      <p className="text-[11px] mo-muted">
        Последнее: {formatSaleDt(last.paid_at)} · {formatMoney(num(last.amount))}
        {ago != null ? ` · ${ago} дн. назад` : ""}
      </p>
      <ul className="space-y-0.5">
        {payments.map((payment, index) => (
          <li key={`${payment.paid_at}-${index}`} className="flex justify-between gap-3 text-[12px]">
            <span className="text-[var(--mo-text)]">
              {formatSaleDt(payment.paid_at)} · {paymentKindLabel(payment.kind)}
            </span>
            <span className="tabular-nums font-medium text-[var(--mo-text)]">
              {formatMoney(num(payment.amount))}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

function clinicTodayYmd(): string {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Dushanbe",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(new Date());
}

function DebtorCollectFields({
  source,
  pending,
  onCollect,
}: {
  source: "booking" | "manual";
  pending: boolean;
  onCollect: (amount: number, paidAt: string, method: "cash" | "alif" | "dc") => void;
}) {
  const [amount, setAmount] = useState("");
  const [paidAt, setPaidAt] = useState(clinicTodayYmd());
  const [method, setMethod] = useState<"cash" | "alif" | "dc">("cash");
  return (
    <div className="debtor-collect">
      <label className="flex flex-col gap-1 text-[11px] mo-muted">
        Принять
        <input
          type="number"
          min={0}
          inputMode="decimal"
          className="mo-input w-24 !min-h-9 text-sm"
          value={amount}
          onChange={(e) => setAmount(e.target.value)}
          aria-label="Сумма оплаты по долгу"
        />
      </label>
      <label className="flex flex-col gap-1 text-[11px] mo-muted">
        Дата
        <DateField value={paidAt} onChange={setPaidAt} aria-label="Дата оплаты по долгу" />
      </label>
      {source === "booking" ? (
        <label className="flex flex-col gap-1 text-[11px] mo-muted">
          Способ
          <select
            className="mo-input !min-h-9 text-sm"
            value={method}
            onChange={(e) => setMethod(e.target.value as "cash" | "alif" | "dc")}
            aria-label="Способ оплаты по долгу"
          >
            <option value="cash">Наличные</option>
            <option value="alif">Алиф</option>
            <option value="dc">DC</option>
          </select>
        </label>
      ) : null}
      <button
        type="button"
        className="btn-primary min-h-9 px-3 text-sm disabled:opacity-50"
        disabled={pending}
        onClick={() => {
          const add = Number(amount);
          if (!Number.isFinite(add) || add <= 0) return;
          onCollect(add, paidAt || clinicTodayYmd(), method);
          setAmount("");
        }}
      >
        Принять оплату
      </button>
    </div>
  );
}

/** Только владелец: исправить цену/оплату или снять ложный долг со списка. */
function DebtorOwnerTools({
  serviceAmount,
  paidAmount,
  pending,
  onCorrect,
  onDismiss,
}: {
  serviceAmount: number;
  paidAmount: number;
  pending: boolean;
  onCorrect: (body: { service_amount: number; paid_amount: number; reason: string }) => void;
  onDismiss: (reason: string) => void;
}) {
  const [price, setPrice] = useState(String(serviceAmount));
  const [paid, setPaid] = useState(String(paidAmount));
  const [reason, setReason] = useState("");
  useEffect(() => {
    setPrice(String(serviceAmount));
    setPaid(String(paidAmount));
  }, [serviceAmount, paidAmount]);
  const priceN = Number(String(price).replace(",", "."));
  const paidN = Number(String(paid).replace(",", "."));
  const reasonOk = reason.trim().length >= 3;
  const amountsOk =
    Number.isFinite(priceN) &&
    priceN >= 0 &&
    Number.isFinite(paidN) &&
    paidN >= 0 &&
    (priceN <= 0 || paidN <= priceN + 0.001);
  return (
    <div className="mt-2 space-y-2 rounded-xl border border-dashed border-[var(--mo-border)] p-2.5">
      <p className="text-[11px] font-semibold text-[var(--mo-text)]">Правка / снять с дебиторки</p>
      <div className="flex flex-wrap items-end gap-2">
        <label className="flex flex-col gap-1 text-[11px] mo-muted">
          Сумма
          <input
            type="number"
            min={0}
            inputMode="decimal"
            className="mo-input w-24 !min-h-9 text-sm"
            value={price}
            onChange={(e) => setPrice(e.target.value)}
            aria-label="Сумма долга"
          />
        </label>
        <label className="flex flex-col gap-1 text-[11px] mo-muted">
          Оплата
          <input
            type="number"
            min={0}
            inputMode="decimal"
            className="mo-input w-24 !min-h-9 text-sm"
            value={paid}
            onChange={(e) => setPaid(e.target.value)}
            aria-label="Оплата по долгу"
          />
        </label>
        <label className="flex min-w-[10rem] flex-1 flex-col gap-1 text-[11px] mo-muted">
          Причина
          <input
            className="mo-input !min-h-9 text-sm"
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            placeholder="Почему правим / снимаем"
            aria-label="Причина правки дебиторки"
          />
        </label>
        <button
          type="button"
          className="btn-secondary min-h-9 px-3 text-sm disabled:opacity-50"
          disabled={pending || !reasonOk || !amountsOk}
          onClick={() => {
            if (!reasonOk || !amountsOk) return;
            onCorrect({
              service_amount: priceN,
              paid_amount: paidN,
              reason: reason.trim(),
            });
          }}
        >
          Сохранить
        </button>
        <button
          type="button"
          className="btn-secondary min-h-9 px-3 text-sm text-red-300 disabled:opacity-50"
          disabled={pending || !reasonOk}
          onClick={() => {
            if (!reasonOk) return;
            if (!window.confirm("Снять эту строку с дебиторки? Запись/продажа не удалятся.")) return;
            onDismiss(reason.trim());
          }}
        >
          Снять с дебиторки
        </button>
      </div>
      <p className="text-[10px] mo-muted">
        «Снять» только убирает из списка долгов. «Сохранить» меняет цену/оплату на карточке.
      </p>
    </div>
  );
}

export function KpiPage() {
  const queryClient = useQueryClient();
  const role = decodeRoleFromToken(getStoredToken());
  const isOwner = role === "owner" || role === "super_owner" || role === "rop";
  const isCompanyOwner = role === "owner" || role === "super_owner";
  const isAdminOrOwner = isOwner || role === "admin" || role === "administrator";
  const isManager = role === "manager";
  const meQuery = useCurrentUserMe();
  const isCurator =
    role === "curator" ||
    (Boolean(meQuery.data?.also_curator) &&
      (role === "expert" || Boolean(meQuery.data?.also_expert)));
  const isAccountant = role === "accountant";
  /** Снять / поправить ложный долг — владелец, админ и бухгалтер (не РОП). */
  const canFixDebtors =
    isCompanyOwner || role === "admin" || role === "administrator" || isAccountant;
  /** Смена типа / потока / менеджера продажи. */
  const canEditSaleMeta = isAdminOrOwner || isAccountant;
  const kpiOps = isAdminOrOwner || isManager || isAccountant;
  /** Подтверждение доплат менеджера — бухгалтер или владелец компании. */
  const canConfirmPay =
    role === "owner" || role === "super_owner" || isAccountant;
  const salesSpace =
    meQuery.data?.crm_mode === "sales" || Boolean(meQuery.data?.desk_sales_enabled);

  const [yearMonth, setYearMonth] = useState(defaultYearMonth);
  const [pipelineId, setPipelineId] = useState<number | null>(null);
  const [listQuery, setListQuery] = useState("");
  const [journalSearch, setJournalSearch] = useState("");
  const [journalOpen, setJournalOpen] = useState(false);
  const [pendingConfirmOpen, setPendingConfirmOpen] = useState(false);
  const [saleProductFilter, setSaleProductFilter] = useState<"all" | "course" | "protocol">("all");
  const [saleFormOpen, setSaleFormOpen] = useState(() =>
    typeof window !== "undefined"
      ? shouldOpenSaleFormFromUrl(window.location.search) || Boolean(peekAfterWonSaleStash())
      : false,
  );
  const [tab, setTab] = useState<TabId>(() => {
    if (isCurator) return "debtors";
    if (typeof window !== "undefined" && shouldOpenSaleFormFromUrl(window.location.search)) {
      return "manual";
    }
    return "sales";
  });

  // CRM-DN: вкладка «Протоколы 30д» убрана.
  useEffect(() => {
    if (tab === "protocols") setTab("manual");
  }, [tab]);

  const [rateDraft, setRateDraft] = useState<Record<string, string>>({});
  const [nameDraft, setNameDraft] = useState<Record<string, string>>({});
  /** Новые продукты до сохранения (service_key = new:N). */
  const [newServiceRows, setNewServiceRows] = useState<
    { key: string; name: string; percent: string }[]
  >([]);
  const [newServiceSeq, setNewServiceSeq] = useState(1);

  const [saleForm, setSaleForm] = useState({
    plan_item_id: "",
    manager_user_id: "",
    stream_no: "",
    group_no: "",
    client_name: "",
    client_phone: "",
    service_amount: "",
    paid_amount: "",
    first_paid_at: "",
    note: "",
  });
  const [selectedLead, setSelectedLead] = useState<KpiLeadPick | null>(null);
  const [leadFromContext, setLeadFromContext] = useState(false);
  const [searchParams] = useSearchParams();
  const location = useLocation();
  const navigate = useNavigate();
  const locationWonState = (location.state as AfterWonNavState | null)?.openSaleForm
    ? (location.state as AfterWonNavState)
    : null;
  const [stashedWonState] = useState<AfterWonNavState | null>(() => peekAfterWonSaleStash());
  const wonNavState = locationWonState ?? stashedWonState;
  const leadIdParam = searchParams.get("lead_id");
  const saleFormParam = searchParams.get("sale_form");
  const saleFormAnchorRef = useRef<HTMLDivElement | null>(null);
  const consumedWonLeadRef = useRef<number | null>(null);
  const [payDraft, setPayDraft] = useState<Record<number, string>>({});
  const [payDates, setPayDates] = useState<Record<number, string>>({});
  const [expandedDebtorKey, setExpandedDebtorKey] = useState<string | null>(null);
  const [patientCard, setPatientCard] = useState<SalesKpiDebtorRow | null>(null);
  const [debtorManager, setDebtorManager] = useState<string | null>(null);

  const pipelinesQuery = useQuery({
    queryKey: ["sales-kpi-pipelines"],
    queryFn: () => apiFetch<SalesKpiPipelineMeta[]>("/api/sales-kpi/pipelines"),
    enabled: role !== "expert" || Boolean(meQuery.data?.also_curator),
  });

  useEffect(() => {
    const list = pipelinesQuery.data ?? [];
    if (!list.length) return;
    if (pipelineId == null || !list.some((x) => x.id === pipelineId)) {
      setPipelineId(list[0].id);
    }
  }, [pipelinesQuery.data, pipelineId]);

  useEffect(() => {
    if (role === "expert" && meQuery.data?.also_curator) setTab("debtors");
  }, [role, meQuery.data?.also_curator]);

  useEffect(() => {
    if (searchParams.get("tab") === "manual") setTab("manual");
  }, [searchParams]);

  useEffect(() => {
    if (!isManager || !meQuery.data?.id) return;
    const id = String(meQuery.data.id);
    setSaleForm((s) => (s.manager_user_id === id ? s : { ...s, manager_user_id: id }));
  }, [isManager, meQuery.data?.id]);

  // Удачно / ?sale_form=1 / ?lead_id= → сразу вкладка «Пакеты» + открытая форма (до fetch)
  useLayoutEffect(() => {
    if (!kpiOps) return;
    const fromUrl = saleFormParam === "1" || Boolean(leadIdParam);
    const fromState = Boolean(wonNavState?.openSaleForm);
    if (!fromUrl && !fromState) return;

    setTab("manual");
    setSaleFormOpen(true);

    if (wonNavState?.openSaleForm) {
      const name = (wonNavState.clientName || "").trim();
      const phone = (wonNavState.clientPhone || "").trim();
      if (wonNavState.leadId > 0) {
        setSelectedLead({
          lead_id: wonNavState.leadId,
          name: name || `#${wonNavState.leadId}`,
          phone: phone || null,
        });
        setLeadFromContext(true);
      }
      if (name || phone) {
        setSaleForm((s) => ({
          ...s,
          client_name: name || s.client_name,
          client_phone: phone || s.client_phone,
        }));
      }
      if (wonNavState.pipelineId != null) setPipelineId(wonNavState.pipelineId);
    }

    requestAnimationFrame(() => {
      saleFormAnchorRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }, [kpiOps, saleFormParam, leadIdParam, wonNavState]);

  // Prefill из API; оставляем sale_form=1 в URL (чтобы remount снова открыл форму)
  useEffect(() => {
    if (!kpiOps) return;
    const raw = leadIdParam || (wonNavState?.leadId != null ? String(wonNavState.leadId) : null);
    if (!raw) return;
    const lid = Number(raw);
    if (!Number.isFinite(lid) || lid < 1) return;
    if (consumedWonLeadRef.current === lid) return;

    let cancelled = false;
    void (async () => {
      try {
        const lead = await apiFetch<Lead>(`/api/leads/${lid}`);
        if (cancelled) return;
        const phone = (lead.phone_display || lead.phone || "").trim();
        const name = (lead.name || "").trim();
        setSelectedLead({
          lead_id: lead.id,
          name: name || `#${lead.id}`,
          phone: phone || lead.phone || null,
        });
        setLeadFromContext(true);
        setSaleForm((s) => ({
          ...s,
          client_name: name || s.client_name,
          client_phone: phone || s.client_phone,
        }));
        if (lead.pipeline_id != null) setPipelineId(lead.pipeline_id);
        setTab("manual");
        setSaleFormOpen(true);
        consumedWonLeadRef.current = lid;
        toast.success(
          `Клиент «${name || `#${lead.id}`}» подставлен — укажите продукт, стоимость и оплату`,
        );

        // Keep sale_form=1; drop lead_id only to avoid repeat toasts on remount
        const next = new URLSearchParams(searchParams);
        next.delete("lead_id");
        next.set("sale_form", "1");
        next.set("tab", "manual");
        navigate(`${location.pathname}?${next.toString()}`, {
          replace: true,
          state: locationWonState ?? null,
        });
        requestAnimationFrame(() => {
          saleFormAnchorRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
        });
      } catch (e) {
        toast.error(e instanceof Error ? e.message : "Lead не найден");
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- keyed by lead id / flags
  }, [kpiOps, leadIdParam, saleFormParam, wonNavState?.leadId]);

  const qs = useMemo(() => {
    if (!pipelineId) return "";
    const p = new URLSearchParams();
    p.set("pipeline_id", String(pipelineId));
    p.set("year_month", yearMonth);
    return p.toString();
  }, [pipelineId, yearMonth]);

  const planQuery = useQuery({
    queryKey: ["sales-kpi-weighted-plan", qs],
    queryFn: () => apiFetch<SalesKpiWeightedPlan>(`/api/sales-kpi/weighted-plan?${qs}`),
    // Бухгалтеру тоже нужен план: продукты в форме/селекте «Тип» и список менеджеров.
    enabled: Boolean(pipelineId && kpiOps && !isCurator),
  });

  const ratesQuery = useQuery({
    queryKey: ["sales-kpi-service-rates", qs],
    queryFn: () => apiFetch<SalesKpiServiceRates>(`/api/sales-kpi/service-rates?${qs}`),
    enabled: Boolean(pipelineId && isOwner && tab === "plan"),
  });

  const earningsQuery = useQuery({
    queryKey: ["sales-kpi-service-earnings", qs],
    queryFn: () => apiFetch<SalesKpiServiceEarningsReport>(`/api/sales-kpi/service-earnings?${qs}`),
    enabled: Boolean(pipelineId && tab === "sales" && !isCurator),
    staleTime: 0,
    refetchInterval: tab === "sales" ? 30_000 : false,
  });

  const manualQuery = useQuery({
    queryKey: ["sales-kpi-manual-sales", qs],
    queryFn: () => apiFetch<SalesKpiManualSale[]>(`/api/sales-kpi/manual-sales?${qs}`),
    enabled: Boolean(pipelineId && kpiOps && tab === "manual"),
  });

  const programRequestsQuery = useQuery({
    queryKey: ["sales-kpi-program-requests"],
    queryFn: () =>
      apiFetch<
        {
          id: number;
          lead_id: number | null;
          program_kind: string;
          program_label: string;
          patient_name: string;
          patient_phone: string;
          manager_user_id?: number | null;
          manager_name?: string | null;
        }[]
      >("/api/sales-kpi/program-requests"),
    enabled: Boolean(kpiOps && tab === "manual"),
  });

  const paymentJournalQuery = useQuery({
    queryKey: ["sales-kpi-payment-journal", pipelineId],
    queryFn: () =>
      apiFetch<SalesKpiPaymentJournalRow[]>(
        `/api/sales-kpi/manual-sales/payments?pipeline_id=${pipelineId}`,
      ),
    enabled: Boolean(pipelineId && (isAdminOrOwner || isAccountant) && tab === "manual" && journalOpen),
  });

  useEffect(() => {
    if (!journalOpen) return;
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") setJournalOpen(false);
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [journalOpen]);

  const debtorsQuery = useQuery({
    queryKey: ["sales-kpi-debtors", qs],
    queryFn: () => apiFetch<SalesKpiDebtorsReport>(`/api/sales-kpi/debtors?${qs}`),
    enabled: Boolean(pipelineId && (isAdminOrOwner || isCurator || isAccountant) && tab === "debtors"),
  });

  const debtorCollectMutation = useMutation({
    mutationFn: async (body: {
      source: "booking" | "manual";
      source_id: number;
      amount: number;
      paid_at: string;
      method: "cash" | "alif" | "dc";
    }) => {
      if (body.source === "booking") {
        await apiFetch(`/api/booking/appointments/${body.source_id}/payment`, {
          method: "PATCH",
          body: JSON.stringify({
            add_payment: body.amount,
            payment_method: body.method,
            paid_at: body.paid_at,
            bill_this_appointment: true,
          }),
        });
        return;
      }
      await apiFetch(`/api/sales-kpi/manual-sales/${body.source_id}/payment`, {
        method: "PATCH",
        body: JSON.stringify({ add_amount: body.amount, paid_at: body.paid_at }),
      });
    },
    onSuccess: () => {
      toast.success("Оплата принята");
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-debtors"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-manual-sales"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const debtorDismissMutation = useMutation({
    mutationFn: (body: { source: "booking" | "manual"; source_id: number; reason: string }) =>
      apiFetch("/api/sales-kpi/debtors/dismiss", {
        method: "POST",
        body: JSON.stringify(body),
      }),
    onSuccess: () => {
      toast.success("Снято с дебиторки");
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-debtors"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-company-report"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const debtorCorrectMutation = useMutation({
    mutationFn: (body: {
      source: "booking" | "manual";
      source_id: number;
      service_amount: number;
      paid_amount: number;
      reason: string;
    }) =>
      apiFetch("/api/sales-kpi/debtors/correct", {
        method: "PATCH",
        body: JSON.stringify(body),
      }),
    onSuccess: () => {
      toast.success("Суммы исправлены");
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-debtors"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-manual-sales"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-company-report"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const companyQuery = useQuery({
    queryKey: ["sales-kpi-company-report", qs],
    queryFn: () =>
      apiFetch<SalesKpiCompanyReport>(`/api/sales-kpi/company-report?${qs}`, {
        timeoutMs: 60_000,
      }),
    enabled: Boolean(pipelineId && isOwner && tab === "company"),
    staleTime: 30_000,
  });

  useEffect(() => {
    if (!ratesQuery.data) return;
    const next: Record<string, string> = {};
    const names: Record<string, string> = {};
    for (const row of ratesQuery.data.items) {
      const n = num(row.manager_percent);
      next[row.service_key] = n > 0 ? String(n) : "";
      names[row.service_key] = row.name;
    }
    setRateDraft(next);
    setNameDraft(names);
    setNewServiceRows([]);
  }, [ratesQuery.data, yearMonth, pipelineId]);

  function addManualServiceRow() {
    const key = `new:${newServiceSeq}`;
    setNewServiceSeq((n) => n + 1);
    setNewServiceRows((rows) => [...rows, { key, name: "", percent: "10" }]);
    setNameDraft((prev) => ({ ...prev, [key]: "" }));
    setRateDraft((prev) => ({ ...prev, [key]: "10" }));
  }

  const saveRatesMutation = useMutation({
    mutationFn: async () => {
      if (!pipelineId) throw new Error("Выберите воронку");
      const existing = (ratesQuery.data?.items ?? []).map((row) => {
        const raw = (rateDraft[row.service_key] ?? "").trim().replace(",", ".");
        const percent = raw === "" ? 0 : Number(raw);
        const name = (nameDraft[row.service_key] ?? row.name).trim().replace(/\s+/g, " ");
        if (!name) throw new Error("Укажите название услуги");
        if (!Number.isFinite(percent) || percent < 0 || percent > 100) {
          throw new Error(`Процент для «${name}» — число от 0 до 100`);
        }
        return { service_key: row.service_key, manager_percent: percent, name };
      });
      const created = newServiceRows.map((row) => {
        const raw = (rateDraft[row.key] ?? row.percent).trim().replace(",", ".");
        const percent = raw === "" ? 0 : Number(raw);
        const name = (nameDraft[row.key] ?? row.name).trim().replace(/\s+/g, " ");
        if (!name) throw new Error("Укажите название нового продукта");
        if (!Number.isFinite(percent) || percent < 0 || percent > 100) {
          throw new Error(`Процент для «${name}» — число от 0 до 100`);
        }
        return { service_key: row.key, manager_percent: percent, name };
      });
      await apiFetch<void>("/api/sales-kpi/service-rates", {
        method: "PUT",
        body: JSON.stringify({
          pipeline_id: pipelineId,
          year_month: yearMonth,
          items: [...existing, ...created],
        }),
      });
    },
    onSuccess: () => {
      toast.success("Услуги сохранены");
      setNewServiceRows([]);
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-service-rates"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-service-earnings"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-weighted-plan"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-company-report"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const createSaleMutation = useMutation({
    mutationFn: async () => {
      if (!pipelineId) throw new Error("Выберите воронку");
      const clientName = saleForm.client_name.trim() || selectedLead?.name?.trim() || "";
      const clientPhone = saleForm.client_phone.trim() || selectedLead?.phone?.trim() || "";
      if (!clientName) throw new Error("Укажите имя клиента или выберите клиента из поиска");
      if (!clientPhone) throw new Error("Укажите телефон или выберите клиента с телефоном");
      const groupNo = saleForm.group_no ? Number(saleForm.group_no) : null;
      await apiFetch<SalesKpiManualSale>("/api/sales-kpi/manual-sales", {
        method: "POST",
        body: JSON.stringify({
          pipeline_id: pipelineId,
          plan_item_id: Number(saleForm.plan_item_id),
          manager_user_id: Number(saleForm.manager_user_id),
          stream_no: null,
          group_no: groupNo,
          client_name: clientName,
          client_phone: clientPhone,
          lead_id: selectedLead?.lead_id ?? null,
          service_amount: Number(saleForm.service_amount),
          paid_amount: Number(saleForm.paid_amount || 0),
          second_paid_amount: 0,
          first_paid_at: saleForm.first_paid_at || null,
          second_paid_at: null,
          note: saleForm.note.trim() || null,
        }),
      });
    },
    onSuccess: () => {
      toast.success(
        isManager
          ? "Запись сохранена. Оплата ждёт подтверждения бухгалтера"
          : selectedLead
            ? `Продажа добавлена · #${selectedLead.lead_id}`
            : "Продажа добавлена без привязки к клиенту",
      );
      setSaleForm({
        plan_item_id: "",
        manager_user_id: isManager && meQuery.data?.id ? String(meQuery.data.id) : "",
        stream_no: "",
        group_no: "",
        client_name: "",
        client_phone: "",
        service_amount: "",
        paid_amount: "",
        first_paid_at: "",
        note: "",
      });
      setSelectedLead(null);
      setLeadFromContext(false);
      clearAfterWonSaleStash();
      if (saleFormParam === "1" || leadIdParam) {
        const next = new URLSearchParams(searchParams);
        next.delete("sale_form");
        next.delete("lead_id");
        navigate(`${location.pathname}?${next.toString()}`, { replace: true, state: null });
      }
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-manual-sales"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-sales-report"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-debtors"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-payment-journal"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-company-report"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-program-requests"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const dismissRequestMutation = useMutation({
    mutationFn: (id: number) =>
      apiFetch(`/api/sales-kpi/program-requests/${id}/dismiss`, { method: "POST" }),
    onSuccess: () => {
      toast.success("Заявка снята");
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-program-requests"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  function fillFromCuratorRequest(req: {
    lead_id: number | null;
    program_kind: string;
    program_label: string;
    patient_name: string;
    patient_phone: string;
    manager_user_id?: number | null;
    manager_name?: string | null;
  }) {
    const item = (planQuery.data?.items ?? [])
      .filter((it) => it.source_type === "manual" || it.source_type === "direction")
      .find((it) => {
        const n = it.name.toLowerCase();
        if (req.program_kind === "protocol") return n.includes("протокол");
        return n.includes("курс") && !n.includes("15");
      });
    if (req.lead_id) {
      setSelectedLead({
        lead_id: req.lead_id,
        name: req.patient_name,
        phone: req.patient_phone,
        manager_name: req.manager_name,
      });
      setLeadFromContext(true);
    } else {
      setSelectedLead(null);
      setLeadFromContext(false);
    }
    setSaleFormOpen(true);
    setSaleForm((s) => ({
      ...s,
      client_name: req.patient_name,
      client_phone: req.patient_phone,
      plan_item_id: item ? String(item.id) : s.plan_item_id,
      manager_user_id: req.manager_user_id ? String(req.manager_user_id) : s.manager_user_id,
    }));
  }

  const changeSaleManager = useMutation({
    mutationFn: async (body: { id: number; managerId?: number; useLead?: boolean }) => {
      await apiFetch<SalesKpiManualSale>(`/api/sales-kpi/manual-sales/${body.id}/manager`, {
        method: "PATCH",
        body: JSON.stringify({
          manager_user_id: body.managerId ?? null,
          use_lead_manager: Boolean(body.useLead),
        }),
      });
    },
    onSuccess: () => {
      toast.success("Менеджер сменён в продаже и в карточке CRM (если связана).");
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-manual-sales"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-service-earnings"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-sales-report"] });
      void queryClient.invalidateQueries({ queryKey: ["leads"] });
      void queryClient.invalidateQueries({ queryKey: ["lead"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const changeSaleFlow = useMutation({
    mutationFn: async (body: { id: number; groupNo: number; streamNo: number }) => {
      await apiFetch<SalesKpiManualSale>(`/api/sales-kpi/manual-sales/${body.id}/flow`, {
        method: "PATCH",
        body: JSON.stringify({
          group_no: body.groupNo,
          stream_no: body.streamNo,
        }),
      });
    },
    onSuccess: () => {
      toast.success("Поток сохранён");
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-manual-sales"] });
      void queryClient.invalidateQueries({ queryKey: ["curator-journal"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const changeSalePlanItem = useMutation({
    mutationFn: async (body: { id: number; planItemId: number }) => {
      await apiFetch<SalesKpiManualSale>(`/api/sales-kpi/manual-sales/${body.id}/plan-item`, {
        method: "PATCH",
        body: JSON.stringify({ plan_item_id: body.planItemId }),
      });
    },
    onSuccess: () => {
      toast.success("Тип продажи сохранён");
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-manual-sales"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-sales-report"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-service-earnings"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-debtors"] });
      void queryClient.invalidateQueries({ queryKey: ["curator-journal"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const payMutation = useMutation({
    mutationFn: async ({ id, add, paid_at }: { id: number; add: number; paid_at: string }) => {
      await apiFetch<SalesKpiManualSale>(`/api/sales-kpi/manual-sales/${id}/payment`, {
        method: "PATCH",
        body: JSON.stringify({ add_amount: add, paid_at: paid_at || todayYmd() }),
      });
    },
    onSuccess: () => {
      toast.success(isManager ? "Доплата ждёт подтверждения бухгалтера" : "Доплата записана в журнал");
      setPayDraft({});
      setPayDates({});
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-manual-sales"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-sales-report"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-debtors"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-payment-journal"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-company-report"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const adjustPaidMutation = useMutation({
    mutationFn: async (body: { id: number; mode: "set" | "subtract"; amount: number; reason: string }) => {
      await apiFetch<SalesKpiManualSale>(`/api/sales-kpi/manual-sales/${body.id}/paid`, {
        method: "PATCH",
        body: JSON.stringify({ mode: body.mode, amount: body.amount, reason: body.reason }),
      });
    },
    onSuccess: () => {
      toast.success("Оплата исправлена. Запись есть в аудите.");
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-manual-sales"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-debtors"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-payment-journal"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-sales-report"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-company-report"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-service-earnings"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const adjustServiceAmountMutation = useMutation({
    mutationFn: async (body: { id: number; service_amount: number; reason: string }) => {
      await apiFetch<SalesKpiManualSale>(`/api/sales-kpi/manual-sales/${body.id}/service-amount`, {
        method: "PATCH",
        body: JSON.stringify({ service_amount: body.service_amount, reason: body.reason }),
      });
    },
    onSuccess: () => {
      toast.success("Стоимость сохранена. Запись есть в аудите.");
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-manual-sales"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-debtors"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-sales-report"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-company-report"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-service-earnings"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const confirmPayMutation = useMutation({
    mutationFn: async ({
      saleId,
      paymentId,
      confirmed,
    }: {
      saleId: number;
      paymentId: number;
      confirmed: boolean;
    }) => {
      await apiFetch<SalesKpiManualSale>(`/api/sales-kpi/manual-sales/${saleId}/payments/${paymentId}/confirm`, {
        method: "POST",
        body: JSON.stringify({ confirmed }),
      });
    },
    onSuccess: (_data, vars) => {
      toast.success(vars.confirmed ? "Оплата подтверждена" : "Отмечено: оплаты не было");
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-manual-sales"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-sales-report"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-debtors"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-payment-journal"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-company-report"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const returnMutation = useMutation({
    mutationFn: async (id: number) => {
      await apiFetch<SalesKpiManualSale>(`/api/sales-kpi/manual-sales/${id}/return`, {
        method: "POST",
        body: JSON.stringify({}),
      });
    },
    onSuccess: () => {
      toast.success("Возврат отмечен — снято с KPI");
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-manual-sales"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-sales-report"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-debtors"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-payment-journal"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const closeSaleMutation = useMutation({
    mutationFn: async ({
      id,
      status,
      reason,
    }: {
      id: number;
      status: "refused" | "completed";
      reason: string;
    }) => {
      await apiFetch<SalesKpiManualSale>(`/api/sales-kpi/manual-sales/${id}/status`, {
        method: "PATCH",
        body: JSON.stringify({ status, reason }),
      });
    },
    onSuccess: (_data, vars) => {
      toast.success(vars.status === "refused" ? "Статус: отказ" : "Статус: завершён");
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-manual-sales"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-sales-report"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-debtors"] });
      void queryClient.invalidateQueries({ queryKey: ["sales-kpi-payment-journal"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const [saleStatusModal, setSaleStatusModal] = useState<null | {
    id: number;
    status: "refused" | "completed";
  }>(null);

  function askCloseSale(id: number, status: "refused" | "completed") {
    setSaleStatusModal({ id, status });
  }

  if (role === "expert" || role === "finance_analyst" || role === "administrator") {
    return <AccessDenied message="Раздел KPI недоступен для вашей роли." />;
  }

  const tabs: { id: TabId; label: string; shortLabel: string; show: boolean }[] = [
    {
      id: "sales",
      label: "Продажи",
      shortLabel: "Продажи",
      show: kpiOps && !isCurator,
    },
    { id: "manual", label: "Пакеты / услуги", shortLabel: "Пакеты", show: kpiOps },
    {
      id: "debtors",
      label: isCurator ? "Дебиторка пакетов" : "Дебиторка",
      shortLabel: "Долги",
      show: isAdminOrOwner || isCurator || isAccountant,
    },
    { id: "company", label: "Отчёт компании", shortLabel: "Отчёт", show: isOwner },
  ];

  /** Продукты для «Добавить продажу»: и manual, и direction (CRM-DN сид). */
  const manualPlanItems = (planQuery.data?.items ?? []).filter(
    (x) => x.source_type === "manual" || x.source_type === "direction",
  );
  const managers = planQuery.data?.managers ?? [];

  const filteredJournal = useMemo(() => {
    const rows = paymentJournalQuery.data ?? [];
    const q = journalSearch.trim().toLowerCase();
    if (!q) return rows;
    return rows.filter((r) =>
      [r.client_name, r.client_phone, r.plan_item_name, r.manager_name, r.recorded_by_name, r.note, String(r.amount)]
        .filter(Boolean)
        .join(" ")
        .toLowerCase()
        .includes(q),
    );
  }, [paymentJournalQuery.data, journalSearch]);

  const filteredManualSales = useMemo(() => {
    let rows = manualQuery.data ?? [];
    // CRM-DN: протоколы скрыты из списка продаж пакетов.
    rows = rows.filter((s) => saleProductKind(s.plan_item_name) !== "protocol");
    if (saleProductFilter !== "all") {
      rows = rows.filter((s) => saleProductKind(s.plan_item_name) === saleProductFilter);
    }
    if (!listQuery.trim()) return rows;
    return rows.filter((s) =>
      matchesKpiListQuery(listQuery, [
        s.client_name,
        s.client_phone,
        s.manager_name,
        s.plan_item_name,
        groupLabel(s.group_no),
        streamLabel(s.stream_no),
        s.group_no,
        s.stream_no,
        s.note,
      ]),
    );
  }, [manualQuery.data, listQuery, saleProductFilter]);

  const pendingPayConfirms = useMemo(() => {
    const rows: Array<{
      sale: SalesKpiManualSale;
      payment: SalesKpiManualSalePayment;
    }> = [];
    for (const sale of manualQuery.data ?? []) {
      for (const p of sale.payments ?? []) {
        if ((p.confirmation ?? "confirmed") === "pending") {
          rows.push({ sale, payment: p });
        }
      }
    }
    return rows;
  }, [manualQuery.data]);
  const pendingPayConfirmCount = pendingPayConfirms.length;

  useEffect(() => {
    if (pendingPayConfirmCount === 0) setPendingConfirmOpen(false);
  }, [pendingPayConfirmCount]);

  const debtorManagers = useMemo(() => {
    const counts = new Map<string, number>();
    for (const row of debtorsQuery.data?.rows ?? []) {
      const name = row.manager_name?.trim() || "Без менеджера";
      counts.set(name, (counts.get(name) ?? 0) + 1);
    }
    return [...counts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], "ru"));
  }, [debtorsQuery.data?.rows]);

  const filteredDebtors = useMemo(() => {
    let rows = debtorsQuery.data?.rows ?? [];
    if (debtorManager) {
      rows = rows.filter((r) => (r.manager_name?.trim() || "Без менеджера") === debtorManager);
    }
    if (!listQuery.trim()) return rows;
    return rows.filter((r) =>
      matchesKpiListQuery(listQuery, [
        r.client_name,
        r.client_phone,
        r.manager_name,
        r.indicator_name,
        r.comment,
        r.source === "booking" ? "запись" : "курс",
      ]),
    );
  }, [debtorManager, debtorsQuery.data?.rows, listQuery]);

  const clinicToday = clinicTodayYmd();
  const callTodayCount = filteredDebtors.filter((r) => Boolean(r.promised_on) && (r.promised_on as string) <= clinicToday).length;
  const debtorCourseTotal = filteredDebtors.reduce((sum, r) => sum + num(r.service_amount), 0);
  const debtorPriceTotal = filteredDebtors.reduce((sum, r) => sum + num(r.debt_amount), 0);
  const debtorsScoped = Boolean(listQuery.trim() || debtorManager);
  const visibleTabs = tabs.filter((t) => t.show);

  return (
    <div
      className={[
        "sales-space-page mo-print-doc mo-print-wide relative mx-auto w-full max-w-none space-y-2 sm:space-y-5",
        tab === "plan" && isOwner ? "pb-[6.5rem]" : "pb-10 sm:pb-14",
      ].join(" ")}
    >
      <PrintMasthead
        title={tab === "debtors" ? "Дебиторка" : "KPI продаж"}
        meta={[
          tab === "debtors" ? "" : tab === "plan" ? "Услуги" : visibleTabs.find((t) => t.id === tab)?.label,
          printMonthLabel(yearMonth),
          tab === "debtors"
            ? `стоимость курсов ${formatMoney(debtorCourseTotal)} · дебиторка ${formatMoney(debtorPriceTotal)}`
            : "",
        ]
          .filter(Boolean)
          .join(" · ")}
      />
      <header className="print-screen-only mo-admin-page-head !border-b-0 pb-0 sm:border-b sm:pb-3">
        <PageHeader
          className="mb-0"
          title="KPI продаж"
          description="У каждой услуги свой процент. Заработок — этот процент от суммы, которую менеджер привёл по ней."
          actions={
            <>
              {isOwner ? (
                <button
                  type="button"
                  className={[
                    "journal-icon-btn print-hide inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border border-[var(--mo-border-strong)] bg-[var(--mo-surface-elevated)] text-[var(--mo-text)]",
                    tab === "plan" ? "ring-2 ring-[var(--mo-accent)] border-transparent" : "",
                  ]
                    .filter(Boolean)
                    .join(" ")}
                  aria-label="Услуги"
                  title="Услуги"
                  aria-pressed={tab === "plan"}
                  onClick={() => setTab("plan")}
                >
                  <Settings className="h-5 w-5" />
                  <span className="journal-icon-btn__tip" role="tooltip">
                    Услуги
                  </span>
                </button>
              ) : null}
              <PrintButton />
            </>
          }
        />
      </header>

      <section className="kpi-toolbar grid grid-cols-2 gap-1.5 rounded-xl border border-[var(--mo-border)] bg-[var(--mo-surface-elevated)] px-2 py-1.5 sm:grid-cols-[minmax(0,10.5rem)_minmax(0,1fr)_minmax(0,12rem)] sm:gap-2 sm:rounded-2xl sm:px-2.5 sm:py-2">
        <label className="order-1 flex min-w-0 flex-col gap-0.5 text-[10px] font-medium leading-tight mo-muted sm:text-[11px]">
          Месяц
          <MonthYearPicker compact value={yearMonth} onChange={setYearMonth} className="kpi-toolbar__control" />
        </label>
        <label className="order-3 col-span-2 flex min-w-0 flex-col gap-0.5 text-[10px] font-medium leading-tight mo-muted sm:order-2 sm:col-span-1 sm:text-[11px]">
          Поиск
          <input
            type="search"
            value={listQuery}
            onChange={(e) => setListQuery(e.target.value)}
            placeholder="ФИО, телефон, поток, менеджер"
            className="mo-input kpi-toolbar__control min-w-0"
            autoComplete="off"
          />
        </label>
        <label className="order-2 flex min-w-0 flex-col gap-0.5 text-[10px] font-medium leading-tight mo-muted sm:order-3 sm:text-[11px]">
          Воронка
          <select
            value={pipelineId ?? ""}
            onChange={(e) => setPipelineId(Number(e.target.value) || null)}
            className="mo-input kpi-toolbar__control truncate"
          >
            {(pipelinesQuery.data ?? []).map((p) => (
              <option key={p.id} value={p.id}>
                {pipelineDisplayName(p.name)}
              </option>
            ))}
          </select>
        </label>
      </section>

      <div className="kpi-tabs" role="tablist" aria-label="Разделы KPI">
        {visibleTabs.map((t) => {
          const active = tab === t.id;
          return (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={active}
              aria-label={t.label}
              onClick={() => setTab(t.id)}
              className={active ? "kpi-tabs__btn is-active" : "kpi-tabs__btn"}
            >
              <span className="kpi-tabs__label kpi-tabs__label--full">{t.label}</span>
              <span className="kpi-tabs__label kpi-tabs__label--short">{t.shortLabel}</span>
            </button>
          );
        })}
          </div>

      {tab === "plan" && isOwner ? (
        <section className="mo-section space-y-3 p-3 sm:space-y-4 sm:p-4">
          <div className="flex items-start justify-between gap-3">
            <div className="min-w-0">
              <h2 className="text-base font-semibold text-[var(--mo-text)] sm:text-lg">Услуги</h2>
              <p className="mt-1 text-sm lux-caption">
                Название и процент правятся для выбранного месяца. Пустой процент — ноль.
                По названию считается, с какой услуги берётся сумма.
              </p>
            </div>
            <button
              type="button"
              onClick={() => saveRatesMutation.mutate()}
              disabled={saveRatesMutation.isPending}
              className="btn-primary shrink-0 text-sm disabled:opacity-50"
            >
              {saveRatesMutation.isPending ? "Сохранение…" : "Сохранить"}
            </button>
          </div>
          {ratesQuery.isLoading ? <p className="text-sm lux-caption">Загрузка услуг…</p> : null}
          {ratesQuery.isError ? (
            <p className="text-sm text-red-300">{(ratesQuery.error as Error).message}</p>
          ) : null}
          {!ratesQuery.isLoading &&
          (ratesQuery.data?.items.length ?? 0) === 0 &&
          newServiceRows.length === 0 ? (
            <p className="text-sm lux-caption">В этой воронке нет услуг — добавьте продукт вручную.</p>
          ) : null}
          {(ratesQuery.data?.items.length ?? 0) > 0 || newServiceRows.length > 0 ? (
            <p className="text-[11px] font-medium mo-muted">Название, под ним процент</p>
          ) : null}
          <div className="kpi-rate-row">
            {(ratesQuery.data?.items ?? []).map((row) => (
              <div key={row.service_key} className="flex min-w-0 flex-col gap-1 text-sm">
                <input
                  type="text"
                  className="mo-input"
                  aria-label={`Название услуги: ${row.name}`}
                  value={nameDraft[row.service_key] ?? row.name}
                  onChange={(e) =>
                    setNameDraft((prev) => ({ ...prev, [row.service_key]: e.target.value }))
                  }
                  placeholder="Название"
                  autoComplete="off"
                />
                <input
                  type="text"
                  inputMode="decimal"
                  className="mo-input"
                  aria-label={`Процент менеджера: ${nameDraft[row.service_key] || row.name}`}
                  value={rateDraft[row.service_key] ?? ""}
                  onChange={(e) =>
                    setRateDraft((prev) => ({ ...prev, [row.service_key]: e.target.value }))
                  }
                  placeholder="%"
                  autoComplete="off"
                />
              </div>
            ))}
            {newServiceRows.map((row) => (
              <div key={row.key} className="flex min-w-0 flex-col gap-1 text-sm">
                <input
                  type="text"
                  className="mo-input"
                  aria-label="Название нового продукта"
                  value={nameDraft[row.key] ?? row.name}
                  onChange={(e) =>
                    setNameDraft((prev) => ({ ...prev, [row.key]: e.target.value }))
                  }
                  placeholder="Новый продукт"
                  autoComplete="off"
                />
                <div className="flex items-center gap-1">
                  <input
                    type="text"
                    inputMode="decimal"
                    className="mo-input min-w-0 flex-1"
                    aria-label="Процент нового продукта"
                    value={rateDraft[row.key] ?? row.percent}
                    onChange={(e) =>
                      setRateDraft((prev) => ({ ...prev, [row.key]: e.target.value }))
                    }
                    placeholder="%"
                    autoComplete="off"
                  />
                  <button
                    type="button"
                    className="btn-secondary shrink-0 px-2 py-1 text-xs"
                    title="Убрать"
                    onClick={() => {
                      setNewServiceRows((rows) => rows.filter((r) => r.key !== row.key));
                      setNameDraft((prev) => {
                        const next = { ...prev };
                        delete next[row.key];
                        return next;
                      });
                      setRateDraft((prev) => {
                        const next = { ...prev };
                        delete next[row.key];
                        return next;
                      });
                    }}
                  >
                    ×
                  </button>
                </div>
              </div>
            ))}
          </div>
          <button type="button" className="btn-secondary text-sm" onClick={addManualServiceRow}>
            + Добавить продукт
          </button>
        </section>
      ) : null}

      {tab === "sales" ? (
        <SalesReportSection
          data={earningsQuery.data}
          loading={earningsQuery.isLoading}
          error={earningsQuery.error as Error | null}
          listQuery={listQuery}
          pipelineId={pipelineId}
          yearMonth={yearMonth}
        />
      ) : null}

      {tab === "company" && isOwner ? (
        <CompanyReportSection
          data={companyQuery.data}
          loading={companyQuery.isLoading}
          error={companyQuery.error as Error | null}
          hideBookingExperts={salesSpace}
        />
      ) : null}

      {tab === "manual" && kpiOps ? (
        <>
        <section className="mo-section space-y-3 p-3 sm:space-y-4 sm:p-4">
          <div>
            <h2 className="text-base font-semibold text-[var(--mo-text)] sm:text-lg">Пакеты и продажи услуг</h2>
            {!manualQuery.isLoading ? (
              <p className="mt-1 text-sm tabular-nums text-[var(--mo-text)]" aria-live="polite">
                Продаж: <span className="font-semibold">{filteredManualSales.length}</span>
                {listQuery.trim() || saleProductFilter !== "all" ? (
                  <span className="mo-muted">
                    {" "}
                    · в фильтре
                    {(manualQuery.data?.length ?? 0) !== filteredManualSales.length
                      ? ` (из ${manualQuery.data?.length ?? 0})`
                      : ""}
                  </span>
                ) : null}
              </p>
            ) : null}
            {isManager ? (
              <p className="kpi-confirm-notice" role="status">
                Доплата после OK — на подтверждение бухгалтеру.
              </p>
            ) : canConfirmPay && pendingPayConfirmCount > 0 ? (
              <button
                type="button"
                className={[
                  "kpi-confirm-notice is-urgent is-button",
                  pendingConfirmOpen ? "is-open" : "",
                ]
                  .filter(Boolean)
                  .join(" ")}
                aria-expanded={pendingConfirmOpen}
                onClick={() => setPendingConfirmOpen((v) => !v)}
              >
                Ждёт подтверждения: {pendingPayConfirmCount}
              </button>
            ) : pendingPayConfirmCount > 0 ? (
              <p className="kpi-confirm-notice" role="status">
                Ждёт подтверждения бухгалтера: {pendingPayConfirmCount}
              </p>
            ) : null}
            {pendingConfirmOpen && pendingPayConfirmCount > 0 && canConfirmPay ? (
              <ul className="kpi-confirm-queue">
                {pendingPayConfirms.map(({ sale, payment }) => (
                  <li key={`${sale.id}-${payment.id}`} className="kpi-confirm-queue__row">
                    <div className="min-w-0">
                      <p className="truncate text-sm font-medium text-[var(--mo-text)]">{sale.client_name}</p>
                      <p className="text-[11px] tabular-nums mo-muted">
                        {formatMoney(num(payment.amount))}
                        {sale.client_phone ? ` · ${sale.client_phone}` : ""}
                        {sale.manager_name ? ` · ${sale.manager_name}` : ""}
                        {payment.paid_at ? ` · ${String(payment.paid_at).slice(0, 10)}` : ""}
                      </p>
                    </div>
                    <span className="flex shrink-0 flex-nowrap gap-1">
                      <button
                        type="button"
                        className="btn-primary px-2.5 py-1 text-[11px]"
                        disabled={confirmPayMutation.isPending}
                        onClick={() =>
                          confirmPayMutation.mutate({
                            saleId: sale.id,
                            paymentId: payment.id,
                            confirmed: true,
                          })
                        }
                      >
                        Оплата прошла
                      </button>
                      <button
                        type="button"
                        className="btn-secondary px-2.5 py-1 text-[11px]"
                        disabled={confirmPayMutation.isPending}
                        onClick={() =>
                          confirmPayMutation.mutate({
                            saleId: sale.id,
                            paymentId: payment.id,
                            confirmed: false,
                          })
                        }
                      >
                        Оплаты не было
                      </button>
                    </span>
                  </li>
                ))}
              </ul>
            ) : null}
          </div>

          {(programRequestsQuery.data ?? []).length > 0 ? (
            <div className="space-y-2 rounded-xl border border-[var(--mo-border)] p-3">
              <p className="text-sm font-semibold text-[var(--mo-text)]">От куратора — подтвердить и принять оплату</p>
              {isManager ? null : (
                <p className="text-[11px] mo-muted">
                  Можно заполнить заявку самим. Если её уже заполнил менеджер — подтвердите оплату.
                </p>
              )}
              <ul className="space-y-2">
                {(programRequestsQuery.data ?? []).map((req) => (
                  <li
                    key={req.id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--mo-border)] px-3 py-2"
                  >
                    <div className="min-w-0">
                      <p className="truncate text-sm font-medium">{req.patient_name}</p>
                      <p className="text-[11px] tabular-nums mo-muted">
                        {req.patient_phone || "—"}
                        {req.lead_id ? ` · #${req.lead_id}` : ""} · {req.program_label}
                        {req.manager_name ? ` · ${req.manager_name}` : ""}
                      </p>
                    </div>
                    <div className="flex gap-2">
                      <button
                        type="button"
                        className="btn-primary px-3 py-1.5 text-xs"
                        onClick={() => fillFromCuratorRequest(req)}
                      >
                        {isManager ? "Заполнить" : "В форму"}
                      </button>
                      <button
                        type="button"
                        className="btn-secondary px-3 py-1.5 text-xs"
                        disabled={dismissRequestMutation.isPending}
                        onClick={() => dismissRequestMutation.mutate(req.id)}
                      >
                        Не продаём
                      </button>
                    </div>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}

          <div ref={saleFormAnchorRef} className="flex flex-wrap gap-2 scroll-mt-20">
            <button
              type="button"
              className="btn-primary min-h-12 w-full text-base disabled:opacity-50 sm:min-h-0 sm:w-auto sm:text-sm"
              disabled={saleFormOpen && (createSaleMutation.isPending || manualPlanItems.length === 0)}
              onClick={() => {
                if (!saleFormOpen) {
                  setSaleFormOpen(true);
                  return;
                }
                createSaleMutation.mutate();
              }}
            >
              Добавить продажу
            </button>
            {saleFormOpen ? (
              <button
                type="button"
                className="btn-secondary min-h-12 w-full text-base sm:min-h-0 sm:w-auto sm:text-sm"
                onClick={() => {
                  setSaleFormOpen(false);
                  clearAfterWonSaleStash();
                  if (saleFormParam === "1" || leadIdParam) {
                    const next = new URLSearchParams(searchParams);
                    next.delete("sale_form");
                    next.delete("lead_id");
                    navigate(`${location.pathname}?${next.toString()}`, {
                      replace: true,
                      state: null,
                    });
                  }
                }}
              >
                Скрыть
              </button>
            ) : null}
            {isManager ? null : (
              <button
                type="button"
                className="btn-secondary min-h-12 w-full text-base sm:min-h-0 sm:w-auto sm:text-sm"
                onClick={() => setJournalOpen(true)}
              >
                Журнал платежей
              </button>
      )}
    </div>

          {saleFormOpen && manualPlanItems.length === 0 ? (
            <p className="text-sm text-amber-700 dark:text-amber-200">
              {planQuery.isLoading
                ? "Загружаем продукты плана…"
                : isAccountant
                  ? "В плане на этот месяц нет продуктов. Попросите владельца добавить их во вкладке «Пакеты / услуги»."
                  : "Нет продуктов плана (Консультация, Интенсив, Курс). Откройте «Пакеты / услуги» или обновите страницу после деплоя."}
            </p>
          ) : saleFormOpen ? (
            <div className="kpi-sale-form grid max-w-5xl grid-cols-1 gap-y-1.5">
              <KpiLeadPicker
                selected={selectedLead}
                lockedFromContext={leadFromContext}
                onSelect={(lead) => {
                  setSelectedLead(lead);
                  setLeadFromContext(false);
                  if (lead) {
                    setSaleForm((s) => ({
                      ...s,
                      client_name: lead.name || s.client_name,
                      client_phone: (lead.phone || "").trim() || s.client_phone,
                    }));
                  }
                }}
              />
              {/* 1 ряд: ФИО · номер · продукт (поток убран) */}
              <div className="kpi-sale-form__row grid grid-cols-1 gap-x-2 gap-y-1.5 sm:grid-cols-3">
                <label className="flex flex-col gap-0.5 text-[11px] mo-muted">
                  Клиент
                  <input
                    className="mo-input !min-h-11 text-base sm:!min-h-0 sm:text-sm"
                    value={saleForm.client_name}
                    placeholder="ФИО"
                    onChange={(e) => {
                      const value = e.target.value;
                      setSaleForm((s) => ({ ...s, client_name: value }));
                      setSelectedLead((cur) =>
                        cur && value.trim() && value.trim() !== cur.name ? null : cur,
                      );
                      setLeadFromContext(false);
                    }}
                  />
                </label>
                <label className="flex flex-col gap-0.5 text-[11px] mo-muted">
                  Телефон
                  <input
                    className="mo-input !min-h-11 text-base sm:!min-h-0 sm:text-sm"
                    inputMode="tel"
                    value={saleForm.client_phone}
                    placeholder="Номер"
                    onChange={(e) => {
                      const value = e.target.value;
                      setSaleForm((s) => ({ ...s, client_phone: value }));
                      setSelectedLead((cur) => {
                        if (!cur) return null;
                        const typed = value.replace(/\D/g, "").slice(-9);
                        const saved = (cur.phone || "").replace(/\D/g, "").slice(-9);
                        if (typed.length >= 4 && saved && typed !== saved) return null;
                        return cur;
                      });
                      setLeadFromContext(false);
                    }}
                  />
                </label>
                <label className="flex flex-col gap-0.5 text-[11px] mo-muted">
                  Продукт
                  <select
                    className="mo-input !min-h-11 text-base sm:!min-h-0 sm:text-sm"
                    value={saleForm.plan_item_id}
                    onChange={(e) => setSaleForm((s) => ({ ...s, plan_item_id: e.target.value }))}
                  >
                    <option value="">—</option>
                    {manualPlanItems.map((it) => (
                      <option key={it.id} value={it.id}>
                        {it.name}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              {/* 2 ряд: менеджер · стоимость · оплата · дата */}
              <div className="kpi-sale-form__row grid grid-cols-2 gap-x-2 gap-y-1.5 sm:grid-cols-4">
                <label className="col-span-2 flex flex-col gap-0.5 text-[11px] mo-muted sm:col-span-1">
                  Менеджер
                  <select
                    className="mo-input !min-h-11 text-base sm:!min-h-0 sm:text-sm"
                    value={saleForm.manager_user_id}
                    disabled={isManager}
                    onChange={(e) => setSaleForm((s) => ({ ...s, manager_user_id: e.target.value }))}
                  >
                    <option value="">—</option>
                    {managers.map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.name}
                      </option>
                    ))}
                    {isManager &&
                    meQuery.data?.id &&
                    !managers.some((m) => m.id === meQuery.data?.id) ? (
                      <option value={meQuery.data.id}>{meQuery.data.full_name || "Вы"}</option>
                    ) : null}
                  </select>
                </label>
                <label className="flex flex-col gap-0.5 text-[11px] mo-muted">
                  Стоимость
                  <input
                    type="number"
                    min={0}
                    inputMode="decimal"
                    className="mo-input !min-h-11 text-base sm:!min-h-0 sm:text-sm"
                    value={saleForm.service_amount}
                    onChange={(e) => setSaleForm((s) => ({ ...s, service_amount: e.target.value }))}
                  />
                </label>
                <label className="flex flex-col gap-0.5 text-[11px] mo-muted">
                  Оплата
                  <input
                    type="number"
                    min={0}
                    inputMode="decimal"
                    className="mo-input !min-h-11 text-base sm:!min-h-0 sm:text-sm"
                    value={saleForm.paid_amount}
                    onChange={(e) => setSaleForm((s) => ({ ...s, paid_amount: e.target.value }))}
                  />
                </label>
                <label className="col-span-2 flex flex-col gap-0.5 text-[11px] mo-muted sm:col-span-1">
                  Дата
                  <DateField
                    value={saleForm.first_paid_at}
                    onChange={(v) => setSaleForm((s) => ({ ...s, first_paid_at: v }))}
                    aria-label="Дата первого платежа"
                  />
                </label>
              </div>
              {isManager ? null : (
                <p className="text-[10px] leading-snug mo-muted">
                  пусто → сегодня; выручка по месяцу даты. Доплату позже — из карточки продажи.
                </p>
              )}
              <label className="flex flex-col gap-0.5 text-[11px] mo-muted">
                Комментарий
                <input
                  className="mo-input !min-h-11 text-base sm:!min-h-0 sm:text-sm"
                  value={saleForm.note}
                  onChange={(e) => setSaleForm((s) => ({ ...s, note: e.target.value }))}
                />
              </label>
            </div>
          ) : null}

          {journalOpen && typeof document !== "undefined"
            ? createPortal(
                <div
                  className="print-sheet-backdrop fixed inset-0 z-[80] flex items-end justify-center bg-black/45 p-0 sm:items-center sm:p-4"
                  onClick={() => setJournalOpen(false)}
                >
                  <div
                    className="print-sheet mo-print-doc mo-print-wide flex max-h-[94dvh] w-full max-w-5xl flex-col overflow-hidden rounded-t-2xl border border-[var(--mo-border)] bg-[var(--mo-surface-elevated)] shadow-2xl sm:rounded-2xl"
                    role="dialog"
                    aria-modal
                    aria-label="Журнал платежей"
                    onClick={(e) => e.stopPropagation()}
                  >
                    <PrintMasthead title="Журнал платежей" meta={printMonthLabel(yearMonth)} />
                    <header className="print-screen-only flex items-start justify-between gap-3 border-b border-[var(--mo-border)] px-4 py-3">
                      <div>
                        <h2 className="text-base font-semibold text-[var(--mo-text)] sm:text-lg">Журнал платежей</h2>
                        <p className="mt-0.5 text-xs mo-muted">Когда, кто внёс и сколько.</p>
                      </div>
                      <div className="flex items-center gap-2 print-hide">
                        <PrintButton />
                        <button
                          type="button"
                          className="btn-secondary min-h-11 px-3 text-sm"
                          onClick={() => setJournalOpen(false)}
                        >
                          Закрыть
                        </button>
                      </div>
                    </header>
                    <div className="print-screen-only border-b border-[var(--mo-border)] px-4 py-3">
                      <label className="flex flex-col gap-1 text-[11px] mo-muted sm:text-sm">
                        Поиск
                        <input
                          className="mo-input !min-h-11 text-base sm:!min-h-0 sm:text-sm"
                          value={journalSearch}
                          placeholder="Имя, телефон, кто внёс, сумма"
                          onChange={(e) => setJournalSearch(e.target.value)}
                          autoFocus
                        />
                      </label>
                    </div>
                    <div className="min-h-0 flex-1 overflow-auto px-4 py-3">
                      <ul className="space-y-2 sm:hidden">
                        {filteredJournal.map((r) => (
                          <li
                            key={`${r.sale_id}-${r.payment_id ?? "first"}-${r.paid_at}`}
                            className="rounded-xl border border-[var(--mo-border)] px-3 py-2"
                          >
                            <div className="flex items-start justify-between gap-2">
                              <p className="truncate text-sm font-semibold text-[var(--mo-text)]">{r.client_name}</p>
                              <span className="shrink-0 text-sm font-semibold tabular-nums">{formatMoney(num(r.amount))}</span>
                            </div>
                            <p className="text-[11px] text-[var(--mo-text-muted)]">
                              {formatSaleDt(r.paid_at)} · {r.plan_item_name}
                              {r.is_first ? " · первый" : " · доплата"}
                            </p>
                            <p className="text-[11px] text-[var(--mo-text-muted)]">
                              Внёс: {r.recorded_by_name || "—"} · менеджер {r.manager_name}
                            </p>
                          </li>
                        ))}
                      </ul>
                      <div className="hidden overflow-x-auto sm:block">
                        <table className="kpi-data-table min-w-[760px] text-sm">
        <thead>
                            <tr>
                              <th>Дата</th>
                              <th>Клиент</th>
                              <th>Услуга</th>
                              <th>Сумма</th>
                              <th>Кто внёс</th>
                              <th>Менеджер</th>
                            </tr>
                          </thead>
                          <tbody>
                            {filteredJournal.map((r) => (
                              <tr key={`${r.sale_id}-${r.payment_id ?? "first"}-${r.paid_at}`}>
                                <td className="whitespace-nowrap tabular-nums">{formatSaleDt(r.paid_at)}</td>
                                <td className="font-medium">{r.client_name}</td>
                                <td>
                                  {r.plan_item_name}
                                  <span className="ml-1 text-[11px] text-[var(--mo-text-muted)]">
                                    {r.is_first ? "первый" : "доплата"}
                                  </span>
                                </td>
                                <td className="tabular-nums whitespace-nowrap">{formatMoney(num(r.amount))}</td>
                                <td>{r.recorded_by_name || "—"}</td>
                                <td>{r.manager_name}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                      {paymentJournalQuery.isLoading ? <p className="text-sm lux-caption">Загрузка журнала…</p> : null}
                      {!paymentJournalQuery.isLoading && filteredJournal.length === 0 ? (
                        <p className="text-sm lux-caption">В журнале ничего не найдено.</p>
                      ) : null}
                    </div>
                    <PrintSign />
                  </div>
                </div>,
                document.body,
              )
            : null}

          <div className="flex flex-wrap gap-1.5 pt-1">
            {(
              [
                ["all", "Все"],
                ["course", "Пакеты"],
              ] as const
            ).map(([id, label]) => (
              <button
                key={id}
                type="button"
                className={["debtor-chip", saleProductFilter === id ? "is-on" : ""].filter(Boolean).join(" ")}
                onClick={() => setSaleProductFilter(id)}
              >
                {label}
              </button>
            ))}
          </div>

          <ul className="space-y-2 pt-1 sm:hidden">
            {filteredManualSales.map((s, idx) => (
              <li key={s.id} className="kpi-sale-card">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <button
                      type="button"
                      className="truncate text-sm font-semibold text-[var(--mo-text)] underline-offset-2 hover:underline"
                      onClick={() => setPatientCard(manualSaleToPatientCard(s))}
                    >
                      <span className="kpi-row-num mr-2 inline-block w-5 text-right tabular-nums mo-muted font-normal">
                        {idx + 1}
                      </span>
                      {s.client_name}
                    </button>
                    {canEditSaleMeta ? (
                      <select
                        className="mo-input mt-1 max-w-full text-[11px]"
                        aria-label={`Тип продажи ${s.client_name}`}
                        title="Сменить продукт / услугу"
                        value={s.plan_item_id}
                        disabled={changeSalePlanItem.isPending}
                        onChange={(e) => {
                          const next = Number(e.target.value);
                          if (!next || next === s.plan_item_id) return;
                          changeSalePlanItem.mutate({ id: s.id, planItemId: next });
                        }}
                      >
                        {manualPlanItems.map((it) => (
                          <option key={it.id} value={it.id}>
                            {it.name}
                          </option>
                        ))}
                        {!manualPlanItems.some((it) => it.id === s.plan_item_id) ? (
                          <option value={s.plan_item_id}>{s.plan_item_name}</option>
                        ) : null}
                      </select>
                    ) : (
                      <p className="truncate text-[11px] text-[var(--mo-text-muted)]">
                        {s.plan_item_name}
                      </p>
                    )}
                    {canEditSaleMeta ? (
                      <div className="mt-1 flex gap-1">
                        <SaleNumberSelect
                          value={s.group_no}
                          options={KPI_GROUP_OPTIONS}
                          label={`Поток ${s.client_name}`}
                          pending={changeSaleFlow.isPending}
                          onPick={(groupNo) =>
                            changeSaleFlow.mutate({
                              id: s.id,
                              groupNo,
                              streamNo: Number(s.stream_no) > 0 ? Number(s.stream_no) : 1,
                            })
                          }
                        />
                      </div>
                    ) : (
                      <p className="truncate text-[11px] text-[var(--mo-text-muted)]">
                        {groupLabel(s.group_no)}
                      </p>
                    )}
                  </div>
                  <span className="shrink-0 text-[11px] tabular-nums text-[var(--mo-text-muted)]">
                    {s.sold_at
                      ? new Date(s.sold_at).toLocaleDateString("ru-RU", {
                          day: "2-digit",
                          month: "2-digit",
                        })
                      : "—"}
                  </span>
                </div>
                <div className="mt-1">
                  {canEditSaleMeta ? (
                    <SaleManagerCell
                      sale={s}
                      managers={managers}
                      pending={changeSaleManager.isPending}
                      onPick={(managerId) => changeSaleManager.mutate({ id: s.id, managerId })}
                      onUseLead={() => changeSaleManager.mutate({ id: s.id, useLead: true })}
                    />
                  ) : (
                    <p className="text-[11px] text-[var(--mo-text-muted)]">{s.manager_name}</p>
                  )}
                </div>
                <div className="mt-1.5 flex flex-wrap items-center gap-2 text-xs text-[var(--mo-text)]">
                  <span className="inline-flex items-center tabular-nums">
                    {formatMoney(num(s.paid_amount))} / {formatMoney(num(s.service_amount))}
                    {canFixDebtors && (s.status === "active" || s.status === "completed") ? (
                      <OwnerServiceAmountAdjust
                        serviceAmount={num(s.service_amount)}
                        paidAmount={num(s.paid_amount)}
                        pending={adjustServiceAmountMutation.isPending}
                        onApply={(body) =>
                          adjustServiceAmountMutation.mutate({ id: s.id, ...body })
                        }
                      />
                    ) : null}
                  </span>
                  <PaymentDecisions
                    sale={s}
                    canConfirm={canConfirmPay}
                    pending={confirmPayMutation.isPending}
                    onDecide={(saleId, paymentId, confirmed) =>
                      confirmPayMutation.mutate({ saleId, paymentId, confirmed })
                    }
                  />
                  {s.status === "returned" ? (
                    <span className="kpi-chip kpi-chip--return">возврат</span>
                  ) : s.status === "refused" ? (
                    <span className="kpi-chip kpi-chip--refuse">отказ</span>
                  ) : s.status === "completed" ? (
                    <span className="kpi-chip kpi-chip--done">завершён</span>
                  ) : null}
                </div>
                {s.status === "active" && num(s.debt_amount) > 0 ? (
                  <div className="mt-2 flex flex-col gap-2">
                    <ManualPayPack
                      paid={num(s.paid_amount)}
                      draft={payDraft[s.id] ?? ""}
                      date={payDates[s.id] || todayYmd()}
                      pending={payMutation.isPending}
                      onDraft={(value) => setPayDraft((prev) => ({ ...prev, [s.id]: value }))}
                      onDate={(value) => setPayDates((prev) => ({ ...prev, [s.id]: value }))}
                      onOk={() =>
                        payMutation.mutate({
                          id: s.id,
                          add: Number(payDraft[s.id] || 0),
                          paid_at: payDates[s.id] || todayYmd(),
                        })
                      }
                    />
                    {isAdminOrOwner ? (
                    <SaleRowActionsMenu
                      onReturn={() => {
                        if (window.confirm("Отметить возврат и снять с KPI?")) {
                          returnMutation.mutate(s.id);
                        }
                      }}
                      onRefuse={() => askCloseSale(s.id, "refused")}
                      onComplete={() => askCloseSale(s.id, "completed")}
                    />
                    ) : null}
                  </div>
                ) : s.status === "active" ? (
                  <div className="mt-2 flex flex-wrap items-center gap-2">
                    {isAdminOrOwner ? (
                    <SaleRowActionsMenu
                      onReturn={() => {
                        if (window.confirm("Отметить возврат и снять с KPI?")) {
                          returnMutation.mutate(s.id);
                        }
                      }}
                      onRefuse={() => askCloseSale(s.id, "refused")}
                      onComplete={() => askCloseSale(s.id, "completed")}
                    />
                    ) : null}
                  </div>
                ) : s.status_reason ? (
                  <p className="mt-1 text-[11px] text-[var(--mo-text-muted)]">Причина: {s.status_reason}</p>
                ) : null}
              </li>
            ))}
            {!manualQuery.isLoading && listQuery.trim() && filteredManualSales.length === 0 ? (
              <p className="text-sm lux-caption">Ничего не найдено по запросу «{listQuery.trim()}».</p>
            ) : null}
            {manualQuery.isLoading ? <p className="text-sm lux-caption">Загрузка…</p> : null}
          </ul>

          <div className="mo-table-scroll mo-table-scroll--page hidden rounded-2xl border border-[var(--mo-border)] bg-[var(--mo-surface)] sm:block">
            <table className="sold-course-sheet w-full min-w-[72rem] text-left">
              <thead>
                <tr className="sold-course-sheet__head border-b border-[var(--mo-border)]">
                  <th className="kpi-row-num">№</th>
                  <th>Дата</th>
                  <th>Тип</th>
                  <th>Поток</th>
                  <th>Менеджер</th>
                  <th>Клиент</th>
                  <th>Телефон</th>
                  <th>Сумма</th>
                  <th>Оплата</th>
                  <th>Долг</th>
                  <th className="print-omit">Доплата</th>
          </tr>
        </thead>
        <tbody>
                {filteredManualSales.map((s, idx) => (
                  <tr key={s.id} className="border-b border-[var(--mo-border)]">
                    <td className="kpi-row-num tabular-nums mo-muted">{idx + 1}</td>
                    <td className="whitespace-nowrap tabular-nums">
                      {s.sold_at ? formatSaleDtCompact(s.sold_at) : "—"}
                    </td>
                    <td>
                      {canEditSaleMeta ? (
                        <select
                          className="mo-input kpi-course-flow kpi-course-flow--wide"
                          aria-label={`Тип продажи ${s.client_name}`}
                          title="Сменить продукт / услугу"
                          value={s.plan_item_id}
                          disabled={changeSalePlanItem.isPending}
                          onChange={(e) => {
                            const next = Number(e.target.value);
                            if (!next || next === s.plan_item_id) return;
                            changeSalePlanItem.mutate({ id: s.id, planItemId: next });
                          }}
                        >
                          {manualPlanItems.map((it) => (
                            <option key={it.id} value={it.id}>
                              {it.name}
                            </option>
                          ))}
                          {!manualPlanItems.some((it) => it.id === s.plan_item_id) ? (
                            <option value={s.plan_item_id}>{s.plan_item_name}</option>
                          ) : null}
                        </select>
                      ) : (
                        s.plan_item_name
                      )}
                    </td>
                    <td className="whitespace-nowrap">
                      {canEditSaleMeta ? (
                        <SaleNumberSelect
                          value={s.group_no}
                          options={KPI_GROUP_OPTIONS}
                          label={`Поток ${s.client_name}`}
                          optionLabel={(n) => `Поток ${n}`}
                          pending={changeSaleFlow.isPending}
                          onPick={(groupNo) =>
                            changeSaleFlow.mutate({
                              id: s.id,
                              groupNo,
                              streamNo: Number(s.stream_no) > 0 ? Number(s.stream_no) : 1,
                            })
                          }
                        />
                      ) : (
                        groupLabel(s.group_no)
                      )}
              </td>
                    <td>
                      {canEditSaleMeta ? (
                        <SaleManagerCell
                          sale={s}
                          managers={managers}
                          pending={changeSaleManager.isPending}
                          plain
                          onPick={(managerId) => changeSaleManager.mutate({ id: s.id, managerId })}
                          onUseLead={() => changeSaleManager.mutate({ id: s.id, useLead: true })}
                        />
                      ) : (
                        s.manager_name
                      )}
                    </td>
                    <td className="font-medium">
                      <button
                        type="button"
                        className="text-left font-medium text-[var(--mo-text)] underline-offset-2 hover:underline"
                        title="История оплат клиента"
                        onClick={() => setPatientCard(manualSaleToPatientCard(s))}
                      >
                        {s.client_name}
                      </button>
                    </td>
                    <td className="tabular-nums">{s.client_phone || "—"}</td>
                    <td className="whitespace-nowrap tabular-nums">
                      {formatMoney(num(s.service_amount))}
                      {canFixDebtors && (s.status === "active" || s.status === "completed") ? (
                        <OwnerServiceAmountAdjust
                          serviceAmount={num(s.service_amount)}
                          paidAmount={num(s.paid_amount)}
                          pending={adjustServiceAmountMutation.isPending}
                          onApply={(body) =>
                            adjustServiceAmountMutation.mutate({ id: s.id, ...body })
                          }
                        />
                      ) : null}
                    </td>
                    <td className="whitespace-nowrap tabular-nums">
                      {formatMoney(num(s.paid_amount))}
                      {isCompanyOwner && s.status === "active" ? (
                        <OwnerPaidAdjust
                          paid={num(s.paid_amount)}
                          serviceAmount={num(s.service_amount)}
                          pending={adjustPaidMutation.isPending}
                          onApply={(body) => adjustPaidMutation.mutate({ id: s.id, ...body })}
                        />
                      ) : null}
                    </td>
                    <td>
                      <span className={["kpi-debt", num(s.debt_amount) <= 0 ? "is-zero" : ""].filter(Boolean).join(" ")}>
                        {formatMoney(num(s.debt_amount))}
                      </span>
                      {s.status === "returned" ? <div className="text-[10px] mo-muted">возврат</div> : null}
                      {s.status === "refused" ? <div className="text-[10px] mo-muted">отказ</div> : null}
                      {s.status === "completed" ? <div className="text-[10px] mo-muted">завершён</div> : null}
                    </td>
                    <td className="print-omit">
                      <div className="kpi-pay-cell">
                        {s.status === "active" && num(s.debt_amount) > 0 ? (
                          <ManualPayPack
                            showPaid={false}
                            paid={num(s.paid_amount)}
                            draft={payDraft[s.id] ?? ""}
                            date={payDates[s.id] || todayYmd()}
                            pending={payMutation.isPending}
                            onDraft={(value) => setPayDraft((prev) => ({ ...prev, [s.id]: value }))}
                            onDate={(value) => setPayDates((prev) => ({ ...prev, [s.id]: value }))}
                            onOk={() =>
                              payMutation.mutate({
                                id: s.id,
                                add: Number(payDraft[s.id] || 0),
                                paid_at: payDates[s.id] || todayYmd(),
                              })
                            }
                          />
                        ) : (
                          <span className="text-[var(--mo-text-muted)]">—</span>
                        )}
                        <PaymentDecisions
                          dense
                          sale={s}
                          canConfirm={canConfirmPay}
                          pending={confirmPayMutation.isPending}
                          onDecide={(saleId, paymentId, confirmed) =>
                            confirmPayMutation.mutate({ saleId, paymentId, confirmed })
                          }
                        />
                      </div>
                    </td>
          </tr>
                ))}
              </tbody>
            </table>
            {!manualQuery.isLoading && listQuery.trim() && filteredManualSales.length === 0 ? (
              <p className="mt-2 text-sm lux-caption">Ничего не найдено по запросу «{listQuery.trim()}».</p>
            ) : null}
            {manualQuery.isLoading ? <p className="mt-2 text-sm lux-caption">Загрузка…</p> : null}
          </div>
        </section>
        </>
      ) : null}

      {tab === "protocols" && kpiOps ? (
        <ProtocolQueuePanel
          enabled
          canReassign={role === "admin" || role === "administrator" || isCompanyOwner}
        />
      ) : null}

      {tab === "debtors" && (isAdminOrOwner || isCurator || isAccountant) ? (
        <section className="mo-section space-y-3 p-3 sm:p-4">
          <div className="print-screen-only flex flex-wrap items-baseline justify-between gap-2">
            <div className="min-w-0">
              <h2 className="text-base font-semibold text-[var(--mo-text)] sm:text-lg">Дебиторка</h2>
              <p className="mt-1 text-sm text-[var(--mo-text)]">
                Звонить сегодня: <span className="font-semibold tabular-nums">{callTodayCount}</span>
              </p>
              <p className="mt-1 hidden text-sm lux-caption sm:block">
                Оплату принимает админ. Владелец и админ могут исправить цену/оплату или снять
                ложный долг со списка.
              </p>
            </div>
            <p className="text-xs mo-muted sm:text-sm">
              Итого
              {debtorsScoped ? " (фильтр)" : ""}:{" "}
              <span className="font-semibold text-[var(--mo-text)]">
                {formatMoney(
                  debtorsScoped
                    ? filteredDebtors.reduce((sum, r) => sum + num(r.debt_amount), 0)
                    : num(debtorsQuery.data?.total_debt),
                )}
              </span>
            </p>
          </div>

          {debtorManagers.length > 0 ? (
            <div className="flex flex-wrap gap-1.5">
              <button
                type="button"
                className={["debtor-chip", debtorManager ? "" : "is-on"].filter(Boolean).join(" ")}
                onClick={() => setDebtorManager(null)}
              >
                Все
              </button>
              {debtorManagers.map(([name, count]) => (
                <button
                  key={name}
                  type="button"
                  className={["debtor-chip", debtorManager === name ? "is-on" : ""].filter(Boolean).join(" ")}
                  onClick={() => setDebtorManager(debtorManager === name ? null : name)}
                >
                  {name} · {count}
                </button>
              ))}
            </div>
          ) : null}

          <ul className="space-y-2 sm:hidden">
            {filteredDebtors.map((r) => {
              const key = `${r.source}-${r.source_id}`;
              const open = expandedDebtorKey === key;
                return (
                <li
                  key={key}
                  className={[
                    "overflow-hidden rounded-xl border border-[var(--mo-border)]",
                    r.promise_overdue ? "is-overdue" : "",
                  ]
                    .filter(Boolean)
                    .join(" ")}
                >
                  <div className="flex w-full items-start justify-between gap-2 px-3 py-2.5 text-left">
                    <div className="min-w-0">
                      <button
                        type="button"
                        className="truncate text-sm font-semibold text-[var(--mo-text)] underline-offset-2 hover:underline"
                        onClick={() => setPatientCard(r)}
                      >
                        {r.client_name}
                      </button>
                      <p className="truncate text-[11px] mo-muted">
                        {r.source === "booking" ? "Запись" : "Курс"} · {r.indicator_name}
                      </p>
                      <p className="truncate text-[11px] mo-muted">
                        {(r.payments ?? [])[0]
                          ? `${formatSaleDt((r.payments ?? [])[0].paid_at)} · ${formatMoney(num((r.payments ?? [])[0].amount))}`
                          : "поступлений нет"}
                      </p>
                    </div>
                    <button
                      type="button"
                      className="shrink-0 text-right"
                      aria-expanded={open}
                      onClick={() => setExpandedDebtorKey(open ? null : key)}
                    >
                      <span className="block text-sm font-semibold tabular-nums kpi-actual-value">
                        {formatMoney(num(r.debt_amount))}
                      </span>
                      <span className="mt-0.5 block text-[10px] mo-muted">{open ? "Скрыть ▲" : "Подробнее ▼"}</span>
                    </button>
                  </div>
                  {open ? (
                    <div className="space-y-1.5 border-t border-[var(--mo-border)] bg-[var(--mo-surface)]/40 px-3 py-2.5 text-[12px]">
                      <div className="flex justify-between gap-2">
                        <span className="mo-muted">Источник</span>
                        <span className="text-[var(--mo-text)]">
                          {r.source === "booking" ? "Запись" : "Курс/протокол"}
                        </span>
                      </div>
                      <div className="flex justify-between gap-2">
                        <span className="mo-muted">Дата</span>
                        <span className="tabular-nums text-[var(--mo-text)]">
                          {r.sold_at ? formatSaleDt(r.sold_at) : "—"}
                        </span>
                      </div>
                      <div className="flex justify-between gap-2">
                        <span className="mo-muted">Телефон</span>
                        <span className="tabular-nums text-[var(--mo-text)]">{r.client_phone || "—"}</span>
                      </div>
                      <div className="flex justify-between gap-2">
                        <span className="mo-muted">Услуга</span>
                        <span className="max-w-[65%] text-right text-[var(--mo-text)]">{r.indicator_name}</span>
                      </div>
                      <div className="flex justify-between gap-2">
                        <span className="mo-muted">Менеджер</span>
                        <span className="max-w-[65%] text-right text-[var(--mo-text)]">
                          {r.manager_name ?? "—"}
                        </span>
                      </div>
                      <div className="flex justify-between gap-2">
                        <span className="mo-muted">Сумма</span>
                        <span className="tabular-nums text-[var(--mo-text)]">
                          {formatMoney(num(r.service_amount))}
                        </span>
                      </div>
                      <div className="flex justify-between gap-2">
                        <span className="mo-muted">Оплата</span>
                        <span className="tabular-nums text-[var(--mo-text)]">
                          {formatMoney(num(r.paid_amount))}
                        </span>
                      </div>
                      <div className="flex justify-between gap-2 border-t border-[var(--mo-border)] pt-1.5 font-semibold">
                        <span className="text-[var(--mo-text)]">Долг</span>
                        <span className="tabular-nums kpi-actual-value">
                          {formatMoney(num(r.debt_amount))}
                        </span>
                      </div>
                      <div className="border-t border-[var(--mo-border)] pt-1.5">
                        <p className="mb-1 font-semibold text-[var(--mo-text)]">Поступления</p>
                        <DebtorReceipts payments={r.payments ?? []} />
                      </div>
                    </div>
                  ) : (
                    <div className="flex justify-between gap-2 border-t border-[var(--mo-border)]/60 px-3 py-1.5 text-[11px] mo-muted">
                      <span className="truncate">{r.manager_name ?? "—"}</span>
                      <span className="tabular-nums">
                        {formatMoney(num(r.paid_amount))} / {formatMoney(num(r.service_amount))}
                      </span>
                    </div>
                  )}
                  <div className="border-t border-[var(--mo-border)] px-3 py-2">
                    {r.promise_overdue ? <p className="mb-1 text-[11px] font-semibold text-red-400">Просрочено</p> : null}
                    {!r.promise_overdue && r.promised_on === clinicToday ? (
                      <p className="mb-1 text-[11px] font-semibold text-[var(--mo-text)]">Сегодня</p>
                    ) : null}
                    {isAdminOrOwner ? (
                      <DebtorCollectFields
                        source={r.source === "booking" ? "booking" : "manual"}
                        pending={debtorCollectMutation.isPending}
                        onCollect={(amount, paidAt, method) =>
                          debtorCollectMutation.mutate({
                            source: r.source === "booking" ? "booking" : "manual",
                            source_id: r.source_id,
                            amount,
                            paid_at: paidAt,
                            method,
                          })
                        }
                      />
                    ) : null}
                    {isCompanyOwner && r.source === "manual" ? (
                      <OwnerPaidAdjust
                        paid={num(r.paid_amount)}
                        serviceAmount={num(r.service_amount)}
                        pending={adjustPaidMutation.isPending}
                        onApply={(body) => adjustPaidMutation.mutate({ id: r.source_id, ...body })}
                      />
                    ) : null}
                    {canFixDebtors ? (
                      <DebtorOwnerTools
                        serviceAmount={num(r.service_amount)}
                        paidAmount={num(r.paid_amount)}
                        pending={debtorDismissMutation.isPending || debtorCorrectMutation.isPending}
                        onCorrect={(body) =>
                          debtorCorrectMutation.mutate({
                            source: r.source === "booking" ? "booking" : "manual",
                            source_id: r.source_id,
                            ...body,
                          })
                        }
                        onDismiss={(reason) =>
                          debtorDismissMutation.mutate({
                            source: r.source === "booking" ? "booking" : "manual",
                            source_id: r.source_id,
                            reason,
                          })
                        }
                      />
                    ) : null}
                      </div>
                </li>
              );
            })}
          </ul>

          <div className="hidden overflow-x-auto sm:block">
            <table className="kpi-data-table text-sm">
              <thead>
                <tr>
                  <th className="py-2 pr-3">Источник</th>
                  <th className="py-2 pr-3">Дата</th>
                  <th className="py-2 pr-3">Клиент</th>
                  <th className="py-2 pr-3">Телефон</th>
                  <th className="py-2 pr-3">Услуга</th>
                  <th className="py-2 pr-3">Менеджер</th>
                  <th className="py-2 pr-3">
                    <span className="print-screen-only">Сумма</span>
                    <span className="mo-print-only">Стоимость курса</span>
                  </th>
                  <th className="py-2 pr-3">Оплата</th>
                  <th className="py-2 pr-3">
                    <span className="print-screen-only">Долг</span>
                    <span className="mo-print-only">Сумма дебиторки</span>
                  </th>
                  <th className="print-omit py-2 pr-3">Сбор</th>
                </tr>
              </thead>
              <tbody>
                {filteredDebtors.map((r) => {
                  const key = `${r.source}-${r.source_id}`;
                  const open = expandedDebtorKey === key;
                  return (
                  <Fragment key={key}>
                  <tr className={r.promise_overdue ? "is-overdue" : undefined}>
                    <td className="py-2 pr-3 whitespace-nowrap">{r.source === "booking" ? "Запись" : "Курс/протокол"}</td>
                    <td className="py-2 pr-3 whitespace-nowrap">
                      {r.sold_at ? formatSaleDt(r.sold_at) : "—"}
                    </td>
                    <td className="py-2 pr-3">
                      <button
                        type="button"
                        className="text-left font-medium text-[var(--mo-text)] underline-offset-2 hover:underline"
                        onClick={() => setPatientCard(r)}
                      >
                        {r.client_name}
                      </button>
                    </td>
                    <td className="py-2 pr-3 whitespace-nowrap">
                      {r.client_phone ? (
                        <a className="tabular-nums text-[var(--mo-text)] underline-offset-2 hover:underline" href={`tel:${r.client_phone}`}>
                          {r.client_phone}
                        </a>
                      ) : (
                        "—"
                      )}
                    </td>
                    <td className="py-2 pr-3 whitespace-nowrap">{r.indicator_name}</td>
                    <td className="py-2 pr-3">{r.manager_name ?? "—"}</td>
                    <td className="py-2 pr-3 whitespace-nowrap">{formatMoney(num(r.service_amount))}</td>
                    <td className="py-2 pr-3 whitespace-nowrap">{formatMoney(num(r.paid_amount))}</td>
                    <td className="py-2 pr-3 whitespace-nowrap kpi-actual-value">{formatMoney(num(r.debt_amount))}</td>
                    <td className="print-omit py-2 pr-3 whitespace-nowrap">
                      {r.promise_overdue ? (
                        <span className="mr-2 text-[11px] font-semibold text-red-400">Просрочено</span>
                      ) : null}
                      {!r.promise_overdue && r.promised_on === clinicToday ? (
                        <span className="mr-2 text-[11px] font-semibold text-[var(--mo-text)]">Сегодня</span>
                      ) : null}
                      <button
                        type="button"
                        className="btn-primary min-h-8 px-3 text-xs"
                        aria-expanded={open}
                        onClick={() => setExpandedDebtorKey(open ? null : key)}
                      >
                        {open ? "Скрыть" : isAdminOrOwner ? "Принять" : "Подробнее"}
                      </button>
                    </td>
                  </tr>
                  {open ? (
                    <tr className="print-screen-only">
                      <td colSpan={10} className="bg-[var(--mo-surface)]/50 px-3 py-3">
                        <div className="debtor-row-panel">
                          <div className="min-w-[16rem] flex-1">
                            <p className="mb-1 text-[12px] font-semibold text-[var(--mo-text)]">Поступления</p>
                            <DebtorReceipts payments={r.payments ?? []} />
                          </div>
                          <div className="min-w-0">
                            {isAdminOrOwner ? (
                              <DebtorCollectFields
                                source={r.source === "booking" ? "booking" : "manual"}
                                pending={debtorCollectMutation.isPending}
                                onCollect={(amount, paidAt, method) =>
                                  debtorCollectMutation.mutate({
                                    source: r.source === "booking" ? "booking" : "manual",
                                    source_id: r.source_id,
                                    amount,
                                    paid_at: paidAt,
                                    method,
                                  })
                                }
                              />
                            ) : null}
                            {isCompanyOwner && r.source === "manual" ? (
                              <OwnerPaidAdjust
                                paid={num(r.paid_amount)}
                                serviceAmount={num(r.service_amount)}
                                pending={adjustPaidMutation.isPending}
                                onApply={(body) =>
                                  adjustPaidMutation.mutate({ id: r.source_id, ...body })
                                }
                              />
                            ) : null}
                            {canFixDebtors ? (
                              <DebtorOwnerTools
                                serviceAmount={num(r.service_amount)}
                                paidAmount={num(r.paid_amount)}
                                pending={
                                  debtorDismissMutation.isPending || debtorCorrectMutation.isPending
                                }
                                onCorrect={(body) =>
                                  debtorCorrectMutation.mutate({
                                    source: r.source === "booking" ? "booking" : "manual",
                                    source_id: r.source_id,
                                    ...body,
                                  })
                                }
                                onDismiss={(reason) =>
                                  debtorDismissMutation.mutate({
                                    source: r.source === "booking" ? "booking" : "manual",
                                    source_id: r.source_id,
                                    reason,
                                  })
                                }
                              />
                            ) : null}
                      </div>
                    </div>
                  </td>
                    </tr>
                  ) : null}
                  </Fragment>
                );
              })}
              </tbody>
              <tfoot className="debtors-print-total">
                <tr>
                  <td colSpan={6}>Итого</td>
                  <td>{formatMoney(debtorCourseTotal)}</td>
                  <td />
                  <td>{formatMoney(debtorPriceTotal)}</td>
            </tr>
              </tfoot>
            </table>
          </div>
          {!debtorsQuery.isLoading && listQuery.trim() && filteredDebtors.length === 0 ? (
            <p className="text-sm lux-caption">Ничего не найдено по запросу «{listQuery.trim()}».</p>
          ) : null}
          {debtorsQuery.isLoading ? <p className="text-sm lux-caption">Загрузка…</p> : null}
          {debtorsQuery.isError ? (
            <p className="text-sm text-red-300">{(debtorsQuery.error as Error).message}</p>
          ) : null}
        </section>
      ) : null}

      {(pipelinesQuery.isLoading || ratesQuery.isLoading) && tab === "plan" ? (
        <p className="text-sm lux-caption">Загрузка…</p>
      ) : null}
      {planQuery.isError ? (
        <p className="text-sm text-red-300">{(planQuery.error as Error).message}</p>
      ) : null}
      {patientCard ? <DebtorPatientCard row={patientCard} onClose={() => setPatientCard(null)} /> : null}
      {saleStatusModal != null ? (
        <RefusalReasonModal
          open
          title={
            saleStatusModal.status === "refused"
              ? "Причина отказа"
              : "Причина завершения"
          }
          hint="Обязательный комментарий к смене статуса продажи."
          confirmLabel={saleStatusModal.status === "refused" ? "Отказ" : "Завершить"}
          busy={closeSaleMutation.isPending}
          onClose={() => {
            if (!closeSaleMutation.isPending) setSaleStatusModal(null);
          }}
          onConfirm={(reason) => {
            closeSaleMutation.mutate(
              {
                id: saleStatusModal.id,
                status: saleStatusModal.status,
                reason,
              },
              { onSuccess: () => setSaleStatusModal(null) },
            );
          }}
        />
      ) : null}
    </div>
  );
}

function parsePlanItemId(serviceKey: string): number | null {
  const m = /^p:(\d+)$/.exec(serviceKey.trim());
  return m ? Number(m[1]) : null;
}

function SalesReportSection({
  data,
  loading,
  error,
  listQuery = "",
  pipelineId = null,
  yearMonth = "",
}: {
  data: SalesKpiServiceEarningsReport | undefined;
  loading: boolean;
  error: Error | null;
  listQuery?: string;
  pipelineId?: number | null;
  yearMonth?: string;
}) {
  const [detailKey, setDetailKey] = useState<{
    managerId: number;
    managerName: string;
    serviceKey: string;
    serviceName: string;
  } | null>(null);

  const planItemId = detailKey ? parsePlanItemId(detailKey.serviceKey) : null;
  const detailQs =
    pipelineId && yearMonth && detailKey && planItemId
      ? `pipeline_id=${pipelineId}&year_month=${encodeURIComponent(yearMonth)}&manager_id=${detailKey.managerId}&plan_item_id=${planItemId}`
      : "";

  const detailQuery = useQuery({
    queryKey: ["sales-kpi-earning-detail", detailQs],
    queryFn: () => apiFetch<SalesKpiEarningDetailOut>(`/api/sales-kpi/service-earnings/detail?${detailQs}`),
    enabled: Boolean(detailQs),
  });

  if (loading) return <p className="text-sm lux-caption">Загрузка заработка…</p>;
  if (error) return <p className="text-sm text-red-300">{error.message}</p>;
  if (!data) return null;

  if (!data.managers.length) {
    return (
      <section className="mo-section p-4">
        <h2 className="lux-subheading">Заработок</h2>
        <p className="mt-2 text-sm lux-caption">
          Нет активных менеджеров на воронке. Назначьте менеджеров — блоки появятся автоматически.
        </p>
      </section>
    );
  }

  const managers = listQuery.trim()
    ? data.managers.filter((m) =>
        matchesKpiListQuery(listQuery, [
          m.manager_name,
          ...m.lines.map((line) => line.name),
        ]),
      )
    : data.managers;

  if (!managers.length) {
    return (
      <section className="mo-section p-4">
        <h2 className="lux-subheading">Заработок</h2>
        <p className="mt-2 text-sm lux-caption">Ничего не найдено по запросу «{listQuery.trim()}».</p>
      </section>
    );
  }

  const openDetail = (managerId: number, managerName: string, serviceKey: string, serviceName: string) => {
    if (!pipelineId || !parsePlanItemId(serviceKey)) return;
    setDetailKey({ managerId, managerName, serviceKey, serviceName });
  };

  return (
    <div className="kpi-sales-board">
      <section className="mo-section px-4 py-3">
        <h2 className="text-[15px] font-semibold text-[var(--mo-text)]">Заработок · {data.year_month}</h2>
        <p className="mt-0.5 text-[11px] lux-caption">
          Новых и Привёл — у кто открыл продажу KPI. В «Новых» только то, что уже в «Привёл»: Курс 15 / протокол — после полной оплаты; Курс — от мин. 5 000 / 3 000. Неполные в детализации серым «не в оплату», в шапку не входят. Неявка в записи не входит. Нажмите на «Новых» или «Привёл». Итого{" "}
          {formatMoney(num(data.total_earning))}
        </p>
      </section>

      <div className="kpi-sales-grid">
      {managers.map((m) => (
        <section key={m.manager_id} className="kpi-sales-card mo-section">
          <h3 className="kpi-sales-card__name">{m.manager_name}</h3>
          {m.lines.length === 0 ? (
            <p className="text-sm lux-caption">В этом месяце нет услуг. Проценты задаются во вкладке «Услуги».</p>
          ) : (
            <>
              <ul className="kpi-sales-compact lg:hidden">
                {m.lines.map((line) => (
                  <li key={line.service_key}>
                    <div className="flex items-baseline justify-between gap-2">
                      <p className="min-w-0 truncate text-[13px] font-semibold leading-tight text-[var(--mo-text)]">
                        {line.name}
                      </p>
                      <span className="shrink-0 text-[12px] font-semibold tabular-nums text-[var(--mo-text)]">
                        {formatMoney(num(line.earning))}
                      </span>
                    </div>
                    <p className="text-[11px] leading-tight tabular-nums mo-muted">
                      <button
                        type="button"
                        className="kpi-earn-num-btn"
                        onClick={() => openDetail(m.manager_id, m.manager_name, line.service_key, line.name)}
                      >
                        новых {line.sales_count}
                      </button>
                      {" · "}
                      <button
                        type="button"
                        className="kpi-earn-num-btn"
                        onClick={() => openDetail(m.manager_id, m.manager_name, line.service_key, line.name)}
                      >
                        привёл {formatMoney(num(line.brought))}
                      </button>
                      {" · "}
                      {num(line.manager_percent)}%
                    </p>
                  </li>
                ))}
                <li className="kpi-sales-compact__total">
                  <span>Итого · новых {m.total_sales}</span>
                  <span className="kpi-actual-value">{formatMoney(num(m.total_earning))}</span>
                </li>
              </ul>
              <div className="hidden lg:block">
                <table className="kpi-data-table kpi-earn-table w-full text-sm">
                  <colgroup>
                    <col className="kpi-earn-col-service" />
                    <col className="kpi-earn-col-new" />
                    <col className="kpi-earn-col-brought" />
                    <col className="kpi-earn-col-pct" />
                    <col className="kpi-earn-col-earn" />
                  </colgroup>
                  <thead>
                    <tr>
                      <th>Услуга</th>
                      <th className="kpi-earn-num">Новых</th>
                      <th className="kpi-earn-num">Привёл</th>
                      <th className="kpi-earn-num">%</th>
                      <th className="kpi-earn-num">Заработок</th>
                    </tr>
                  </thead>
                  <tbody>
                    {m.lines.map((line) => (
                      <tr key={line.service_key}>
                        <td>{line.name}</td>
                        <td className="kpi-earn-num tabular-nums">
                          <button
                            type="button"
                            className="kpi-earn-num-btn"
                            onClick={() => openDetail(m.manager_id, m.manager_name, line.service_key, line.name)}
                          >
                            {line.sales_count}
                          </button>
                        </td>
                        <td className="kpi-earn-num">
                          <button
                            type="button"
                            className="kpi-earn-num-btn"
                            onClick={() => openDetail(m.manager_id, m.manager_name, line.service_key, line.name)}
                          >
                            {formatMoney(num(line.brought))}
                          </button>
                        </td>
                        <td className="kpi-earn-num tabular-nums">{num(line.manager_percent)}</td>
                        <td className="kpi-earn-num tabular-nums">{formatMoney(num(line.earning))}</td>
                      </tr>
                    ))}
                    <tr className="kpi-matrix-row-highlight">
                      <td className="font-semibold">Итого</td>
                      <td className="kpi-earn-num font-semibold tabular-nums">{m.total_sales}</td>
                      <td className="kpi-earn-num" />
                      <td className="kpi-earn-num" />
                      <td className="kpi-earn-num font-semibold kpi-actual-value tabular-nums">
                        {formatMoney(num(m.total_earning))}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </>
          )}
        </section>
      ))}
      </div>

      {detailKey && typeof document !== "undefined"
        ? createPortal(
            <div
              className="fixed inset-0 z-[80] flex items-end justify-center bg-black/45 p-0 sm:items-center sm:p-4"
              onClick={() => setDetailKey(null)}
            >
              <div
                className="flex max-h-[92dvh] w-full max-w-2xl flex-col overflow-hidden rounded-t-2xl border border-[var(--mo-border)] bg-[var(--mo-surface-elevated)] shadow-2xl sm:rounded-2xl"
                role="dialog"
                aria-modal
                aria-label="Отчёт по услуге"
                onClick={(e) => e.stopPropagation()}
              >
                <header className="flex items-start justify-between gap-3 border-b border-[var(--mo-border)] px-4 py-3">
                  <div className="min-w-0">
                    <h2 className="truncate text-base font-semibold text-[var(--mo-text)]">
                      {detailKey.serviceName} · {detailKey.managerName}
                    </h2>
                    <p className="mt-0.5 text-xs mo-muted">
                      {yearMonth}
                      {detailQuery.data
                        ? ` · новых ${detailQuery.data.sales_count} · привёл ${formatMoney(num(detailQuery.data.brought))}`
                        : null}
                    </p>
                  </div>
                  <button type="button" className="btn-secondary min-h-10 shrink-0 px-3 text-sm" onClick={() => setDetailKey(null)}>
                    Закрыть
                  </button>
                </header>
                <div className="min-h-0 flex-1 overflow-auto px-4 py-3">
                  {detailQuery.isLoading ? (
                    <p className="text-sm mo-muted">Загрузка…</p>
                  ) : detailQuery.error ? (
                    <p className="text-sm text-red-300">{(detailQuery.error as Error).message}</p>
                  ) : !detailQuery.data?.rows.length ? (
                    <p className="text-sm mo-muted">Нет продаж по этой услуге за месяц.</p>
                  ) : (
                    <>
                      <p className="mb-2 text-[11px] mo-muted">
                        Сумма — за сколько продали. Оплата — всего внесено. Неполная (Курс 15 / Протокол) и ниже мин. (Курс) — строка есть, серым «не в оплату», в % не входит. Итого в шапке — только зачтённое.
                      </p>
                      <ul className="space-y-2 sm:hidden">
                        {detailQuery.data.rows.map((r, idx) => {
                          const credited = num(r.brought_amount);
                          const monthPay = num(r.month_paid_amount);
                          const showAmt = credited > 0 ? credited : monthPay;
                          const notPaid = credited <= 0 && monthPay > 0;
                          return (
                          <li key={`${r.source}-${r.source_id}`} className="rounded-xl border border-[var(--mo-border)] px-3 py-2">
                            <div className="flex items-start justify-between gap-2">
                              <p className="min-w-0 truncate text-sm text-[var(--mo-text)]">
                                <span className="kpi-row-num mr-2 inline-block w-5 text-right tabular-nums mo-muted">
                                  {idx + 1}
                                </span>
                                {r.client_name}
                              </p>
                              <span className={`shrink-0 text-sm tabular-nums ${notPaid ? "mo-muted" : "font-semibold text-[var(--mo-text)]"}`}>
                                {showAmt > 0 ? formatMoney(showAmt) : "—"}
                                {notPaid ? " · не в оплату" : ""}
                              </span>
                            </div>
                            <p className="text-[11px] mo-muted">
                              сумма {formatMoney(num(r.service_amount))} · оплата {formatMoney(num(r.paid_amount))}
                              {r.is_new ? " · новый" : " · доплата"}
                              {r.sold_at ? ` · ${String(r.sold_at).slice(0, 10)}` : ""}
                              {notPaid && r.note ? ` · ${r.note}` : ""}
                            </p>
                          </li>
                          );
                        })}
                      </ul>
                      <table className="kpi-data-table hidden w-full text-sm sm:table">
                        <thead>
                          <tr>
                            <th className="kpi-row-num">№</th>
                            <th>Клиент</th>
                            <th>Сумма</th>
                            <th>Оплата</th>
                            <th>Привёл</th>
                            <th>Дата</th>
                            <th></th>
                          </tr>
                        </thead>
                        <tbody>
                          {detailQuery.data.rows.map((r, idx) => {
                            const credited = num(r.brought_amount);
                            const monthPay = num(r.month_paid_amount);
                            const showAmt = credited > 0 ? credited : monthPay;
                            const notPaid = credited <= 0 && monthPay > 0;
                            return (
                            <tr key={`${r.source}-${r.source_id}`}>
                              <td className="kpi-row-num tabular-nums mo-muted">{idx + 1}</td>
                              <td>{r.client_name}</td>
                              <td className="tabular-nums">{formatMoney(num(r.service_amount))}</td>
                              <td className="tabular-nums">{formatMoney(num(r.paid_amount))}</td>
                              <td className={`tabular-nums ${notPaid ? "mo-muted" : "font-semibold"}`}>
                                {showAmt > 0 ? formatMoney(showAmt) : "—"}
                                {notPaid ? (
                                  <span className="mt-0.5 block text-[10px] font-normal mo-muted">не в оплату</span>
                                ) : null}
                              </td>
                              <td className="tabular-nums">{r.sold_at ? String(r.sold_at).slice(0, 10) : "—"}</td>
                              <td className="text-[11px] mo-muted">
                                {notPaid && r.note
                                  ? r.note
                                  : `${r.is_new ? "новый" : "доплата"}${r.source === "booking" ? " · запись" : " · KPI"}`}
                              </td>
                            </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </>
                  )}
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}
    </div>
  );
}

function CompanyReportSection({
  data,
  loading,
  error,
  hideBookingExperts = false,
}: {
  data: SalesKpiCompanyReport | undefined;
  loading: boolean;
  error: Error | null;
  hideBookingExperts?: boolean;
}) {
  if (loading) {
  return (
      <p className="text-sm lux-caption">
        Загрузка отчёта компании… Считаем записи и продажи за месяц — обычно 5–20 сек.
      </p>
    );
  }
  if (error) return <p className="text-sm text-red-300">{error.message}</p>;
  if (!data) return null;

  return (
    <div className="space-y-4 sm:space-y-6">
      <section className="mo-section p-3 sm:p-4">
        <h2 className="text-base font-semibold text-[var(--mo-text)] sm:text-lg">
          Отчёт компании · {data.year_month}
        </h2>
        <p className="mt-1 hidden text-sm lux-caption sm:block">
          Сводка за месяц. Выручка = все продажи: визиты, курсы, интенсив и пакеты. Дебиторка =
          остаток визитов + долги пакетов.
        </p>
        <div className="kpi-report-metrics mt-3 grid w-full grid-cols-2 gap-2 sm:mt-4 sm:gap-3 lg:grid-cols-5">
          <div className="kpi-report-metric rounded-xl border border-[var(--mo-border)] bg-[var(--mo-surface)]/40 p-2.5 sm:p-3">
            <div className="text-[11px] mo-muted sm:text-xs">Выполнение плана</div>
            <div className="kpi-report-metric__value mt-1 font-semibold text-[var(--mo-text)]">
              {num(data.plan_completion_percent).toFixed(1)}%
            </div>
            {data.days_in_month ? (
              <div className="kpi-report-metric__hint mo-muted">
                <span className="kpi-report-metric__hint-line">
                  день {data.days_elapsed ?? 0} из {data.days_in_month} (
                  {num(data.month_progress_percent).toFixed(0)}%)
                </span>
              </div>
            ) : null}
          </div>
          <div className="kpi-report-metric rounded-xl border border-teal-500/35 bg-teal-500/10 p-2.5 sm:p-3">
            <div className="text-[11px] mo-muted sm:text-xs">Выручка (TJS)</div>
            <div className="kpi-report-metric__value mt-1 font-semibold kpi-actual-value">
              {formatMoney(data.revenue_total)}
            </div>
            <div className="kpi-report-metric__hint mo-muted">
              <span className="kpi-report-metric__hint-line">
                {hideBookingExperts ? "стол" : "визиты"}{" "}
                {formatMoney(data.revenue_booking, { currency: false })}
                {Number(data.revenue_manual) > 0
                  ? ` · курсы ${formatMoney(data.revenue_manual, { currency: false })}`
                  : ""}
              </span>
              {Number(data.revenue_manual) > 0 ? (
                <span className="kpi-report-metric__hint-line">
                  новые {formatMoney(data.revenue_manual_new ?? 0, { currency: false })} · доплаты{" "}
                  {formatMoney(data.revenue_manual_topup ?? 0, { currency: false })}
                </span>
              ) : null}
            </div>
          </div>
          <div className="kpi-report-metric rounded-xl border border-rose-500/30 bg-rose-500/5 p-2.5 sm:p-3">
            <div className="text-[11px] mo-muted sm:text-xs">Возвраты (TJS)</div>
            <div className="kpi-report-metric__value mt-1 font-semibold tabular-nums text-rose-700 dark:text-rose-300">
              {formatMoney(data.refunds_total ?? 0)}
            </div>
            <div className="kpi-report-metric__hint mo-muted">
              <span className="kpi-report-metric__hint-line">
                {hideBookingExperts ? "стол" : "визиты"}{" "}
                {formatMoney(data.refunds_booking ?? 0, { currency: false })} · курсы{" "}
                {formatMoney(data.refunds_manual ?? 0, { currency: false })}
              </span>
            </div>
          </div>
          <div className="kpi-report-metric rounded-xl border border-[var(--mo-border)] p-2.5 sm:p-3">
            <div className="text-[11px] mo-muted sm:text-xs">Дебиторка (остаток)</div>
            <div className="kpi-report-metric__value mt-1 font-semibold text-amber-600 dark:text-amber-200">
              {formatMoney(data.debtor_total)}
            </div>
            <div className="kpi-report-metric__hint mo-muted">
              <span className="kpi-report-metric__hint-line">
                {hideBookingExperts ? "запись" : "визиты"}{" "}
                {formatMoney(data.debtor_booking, { currency: false })} · курсы{" "}
                {formatMoney(data.debtor_manual, { currency: false })}
              </span>
            </div>
          </div>
          <div className="kpi-report-metric rounded-xl border border-[var(--mo-border)] p-2.5 sm:p-3">
            <div className="text-[11px] mo-muted sm:text-xs">Кредиторка</div>
            <div className="kpi-report-metric__value mt-1 font-semibold text-[var(--mo-text)]">
              {formatMoney(data.creditor_total)}
            </div>
            <div className="kpi-report-metric__hint mo-muted">
              <span className="kpi-report-metric__hint-line">оплачено, срок ещё не наступил</span>
            </div>
          </div>
        </div>

        <div className="mt-4 rounded-xl border border-[var(--mo-border)] bg-[var(--mo-surface)]/50 p-4">
          <h3 className="text-sm font-semibold text-[var(--mo-text)]">Ориентир при % плана</h3>
          <p className="mt-1 text-xs mo-muted">
            Грубо: факт выручки × (цель % / текущий %). Это не касса и не прогноз банка — только
            линейная оценка от выполнения плана по продуктам. При низком % плана блок скрыт.
          </p>
          {data.revenue_at_plan_100_percent == null ? (
            <p className="mt-3 text-sm lux-caption">
              Нет оценки (нужны выручка и достаточный % плана; при &lt;20% экстраполяция на 100% не
              показывается).
            </p>
          ) : (
            <div className="mt-3 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
              <div className="rounded-lg border border-emerald-500/40 bg-emerald-500/10 p-3 sm:col-span-2 lg:col-span-1">
                <div className="text-[11px] font-medium text-emerald-200">При 100% плана</div>
                <div className="mt-1 text-2xl font-semibold tabular-nums text-[var(--mo-text)]">
                  {formatMoney(data.revenue_at_plan_100_percent)}
                </div>
              </div>
              <div className="rounded-lg border border-[var(--mo-border)] p-3">
                <div className="text-[11px] mo-muted">Сейчас факт</div>
                <div className="mt-1 text-lg font-semibold tabular-nums text-[var(--mo-text)]">
                  {num(data.plan_completion_percent).toFixed(1)}% · {formatMoney(data.revenue_total)}
                </div>
              </div>
              <div className="rounded-lg border border-[var(--mo-border)] p-3">
                <div className="text-[11px] mo-muted">При 25%</div>
                <div className="mt-1 text-lg font-semibold tabular-nums text-[var(--mo-text)]">
                  {formatMoney(data.revenue_at_plan_25_percent)}
                </div>
              </div>
              <div className="rounded-lg border border-[var(--mo-border)] p-3">
                <div className="text-[11px] mo-muted">При 50%</div>
                <div className="mt-1 text-lg font-semibold tabular-nums text-[var(--mo-text)]">
                  {formatMoney(data.revenue_at_plan_50_percent)}
                </div>
              </div>
            </div>
          )}
        </div>

        <div className="mt-4 rounded-xl border border-[var(--mo-border)] p-4">
          <h3 className="text-sm font-semibold text-[var(--mo-text)]">Прогноз на конец месяца</h3>
          <p className="mt-1 text-xs mo-muted">{data.forecast_note || "—"}</p>
          <div className="mt-3 grid gap-3 sm:grid-cols-2">
            <div>
              <div className="text-xs mo-muted">Прогноз выполнения плана</div>
              <div className="mt-1 text-2xl font-semibold text-[var(--mo-text)]">
                {data.forecast_plan_completion_percent == null
                  ? "—"
                  : `${num(data.forecast_plan_completion_percent).toFixed(1)}%`}
              </div>
            </div>
            <div>
              <div className="text-xs mo-muted">Прогноз выручки</div>
              <div className="mt-1 text-2xl font-semibold kpi-actual-value">
                {data.forecast_revenue == null ? "—" : formatMoney(data.forecast_revenue)}
              </div>
            </div>
          </div>
        </div>

        <p className="mt-3 text-sm mo-muted">
          Заработок менеджеров по услугам:{" "}
          <span className="font-medium text-[var(--mo-text)]">
            {formatMoney(data.managers_sales_bonus_total)}
          </span>
        </p>
      </section>

      <CompanyMonthCompare pipelineId={data.pipeline_id} yearMonth={data.year_month} />

      <section className="mo-section p-4">
        <h3 className="mb-1 text-lg font-semibold text-[var(--mo-text)]">План компании по продуктам</h3>
        <p className="mb-3 text-xs mo-muted">
          Колонка «План» — сумма планов всех менеджеров по продукту (как во вкладке «Продажи»).
        </p>
        {data.plan_lines.length === 0 ? (
          <p className="text-sm lux-caption">План на месяц не задан.</p>
        ) : (
    <div className="overflow-x-auto">
            <table className="kpi-data-table min-w-[800px] text-sm">
        <thead>
                <tr>
                  <th className="py-2 pr-3">Продукт</th>
                  <th className="py-2 pr-3">План</th>
                  <th className="py-2 pr-3">Вес %</th>
                  <th className="py-2 pr-3">Факт</th>
                  <th className="py-2 pr-3">Выполн.</th>
                  <th className="py-2 pr-3">Вклад %</th>
                </tr>
              </thead>
              <tbody>
                {data.plan_lines.map((line) => (
                  <tr key={line.plan_item_id}>
                    <td className="py-2 pr-3">{line.name}</td>
                    <td className="py-2 pr-3">{line.plan_qty}</td>
                    <td className="py-2 pr-3">{num(line.weight_percent)}</td>
                    <td className="py-2 pr-3">{line.fact_qty}</td>
                    <td className="py-2 pr-3">{pctLabel(line.completion)}</td>
                    <td className="py-2 pr-3">{contribLabel(line.contribution)}</td>
                  </tr>
                ))}
                <tr className="kpi-matrix-row-highlight">
                  <td className="py-2 pr-3 font-semibold" colSpan={5}>
                    ИТОГО вклад / % плана
                  </td>
                  <td className="py-2 pr-3 font-semibold">
                    {contribLabel(data.total_contribution)} · {num(data.plan_completion_percent).toFixed(1)}%
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        )}
      </section>

      {!hideBookingExperts ? (
      <>
      <ServiceRevenueCharts services={data.service_stats ?? []} experts={data.expert_stats} />
      <section className="mo-section p-4">
        <h3 className="mb-3 text-lg font-semibold text-[var(--mo-text)]">По услугам</h3>
        <p className="mb-3 text-sm lux-caption">
          По услугам CRM-DN: консультация, пакеты и разовые услуги — итог за месяц.
        </p>
        <div className="overflow-x-auto">
          <table className="kpi-data-table min-w-[1100px] text-sm">
            <thead>
              <tr>
            <th className="py-2 pr-3">Услуга</th>
                <th className="py-2 pr-3">Записей</th>
                <th className="py-2 pr-3">Явились</th>
                <th className="py-2 pr-3">Не явились</th>
                <th className="py-2 pr-3">Ещё booked</th>
                <th className="py-2 pr-3">Оплачено полностью</th>
                <th className="py-2 pr-3" title="Выручка по явкам (неявка сюда не входит)">
                  Всего оплат
                </th>
                <th className="py-2 pr-3">Дебиторка</th>
          </tr>
        </thead>
        <tbody>
              {(data.service_stats ?? []).map((s) => (
                <tr key={s.direction_id ?? s.direction_name}>
                  <td className="py-2 pr-3 font-medium">{s.direction_name}</td>
                  <td className="py-2 pr-3">{s.appointments_total}</td>
                  <td className="py-2 pr-3">{s.appeared_count}</td>
                  <td className="py-2 pr-3">{s.no_show_count}</td>
                  <td className="py-2 pr-3">{s.booked_count ?? 0}</td>
                  <td className="py-2 pr-3">{formatMoney(s.paid_full_amount ?? 0)}</td>
                  <td className="py-2 pr-3">{formatMoney(s.revenue_paid)}</td>
                  <td className="py-2 pr-3">{formatMoney(s.debtor_amount ?? 0)}</td>
            </tr>
          ))}
              {(data.service_stats ?? []).length === 0 ? (
                <tr>
                  <td colSpan={8} className="py-3 mo-muted">
                    Нет записей за месяц
                  </td>
                </tr>
              ) : null}
            </tbody>
          </table>
        </div>
      </section>

      <section className="mo-section p-4">
        <h3 className="mb-3 text-lg font-semibold text-[var(--mo-text)]">По экспертам</h3>
        <p className="mb-3 text-sm lux-caption">
          Сводка по специалисту (все его услуги вместе). Детализация по услугам — в таблице выше.
        </p>
        <div className="overflow-x-auto">
          <table className="kpi-data-table min-w-[1000px] text-sm">
            <thead>
              <tr>
                <th className="py-2 pr-3">Эксперт</th>
                <th className="py-2 pr-3">Записей</th>
                <th className="py-2 pr-3">Явились</th>
                <th className="py-2 pr-3">Не явились</th>
                <th className="py-2 pr-3">Оплачено полностью</th>
                <th className="py-2 pr-3" title="Выручка по явкам (неявка сюда не входит)">
                  Всего оплат
                </th>
                <th className="py-2 pr-3">Дебиторка</th>
                <th className="py-2 pr-3">Кредиторка</th>
              </tr>
            </thead>
            <tbody>
              {data.expert_stats.map((e) => (
                <tr key={e.specialist_id}>
                  <td className="py-2 pr-3">
                    <div>{e.specialist_name}</div>
                    {e.kpi_service_name ? (
                      <div className="text-xs mo-muted">KPI: {e.kpi_service_name}</div>
                    ) : null}
                  </td>
                  <td className="py-2 pr-3">{e.appointments_total}</td>
                  <td className="py-2 pr-3">{e.appeared_count}</td>
                  <td className="py-2 pr-3">{e.no_show_count}</td>
                  <td className="py-2 pr-3">{formatMoney(e.paid_full_amount ?? 0)}</td>
                  <td className="py-2 pr-3">{formatMoney(e.revenue_paid)}</td>
                  <td className="py-2 pr-3">{formatMoney(e.debtor_amount)}</td>
                  <td className="py-2 pr-3">{formatMoney(e.creditor_amount)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      </>
      ) : null}
      <PrintSign />
    </div>
  );
}
