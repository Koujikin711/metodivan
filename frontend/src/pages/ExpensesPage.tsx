import {
  DndContext,
  KeyboardSensor,
  PointerSensor,
  closestCenter,
  useSensor,
  useSensors,
  type DragEndEvent,
} from "@dnd-kit/core";
import {
  SortableContext,
  arrayMove,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FormEvent, Fragment, useEffect, useMemo, useRef, useState } from "react";
import toast from "react-hot-toast";
import { useSearchParams } from "react-router-dom";

import { Check, GripVertical, Pencil } from "@/components/icons";
import { apiFetch, getStoredToken } from "@/lib/api";
import { decodeRoleFromToken } from "@/lib/auth";
import { CRM_DN_DEFAULT_SPECIALTY, CRM_DN_SPECIALTY_SUGGESTIONS } from "@/lib/crmDnSpecialties";
import { EXPENSE_CATALOG } from "@/lib/expenseCatalog";
import { APP_CURRENCY } from "@/lib/money";
import { pipelineDisplayName } from "@/lib/pipelineDisplayName";
import { DateField } from "@/components/DateField";
import { Printer } from "@/components/icons";
import { MonthYearPicker } from "@/components/MonthYearPicker";

type StaffCard = {
  id: number;
  full_name: string | null;
  phone: string | null;
  role: string;
  base_salary: string | number | null;
  payout_bank: string | null;
};

type PayrollRow = {
  user_id: number;
  full_name: string;
  expert_title?: string;
  phone: string | null;
  payout_bank: string | null;
  base_salary: string | number | null;
  bonus: string | number;
  debt: string | number;
  debt_label: string;
  formula: string;
  adjustment: string | number;
  adjustment_reason: string;
  advances: string | number;
  remainder: string | number;
};

type PayrollReport = {
  year_month: string;
  pipeline_name: string | null;
  rows: PayrollRow[];
};

type ExpenseRow = {
  id: number;
  txn_date: string;
  revenue?: number | string;
  expense: number | string;
  bank: string | null;
  basis: string | null;
  counterparty: string | null;
  phone: string | null;
  via_person: string | null;
  product_service: string | null;
  article: string | null;
  detail_category: string | null;
  brief_category: string | null;
  source: string;
  expense_confirm?: string | null;
  employee_user_id?: number | null;
};

function defaultYearMonth() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

function money(v: number | string | null | undefined) {
  const n = Number(v || 0);
  return n.toLocaleString("ru-RU", { maximumFractionDigits: 2, signDisplay: "auto" });
}

function parseMoneyInput(raw: string): number {
  const t = raw.trim().replace(/\s/g, "").replace(",", ".").replace("−", "-");
  if (!t || t === "-" || t === ".") return 0;
  const n = Number(t);
  return Number.isFinite(n) ? n : 0;
}

function moneyInput(v: number | string | null | undefined): string {
  if (v == null || v === "") return "";
  const n = Number(v);
  return Number.isFinite(n) ? String(n) : "";
}

function PayrollInfo({ title, formula }: { title: string; formula: string }) {
  const btnRef = useRef<HTMLButtonElement>(null);
  const [tip, setTip] = useState<{ top: number; left: number } | null>(null);
  const text = [title, formula].filter(Boolean).join("\n");
  if (!text) return null;
  const show = () => {
    const rect = btnRef.current?.getBoundingClientRect();
    if (!rect) return;
    setTip({
      top: rect.bottom + 6,
      left: Math.max(8, Math.min(rect.left - 8, window.innerWidth - 280)),
    });
  };
  return (
    <>
      <button
        ref={btnRef}
        type="button"
        className="payroll-info"
        aria-label="Формула начисления"
        onMouseEnter={show}
        onMouseLeave={() => setTip(null)}
        onFocus={show}
        onBlur={() => setTip(null)}
      >
        i
      </button>
      {tip ? (
        <span className="payroll-info-tip" role="tooltip" style={{ top: tip.top, left: tip.left }}>
          {title ? <strong>{title}</strong> : null}
          {formula ? <span>{formula}</span> : null}
        </span>
      ) : null}
    </>
  );
}

function PayrollLine({
  row,
  year,
  month,
  onSaved,
  onRemove,
}: {
  row: PayrollRow;
  year: number;
  month: number;
  onSaved: () => void;
  onRemove: () => void;
}) {
  const [amount, setAmount] = useState(row.adjustment == null ? "" : String(row.adjustment));
  const [debt, setDebt] = useState(() => (Number(row.debt || 0) ? String(row.debt) : ""));
  const [salary, setSalary] = useState(moneyInput(row.base_salary));
  const [bonus, setBonus] = useState(moneyInput(row.bonus));
  const [advances, setAdvances] = useState(moneyInput(row.advances));
  const [phone, setPhone] = useState(row.phone || "");
  const [bank, setBank] = useState(row.payout_bank || "");
  const [fullName, setFullName] = useState(row.full_name);
  const parsedDebt = parseMoneyInput(debt);
  const parsedSalary = parseMoneyInput(salary);
  const parsedBonus = parseMoneyInput(bonus);
  const parsedAdvances = parseMoneyInput(advances);
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({
    id: row.user_id,
  });
  const save = useMutation({
    mutationFn: () => {
      const body: Record<string, unknown> = {
        user_id: row.user_id,
        amount: Number(amount || 0),
        reason: row.adjustment_reason || "",
        company_debt: parsedDebt,
      };
      if (parsedSalary !== Number(row.base_salary || 0)) body.base_salary = parsedSalary;
      if (parsedBonus !== Number(row.bonus || 0)) body.bonus = parsedBonus;
      if (parsedAdvances !== Number(row.advances || 0)) body.advances = parsedAdvances;
      return apiFetch(`/api/finance/payroll/adjustment?year=${year}&month=${month}`, {
        method: "PUT",
        body: JSON.stringify(body),
      });
    },
    onSuccess: () => onSaved(),
    onError: (e: Error) => toast.error(e.message),
  });
  const saveContact = useMutation({
    mutationFn: (body: { phone?: string; payout_bank?: string }) =>
      apiFetch(`/api/employees/${row.user_id}/profile`, {
        method: "POST",
        body: JSON.stringify(body),
      }),
    onSuccess: () => onSaved(),
    onError: (e: Error) => toast.error(e.message),
  });
  const saveName = useMutation({
    mutationFn: () =>
      apiFetch(`/api/employees/${row.user_id}/profile`, {
        method: "POST",
        body: JSON.stringify({ full_name: fullName.trim() }),
      }),
    onSuccess: () => onSaved(),
    onError: (e: Error) => toast.error(e.message),
  });
  return (
    <tr
      ref={setNodeRef}
      style={{ transform: CSS.Translate.toString(transform), transition }}
      className={isDragging ? "payroll-row-dragging" : undefined}
    >
      <td className="payroll-person">
        <div className="payroll-person-head">
          <button
            type="button"
            className="payroll-drag"
            aria-label={`Переместить ${row.full_name}`}
            {...attributes}
            {...listeners}
          >
            <GripVertical className="h-3.5 w-3.5" />
          </button>
          <input
            className="mo-input payroll-name"
            value={fullName}
            aria-label={`ФИО ${row.full_name}`}
            onChange={(e) => setFullName(e.target.value)}
            onBlur={() => {
              const next = fullName.trim();
              if (next.length >= 2 && next !== row.full_name.trim()) saveName.mutate();
            }}
          />
          <PayrollInfo title={row.expert_title || ""} formula={row.formula || ""} />
          <button type="button" className="payroll-remove" onClick={onRemove}>
            Убрать
          </button>
        </div>
      </td>
      <td className="payroll-phone">
        <input
          className="mo-input payroll-adjust tabular-nums"
          value={phone}
          inputMode="tel"
          aria-label={`Телефон ${row.full_name}`}
          onChange={(e) => setPhone(e.target.value)}
          onBlur={() => {
            const next = phone.replace(/\D/g, "");
            const prev = (row.phone || "").replace(/\D/g, "");
            if (next === prev) return;
            if (next.length < 7) {
              toast.error("Телефон короче 7 цифр");
              return;
            }
            saveContact.mutate({ phone: next });
          }}
        />
      </td>
      <td>
        <input
          className="mo-input payroll-adjust"
          value={bank}
          aria-label={`Выплата ${row.full_name}`}
          onChange={(e) => setBank(e.target.value)}
          onBlur={() => {
            const next = bank.trim();
            if (next !== (row.payout_bank || "").trim()) saveContact.mutate({ payout_bank: next });
          }}
        />
      </td>
      <td className="payroll-num">
        <input
          className="mo-input payroll-adjust tabular-nums"
          inputMode="decimal"
          value={salary}
          aria-label={`Оклад ${row.full_name}`}
          onChange={(e) => setSalary(e.target.value)}
          onBlur={() => {
            if (parsedSalary !== Number(row.base_salary || 0)) save.mutate();
          }}
        />
      </td>
      <td className="payroll-num">
        <input
          className="mo-input payroll-adjust tabular-nums"
          inputMode="decimal"
          value={bonus}
          aria-label={`Начисление ${row.full_name}`}
          onChange={(e) => setBonus(e.target.value)}
          onBlur={() => {
            if (parsedBonus !== Number(row.bonus || 0)) save.mutate();
          }}
        />
      </td>
      <td className={parsedDebt < 0 ? "payroll-num payroll-debt-minus" : "payroll-num"} title={row.debt_label || undefined}>
        <input
          className="mo-input payroll-adjust tabular-nums"
          inputMode="decimal"
          value={debt}
          placeholder="0"
          aria-label={`долг- и долг+ ${row.full_name}`}
          onChange={(e) => setDebt(e.target.value)}
          onBlur={() => {
            if (parsedDebt !== Number(row.debt || 0)) save.mutate();
          }}
        />
      </td>
      <td>
        <input
          className="mo-input payroll-adjust tabular-nums"
          inputMode="decimal"
          value={amount}
          aria-label={`Корректировка ${row.full_name}`}
          onChange={(e) => setAmount(e.target.value)}
          onBlur={() => {
            if (Number(amount || 0) !== Number(row.adjustment || 0)) save.mutate();
          }}
        />
      </td>
      <td className="payroll-num">
        <input
          className="mo-input payroll-adjust tabular-nums"
          inputMode="decimal"
          value={advances}
          aria-label={`Авансы ${row.full_name}`}
          onChange={(e) => setAdvances(e.target.value)}
          onBlur={() => {
            if (parsedAdvances !== Number(row.advances || 0)) save.mutate();
          }}
        />
      </td>
      <td className="payroll-num payroll-pay">
        {money(parsedSalary + parsedBonus + Number(amount || 0) + parsedDebt - parsedAdvances)}
      </td>
    </tr>
  );
}

