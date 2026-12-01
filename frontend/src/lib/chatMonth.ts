import { BOOKING_TIME_ZONE } from "@/lib/bookingTz";
import type { ChatThreadBucketCounts } from "@/lib/types";

const MONTH_LABELS_RU = [
  "январь",
  "февраль",
  "март",
  "апрель",
  "май",
  "июнь",
  "июль",
  "август",
  "сентябрь",
  "октябрь",
  "ноябрь",
  "декабрь",
] as const;

/** Текущий календарный месяц клиники (Asia/Dushanbe), не TZ браузера. */
export function currentYearMonth(at: Date = new Date()): string {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: BOOKING_TIME_ZONE,
    year: "numeric",
    month: "2-digit",
  }).formatToParts(at);
  const y = parts.find((p) => p.type === "year")?.value;
  const m = parts.find((p) => p.type === "month")?.value;
  if (!y || !m) {
    return `${at.getFullYear()}-${String(at.getMonth() + 1).padStart(2, "0")}`;
  }
  return `${y}-${m}`;
}

export function shiftYearMonth(ym: string, delta: number): string {
  const [y, m] = ym.split("-").map(Number);
  const d = new Date(y, m - 1 + delta, 1);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

export function formatChatMonthLabel(ym: string): string {
  const [y, m] = ym.split("-").map(Number);
  if (!y || !m || m < 1 || m > 12) return ym || "месяц";
  return `${MONTH_LABELS_RU[m - 1]} ${y}`;
}

/** Есть ли диалоги в ответе bucket-counts (стадии sales или clinic-бакеты). */
export function chatBucketCountsTotal(c: ChatThreadBucketCounts | undefined | null): number {
  if (!c) return 0;
  const stages = c.sales_stages
    ? Object.values(c.sales_stages).reduce((sum, n) => sum + (Number(n) || 0), 0)
    : 0;
  if (stages > 0) return stages;
  return (
    (c.transferred || 0) +
    (c.own || 0) +
    (c.sold || 0) +
    (c.awaiting_reply || 0) +
    (c.no_reply || 0)
  );
}

/**
 * Стартовый месяц списка чатов: текущий в TZ клиники;
 * если в нём пусто, а в предыдущем есть диалоги — предыдущий.
 */
export function pickDefaultChatMonth(opts: {
  currentYm: string;
  currentTotal: number;
  previousTotal: number;
}): string {
  const prev = shiftYearMonth(opts.currentYm, -1);
  if (opts.currentTotal <= 0 && opts.previousTotal > 0) return prev;
  return opts.currentYm;
}