function periodLabel(yearMonth: string) {
  const [ys, ms] = yearMonth.split("-");
  const day = new Date(Number(ys), Number(ms) - 1, 1);
  if (Number.isNaN(day.getTime())) return yearMonth;
  const name = day.toLocaleString("ru-RU", { month: "long", year: "numeric" });
  return name.charAt(0).toUpperCase() + name.slice(1);
}

function ExpensesPrintHead({
  title,
  period,
  total,
  totalLabel = "итого",
}: {
  title: string;
  period: string;
  total: string;
  totalLabel?: string;
}) {
  return (
    <header className="expenses-print-head">
      <h1>{title}</h1>
      <p>
        {period}
        <span>
          {" "}
          · {totalLabel} {total} {APP_CURRENCY}
        </span>
      </p>
    </header>
  );
}

function ExpensesPrintSign() {
  return (
    <footer className="expenses-print-sign">
      <div>
        <span>Составил</span>
        <i />
      </div>
      <div>
        <span>Проверил</span>
        <i />
      </div>
    </footer>
  );
}

/** 07.09.26 */
function formatDateShort(isoDate: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(isoDate || "");
  if (!m) return isoDate || "—";
  return `${m[3]}.${m[2]}.${m[1]!.slice(-2)}`;
}

function expenseCounts(row: ExpenseRow): boolean {
  return row.expense_confirm !== "pending" && row.expense_confirm !== "rejected";
}

function isRefundExpense(row: ExpenseRow): boolean {
  return (row.brief_category || "").trim().toLowerCase() === "возврат";
}

function refundServiceName(row: ExpenseRow): string {
  const detail = (row.detail_category || "").trim();
  const product = (row.product_service || "").trim();
  if (detail && detail !== "Возвраты") return detail;
  if (product && product !== "Возвраты") return product;
  return detail || product || "—";
}

function expenseCountsAsSpend(row: ExpenseRow): boolean {
  return expenseCounts(row) && Number(row.expense || 0) > 0 && !isRefundExpense(row);
}

type ExpenseDraft = {
  txn_date: string;
  expense: string;
  bank: string;
  basis: string;
  counterparty: string;
  phone: string;
  via_person: string;
  product_service: string;
  article: string;
  detail_category: string;
  brief_category: string;
  employee_user_id: string;
  counts: boolean;
};

function draftFromRow(row: ExpenseRow): ExpenseDraft {
  return {
    txn_date: (row.txn_date || "").slice(0, 10),
    expense: moneyInput(row.expense),
    bank: row.bank || "",
    basis: row.basis || "",
    counterparty: row.counterparty || "",
    phone: row.phone || "",
    via_person: row.via_person || "",
    product_service: row.product_service || "",
    article: row.article || "",
    detail_category: row.detail_category || "",
    brief_category: row.brief_category || "Расход",
    employee_user_id: row.employee_user_id ? String(row.employee_user_id) : "",
    counts: expenseCounts(row),
  };
}

function ExpenseConfirm({
  row,
  isOwner,
  pending,
  onDecide,
  onEdit,
}: {
  row: ExpenseRow;
  isOwner: boolean;
  pending: boolean;
  onDecide: (confirmed: boolean) => void;
  onEdit?: () => void;
}) {
  const edit = isOwner && onEdit ? (
        <button
          type="button"
          className="expenses-screen-only journal-icon-btn inline-flex h-8 w-8 items-center justify-center rounded-lg text-[var(--mo-text)]"
          aria-label="Править"
          title="Править"
          onClick={onEdit}
        >
          <Pencil className="h-4 w-4" />
          <span className="journal-icon-btn__tip" role="tooltip">
            Править
          </span>
        </button>
  ) : null;
  if (row.expense_confirm === "pending") {
    if (!isOwner) {
      return (
        <span>
          <span className="expenses-print-mark">ждёт</span>
          <span className="expenses-screen-only text-[11px] text-amber-300">Ждёт владельца</span>
        </span>
      );
    }
    return (
      <span className="flex flex-wrap gap-1">
        <span className="expenses-print-mark">ждёт</span>
        <span className="expenses-screen-only contents">
        <button type="button" className="btn-primary btn-table" disabled={pending} onClick={() => onDecide(true)}>
          Подтвердить
        </button>
        <button type="button" className="btn-secondary btn-table" disabled={pending} onClick={() => onDecide(false)}>
          Отклонить
        </button>
        {edit}
        </span>
      </span>
    );
  }
  if (row.expense_confirm !== "confirmed" && row.expense_confirm !== "rejected") {
    return edit;
  }
  const confirmed = row.expense_confirm === "confirmed";
  const label = confirmed ? "Подтверждён" : "Отклонён";
  const printWord = confirmed ? "да" : "нет";
  return (
    <span className="flex flex-wrap items-center gap-1">
      <span className="expenses-print-mark">{printWord}</span>
      <span
        className={[
          "expenses-screen-only inline-flex h-6 w-6 items-center justify-center",
          confirmed ? "text-emerald-500" : "text-[var(--mo-danger,#ef4444)]",
        ].join(" ")}
        title={label}
        aria-label={label}
      >
        {confirmed ? (
          <Check className="h-4 w-4" />
        ) : (
          <svg viewBox="0 0 24 24" className="h-4 w-4" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden>
            <path d="M18 6 6 18M6 6l12 12" />
          </svg>
        )}
      </span>
      {edit}
    </span>
  );
}

function ExpenseEditForm({
  draft,
  staff,
  pending,
  onChange,
  onSave,
  onClose,
}: {
  draft: ExpenseDraft;
  staff: StaffCard[];
  pending: boolean;
  onChange: (next: ExpenseDraft) => void;
  onSave: () => void;
  onClose: () => void;
}) {
  const set = (patch: Partial<ExpenseDraft>) => onChange({ ...draft, ...patch });
  return (
    <div className="grid gap-2 rounded-xl border border-[var(--mo-border)] bg-[var(--mo-surface)] p-3">
      <div className="grid gap-2 sm:grid-cols-4">
        <label className="text-[11px] text-[var(--mo-text-muted)]">
          Дата
          <input className="mo-input mt-1" type="date" value={draft.txn_date} onChange={(e) => set({ txn_date: e.target.value })} />
        </label>
        <label className="text-[11px] text-[var(--mo-text-muted)]">
          Сумма
          <input
            className="mo-input mt-1"
            inputMode="decimal"
            value={draft.expense}
            onChange={(e) => set({ expense: e.target.value })}
            title="Плюс — расход; минус — возврат / Поступления"
          />
          <span className="mt-0.5 block text-[10px] mo-muted">Минус = возврат (задумано)</span>
        </label>
        <label className="text-[11px] text-[var(--mo-text-muted)]">
          Банк
          <input className="mo-input mt-1" value={draft.bank} onChange={(e) => set({ bank: e.target.value })} />
        </label>
        <label className="text-[11px] text-[var(--mo-text-muted)]">
          Статья
          <input className="mo-input mt-1" value={draft.article} onChange={(e) => set({ article: e.target.value })} />
        </label>
        <label className="text-[11px] text-[var(--mo-text-muted)]">
          Основание
          <input className="mo-input mt-1" value={draft.basis} onChange={(e) => set({ basis: e.target.value })} />
        </label>
        <label className="text-[11px] text-[var(--mo-text-muted)]">
          Кому
          <input className="mo-input mt-1" value={draft.counterparty} onChange={(e) => set({ counterparty: e.target.value })} />
        </label>
        <label className="text-[11px] text-[var(--mo-text-muted)]">
          Телефон
          <input className="mo-input mt-1" value={draft.phone} onChange={(e) => set({ phone: e.target.value })} />
        </label>
        <label className="text-[11px] text-[var(--mo-text-muted)]">
          Через кого
          <input className="mo-input mt-1" value={draft.via_person} onChange={(e) => set({ via_person: e.target.value })} />
        </label>
        <label className="text-[11px] text-[var(--mo-text-muted)]">
          Товар / услуга — стандартный список CRM-DN; своё — «Другое…»
          <input className="mo-input mt-1" value={draft.product_service} onChange={(e) => set({ product_service: e.target.value })} />
        </label>
        <label className="text-[11px] text-[var(--mo-text-muted)]">
          Подробно
          <input
            className="mo-input mt-1"
            value={
              draft.brief_category.trim().toLowerCase() === "возврат"
                ? draft.product_service
                : draft.detail_category
            }
            readOnly={draft.brief_category.trim().toLowerCase() === "возврат"}
            onChange={(e) => set({ detail_category: e.target.value })}
          />
          {draft.brief_category.trim().toLowerCase() === "возврат" ? (
            <span className="mt-0.5 block text-[10px] mo-muted">Название услуги</span>
          ) : null}
        </label>
        <label className="text-[11px] text-[var(--mo-text-muted)]">
          Кратко
          <input className="mo-input mt-1" value={draft.brief_category} onChange={(e) => set({ brief_category: e.target.value })} />
        </label>
        <label className="text-[11px] text-[var(--mo-text-muted)]">
          Сотрудник
          <select className="mo-input mt-1" value={draft.employee_user_id} onChange={(e) => set({ employee_user_id: e.target.value })}>
            <option value="">Не выбран</option>
            {staff.map((person) => (
              <option key={person.id} value={person.id}>
                {person.full_name || `#${person.id}`}
              </option>
            ))}
          </select>
        </label>
      </div>
      <label className="flex items-center gap-2 text-sm text-[var(--mo-text)]">
        <input type="checkbox" checked={draft.counts} onChange={(e) => set({ counts: e.target.checked })} />
        Входит в итог месяца
      </label>
      <div className="flex gap-2">
        <button type="button" className="btn-primary btn-table" disabled={pending} onClick={onSave}>
          {pending ? "Сохранение…" : "Сохранить"}
        </button>
        <button type="button" className="btn-secondary btn-table" onClick={onClose}>
          Закрыть
        </button>
      </div>
    </div>
  );
}

export function ExpensesPage() {
  const qc = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const role = decodeRoleFromToken(getStoredToken());
  const isOwner = role === "owner" || role === "super_owner";
  const [yearMonth, setYearMonth] = useState(() => {
    const ym = searchParams.get("ym") || "";
    return /^\d{4}-\d{2}$/.test(ym) ? ym : defaultYearMonth();
  });
  const [search, setSearch] = useState("");
  const [view, setView] = useState<"journal" | "payroll">("journal");
  const [employeeId, setEmployeeId] = useState("");
  const [payrollAddOpen, setPayrollAddOpen] = useState(false);
  const [payrollName, setPayrollName] = useState("");
  const [payrollRole, setPayrollRole] = useState("manager");
  const [payrollSpec, setPayrollSpec] = useState(CRM_DN_DEFAULT_SPECIALTY);
  const [payrollPhone, setPayrollPhone] = useState("");
  const [pendingOpen, setPendingOpen] = useState(false);
  const [focusId, setFocusId] = useState<number | null>(() => {
    const raw = searchParams.get("focus");
    const n = raw ? Number(raw) : NaN;
    return Number.isFinite(n) && n > 0 ? n : null;
  });
  const year = Number(yearMonth.slice(0, 4));
  const month = Number(yearMonth.slice(5, 7));

  const listQuery = useQuery({
    queryKey: ["finance-expenses", year, month],
    queryFn: () =>
      apiFetch<ExpenseRow[]>(`/api/finance/expenses?year=${year}&month=${month}&limit=1000`, {
        timeoutMs: 25_000,
      }),
    retry: 1,
  });
  const refundsQuery = useQuery({
    queryKey: ["finance-expense-refunds", year, month],
    queryFn: () =>
      apiFetch<ExpenseRow[]>(`/api/finance/expenses/refunds?year=${year}&month=${month}&limit=1000`, {
        timeoutMs: 25_000,
      }),
    retry: 1,
  });

  const pendingQuery = useQuery({
    queryKey: ["finance-expenses-pending"],
    queryFn: () => apiFetch<ExpenseRow[]>("/api/finance/expenses/pending-confirm"),
    enabled: isOwner,
    refetchInterval: 30_000,
  });
  const pendingRows = pendingQuery.data ?? [];
  const pendingCount = pendingRows.length;
  const pendingTotal = useMemo(
    () => pendingRows.reduce((sum, row) => sum + Math.abs(Number(row.expense || 0)), 0),
    [pendingRows],
  );

  useEffect(() => {
    if (pendingCount === 0) setPendingOpen(false);
  }, [pendingCount]);

  useEffect(() => {
    const ym = searchParams.get("ym") || "";
    if (/^\d{4}-\d{2}$/.test(ym) && ym !== yearMonth) setYearMonth(ym);
    const raw = searchParams.get("focus");
    const n = raw ? Number(raw) : NaN;
    if (Number.isFinite(n) && n > 0) {
      setFocusId(n);
      setView("journal");
      setPendingOpen(true);
    }
    if (ym || raw) {
      const next = new URLSearchParams(searchParams);
      next.delete("ym");
      next.delete("focus");
      setSearchParams(next, { replace: true });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- one-shot from URL
  }, []);

  useEffect(() => {
    if (!focusId || listQuery.isLoading) return;
    const nodes = document.querySelectorAll(`[data-expense-focus="${focusId}"]`);
    let target: Element | null = null;
    nodes.forEach((el) => {
      if (!target && el.getClientRects().length > 0) target = el;
    });
    if (target) {
      target.scrollIntoView({ block: "center", behavior: "smooth" });
      const t = window.setTimeout(() => setFocusId(null), 4000);
      return () => window.clearTimeout(t);
    }
  }, [focusId, listQuery.isLoading, listQuery.data]);

  const [txnDate, setTxnDate] = useState(() => new Date().toISOString().slice(0, 10));
  const [expense, setExpense] = useState("");
  const [bank, setBank] = useState("Касса");
  const [article, setArticle] = useState("ФОТ");
  const [brief, setBrief] = useState("Расход");
  const [detail, setDetail] = useState("");
  const [product, setProduct] = useState("");
  const [basis, setBasis] = useState("");
  const [counterparty, setCounterparty] = useState("");
  const fot = article.trim().toUpperCase() === "ФОТ";
  const staffQuery = useQuery({
    queryKey: ["finance-staff"],
    queryFn: () => apiFetch<StaffCard[]>("/api/finance/staff"),
  });
  const payrollQuery = useQuery({
    queryKey: ["finance-payroll", year, month],
    queryFn: () => apiFetch<PayrollReport>(`/api/finance/payroll?year=${year}&month=${month}`),
    enabled: view === "payroll",
  });
  const payrollSensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 4 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );
  const reorderPayroll = useMutation({
    mutationFn: (userIds: number[]) =>
      apiFetch("/api/finance/payroll/order", {
        method: "PUT",
        body: JSON.stringify({ user_ids: userIds }),
      }),
    onError: (e: Error) => {
      toast.error(e.message);
      void qc.invalidateQueries({ queryKey: ["finance-payroll", year, month] });
    },
  });
  const payrollRows = payrollQuery.data?.rows ?? [];
  const onPayrollDragEnd = (event: DragEndEvent) => {
    const { active, over } = event;
    if (!over || active.id === over.id) return;
    const oldIndex = payrollRows.findIndex((row) => row.user_id === active.id);
    const newIndex = payrollRows.findIndex((row) => row.user_id === over.id);
    if (oldIndex < 0 || newIndex < 0) return;
    const next = arrayMove(payrollRows, oldIndex, newIndex);
    qc.setQueryData<PayrollReport>(["finance-payroll", year, month], (prev) =>
      prev ? { ...prev, rows: next } : prev,
    );
    reorderPayroll.mutate(next.map((row) => row.user_id));
  };
  const addPayrollMutation = useMutation({
    mutationFn: () =>
      apiFetch("/api/employees/for-payroll", {
        method: "POST",
        body: JSON.stringify({
          full_name: payrollName.trim(),
          role: payrollRole,
          specialization: payrollRole === "expert" ? payrollSpec.trim() : null,
          phone: payrollPhone.trim() || null,
        }),
      }),
    onSuccess: () => {
      toast.success("Сотрудник добавлен в ведомость");
      setPayrollAddOpen(false);
      setPayrollName("");
      setPayrollPhone("");
      void qc.invalidateQueries({ queryKey: ["finance-payroll"] });
      void qc.invalidateQueries({ queryKey: ["finance-staff"] });
      void qc.invalidateQueries({ queryKey: ["employees"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });
  const removePayrollMutation = useMutation({
    mutationFn: (userId: number) =>
      apiFetch(`/api/finance/payroll/members/${userId}`, { method: "DELETE" }),
    onSuccess: () => {
      toast.success("Убран с ведомости");
      void qc.invalidateQueries({ queryKey: ["finance-payroll"] });
      void qc.invalidateQueries({ queryKey: ["finance-payroll-hidden"] });
      void qc.invalidateQueries({ queryKey: ["employees"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });
  const hiddenPayrollQuery = useQuery({
    queryKey: ["finance-payroll-hidden"],
    queryFn: () => apiFetch<{ user_id: number; full_name: string }[]>("/api/finance/payroll/hidden"),
    enabled: view === "payroll" && payrollAddOpen,
  });
  const restorePayrollMutation = useMutation({
    mutationFn: (userId: number) =>
      apiFetch(`/api/finance/payroll/members/${userId}/restore`, { method: "POST" }),
    onSuccess: () => {
      toast.success("Сотрудник снова в ведомости");
      setPayrollAddOpen(false);
      void qc.invalidateQueries({ queryKey: ["finance-payroll"] });
      void qc.invalidateQueries({ queryKey: ["finance-payroll-hidden"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });
  const [phone, setPhone] = useState("");
  const [viaPerson, setViaPerson] = useState("");

  const catalog = EXPENSE_CATALOG;
  const rows = listQuery.data ?? [];
  const refundRows = refundsQuery.data ?? [];
  const revenueRefundTotal = useMemo(
    () => refundRows.reduce((sum, row) => sum + Math.abs(Number(row.revenue || 0)), 0),
    [refundRows],
  );
  const filtered = useMemo(() => {
    const term = search.trim().toLowerCase().replace(/ё/g, "е");
    if (!term) return rows;
    const digits = term.replace(/\D/g, "");
    return rows.filter((r) => {
      const blob = [
        formatDateShort(r.txn_date),
        r.txn_date,
        String(r.expense ?? ""),
        money(r.expense),
        r.bank,
        r.basis,
        r.counterparty,
        r.phone,
        r.via_person,
        r.product_service,
        r.article,
        r.detail_category,
        r.brief_category,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase()
        .replace(/ё/g, "е");
      if (blob.includes(term)) return true;
      if (digits.length >= 3) {
        const phone = (r.phone || "").replace(/\D/g, "");
        if (phone.includes(digits)) return true;
      }
      return false;
    });
  }, [rows, search]);
  const total = useMemo(
    () => filtered.reduce((s, r) => s + (expenseCountsAsSpend(r) ? Number(r.expense || 0) : 0), 0),
    [filtered],
  );
  const refundTotal = useMemo(
    () =>
      filtered.reduce(
        (s, r) => s + (expenseCounts(r) && Number(r.expense || 0) > 0 && isRefundExpense(r) ? Number(r.expense || 0) : 0),
        0,
      ),
    [filtered],
  );

  const createMutation = useMutation({
    mutationFn: () => {
      const amount = parseMoneyInput(expense);
      if (!Number.isFinite(amount) || amount <= 0) {
        throw new Error("Укажите сумму расхода больше 0");
      }
      const briefValue = resolveCatalogValue(brief) || "Расход";
      const serviceName = resolveCatalogValue(product);
      const refund = briefValue.trim().toLowerCase() === "возврат";
      if (refund && !serviceName) {
        throw new Error("При возврате укажите название услуги");
      }
      return apiFetch<ExpenseRow>("/api/finance/expenses", {
        method: "POST",
        timeoutMs: 30_000,
        body: JSON.stringify({
          txn_date: txnDate,
          expense: amount,
          bank: resolveCatalogValue(bank),
          article: resolveCatalogValue(article),
          brief_category: briefValue,
          detail_category: refund ? serviceName : resolveCatalogValue(detail),
          product_service: serviceName,
          basis: basis || null,
          counterparty: counterparty || null,
          employee_user_id: fot && employeeId ? Number(employeeId) : null,
          phone: phone || null,
          via_person: viaPerson || null,
        }),
      });
    },
    onSuccess: (row) => {
      toast.success(row.expense_confirm === "pending" ? "Ждёт подтверждения владельца" : "Расход сохранён");
      setExpense("");
      setBasis("");
      setCounterparty("");
      setEmployeeId("");
      setPhone("");
      void qc.invalidateQueries({ queryKey: ["finance-expenses"] });
      void qc.invalidateQueries({ queryKey: ["finance-expenses-pending"] });
      void qc.invalidateQueries({ queryKey: ["finance-payroll"] });
    },
    onError: (e: Error) => toast.error(e.message || "Не удалось сохранить расход", { duration: 7000 }),
  });
  const confirmMutation = useMutation({
    mutationFn: (body: { id: number; confirmed: boolean }) =>
      apiFetch<ExpenseRow>(`/api/finance/expenses/${body.id}/confirm?confirmed=${body.confirmed ? "true" : "false"}`, {
        method: "POST",
      }),
    onSuccess: (row) => {
      toast.success(row.expense_confirm === "confirmed" ? "Расход подтверждён" : "Расход отклонён");
      void qc.invalidateQueries({ queryKey: ["finance-expenses"] });
      void qc.invalidateQueries({ queryKey: ["finance-expenses-pending"] });
      void qc.invalidateQueries({ queryKey: ["finance-payroll"] });
    },
    onError: (e: Error) => toast.error(e.message),
  });
  const [editId, setEditId] = useState<number | null>(null);
  const [editDraft, setEditDraft] = useState<ExpenseDraft | null>(null);
  const updateMutation = useMutation({
    mutationFn: (body: { id: number; draft: ExpenseDraft }) => {
      const amount = parseMoneyInput(body.draft.expense);
      if (!Number.isFinite(amount) || amount <= 0) {
        throw new Error("Укажите сумму расхода больше 0");
      }
      if (!body.draft.txn_date) {
        throw new Error("Укажите дату");
      }
      const refund = (body.draft.brief_category || "").trim().toLowerCase() === "возврат";
      const serviceName = (body.draft.product_service || "").trim();
      if (refund && !serviceName) {
        throw new Error("При возврате укажите название услуги");
      }
      return apiFetch<ExpenseRow>(`/api/finance/expenses/${body.id}`, {
        method: "PATCH",
        timeoutMs: 30_000,
        body: JSON.stringify({
          txn_date: body.draft.txn_date,
          expense: amount,
          bank: body.draft.bank || null,
          basis: body.draft.basis || null,
          counterparty: body.draft.counterparty || null,
          phone: body.draft.phone || null,
          via_person: body.draft.via_person || null,
          product_service: body.draft.product_service || null,
          article: body.draft.article || null,
          detail_category: refund ? serviceName : body.draft.detail_category || null,
          brief_category: body.draft.brief_category || "Расход",
          employee_user_id: body.draft.employee_user_id ? Number(body.draft.employee_user_id) : null,
          counts: body.draft.counts,
        }),
      });
    },
    onSuccess: () => {
      toast.success("Расход исправлен");
      setEditId(null);
      setEditDraft(null);
      void qc.invalidateQueries({ queryKey: ["finance-expenses"] });
      void qc.invalidateQueries({ queryKey: ["finance-expenses-pending"] });
      void qc.invalidateQueries({ queryKey: ["finance-payroll"] });
    },
    onError: (e: Error) => toast.error(e.message || "Не удалось сохранить расход", { duration: 7000 }),
  });
  const openEdit = (row: ExpenseRow) => {
    setEditId(row.id);
    setEditDraft(draftFromRow(row));
  };

  function resolveCatalogValue(raw: string): string | null {
    const v = raw.trim();
    if (!v || v === "__custom__") return null;
    return v;
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    const amount = Number(expense);
    if (!Number.isFinite(amount) || amount <= 0) {
      toast.error("Укажите сумму расхода");
      return;
    }
    if (detail === "__custom__" || product === "__custom__" || bank === "__custom__" || article === "__custom__") {
      toast.error("Выберите «Другое…» и введите своё значение в поле ниже");
      return;
    }
    createMutation.mutate();
  }

  function selectOrCustom(
    value: string,
    options: string[],
    onChange: (v: string) => void,
    label: string,
  ) {
    const inList = Boolean(value) && options.includes(value);
    /** Пусто = «—»; «__custom__» или любой текст вне списка = своё. */
    const selectValue = inList ? value : value === "" ? "" : "__custom__";
    const customMode = selectValue === "__custom__";
    const customText = value === "__custom__" ? "" : value;
    return (
      <div className="expenses-field">
        <span className="expenses-field__label">{label}</span>
        <select
          className="mo-input expenses-field__control"
          value={selectValue}
          onChange={(ev) => {
            const next = ev.target.value;
            if (next === "__custom__") onChange("__custom__");
            else onChange(next);
          }}
          aria-label={label}
        >
          <option value="">—</option>
          {options.map((o) => (
            <option key={o} value={o}>
              {o}
            </option>
          ))}
          <option value="__custom__">Другое…</option>
        </select>
        {customMode ? (
          <input
            className="mo-input expenses-field__control expenses-field__custom"
            value={customText}
            onChange={(ev) => {
              const text = ev.target.value.trimStart();
              onChange(text.length === 0 ? "__custom__" : text);
            }}
            placeholder="Введите своё значение"
            aria-label={`${label}: своё значение`}
            autoFocus={value === "__custom__"}
          />
        ) : null}
      </div>
    );
  }

  return (
    <div className="expenses-page mo-fill-page relative w-full min-w-0">
      <div className="mo-admin-page-head expenses-page__head">
        <div className="min-w-0 flex-1">
          <h1 className="mo-page-title">Расходы</h1>
          <div className="mt-2 flex flex-wrap gap-1.5">
            <button
              type="button"
              className={["debtor-chip", view === "journal" ? "is-on" : ""].filter(Boolean).join(" ")}
              onClick={() => setView("journal")}
            >
              Журнал
            </button>
            <button
              type="button"
              className={["debtor-chip", view === "payroll" ? "is-on" : ""].filter(Boolean).join(" ")}
              onClick={() => setView("payroll")}
            >
              Ведомость
            </button>
          </div>
          <p className="mo-page-sub hidden sm:block">
            Банк, статья, товар. «Кому» — получатель (ЗП), «Через кого» — кто передал; это разные роли.
          </p>
          {isOwner && pendingCount > 0 ? (
            <>
              <button
                type="button"
                className={["kpi-confirm-notice is-urgent is-button", pendingOpen ? "is-open" : ""]
                  .filter(Boolean)
                  .join(" ")}
                aria-expanded={pendingOpen}
                onClick={() => setPendingOpen((v) => !v)}
              >
                Ждёт подтверждения: {pendingCount} · {money(pendingTotal)} {APP_CURRENCY}
              </button>
              {pendingOpen ? (
                <ul className="kpi-confirm-queue">
                  {pendingRows.map((row) => {
                    const ym = (row.txn_date || "").slice(0, 7);
                    return (
                      <li key={row.id} className="kpi-confirm-queue__row">
                        <button
                          type="button"
                          className="min-w-0 flex-1 text-left"
                          onClick={() => {
                            if (ym && ym !== yearMonth) setYearMonth(ym);
                            setView("journal");
                            setFocusId(row.id);
                          }}
                        >
                          <p className="truncate text-sm font-medium text-[var(--mo-text)]">
                            {row.counterparty || row.basis || "Расход"}
                          </p>
                          <p className="text-[11px] tabular-nums mo-muted">
                            {money(row.expense)} {APP_CURRENCY}
                            {row.txn_date ? ` · ${formatDateShort(row.txn_date)}` : ""}
                            {row.bank ? ` · ${row.bank}` : ""}
                          </p>
                        </button>
                        <span className="flex shrink-0 flex-nowrap gap-1">
                          <button
                            type="button"
                            className="btn-primary px-2.5 py-1 text-[11px]"
                            disabled={confirmMutation.isPending}
                            onClick={() => confirmMutation.mutate({ id: row.id, confirmed: true })}
                          >
                            Подтвердить
                          </button>
                          <button
                            type="button"
                            className="btn-secondary px-2.5 py-1 text-[11px]"
                            disabled={confirmMutation.isPending}
                            onClick={() => confirmMutation.mutate({ id: row.id, confirmed: false })}
                          >
                            Отклонить
                          </button>
                        </span>
                      </li>
                    );
                  })}
                </ul>
              ) : null}
            </>
          ) : null}
        </div>
        <div className="expenses-page__tools">
          <button
            type="button"
            className="journal-icon-btn print-hide inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border border-[var(--mo-border-strong)] bg-[var(--mo-surface-elevated)] text-[var(--mo-text)]"
            aria-label="Печать"
            onClick={() => window.print()}
          >
            <Printer className="h-5 w-5" />
            <span className="journal-icon-btn__tip" role="tooltip">
              Печать
            </span>
          </button>
          <MonthYearPicker className="expenses-month-picker" value={yearMonth} onChange={setYearMonth} />
        </div>
      </div>

      <div className="mo-fill-page-scroll expenses-page__body">
        <form onSubmit={onSubmit} className="expenses-form">
          <div className="expenses-form__grid">
            <label className="expenses-field">
              <span className="expenses-field__label">Дата</span>
              <DateField
                className="expenses-field__control"
                value={txnDate}
                onChange={setTxnDate}
                required
                aria-label="Дата расхода"
              />
            </label>
            <label className="expenses-field">
              <span className="expenses-field__label">Сумма ({APP_CURRENCY})</span>
              <input
                type="number"
                inputMode="decimal"
                min={0}
                step="0.01"
                className="mo-input expenses-field__control tabular-nums"
                value={expense}
                onChange={(e) => setExpense(e.target.value)}
                required
              />
              {Number(expense) > 500 && !isOwner ? (
                <span className="mt-1 block text-[11px] text-[var(--mo-text-muted)]">
                  Больше 500 сомони попадёт в журнал после подтверждения владельца.
                </span>
              ) : null}
            </label>
            {selectOrCustom(bank, [...catalog.banks], setBank, "Банк")}
            {selectOrCustom(article, [...catalog.articles], setArticle, "Статья")}
            {selectOrCustom(brief, [...catalog.brief_categories], setBrief, "Кратко")}
            {brief.trim().toLowerCase() === "возврат" ? (
              <label className="expenses-field">
                <span className="expenses-field__label">Подробно</span>
                <input
                  className="mo-input expenses-field__control"
                  value={product && product !== "__custom__" ? product : ""}
                  readOnly
                  placeholder="Название услуги"
                  aria-label="Подробно"
                />
                <span className="expenses-field__hint">Название услуги из поля «Товар / услуга»</span>
              </label>
            ) : (
              selectOrCustom(detail, [...catalog.detail_categories], setDetail, "Подробно")
            )}
            {selectOrCustom(product, [...catalog.products], setProduct, "Товар / услуга")}
            <p className="col-span-full text-[11px] text-[var(--mo-text-muted)]">
              Стандартный список CRM-DN. Нет нужной позиции — выберите «Другое…» и введите своё значение в поле
              ниже.
            </p>
            <div className="expenses-payees">
            <label className="expenses-field">
              <span className="expenses-field__label">Основание</span>
              <input
                className="mo-input expenses-field__control"
                value={basis}
                onChange={(e) => setBasis(e.target.value)}
              />
            </label>
            <label className="expenses-field">
              <span className="expenses-field__label">Кому (получатель)</span>
              {fot ? (
                <select
                  className="mo-input expenses-field__control"
                  value={employeeId}
                  onChange={(e) => {
                    const id = e.target.value;
                    setEmployeeId(id);
                    const person = (staffQuery.data ?? []).find((s) => String(s.id) === id);
                    if (!person) {
                      setCounterparty("");
                      return;
                    }
                    setCounterparty(person.full_name || "");
                    if (person.phone) setPhone(person.phone);
                    if (person.payout_bank) setBank(person.payout_bank);
                  }}
                >
                  <option value="">Выберите сотрудника</option>
                  {(staffQuery.data ?? []).map((person) => (
                    <option key={person.id} value={person.id}>
                      {person.full_name}
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  className="mo-input expenses-field__control"
                  value={counterparty}
                  onChange={(e) => setCounterparty(e.target.value)}
                />
              )}
              <span className="expenses-field__hint">
                {fot
                  ? "Телефон и банк подставляются из карточки, если они там есть"
                  : "Кому ушли деньги (ЗП, оплата услуги)"}
              </span>
            </label>
            <label className="expenses-field">
              <span className="expenses-field__label">Телефон</span>
              <input
                type="tel"
                inputMode="tel"
                className="mo-input expenses-field__control"
                value={phone}
                onChange={(e) => setPhone(e.target.value)}
              />
            </label>
            <label className="expenses-field">
              <span className="expenses-field__label">Через кого (передал)</span>
              <input
                className="mo-input expenses-field__control"
                value={viaPerson}
                onChange={(e) => setViaPerson(e.target.value)}
              />
              <span className="expenses-field__hint">Кто передал. Даже если это тот же человек — пишите отдельно</span>
            </label>
            </div>
          </div>
          <div className="expenses-form__actions">
            <button
              type="submit"
              disabled={createMutation.isPending}
              className="btn-primary expenses-form__submit"
            >
              {createMutation.isPending ? "Сохранение…" : "Добавить расход"}
            </button>
          </div>
        </form>

        {view === "payroll" ? (
          <section className="expenses-month">
            <ExpensesPrintHead
              title="Ведомость"
              period={periodLabel(yearMonth)}
              totalLabel="к выплате"
              total={money(
                (payrollQuery.data?.rows ?? []).reduce((sum, row) => sum + Number(row.remainder || 0), 0),
              )}
            />
            <div className="expenses-month__head">
              <h2 className="expenses-month__title">Ведомость</h2>
              <button type="button" className="btn-secondary px-3 py-1.5 text-sm" onClick={() => setPayrollAddOpen(true)}>
                Добавить
              </button>
              <span className="expenses-month__total tabular-nums">
                {payrollQuery.data?.pipeline_name
                  ? `Бонус из KPI · ${pipelineDisplayName(payrollQuery.data.pipeline_name)}`
                  : "Бонус из KPI"}
              </span>
            </div>
            <p className="payroll-note">
              Графы строки правятся вручную. «К выплате» — сумма оклада, начисления, долга и корректировки минус авансы. Долг: минус — сотрудник должен компании, без минуса — компания должна сотруднику. Пока аванс не вписан, он берётся из расходов за этот месяц (ФОТ или зарплата).
            </p>
            {payrollQuery.isLoading ? <p className="text-sm mo-muted">Загрузка…</p> : null}
            {payrollQuery.isError ? (
              <p className="text-sm text-red-300">{(payrollQuery.error as Error).message}</p>
            ) : null}
            {!payrollQuery.isLoading && (payrollQuery.data?.rows.length ?? 0) === 0 ? (
              <p className="text-sm mo-muted">За этот месяц нечего показать: нет оклада, бонуса и авансов.</p>
            ) : null}
            {(payrollQuery.data?.rows.length ?? 0) > 0 ? (
              <div className="payroll-sheet-wrap">
                <table className="kpi-data-table payroll-sheet text-sm">
                  <colgroup>
                    <col className="payroll-col-person" />
                    <col className="payroll-col-phone" />
                    <col className="payroll-col-bank" />
                    <col className="payroll-col-num" />
                    <col className="payroll-col-num" />
                    <col className="payroll-col-debt" />
                    <col className="payroll-col-adjust" />
                    <col className="payroll-col-num" />
                    <col className="payroll-col-num" />
                  </colgroup>
                  <thead>
                    <tr>
                      <th>Сотрудник</th>
                      <th>Телефон</th>
                      <th>Выплата</th>
                      <th className="payroll-num">Оклад</th>
                      <th className="payroll-num">Начисление</th>
                      <th className="payroll-num payroll-debt" title="долг− — сотрудник должен компании. долг+ — компания должна сотруднику.">
                        долг−
                        <br />
                        долг+
                      </th>
                      <th>Корректировка</th>
                      <th className="payroll-num">Авансы</th>
                      <th className="payroll-num">К выплате</th>
                    </tr>
                  </thead>
                  <DndContext sensors={payrollSensors} collisionDetection={closestCenter} onDragEnd={onPayrollDragEnd}>
                    <SortableContext items={payrollRows.map((row) => row.user_id)} strategy={verticalListSortingStrategy}>
                      <tbody>
                        {payrollRows.map((row) => (
                          <PayrollLine
                            key={`${row.user_id}-${year}-${month}`}
                            row={row}
                            year={year}
                            month={month}
                            onSaved={() => void payrollQuery.refetch()}
                            onRemove={() => {
                              if (!window.confirm(`Убрать ${row.full_name} с ведомости?`)) return;
                              removePayrollMutation.mutate(row.user_id);
                            }}
                          />
                        ))}
                      </tbody>
                    </SortableContext>
                  </DndContext>
                </table>
              </div>
            ) : null}
            {payrollAddOpen ? (
              <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
                <div className="w-full max-w-md rounded-2xl border border-[var(--mo-border)] bg-[var(--mo-surface-elevated)] p-5 shadow-2xl">
                  <h3 className="text-base font-semibold">Добавить в ведомость</h3>
                  <p className="mt-1 text-sm mo-muted">
                    Человек появится в расчёте зарплаты. Логин для входа не создаётся.
                  </p>
                  {(hiddenPayrollQuery.data?.length ?? 0) > 0 ? (
                    <div className="mt-3">
                      <div className="text-sm mo-muted">Вернуть на ведомость</div>
                      <div className="mt-1 flex flex-wrap gap-2">
                        {(hiddenPayrollQuery.data ?? []).map((person) => (
                          <button
                            key={person.user_id}
                            type="button"
                            className="btn-secondary px-3 py-1.5 text-sm"
                            onClick={() => restorePayrollMutation.mutate(person.user_id)}
                          >
                            {person.full_name}
                          </button>
                        ))}
                      </div>
                    </div>
                  ) : null}
                  <div className="mt-3 grid gap-3">
                    <label className="text-sm mo-muted">
                      ФИО
                      <input className="mo-input mt-1" value={payrollName} onChange={(e) => setPayrollName(e.target.value)} />
                    </label>
                    <label className="text-sm mo-muted">
                      Роль
                      <select className="mo-input mt-1" value={payrollRole} onChange={(e) => setPayrollRole(e.target.value)}>
                        <option value="manager">Менеджер</option>
                        <option value="curator">Куратор</option>
                        <option value="administrator">Администратор</option>
                        <option value="expert">Эксперт</option>
                        <option value="accountant">Бухгалтер</option>
                        <option value="rop">РОП</option>
                        <option value="admin">Админ воронки</option>
                      </select>
                    </label>
                    {payrollRole === "expert" ? (
                      <label className="text-sm mo-muted">
                        Специальность
                        <input
                          className="mo-input mt-1"
                          value={payrollSpec}
                          onChange={(e) => setPayrollSpec(e.target.value)}
                          list="payroll-sheet-specs"
                        />
                        <datalist id="payroll-sheet-specs">
                          {CRM_DN_SPECIALTY_SUGGESTIONS.map((s) => (
                            <option key={s} value={s} />
                          ))}
                        </datalist>
                      </label>
                    ) : null}
                    <label className="text-sm mo-muted">
                      Телефон, если есть
                      <input className="mo-input mt-1" value={payrollPhone} onChange={(e) => setPayrollPhone(e.target.value)} />
                    </label>
                    <div className="flex gap-2">
                      <button
                        type="button"
                        className="btn-primary flex-1 disabled:opacity-60"
                        disabled={
                          addPayrollMutation.isPending ||
                          payrollName.trim().length < 2 ||
                          (payrollRole === "expert" && payrollSpec.trim().length < 2)
                        }
                        onClick={() => addPayrollMutation.mutate()}
                      >
                        {addPayrollMutation.isPending ? "Добавление…" : "Добавить"}
                      </button>
                      <button type="button" className="btn-secondary" onClick={() => setPayrollAddOpen(false)}>
                        Закрыть
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            ) : null}
            <ExpensesPrintSign />
          </section>
        ) : null}

        {view === "journal" ? (
        <section className="expenses-month">
          <ExpensesPrintHead
            title="Журнал расходов"
            period={periodLabel(yearMonth)}
            total={money(total)}
          />
          <div className="expenses-month__head">
            <h2 className="expenses-month__title">За месяц</h2>
            <input
              className="mo-input expenses-month__search"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Поиск: кому, телефон, сумма, статья"
              aria-label="Поиск расхода"
            />
            <span className="expenses-month__total tabular-nums">
              {listQuery.isLoading
                ? "Итого: …"
                : search.trim()
                  ? `Найдено ${filtered.length} · ${money(total)} ${APP_CURRENCY}`
                  : `Итого: ${money(total)} ${APP_CURRENCY}${revenueRefundTotal > 0 ? ` · Возвраты: ${money(-revenueRefundTotal)} ${APP_CURRENCY}` : ""}`}
            </span>
          </div>
          {listQuery.isLoading ? (
            <p className="expenses-month__empty">Загрузка списка…</p>
          ) : listQuery.isError ? (
            <div className="expenses-month__empty space-y-2">
              <p className="text-sm text-[var(--mo-danger,#ef4444)]">
                {(listQuery.error as Error)?.message || "Не удалось загрузить расходы"}
              </p>
              <button
                type="button"
                className="btn-primary btn-table"
                onClick={() => void listQuery.refetch()}
              >
                Повторить
              </button>
            </div>
          ) : rows.length === 0 ? (
            <p className="expenses-month__empty">Пока нет расходов за этот месяц.</p>
          ) : filtered.length === 0 ? (
            <p className="expenses-month__empty">Ничего не найдено.</p>
          ) : (
            <>
              <ul className="expenses-month__cards md:hidden">
                {filtered.map((r) => (
                  <li
                    key={r.id}
                    data-expense-focus={r.id}
                    className={[
                      "expenses-month__card",
                      focusId === r.id ? "ring-2 ring-amber-400/70" : "",
                    ]
                      .filter(Boolean)
                      .join(" ")}
                  >
                    <div className="expenses-month__card-top">
                      <div className="min-w-0">
                        <div className="expenses-month__card-title">
                          {r.article || r.detail_category || "Расход"}
                        </div>
                        <div className="expenses-month__card-meta">
                          <span>{formatDateShort(r.txn_date)}</span>
                          {r.bank ? <span>{r.bank}</span> : null}
                          {r.brief_category ? <span>{r.brief_category}</span> : null}
                        </div>
                      </div>
                      <div className="text-right">
                        <div className="expenses-month__card-sum tabular-nums">{money(r.expense)}</div>
                        <ExpenseConfirm
                          row={r}
                          isOwner={isOwner}
                          pending={confirmMutation.isPending}
                          onDecide={(confirmed) => confirmMutation.mutate({ id: r.id, confirmed })}
                          onEdit={() => openEdit(r)}
                        />
                      </div>
                    </div>
                    {editId === r.id && editDraft ? (
                      <div className="mt-2">
                        <ExpenseEditForm
                          draft={editDraft}
                          staff={staffQuery.data ?? []}
                          pending={updateMutation.isPending}
                          onChange={setEditDraft}
                          onSave={() => updateMutation.mutate({ id: r.id, draft: editDraft })}
                          onClose={() => {
                            setEditId(null);
                            setEditDraft(null);
                          }}
                        />
                      </div>
                    ) : null}
                    <div className="expenses-month__card-grid">
                      {r.basis ? (
                        <div>
                          <span className="expenses-month__card-k">Основание</span>
                          <span>{r.basis}</span>
                        </div>
                      ) : null}
                      {r.counterparty ? (
                        <div>
                          <span className="expenses-month__card-k">Контрагент</span>
                          <span>{r.counterparty}</span>
                        </div>
                      ) : null}
                      {r.phone ? (
                        <div>
                          <span className="expenses-month__card-k">Телефон</span>
                          <span>{r.phone}</span>
                        </div>
                      ) : null}
                      {r.via_person ? (
                        <div>
                          <span className="expenses-month__card-k">Через</span>
                          <span>{r.via_person}</span>
                        </div>
                      ) : null}
                      {r.product_service ? (
                        <div>
                          <span className="expenses-month__card-k">Товар/услуга</span>
                          <span>{r.product_service}</span>
                        </div>
                      ) : null}
                      {r.detail_category ? (
                        <div>
                          <span className="expenses-month__card-k">Подробно</span>
                          <span>{r.detail_category}</span>
                        </div>
                      ) : null}
                    </div>
                  </li>
                ))}
              </ul>

              <div className="expenses-month__table-wrap hidden md:block">
                <table className="expenses-month__table">
                  <thead>
                    <tr>
                      <th>Дата</th>
                      <th>Сумма</th>
                      <th>Банк</th>
                      <th>Основание</th>
                      <th>Контрагенты</th>
                      <th>Телефон</th>
                      <th>Через</th>
                      <th>Товар/услуга</th>
                      <th>Статья</th>
                      <th>Подробно</th>
                      <th>Кратко</th>
                      <th>Подтверждение</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filtered.map((r) => (
                      <Fragment key={r.id}>
                      <tr
                        data-expense-focus={r.id}
                        className={focusId === r.id ? "bg-amber-500/10" : undefined}
                      >
                        <td className="tabular-nums whitespace-nowrap">{formatDateShort(r.txn_date)}</td>
                        <td className="tabular-nums whitespace-nowrap font-semibold">{money(r.expense)}</td>
                        <td>{r.bank || "—"}</td>
                        <td>{r.basis || "—"}</td>
                        <td>{r.counterparty || "—"}</td>
                        <td className="tabular-nums whitespace-nowrap">{r.phone || "—"}</td>
                        <td>{r.via_person || "—"}</td>
                        <td>{r.product_service || "—"}</td>
                        <td>{r.article || "—"}</td>
                        <td>{r.detail_category || "—"}</td>
                        <td>{r.brief_category || "—"}</td>
                        <td>
                          <ExpenseConfirm
                            row={r}
                            isOwner={isOwner}
                            pending={confirmMutation.isPending}
                            onDecide={(confirmed) => confirmMutation.mutate({ id: r.id, confirmed })}
                            onEdit={() => openEdit(r)}
                          />
                        </td>
                      </tr>
                      {editId === r.id && editDraft ? (
                        <tr>
                          <td colSpan={12}>
                            <ExpenseEditForm
                              draft={editDraft}
                              staff={staffQuery.data ?? []}
                              pending={updateMutation.isPending}
                              onChange={setEditDraft}
                              onSave={() => updateMutation.mutate({ id: r.id, draft: editDraft })}
                              onClose={() => {
                                setEditId(null);
                                setEditDraft(null);
                              }}
                            />
                          </td>
                        </tr>
                      ) : null}
                      </Fragment>
                    ))}
                  </tbody>
                  <tfoot>
                    <tr>
                      <td>Итого</td>
                      <td>
                        {money(total)} {APP_CURRENCY}
                      </td>
                      <td colSpan={10}>
                        {refundTotal > 0 ? (
                          <span className="text-xs mo-muted tabular-nums">
                            Возвраты отдельно: {money(refundTotal)} {APP_CURRENCY}
                          </span>
                        ) : null}
                      </td>
                    </tr>
                  </tfoot>
                </table>
              </div>
            </>
          )}
          {!listQuery.isLoading && !listQuery.isError && filtered.length === 0 ? (
            <p className="expenses-print-empty">За этот месяц записей нет.</p>
          ) : null}
          {refundRows.length > 0 ? (
            <div className="mt-4">
              <div className="expenses-month__head">
                <h2 className="expenses-month__title">Возвраты</h2>
                <span className="expenses-month__total tabular-nums">
                  {money(-revenueRefundTotal)} {APP_CURRENCY}
                </span>
              </div>
              <p className="mb-2 text-xs mo-muted">
                Снятия оплаты и возвраты. В итог расходов не входят, уменьшают выручку.
              </p>
              <ul className="expenses-month__cards md:hidden">
                {refundRows.map((r) => (
                  <li key={r.id} className="expenses-month__card">
                    <div className="expenses-month__card-top">
                      <div className="min-w-0">
                        <div className="expenses-month__card-title">{r.counterparty || "Без клиента"}</div>
                        <div className="expenses-month__card-meta">
                          <span>{formatDateShort(r.txn_date)}</span>
                          <span>{refundServiceName(r)}</span>
                        </div>
                      </div>
                      <div className="expenses-month__card-sum tabular-nums">{money(r.revenue)}</div>
                    </div>
                  </li>
                ))}
              </ul>
              <div className="expenses-month__table-wrap hidden md:block">
                <table className="expenses-month__table">
                  <thead>
                    <tr>
                      <th>Дата</th>
                      <th>Сумма</th>
                      <th>Клиент</th>
                      <th>Услуга</th>
                      <th>Телефон</th>
                    </tr>
                  </thead>
                  <tbody>
                    {refundRows.map((r) => (
                      <tr key={r.id}>
                        <td className="tabular-nums whitespace-nowrap">{formatDateShort(r.txn_date)}</td>
                        <td className="tabular-nums whitespace-nowrap font-semibold">{money(r.revenue)}</td>
                        <td>{r.counterparty || "—"}</td>
                        <td>{refundServiceName(r)}</td>
                        <td className="tabular-nums whitespace-nowrap">{r.phone || "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                  <tfoot>
                    <tr>
                      <td>Возвраты</td>
                      <td>
                        {money(-revenueRefundTotal)} {APP_CURRENCY}
                      </td>
                      <td colSpan={3} />
                    </tr>
                  </tfoot>
                </table>
              </div>
            </div>
          ) : null}
          <ExpensesPrintSign />
        </section>
        ) : null}
      </div>
    </div>
  );
}
