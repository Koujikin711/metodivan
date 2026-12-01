import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { useSearchParams, useNavigate } from "react-router-dom";
import toast from "react-hot-toast";

import { AccessDenied } from "@/components/AccessDenied";
import { PatientPhone, displayPatientPhone } from "@/components/PatientPhone";
import { ChatMediaVideo } from "@/components/ChatMediaVideo";
import { RefusalReasonModal } from "@/components/RefusalReasonModal";
import { isServerUnavailableError } from "@/components/ServerUnavailableState";
import { WaitingCallbackModal } from "@/components/WaitingCallbackModal";
import { useChatRealtime } from "@/hooks/useChatRealtime";
import { useCurrentUserMe } from "@/hooks/useCurrentUserMe";
import { apiFetch, getActiveCompanyId, getStoredToken, resolveApiUrl, resolveMediaUrl } from "@/lib/api";
import { APP_TIME_ZONE, parseApiDate } from "@/lib/apiDate";
import { decodeRoleFromToken } from "@/lib/auth";
import {
  chatDraftPreview,
  clearChatDraft,
  hasChatDraft,
  readChatDraft,
  writeChatDraft,
} from "@/lib/chatDrafts";
import { afterWonHref, afterWonNavState, stashAfterWonSale } from "@/lib/afterWonNavigate";
import { isRefusalStageName } from "@/lib/leadStageChips";
import { openLeadCard } from "@/lib/leadReturn";
import {
  chatBucketCountsTotal,
  currentYearMonth,
  formatChatMonthLabel,
  pickDefaultChatMonth,
  shiftYearMonth,
} from "@/lib/chatMonth";
import { formatMoney, formatCompactCount } from "@/lib/money";
import type {
  ChatMessage,
  ChatThread,
  ChatThreadBucket,
  ChatThreadBucketCounts,
  Lead,
  LeadStatusPatchResponse,
  PipelineStage,
  SalesStageKey,
} from "@/lib/types";

function threadPhoneForDisplay(t: ChatThread): string {
  const fromLead = displayPatientPhone({
    phone: t.lead_phone,
    phone_display: t.lead_phone_display,
  });
  if (fromLead !== "—") return fromLead;
  const ext = (t.external_chat_id || "").trim();
  if (!ext) return "—";
  const local = ext.includes("@") ? ext.split("@")[0] : ext;
  const digits = local.replace(/\D/g, "");
  if (digits.length >= 9) {
    return digits.startsWith("992") ? `+${digits}` : `+992${digits}`;
  }
  return local || "—";
}

/** Не показываем техническое имя интеграции в списке диалогов. */
function threadProviderLabel(provider: string | null | undefined): string | null {
  const raw = (provider || "").trim();
  if (!raw) return null;
  const key = raw.toLowerCase().replace(/\s+/g, "_");
  if (key === "green_api") return null;
  if (key === "instagram") return "Instagram";
  if (key === "telegram") return "Telegram";
  return raw;
}

function isHiddenIntegrationLabel(value: string | null | undefined): boolean {
  const key = (value || "").trim().toLowerCase().replace(/\s+/g, "_");
  return key === "green_api";
}

function threadDisplayTitle(t: ChatThread): string {
  const name = (t.lead_name || "").trim();
  if (name) return name;
  const title = (t.title || "").trim();
  if (title && !isHiddenIntegrationLabel(title)) return title;
  return `Диалог #${t.id}`;
}

const IMAGE_EXT_RE = /\.(jpe?g|png|gif|webp|bmp|svg|avif|heic|heif)(\?|#|$)/i;

function localDateKey(raw: string | null | undefined): string {
  if (!raw) return "";
  const d = parseApiDate(raw);
  if (!d) return "";
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: APP_TIME_ZONE,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(d);
}

function formatChatDateSeparator(raw: string | null | undefined): string {
  if (!raw) return "";
  const d = parseApiDate(raw);
  if (!d) return "";
  const now = new Date();
  const msgKey = localDateKey(raw);
  const todayKey = localDateKey(now.toISOString());
  if (msgKey === todayKey) return "Сегодня";
  const yesterdayKey = localDateKey(new Date(Date.now() - 86_400_000).toISOString());
  if (msgKey === yesterdayKey) return "Вчера";
  try {
    const opts: Intl.DateTimeFormatOptions =
      d.getFullYear() === now.getFullYear()
        ? { day: "numeric", month: "long", timeZone: APP_TIME_ZONE }
        : { day: "numeric", month: "long", year: "numeric", timeZone: APP_TIME_ZONE };
    return new Intl.DateTimeFormat("ru-RU", opts).format(d);
  } catch {
    return d.toLocaleDateString("ru-RU", { timeZone: APP_TIME_ZONE });
  }
}

function formatChatTime(raw: string | null | undefined): string {
  if (!raw) return "";
  const d = parseApiDate(raw);
  if (!d) return "";
  try {
    return new Intl.DateTimeFormat("ru-RU", {
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
      timeZone: APP_TIME_ZONE,
    }).format(d);
  } catch {
    const hh = String(d.getHours()).padStart(2, "0");
    const mm = String(d.getMinutes()).padStart(2, "0");
    return `${hh}:${mm}`;
  }
}

type DeliveryTone = "neutral" | "good" | "seen" | "bad";

function deliveryMeta(statusRaw: string | null | undefined): { label: string; tone: DeliveryTone } {
  const s = (statusRaw || "").trim().toLowerCase();
  if (!s) return { label: "", tone: "neutral" };
  if (s === "read" || s === "seen" || s === "viewed") return { label: "Просмотрено", tone: "seen" };
  if (s === "delivered") return { label: "Доставлено", tone: "good" };
  // «Отправлено» / «Отправка…» не показываем — достаточно времени
  if (s === "sent" || s === "sending") return { label: "", tone: "neutral" };
  if (s === "failed" || s === "error") return { label: "Не отправлено", tone: "bad" };
  return { label: statusRaw || "", tone: "neutral" };
}

function looksLikeImageAttachment(m: ChatMessage): boolean {
  if ((m.message_type ?? "text") === "image") return true;
  const mime = (m.media_mime || "").toLowerCase();
  if (mime.startsWith("image/")) return true;
  const name = (m.file_name || "").trim();
  if (name && IMAGE_EXT_RE.test(name)) return true;
  const raw = (m.media_url || "").trim();
  if (raw) {
    try {
      const path = new URL(raw, "https://example.com").pathname;
      if (IMAGE_EXT_RE.test(path)) return true;
    } catch {
      /* ignore */
    }
  }
  return false;
}

const AUDIO_EXT_RE = /\.(ogg|opus|mp3|m4a|aac|amr|webm|wav)(\?|#|$)/i;

function looksLikeAudioAttachment(m: ChatMessage): boolean {
  const mime = (m.media_mime || "").toLowerCase().split(";")[0].trim();
  if (mime.startsWith("audio/")) return true;
  const name = (m.file_name || "").trim();
  if (name && AUDIO_EXT_RE.test(name)) return true;
  const raw = (m.media_url || "").trim();
  if (raw) {
    try {
      const path = new URL(raw, "https://example.com").pathname;
      if (AUDIO_EXT_RE.test(path)) return true;
    } catch {
      /* ignore */
    }
  }
  return false;
}

function imageCaptionToShow(m: ChatMessage): string | null {
  const t = (m.text || "").trim();
  if (!t) return null;
  if (t === "📷 Фото" || t === "📎 Вложение") return null;
  const fn = (m.file_name || "").trim();
  if (fn && (t === fn || t === `📎 ${fn}`)) return null;
  return m.text;
}

/** Служебные подписи медиа — не дублируем рядом с плеером/превью. */
function isMediaPlaceholderText(text: string): boolean {
  const t = text.trim();
  if (!t) return true;
  if (/^[🎵🎤📷🎬📎]\s*/u.test(t)) return true;
  const low = t.toLowerCase();
  return (
    low === "файл" ||
    low === "вложение" ||
    low === "аудио" ||
    low === "голосовое" ||
    low === "голосовое сообщение" ||
    low === "фото" ||
    low === "видео"
  );
}

function audioCaptionToShow(m: ChatMessage): string | null {
  const t = (m.text || "").trim();
  if (!t || isMediaPlaceholderText(t)) return null;
  const fn = (m.file_name || "").trim();
  if (fn && (t === fn || t === `📎 ${fn}`)) return null;
  return t;
}

function documentLabelToShow(m: ChatMessage): string {
  const fn = (m.file_name || "").trim();
  if (fn) return fn;
  const t = (m.text || "").trim();
  if (t && !isMediaPlaceholderText(t)) return t;
  return "Документ";
}

function documentExtraCaption(m: ChatMessage, label: string): string | null {
  const t = (m.text || "").trim();
  if (!t || isMediaPlaceholderText(t)) return null;
  if (t === label || t === `📎 ${label}`) return null;
  return t;
}

/** Фото / видео / аудио — без цветной «текстовой» заливки пузыря. */
function isVisualMediaMessage(m: ChatMessage): boolean {
  const mt = m.message_type ?? "text";
  if (mt === "audio" || mt === "image" || mt === "video") return true;
  if (looksLikeAudioAttachment(m) || looksLikeImageAttachment(m)) return true;
  return false;
}

function isProtectedApiMediaUrl(url: string | null | undefined): boolean {
  const u = (url || "").trim();
  if (!u) return true;
  if (u.startsWith("/api/chat/messages/")) return true;
  try {
    const path = new URL(u, "https://example.com").pathname;
    return /^\/api\/chat\/messages\/\d+\/media\/?$/i.test(path);
  } catch {
    return false;
  }
}

function useInViewport(rootMargin = "240px"): {
  ref: { current: HTMLDivElement | null };
  visible: boolean;
} {
  const ref = useRef<HTMLDivElement | null>(null);
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    const el = ref.current;
    if (!el || visible) return;
    if (typeof IntersectionObserver === "undefined") {
      setVisible(true);
      return;
    }
    const obs = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) {
          setVisible(true);
          obs.disconnect();
        }
      },
      { rootMargin },
    );
    obs.observe(el);
    return () => obs.disconnect();
  }, [rootMargin, visible]);
  return { ref, visible };
}

function useProtectedMediaSrc(message: ChatMessage, enabled: boolean): {
  src: string | null;
  loading: boolean;
  failed: boolean;
} {
  const [src, setSrc] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!enabled) {
      setSrc(null);
      setLoading(false);
      setFailed(false);
      return;
    }
    const external = (message.media_url || "").trim();
    if (
      external &&
      /^https?:\/\//i.test(external) &&
      !external.toLowerCase().includes("downloadfile") &&
      !isProtectedApiMediaUrl(external)
    ) {
      setSrc(external);
      setLoading(false);
      setFailed(false);
      return;
    }

    let cancelled = false;
    let objectUrl: string | null = null;
    const path = `/api/chat/messages/${message.id}/media`;

    setLoading(true);
    setFailed(false);
    setSrc(null);

    void (async () => {
      try {
        const headers = new Headers();
        const token = getStoredToken();
        if (token) headers.set("Authorization", `Bearer ${token}`);
        const companyId = getActiveCompanyId();
        if (companyId != null) headers.set("X-Company-Id", String(companyId));
        const res = await fetch(resolveApiUrl(path), { headers });
        if (!res.ok) throw new Error(String(res.status));
        const blob = await res.blob();
        objectUrl = URL.createObjectURL(blob);
        if (!cancelled) {
          setSrc(objectUrl);
          setFailed(false);
        }
      } catch {
        if (!cancelled) {
          setSrc(null);
          setFailed(true);
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();

    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [message.id, message.media_url, enabled]);

  return { src, loading, failed };
}

function MessageBody({ m }: { m: ChatMessage }) {
  const { ref: mediaGateRef, visible: mediaInView } = useInViewport("280px");
  const mt = m.message_type ?? "text";
  const showAsAudio = mt === "audio" || looksLikeAudioAttachment(m);
  const hasMedia = mt !== "text" || Boolean((m.media_url || "").trim());
  const rawMedia = (m.media_url || "").trim();
  const needsProtectedFetch =
    hasMedia &&
    (isProtectedApiMediaUrl(rawMedia) || !/^https?:\/\//i.test(rawMedia) || rawMedia.toLowerCase().includes("downloadfile"));
  const { src: protectedSrc, loading: mediaLoading, failed: mediaFailed } = useProtectedMediaSrc(
    m,
    needsProtectedFetch && mediaInView,
  );
  const directUrl =
    !needsProtectedFetch && rawMedia && /^https?:\/\//i.test(rawMedia) ? resolveMediaUrl(rawMedia) : null;
  const url = protectedSrc ?? directUrl;
  const showAsImage =
    !showAsAudio &&
    mt !== "video" &&
    mt !== "audio" &&
    (mt === "image" || looksLikeImageAttachment(m));

  if (needsProtectedFetch && !mediaInView) {
    return (
      <div ref={mediaGateRef} className="min-h-[2.75rem] text-sm lux-caption">
        {m.text?.trim() || (showAsAudio ? "Голосовое…" : showAsImage ? "Фото…" : mt === "video" ? "Видео…" : "Медиа…")}
      </div>
    );
  }
  if (showAsImage) {
    const cap = imageCaptionToShow(m);
    if (url) {
      return (
        <div className="space-y-2">
          <a href={url} target="_blank" rel="noreferrer" className="block overflow-hidden rounded-lg">
            <img src={url} alt="" className="max-h-64 w-full object-contain" />
          </a>
          {cap ? <div>{cap}</div> : null}
        </div>
      );
    }
    if (mediaLoading) {
      return (
        <div className="space-y-2">
          <div className="flex h-32 max-w-xs items-center justify-center rounded-lg bg-[var(--mo-surface-elevated)] text-xs lux-caption">
            Загрузка фото…
          </div>
          {cap ? <div>{cap}</div> : null}
        </div>
      );
    }
    if (mediaFailed || m.text) {
      return (
        <div className="space-y-1">
          <div className="text-sm">{m.text || "📷 Фото"}</div>
          {mediaFailed ? (
            <div className="text-[11px] lux-caption">Файл не найден — нажмите «Догрузить медиа» вверху чата</div>
          ) : null}
        </div>
      );
    }
    return <div>{m.text || "📷 Фото"}</div>;
  }

  if (mt === "video" && url) {
    return (
      <div className="space-y-2">
        <ChatMediaVideo src={url} fileName={m.file_name} />
        {m.text && m.text !== "🎬 Видео" && !isMediaPlaceholderText(m.text) ? <div>{m.text}</div> : null}
      </div>
    );
  }

  if (showAsAudio && url) {
    const cap = audioCaptionToShow(m);
    return (
      <div className="chat-msg-media space-y-2">
        <audio src={url} controls className="chat-msg-audio" preload="metadata" />
        {cap ? <div>{cap}</div> : null}
      </div>
    );
  }

  if (url) {
    const label = documentLabelToShow(m);
    return (
      <div className="space-y-2">
        <a
          href={url}
          target="_blank"
          rel="noreferrer"
          className="inline-flex items-center gap-1.5 font-medium underline underline-offset-2 text-[var(--mo-accent-hover)] hover:opacity-90"
        >
          {label}
        </a>
        {documentExtraCaption(m, label) ? <div>{documentExtraCaption(m, label)}</div> : null}
      </div>
    );
  }

  return <span className="chat-msg-text">{m.text}</span>;
}

function MicIcon({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 24 24" fill="none" aria-hidden>
      <path
        fill="currentColor"
        d="M12 14a3 3 0 0 0 3-3V5a3 3 0 1 0-6 0v6a3 3 0 0 0 3 3zm5-3a5 5 0 0 1-10 0H5a7 7 0 0 0 6 6.92V20H9v2h6v-2h-2v-2.08A7 7 0 0 0 19 11h-2z"
      />
    </svg>
  );
}

function SendPlaneIcon({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 24 24" fill="none" aria-hidden>
      <path
        fill="currentColor"
        d="M3.4 20.4l17.45-7.48a1 1 0 000-1.84L3.4 3.6a.993.993 0 00-1.39.91L2 9.12c0 .5.37.93.87.99L17 12 2.87 13.88c-.5.07-.87.5-.87 1l.01 4.61c0 .71.73 1.2 1.39.91z"
      />
    </svg>
  );
}

function PaperclipIcon({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 24 24" fill="none" aria-hidden>
      <path
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinecap="round"
        strokeLinejoin="round"
        d="M21.44 11.05l-8.49 8.49a5.25 5.25 0 01-7.42-7.42l8.84-8.84a3.5 3.5 0 014.95 4.95l-8.84 8.84a1.75 1.75 0 01-2.47-2.47l7.78-7.78"
      />
    </svg>
  );
}

function MapPinIcon({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 24 24" fill="none" aria-hidden>
      <path
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinecap="round"
        strokeLinejoin="round"
        d="M12 21s7-4.5 7-11a7 7 0 10-14 0c0 6.5 7 11 7 11z"
      />
      <circle cx="12" cy="10" r="2.5" stroke="currentColor" strokeWidth="1.8" />
    </svg>
  );
}

function GalleryIcon({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 24 24" fill="none" aria-hidden>
      <rect x="3" y="5" width="18" height="14" rx="2" stroke="currentColor" strokeWidth="1.8" />
      <circle cx="8.5" cy="10" r="1.5" fill="currentColor" />
      <path
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinecap="round"
        strokeLinejoin="round"
        d="M3 16l5-4 4 3 3-2 6 5"
      />
    </svg>
  );
}

function FileDocIcon({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 24 24" fill="none" aria-hidden>
      <path
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinecap="round"
        strokeLinejoin="round"
        d="M14 3H7a2 2 0 00-2 2v14a2 2 0 002 2h10a2 2 0 002-2V8l-5-5z"
      />
      <path stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" d="M14 3v5h5M8 13h8M8 17h5" />
    </svg>
  );
}

type ClinicWhatsappLocation = {
  name_location: string;
  address: string;
  latitude: number;
  longitude: number;
};

const THREE_DAYS_MS = 3 * 24 * 60 * 60 * 1000;
const THREADS_PAGE_SIZE = 20;

const CHAT_BUCKET_TABS: { id: ChatThreadBucket; label: string; hint: string }[] = [
  { id: "transferred", label: "Переданные", hint: "После перераспределения" },
  { id: "own", label: "Мои", hint: "Изначально ваши" },
  { id: "awaiting_reply", label: "Ждут ответа", hint: "Клиент написал или новый лид без переписки" },
  { id: "sold", label: "Проданные", hint: "Закрытые сделки" },
];

/** Отдельно от стадий: кто написал, а ответа ещё нет. */
const AWAITING_REPLY_HINT = "Написали, им ещё не ответили";

/** Без «Новый лид» и «Архив» — они только в списке диалогов / авто. */
const SALES_STAGE_TABS: { id: SalesStageKey; label: string; hint: string; color: string }[] = [
  { id: "in_progress", label: "В работе", hint: "Ответил менеджер", color: "#0ea5e9" },
  { id: "unanswered", label: "Не ответили", hint: "Не взяли трубку", color: "#94a3b8" },
  { id: "waiting", label: "Ожидание", hint: "Ждём оплату / клиента", color: "#f59e0b" },
  { id: "won", label: "Удачно", hint: "Продано / записано", color: "#22c55e" },
  { id: "lost", label: "Отказ", hint: "Отказ клиента", color: "#ef4444" },
];

const SALES_STAGE_COLORS: Record<SalesStageKey, string> = {
  new: "#64748b",
  in_progress: "#0ea5e9",
  unanswered: "#94a3b8",
  waiting: "#f59e0b",
  won: "#22c55e",
  lost: "#ef4444",
  archive: "#78716c",
};

function isWaitingStageName(name: string | null | undefined): boolean {
  const n = (name || "").trim().toLowerCase();
  return n === "в ожидании" || (n.includes("ожид") && !n.includes("ответа"));
}

function salesStageKeyFromName(name: string | null | undefined): SalesStageKey | null {
  const n = (name || "").trim().toLowerCase();
  if (!n) return null;
  if (n.includes("не ответ")) return "unanswered";
  if (n.includes("нов")) return "new";
  if (n.includes("архив")) return "archive";
  if (n.includes("ожид")) return "waiting";
  if (n.includes("удач") || n.includes("успеш")) return "won";
  if (n.includes("отказ") || n.includes("потеря")) return "lost";
  if (n.includes("обработ") || n.includes("работ")) return "in_progress";
  return null;
}

function patchPinnedThreadLeadStage(
  prev: ChatThread | null,
  lead: Pick<Lead, "id" | "status_id" | "stage_name" | "manager_id" | "manager_name">,
): ChatThread | null {
  if (!prev || prev.lead_id !== lead.id) return prev;
  return {
    ...prev,
    lead_status_id: lead.status_id,
    lead_stage_name: lead.stage_name,
    lead_stage_key: salesStageKeyFromName(lead.stage_name),
    manager_id: lead.manager_id ?? prev.manager_id,
    manager_name: lead.manager_name ?? prev.manager_name,
  };
}

function stageColorForThread(t: Pick<ChatThread, "lead_stage_key" | "lead_stage_name">): string {
  if (t.lead_stage_key && SALES_STAGE_COLORS[t.lead_stage_key]) {
    return SALES_STAGE_COLORS[t.lead_stage_key];
  }
  const n = (t.lead_stage_name || "").trim().toLowerCase();
  if (n.includes("не ответ")) return SALES_STAGE_COLORS.unanswered;
  if (n.includes("нов")) return SALES_STAGE_COLORS.new;
  if (n.includes("обработ") || n.includes("работ")) return SALES_STAGE_COLORS.in_progress;
  if (n.includes("ожид")) return SALES_STAGE_COLORS.waiting;
  if (n.includes("удач") || n.includes("успеш")) return SALES_STAGE_COLORS.won;
  if (n.includes("отказ") || n.includes("потеря")) return SALES_STAGE_COLORS.lost;
  if (n.includes("архив")) return SALES_STAGE_COLORS.archive;
  return "var(--mo-text)";
}

function stageLabelForDisplay(name: string | null | undefined): string {
  const raw = (name || "").trim();
  if (raw === "В обработке") return "В работе";
  return raw;
}

function formatSaleMoney(raw: string | null | undefined): string {
  if (!raw) return "—";
  const n = Number(raw);
  if (!Number.isFinite(n)) return raw;
  return formatMoney(n, { digits: 0 });
}

function saleSummaryLine(t: ChatThread): string | null {
  if (!t.sale_service_title && !t.sale_amount && !t.sale_paid_amount) return null;
  const paid = formatSaleMoney(t.sale_paid_amount);
  const total = formatSaleMoney(t.sale_amount);
  const svc = (t.sale_service_title || "Услуга").trim();
  return `${svc} · оплачено ${paid}${total !== "—" ? ` из ${total}` : ""}`;
}

/** Зелёный: последнее сообщение от клиента (ждём ответ). Голубой: в пределах 3 суток с первого сообщения в чате. */
type ThreadAttention = "waiting_reply" | "recent_window" | "normal";

function threadAttention(t: ChatThread): ThreadAttention {
  if (t.last_message_direction === "in") return "waiting_reply";
  const raw = t.first_message_at;
  if (!raw) return "normal";
  const first = new Date(raw).getTime();
  if (Number.isNaN(first)) return "normal";
  if (Date.now() - first <= THREE_DAYS_MS) return "recent_window";
  return "normal";
}

function threadRowClasses(t: ChatThread, selected: boolean) {
  const base =
    "chat-thread-row flex w-full items-start gap-2 rounded-xl border px-2.5 py-1.5 text-left transition";
  if (selected) return [base, "chat-thread-row--selected"].join(" ");
  const attn = threadAttention(t);
  if (attn === "waiting_reply") return [base, "chat-thread-row--waiting"].join(" ");
  if (attn === "recent_window") return [base, "chat-thread-row--recent"].join(" ");
  return [base, "chat-thread-row--default"].join(" ");
}

export function ChatPage() {
  const qc = useQueryClient();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const messagesScrollRef = useRef<HTMLDivElement>(null);
  const threadsListRef = useRef<HTMLDivElement>(null);
  const threadsLoadMoreRef = useRef<HTMLDivElement>(null);
  const [tabVisible, setTabVisible] = useState(
    () => typeof document !== "undefined" && document.visibilityState === "visible",
  );

  useEffect(() => {
    const onVis = () => setTabVisible(document.visibilityState === "visible");
    document.addEventListener("visibilitychange", onVis);
    return () => document.removeEventListener("visibilitychange", onVis);
  }, []);

  const [threadSearch, setThreadSearch] = useState("");
  const [threadSearchDebounced, setThreadSearchDebounced] = useState("");
  const userRole = decodeRoleFromToken(getStoredToken());
  const companyId = getActiveCompanyId();
  const meQuery = useCurrentUserMe();
  const salesChatMode = meQuery.data?.chat_stages_enabled !== false;
  const showManagerChatBuckets =
    userRole === "manager" ||
    userRole === "admin" ||
    userRole === "owner" ||
    userRole === "accountant";
  const stageTabs = SALES_STAGE_TABS;
  const [chatBucket, setChatBucket] = useState<ChatThreadBucket>("own");
  /** null = все стадии. Со «Ждут ответа» не сочетается. */
  const [salesStageKey, setSalesStageKey] = useState<SalesStageKey | null>(null);
  /** null = весь месяц, как в WhatsApp: последнее сообщение сверху. */
  const [replyQueue, setReplyQueue] = useState<ChatThreadBucket | null>(null);
  /** Месяц последнего сообщения — календарь клиники; пустой текущий → прошлый с данными. */
  const clinicMonthDefault = useMemo(() => currentYearMonth(), []);
  const [chatMonth, setChatMonth] = useState(clinicMonthDefault);
  const userPickedMonthRef = useRef(false);
  const [monthDefaultReady, setMonthDefaultReady] = useState(false);
  const [statusOpen, setStatusOpen] = useState(false);
  const [waitingModalLeadId, setWaitingModalLeadId] = useState<number | null>(null);
  const [refusalModal, setRefusalModal] = useState<{
    leadId: number;
    statusId: number;
    stageName: string;
  } | null>(null);

  useChatRealtime(
    userRole === "manager" ||
      userRole === "admin" ||
      userRole === "owner" ||
      userRole === "accountant",
  );

  useEffect(() => {
    const t = window.setTimeout(() => setThreadSearchDebounced(threadSearch.trim()), 220);
    return () => window.clearTimeout(t);
  }, [threadSearch]);

  const bucketCountsQuery = useQuery({
    queryKey: ["chat-thread-bucket-counts", threadSearchDebounced, chatMonth],
    queryFn: () => {
      const p = new URLSearchParams();
      if (threadSearchDebounced) p.set("q", threadSearchDebounced);
      if (chatMonth) p.set("year_month", chatMonth);
      return apiFetch<ChatThreadBucketCounts>(`/api/chat/threads/bucket-counts?${p.toString()}`);
    },
    enabled: showManagerChatBuckets,
    refetchInterval: tabVisible ? 20000 : false,
    refetchOnWindowFocus: false,
  });

  const prevMonthCandidate = shiftYearMonth(clinicMonthDefault, -1);
  const prevMonthProbeQuery = useQuery({
    queryKey: ["chat-thread-bucket-counts", "", prevMonthCandidate, "default-month-probe"],
    queryFn: () => {
      const p = new URLSearchParams();
      p.set("year_month", prevMonthCandidate);
      return apiFetch<ChatThreadBucketCounts>(`/api/chat/threads/bucket-counts?${p.toString()}`);
    },
    enabled:
      showManagerChatBuckets &&
      !monthDefaultReady &&
      !userPickedMonthRef.current &&
      chatMonth === clinicMonthDefault &&
      !threadSearchDebounced,
    staleTime: 60_000,
    refetchOnWindowFocus: false,
  });

  useEffect(() => {
    if (!showManagerChatBuckets) {
      if (!monthDefaultReady) setMonthDefaultReady(true);
      return;
    }
    if (monthDefaultReady || userPickedMonthRef.current) return;
    if (threadSearchDebounced) return;
    if (chatMonth !== clinicMonthDefault) {
      setMonthDefaultReady(true);
      return;
    }
    if (!bucketCountsQuery.isSuccess) return;
    if (!prevMonthProbeQuery.isSuccess) {
      if (prevMonthProbeQuery.isError) setMonthDefaultReady(true);
      return;
    }
    const picked = pickDefaultChatMonth({
      currentYm: clinicMonthDefault,
      currentTotal: chatBucketCountsTotal(bucketCountsQuery.data),
      previousTotal: chatBucketCountsTotal(prevMonthProbeQuery.data),
    });
    if (picked !== chatMonth) setChatMonth(picked);
    setMonthDefaultReady(true);
  }, [
    showManagerChatBuckets,
    monthDefaultReady,
    threadSearchDebounced,
    chatMonth,
    clinicMonthDefault,
    bucketCountsQuery.isSuccess,
    bucketCountsQuery.data,
    prevMonthProbeQuery.isSuccess,
    prevMonthProbeQuery.isError,
    prevMonthProbeQuery.data,
    prevMonthCandidate,
  ]);

  const shiftChatMonth = (delta: number) => {
    userPickedMonthRef.current = true;
    setMonthDefaultReady(true);
    setChatMonth((m) => shiftYearMonth(m, delta));
  };

  const threadsQuery = useInfiniteQuery({
    queryKey: [
      "chat-threads",
      threadSearchDebounced,
      chatMonth,
      salesChatMode
        ? `stage:${salesStageKey ?? "all"}|reply:${replyQueue ?? "all"}`
        : showManagerChatBuckets
          ? chatBucket
          : "all",
    ],
    initialPageParam: 0,
    queryFn: ({ pageParam }) => {
      const p = new URLSearchParams();
      if (threadSearchDebounced) p.set("q", threadSearchDebounced);
      if (showManagerChatBuckets && chatMonth) p.set("year_month", chatMonth);
      if (showManagerChatBuckets) {
        if (salesChatMode) {
          if (salesStageKey) p.set("stage_key", salesStageKey);
          else if (replyQueue) p.set("bucket", replyQueue);
        } else {
          p.set("bucket", chatBucket);
        }
      }
      p.set("limit", String(THREADS_PAGE_SIZE));
      p.set("offset", String(pageParam));
      return apiFetch<ChatThread[]>(`/api/chat/threads?${p.toString()}`);
    },
    getNextPageParam: (lastPage, _pages, lastPageParam) => {
      if (lastPage.length < THREADS_PAGE_SIZE) return undefined;
      return Number(lastPageParam) + lastPage.length;
    },
    retry: (count, err) => {
      if (isServerUnavailableError(err)) return false;
      return count < 1;
    },
    refetchInterval: tabVisible ? 20000 : false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: true,
    placeholderData: (prev) => prev,
  });
  const [threadId, setThreadId] = useState<number | null>(null);
  /** Снимок открытого диалога — не теряется, если после ответа он выпал из вкладки/списка. */
  const [pinnedThread, setPinnedThread] = useState<ChatThread | null>(null);
  const leadFromQuery = Number(searchParams.get("lead_id"));
  const leadFromQueryValid = Number.isFinite(leadFromQuery) && leadFromQuery > 0;

  const threadByLeadQuery = useQuery({
    queryKey: ["chat-thread-by-lead", leadFromQuery],
    queryFn: () => apiFetch<ChatThread>(`/api/chat/threads/by-lead/${leadFromQuery}`),
    enabled: leadFromQueryValid && threadId == null,
    retry: false,
  });

  const threadByIdQuery = useQuery({
    queryKey: ["chat-thread", threadId, companyId],
    queryFn: () => apiFetch<ChatThread>(`/api/chat/threads/${threadId}`),
    enabled: threadId != null,
    staleTime: 15_000,
  });

  const allThreads = useMemo(() => {
    const pages = threadsQuery.data?.pages ?? [];
    const seen = new Set<number>();
    const merged: ChatThread[] = [];
    for (const page of pages) {
      for (const t of page) {
        if (seen.has(t.id)) continue;
        seen.add(t.id);
        merged.push(t);
      }
    }
    return merged;
  }, [threadsQuery.data]);

  useEffect(() => {
    if (!leadFromQueryValid || threadId != null) return;
    if (threadByLeadQuery.data) {
      openThread(threadByLeadQuery.data);
      // Открытие чата с «Новый лид» переводит в «В обработке» на бэке — обновим доску.
      void qc.invalidateQueries({ queryKey: ["leads"] });
      void qc.invalidateQueries({ queryKey: ["leads-table"] });
      void qc.invalidateQueries({ queryKey: ["leads-stage-counts"] });
      return;
    }
    const match = allThreads.find((t) => t.lead_id === leadFromQuery);
    if (match) openThread(match);
  }, [leadFromQueryValid, leadFromQuery, threadId, threadByLeadQuery.data, allThreads, qc]);

  useEffect(() => {
    if (!threadByLeadQuery.isError) return;
    const msg = (threadByLeadQuery.error as Error).message || "Чат не найден";
    toast.error(msg, { id: `chat-lead-${leadFromQuery}` });
  }, [threadByLeadQuery.isError, threadByLeadQuery.error, leadFromQuery]);

  function openThread(t: ChatThread) {
    setThreadId(t.id);
    setPinnedThread(t);
  }

  function closeChat() {
    setThreadId(null);
    setPinnedThread(null);
    setStatusOpen(false);
    if (searchParams.has("lead_id")) {
      const next = new URLSearchParams(searchParams);
      next.delete("lead_id");
      setSearchParams(next, { replace: true });
    }
  }

  const [text, setText] = useState("");
  const textRef = useRef(text);
  textRef.current = text;
  const draftThreadRef = useRef<number | null>(null);
  useEffect(() => {
    const el = composerRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
  }, [text]);

  const [draftTick, setDraftTick] = useState(0);
  // Черновик: при смене диалога текст не пропадает — вернёшься, и он на месте.
  useEffect(() => {
    const prev = draftThreadRef.current;
    if (prev != null && prev !== threadId) {
      writeChatDraft(prev, textRef.current);
      setDraftTick((n) => n + 1);
    }
    draftThreadRef.current = threadId;
    if (threadId == null) {
      setText("");
      return;
    }
    setText(readChatDraft(threadId));
  }, [threadId]);

  useEffect(() => {
    if (threadId == null) return;
    const t = window.setTimeout(() => {
      writeChatDraft(threadId, text);
      setDraftTick((n) => n + 1);
    }, 250);
    return () => window.clearTimeout(t);
  }, [threadId, text]);

  const [pendingFile, setPendingFile] = useState<File | null>(null);
  const [attachMenuOpen, setAttachMenuOpen] = useState(false);
  const [locOpen, setLocOpen] = useState(false);
  const [locBusy, setLocBusy] = useState(false);
  const [locError, setLocError] = useState("");
  const [isRecording, setIsRecording] = useState(false);
  const [voiceFinishing, setVoiceFinishing] = useState(false);
  const attachMenuRef = useRef<HTMLDivElement>(null);
  const [voiceDraftFile, setVoiceDraftFile] = useState<File | null>(null);
  const [voiceDraftUrl, setVoiceDraftUrl] = useState<string | null>(null);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const recordChunksRef = useRef<BlobPart[]>([]);
  const recordStreamRef = useRef<MediaStream | null>(null);
  const threadIdRef = useRef<number | null>(threadId);
  useEffect(() => {
    threadIdRef.current = threadId;
  }, [threadId]);

  const canSendMessage = Boolean(text.trim() || pendingFile || voiceDraftFile);
  /** На мобиле в открытом диалоге сразу без нижней панели — без скачка при фокусе/наборе */
  const hideMobileBottomNav = threadId != null;

  useEffect(() => {
    const root = document.documentElement;
    if (hideMobileBottomNav) root.setAttribute("data-chat-composing", "1");
    else root.removeAttribute("data-chat-composing");
    return () => root.removeAttribute("data-chat-composing");
  }, [hideMobileBottomNav]);

  /** Android/iOS: высота под клавиатуру — композер остаётся над ней */
  useEffect(() => {
    if (threadId == null) return;
    const vv = window.visualViewport;
    if (!vv) return;
    const sync = () => {
      const layoutH = window.innerHeight;
      const visibleH = vv.height;
      const offsetTop = vv.offsetTop || 0;
      const inset = Math.max(0, layoutH - visibleH - offsetTop);
      /* Порог: игнорируем мелкий jitter; на iOS/Android клавиатура обычно заметно больше */
      const px = inset < 48 ? 0 : Math.round(inset);
      document.documentElement.style.setProperty("--chat-keyboard-inset", `${px}px`);
    };
    vv.addEventListener("resize", sync);
    vv.addEventListener("scroll", sync);
    window.addEventListener("focusin", sync);
    window.addEventListener("focusout", sync);
    sync();
    return () => {
      vv.removeEventListener("resize", sync);
      vv.removeEventListener("scroll", sync);
      window.removeEventListener("focusin", sync);
      window.removeEventListener("focusout", sync);
      document.documentElement.style.removeProperty("--chat-keyboard-inset");
    };
  }, [threadId]);

  const clearPendingFile = () => {
    setPendingFile(null);
    if (fileInputRef.current) fileInputRef.current.value = "";
  };

  const selectedThread = useMemo(() => allThreads.find((t) => t.id === threadId) ?? null, [allThreads, threadId]);

  useEffect(() => {
    if (threadId == null) {
      setPinnedThread(null);
      return;
    }
    if (threadByIdQuery.data?.id === threadId) {
      setPinnedThread(threadByIdQuery.data);
      return;
    }
    if (selectedThread) setPinnedThread(selectedThread);
  }, [threadId, selectedThread, threadByIdQuery.data]);

  const activeThread = useMemo(() => {
    if (threadId == null) return null;
    if (threadByIdQuery.data?.id === threadId) return threadByIdQuery.data;
    const pinned = pinnedThread?.id === threadId ? pinnedThread : null;
    const fromList = selectedThread;
    if (pinned && fromList) {
      return {
        ...pinned,
        lead_status_id: fromList.lead_status_id ?? pinned.lead_status_id,
        lead_stage_name: fromList.lead_stage_name ?? pinned.lead_stage_name,
        lead_stage_key: fromList.lead_stage_key ?? pinned.lead_stage_key,
        manager_id: fromList.manager_id ?? pinned.manager_id,
        manager_name: fromList.manager_name ?? pinned.manager_name,
        updated_at: fromList.updated_at,
      };
    }
    return pinned ?? fromList;
  }, [threadId, threadByIdQuery.data, pinnedThread, selectedThread]);

  const selectedManagerLabel = useMemo(() => {
    const raw = (activeThread?.manager_name || "").trim();
    if (raw) return raw;
    return "—";
  }, [activeThread?.manager_name]);

  const showListOnMobile = threadId == null;
  const displayThreads = useMemo(() => {
    const list = [...allThreads];
    if (!showManagerChatBuckets) {
      list.sort((a, b) => {
        const aw = a.last_message_direction === "in" ? 1 : 0;
        const bw = b.last_message_direction === "in" ? 1 : 0;
        if (bw !== aw) return bw - aw;
        const ts = new Date(b.updated_at).getTime() - new Date(a.updated_at).getTime();
        if (ts !== 0) return ts;
        return b.id - a.id;
      });
    }
    return list;
  }, [allThreads, showManagerChatBuckets]);

  const prevChatBucketRef = useRef(chatBucket);
  useEffect(() => {
    if (!showManagerChatBuckets) return;
    if (prevChatBucketRef.current === chatBucket) return;
    prevChatBucketRef.current = chatBucket;
    closeChat();
  }, [chatBucket, showManagerChatBuckets]);

  const messagesQuery = useQuery({
    queryKey: ["chat-messages", threadId],
    queryFn: () =>
      apiFetch<ChatMessage[]>(`/api/chat/threads/${threadId}/messages?limit=50&offset=0`, {
        /* Бэкенд режет Green backfill ~3с; 10с — запас на сеть, без вечной «Загрузка…». */
        timeoutMs: 10_000,
      }),
    enabled: !!threadId,
    staleTime: 4_000,
    retry: (count, err) => {
      /* На телефоне 4×retry при 503 выглядят как вечная «Загрузка сообщений…» */
      if (isServerUnavailableError(err)) return false;
      return count < 1;
    },
    refetchInterval: tabVisible && threadId ? 12_000 : false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: true,
  });
  const [messagesSlow, setMessagesSlow] = useState(false);
  useEffect(() => {
    setMessagesSlow(false);
    if (!threadId || !messagesQuery.isPending || messagesQuery.data) return;
    const t = window.setTimeout(() => setMessagesSlow(true), 10_000);
    return () => window.clearTimeout(t);
  }, [threadId, messagesQuery.isPending, messagesQuery.dataUpdatedAt]);
  const [olderMessages, setOlderMessages] = useState<ChatMessage[]>([]);
  const [olderOffset, setOlderOffset] = useState(50);
  const [hasOlder, setHasOlder] = useState(true);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const stickToBottomRef = useRef(true);
  const loadingOlderRef = useRef(false);

  useEffect(() => {
    setOlderMessages([]);
    setOlderOffset(50);
    setHasOlder(true);
    stickToBottomRef.current = true;
  }, [threadId]);

  useEffect(() => {
    if (!threadsQuery.hasNextPage || threadsQuery.isFetchingNextPage) return;
    const root = threadsListRef.current;
    const target = threadsLoadMoreRef.current;
    if (!root || !target) return;
    const observer = new IntersectionObserver(
      (entries) => {
        const hit = entries.some((e) => e.isIntersecting);
        if (!hit) return;
        if (!threadsQuery.hasNextPage || threadsQuery.isFetchingNextPage) return;
        void threadsQuery.fetchNextPage();
      },
      { root, rootMargin: "120px" },
    );
    observer.observe(target);
    return () => observer.disconnect();
  }, [threadsQuery.hasNextPage, threadsQuery.isFetchingNextPage, threadsQuery.fetchNextPage, displayThreads.length]);

  const shownMessages = useMemo(() => {
    const byId = new Map<number, ChatMessage>();
    for (const m of [...olderMessages, ...(messagesQuery.data ?? [])]) byId.set(m.id, m);
    const seen = new Set<string>();
    const out: ChatMessage[] = [];
    for (const m of byId.values()) {
      const text = (m.text || "").trim();
      const sec = Math.floor(new Date(m.created_at).getTime() / 1000);
      const key = text.length >= 40 ? `${m.direction}|${text}|${sec}` : `id:${m.id}`;
      if (seen.has(key)) continue;
      seen.add(key);
      out.push(m);
    }
    out.sort((a, b) => {
      const ta = new Date(a.created_at).getTime();
      const tb = new Date(b.created_at).getTime();
      if (ta !== tb) return ta - tb;
      return a.id - b.id;
    });
    return out;
  }, [olderMessages, messagesQuery.data]);

  const lastMsgId = shownMessages.at(-1)?.id;
  const msgCount = shownMessages.length;
  useEffect(() => {
    if (msgCount === 0 || !stickToBottomRef.current) return;
    const box = messagesScrollRef.current;
    if (!box) return;
    box.scrollTo({ top: box.scrollHeight, behavior: "auto" });
  }, [threadId, lastMsgId, msgCount]);

  const loadOlderMessages = async () => {
    if (threadId == null || !hasOlder || loadingOlderRef.current) return;
    loadingOlderRef.current = true;
    setLoadingOlder(true);
    const box = messagesScrollRef.current;
    const prevHeight = box?.scrollHeight ?? 0;
    stickToBottomRef.current = false;
    try {
      const page = await apiFetch<ChatMessage[]>(
        `/api/chat/threads/${threadId}/messages?limit=50&offset=${olderOffset}`,
        { timeoutMs: 25_000 },
      );
      if (page.length < 50) setHasOlder(false);
      if (page.length > 0) {
        setOlderMessages((prev) => [...page, ...prev]);
        setOlderOffset((n) => n + page.length);
      }
      requestAnimationFrame(() => {
        if (!box) return;
        box.scrollTop += box.scrollHeight - prevHeight;
      });
    } catch {
      /* следующая попытка при прокрутке вверх */
    } finally {
      loadingOlderRef.current = false;
      setLoadingOlder(false);
    }
  };

  const sendMutation = useMutation({
    mutationFn: async (voiceOrOverrideFile?: File) => {
      if (threadId == null) throw new Error("Нет диалога");
      const fileToSend = voiceOrOverrideFile ?? pendingFile;
      if (fileToSend) {
        if (fileToSend.size === 0) {
          throw new Error("Файл пустой — запишите голос ещё раз.");
        }
        const fd = new FormData();
        fd.append("file", fileToSend);
        if (text.trim()) fd.append("text", text.trim());
        return apiFetch<ChatMessage>(`/api/chat/threads/${threadId}/messages/attachment`, {
          method: "POST",
          body: fd,
        });
      }
      if (!text.trim()) throw new Error("Пустое сообщение");
      return apiFetch<ChatMessage>(`/api/chat/threads/${threadId}/messages`, {
        method: "POST",
        body: JSON.stringify({ text }),
        // Бэкенд: Green ≤12с + быстрый отказ QR; не держать кнопку 45с.
        timeoutMs: 20_000,
      });
    },
    onSuccess: () => {
      setText("");
      if (threadId != null) clearChatDraft(threadId);
      setPendingFile(null);
      if (fileInputRef.current) fileInputRef.current.value = "";
      // Сначала лента текущего чата; список диалогов — следом (не блокирует ввод).
      void qc.invalidateQueries({ queryKey: ["chat-messages", threadId] });
      void qc.invalidateQueries({ queryKey: ["chat-thread", threadId] });
      void qc.invalidateQueries({ queryKey: ["chat-threads"] });
      void qc.invalidateQueries({ queryKey: ["chat-thread-bucket-counts"] });
    },
    onError: (e: Error) => toast.error(e.message || "Не удалось отправить", { duration: 7000 }),
  });

  const clinicLocationQuery = useQuery({
    queryKey: ["chat-clinic-location"],
    queryFn: () => apiFetch<ClinicWhatsappLocation>("/api/chat/clinic-location"),
    staleTime: 60 * 60 * 1000,
    enabled: locOpen,
  });

  useEffect(() => {
    if (!attachMenuOpen) return;
    function onDocPointerDown(e: MouseEvent | TouchEvent) {
      const el = attachMenuRef.current;
      if (!el) return;
      if (e.target instanceof Node && !el.contains(e.target)) {
        setAttachMenuOpen(false);
      }
    }
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") setAttachMenuOpen(false);
    }
    document.addEventListener("mousedown", onDocPointerDown);
    document.addEventListener("touchstart", onDocPointerDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDocPointerDown);
      document.removeEventListener("touchstart", onDocPointerDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [attachMenuOpen]);

  function openFilePicker(accept: string) {
    setAttachMenuOpen(false);
    const input = fileInputRef.current;
    if (!input) return;
    input.accept = accept;
    input.click();
  }

  async function sendLocation() {
    if (threadId == null || locBusy) return;
    setLocBusy(true);
    setLocError("");
    try {
      await apiFetch<ChatMessage>(`/api/chat/threads/${threadId}/messages/location`, {
        method: "POST",
        body: JSON.stringify({}),
        timeoutMs: 45_000,
      });
      setLocOpen(false);
      setLocError("");
      void qc.invalidateQueries({ queryKey: ["chat-messages", threadId] });
      void qc.invalidateQueries({ queryKey: ["chat-threads"] });
      void qc.invalidateQueries({ queryKey: ["chat-thread", threadId] });
      void qc.invalidateQueries({ queryKey: ["chat-thread-bucket-counts"] });
      toast.success("Локация отправлена в WhatsApp");
    } catch (e) {
      const msg = e instanceof Error ? e.message : "Не удалось отправить локацию";
      setLocError(msg);
      toast.error(msg, { duration: 6000 });
    } finally {
      setLocBusy(false);
    }
  }

  const leadForStatusQuery = useQuery({
    queryKey: ["lead", activeThread?.lead_id, "chat-status-pipeline"],
    queryFn: () => apiFetch<Lead>(`/api/leads/${activeThread!.lead_id}`),
    enabled: Boolean(
      salesChatMode &&
        statusOpen &&
        activeThread?.lead_id &&
        activeThread.pipeline_id == null,
    ),
  });
  const statusStagesPipelineId =
    activeThread?.pipeline_id ?? leadForStatusQuery.data?.pipeline_id ?? null;
  const statusStagesQuery = useQuery({
    queryKey: ["stages", statusStagesPipelineId, "chat-status"],
    queryFn: () =>
      apiFetch<PipelineStage[]>(
        statusStagesPipelineId
          ? `/api/stages?pipeline_id=${statusStagesPipelineId}`
          : "/api/stages",
      ),
    enabled: Boolean(salesChatMode && statusOpen && statusStagesPipelineId),
  });

  const setLeadStatusMutation = useMutation({
    mutationFn: async ({
      leadId,
      statusId,
      refusalReason,
    }: {
      leadId: number;
      statusId: number;
      stageName: string;
      refusalReason?: string;
    }) => {
      return apiFetch<LeadStatusPatchResponse>(`/api/leads/${leadId}/status`, {
        method: "PATCH",
        body: JSON.stringify({
          status_id: statusId,
          assign_to_me: true,
          ...(refusalReason ? { refusal_reason: refusalReason } : {}),
        }),
      });
    },
    onSuccess: (data, { stageName }) => {
      setPinnedThread((prev) => patchPinnedThreadLeadStage(prev, data));
      toast.success("Статус обновлён");
      setStatusOpen(false);
      void qc.invalidateQueries({ queryKey: ["chat-threads"] });
      void qc.invalidateQueries({ queryKey: ["chat-thread", threadId] });
      void qc.invalidateQueries({ queryKey: ["chat-thread-bucket-counts"] });
      void qc.invalidateQueries({ queryKey: ["leads"] });
      if (salesChatMode && stageName.trim() === "Удачно") {
        const href = afterWonHref(data.id, meQuery.data);
        const navState = afterWonNavState(data);
        if (href.startsWith("/kpi")) stashAfterWonSale(navState);
        toast.success(
          href.startsWith("/kpi")
            ? "Открываем «Добавить продажу»"
            : "Открываем онлайн-запись — специалист необязателен",
        );
        navigate(href, { state: href.startsWith("/kpi") ? navState : undefined });
      }
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const repairMediaMutation = useMutation({
    mutationFn: async () => {
      if (threadId == null) throw new Error("Нет диалога");
      return apiFetch<{ checked: number; repaired: number; failed: number }>(
        `/api/chat/threads/${threadId}/repair-media`,
        { method: "POST" },
      );
    },
    onSuccess: (data) => {
      void qc.invalidateQueries({ queryKey: ["chat-messages", threadId] });
      if (data.repaired > 0) {
        toast.success(`Догружено медиа: ${data.repaired}`);
      } else if (data.failed > 0) {
        toast.error(`Не удалось догрузить: ${data.failed} (ссылки Green API могли истечь)`);
      } else {
        toast.success("Все медиа уже на сервере");
      }
    },
    onError: (e: Error) => toast.error(e.message),
  });

  const stopVoiceRecording = () => {
    const mr = mediaRecorderRef.current;
    if (mr && mr.state === "recording") {
      try {
        mr.requestData();
      } catch {
        /* ignore */
      }
    }
    if (mr && mr.state !== "inactive") mr.stop();
  };

  useEffect(() => {
    return () => {
      stopVoiceRecording();
      recordStreamRef.current?.getTracks().forEach((t) => t.stop());
      if (voiceDraftUrl) URL.revokeObjectURL(voiceDraftUrl);
    };
  }, []);

  useEffect(() => {
    stopVoiceRecording();
    recordStreamRef.current?.getTracks().forEach((t) => t.stop());
    recordStreamRef.current = null;
    setIsRecording(false);
    setVoiceFinishing(false);
    if (voiceDraftUrl) URL.revokeObjectURL(voiceDraftUrl);
    setVoiceDraftUrl(null);
    setVoiceDraftFile(null);
  }, [threadId]);

  const clearVoiceDraft = () => {
    if (voiceDraftUrl) URL.revokeObjectURL(voiceDraftUrl);
    setVoiceDraftUrl(null);
    setVoiceDraftFile(null);
  };

  const startVoiceRecording = async () => {
    if (threadId == null) return;
    if (!navigator.mediaDevices?.getUserMedia) {
      toast.error("Запись голоса не поддерживается в этом браузере");
      return;
    }
    if (sendMutation.isPending || voiceFinishing) return;
    const startedForThread = threadId;
    try {
      setPendingFile(null);
      clearVoiceDraft();
      if (fileInputRef.current) fileInputRef.current.value = "";
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      recordStreamRef.current = stream;
      recordChunksRef.current = [];
      let mime = "";
      if (MediaRecorder.isTypeSupported("audio/ogg;codecs=opus")) mime = "audio/ogg;codecs=opus";
      else if (MediaRecorder.isTypeSupported("audio/webm;codecs=opus")) mime = "audio/webm;codecs=opus";
      else if (MediaRecorder.isTypeSupported("audio/webm")) mime = "audio/webm";
      else if (MediaRecorder.isTypeSupported("audio/mp4")) mime = "audio/mp4";
      const mr = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream);
      mediaRecorderRef.current = mr;
      const chosenMime = mr.mimeType || mime || "audio/webm";
      const isOgg = chosenMime.includes("ogg");
      mr.ondataavailable = (ev) => {
        if (ev.data.size > 0) recordChunksRef.current.push(ev.data);
      };
      mr.onstop = () => {
        stream.getTracks().forEach((t) => t.stop());
        recordStreamRef.current = null;
        mediaRecorderRef.current = null;
        setIsRecording(false);
        if (threadIdRef.current !== startedForThread) {
          setVoiceFinishing(false);
          return;
        }
        // WebKit / часть Chrome досылают последний chunk после onstop — без паузы сервер получает пустой файл.
        window.setTimeout(() => {
          if (threadIdRef.current !== startedForThread) {
            setVoiceFinishing(false);
            return;
          }
          const blob = new Blob(recordChunksRef.current, { type: chosenMime });
          if (blob.size < 256) {
            toast.error("Запись слишком короткая");
            setVoiceFinishing(false);
            return;
          }
          const ext =
            chosenMime.includes("mp4") || chosenMime.includes("m4a") || chosenMime.includes("aac")
              ? "m4a"
              : isOgg
                ? "ogg"
                : "webm";
          const file = new File([blob], `voice-${Date.now()}.${ext}`, { type: blob.type || chosenMime });
          const url = URL.createObjectURL(blob);
          setVoiceDraftFile(file);
          setVoiceDraftUrl(url);
          setVoiceFinishing(false);
        }, 150);
      };
      // Интервал + пауза после stop: иначе часть браузеров отдаёт 0 байт на сервер.
      mr.start(200);
      setIsRecording(true);
    } catch {
      setVoiceFinishing(false);
      recordStreamRef.current?.getTracks().forEach((t) => t.stop());
      recordStreamRef.current = null;
      toast.error("Нет доступа к микрофону. Разрешите запись в настройках браузера.");
    }
  };

  const toggleVoiceRecording = () => {
    if (isRecording) {
      const mr = mediaRecorderRef.current;
      setVoiceFinishing(true);
      if (!mr || mr.state === "inactive") {
        setVoiceFinishing(false);
        setIsRecording(false);
        recordStreamRef.current?.getTracks().forEach((t) => t.stop());
        recordStreamRef.current = null;
        return;
      }
      stopVoiceRecording();
      return;
    }
    void startVoiceRecording();
  };

  const sendVoiceDraft = () => {
    if (!voiceDraftFile || sendMutation.isPending) return;
    setVoiceFinishing(true);
    const file = voiceDraftFile;
    sendMutation.mutate(file, {
      onSuccess: () => clearVoiceDraft(),
      onError: () => {
        /* toast уже в sendMutation.onError — черновик голоса оставляем для повтора */
      },
      onSettled: () => setVoiceFinishing(false),
    });
  };

  if (userRole === "administrator") {
    return <AccessDenied message="Чаты недоступны для роли администратора клиники." />;
  }

  return (
    <div
      data-chat-page
      className={[
        "relative mx-auto flex h-full w-full max-w-none flex-col gap-2 sm:gap-3 lg:min-h-0 lg:flex-1 lg:gap-3 lg:overflow-hidden",
        "max-lg:m-0 max-lg:min-h-0 max-lg:flex-1 max-lg:gap-0 max-lg:overflow-hidden",
        "max-lg:h-full max-lg:max-h-full",
      ].join(" ")}
    >
      <header className="hidden shrink-0 lg:block">
        <h1 className="lux-heading-page text-xl sm:text-2xl">Чат</h1>
        {userRole === "manager" ? null : (
          <p className="mt-0.5 hidden text-sm lux-caption xl:block">
            Переписка с клиентами: текст, фото, видео, голос, файлы.
          </p>
        )}
      </header>

      <div
        className={[
          "grid min-h-0 flex-1 gap-3 lg:h-full lg:min-h-0 lg:grid-cols-[minmax(320px,360px)_minmax(0,1fr)] lg:gap-3 lg:overflow-hidden",
          "max-lg:h-full max-lg:gap-0",
        ].join(" ")}
      >
        <section
          className={[
            "mo-card chat-dialogs-rail flex min-h-0 flex-col overflow-hidden p-3 max-lg:rounded-none max-lg:border-0 max-lg:shadow-none max-lg:p-2.5 lg:h-full lg:min-w-[320px] lg:max-w-[360px] lg:shrink-0",
            "max-lg:h-full max-lg:min-h-0",
            showListOnMobile ? "mo-panel-enter flex" : "hidden lg:flex",
          ].join(" ")}
        >
          <div className="chat-dialogs-head mb-2 max-lg:mb-1.5">
            <div className="min-w-0 truncate text-base font-semibold tracking-tight text-[var(--mo-accent-hover)] max-lg:text-sm">
              Диалоги
            </div>
            {showManagerChatBuckets ? (
              <div className="chat-month-nav shrink-0" title="Диалоги, где последнее сообщение в этом месяце">
                <button
                  type="button"
                  className="chat-month-nav__btn"
                  aria-label="Предыдущий месяц"
                  onClick={() => shiftChatMonth(-1)}
                >
                  {"‹"}
                </button>
                <div className="chat-month-nav__label">{formatChatMonthLabel(chatMonth)}</div>
                <button
                  type="button"
                  className="chat-month-nav__btn"
                  aria-label="Следующий месяц"
                  onClick={() => shiftChatMonth(1)}
                >
                  {"›"}
                </button>
              </div>
            ) : null}
          </div>

          {showManagerChatBuckets ? (
            <div className="mb-2.5 shrink-0 max-lg:mb-2 sm:mb-3">
              <div
                className={
                  salesChatMode
                    ? "chat-stage-tabs chat-stage-tabs--sales"
                    : "chat-stage-tabs grid grid-cols-2 gap-1.5 sm:grid-cols-4"
                }
              >
                {(salesChatMode ? stageTabs : CHAT_BUCKET_TABS).map((tab) => {
                  const active = salesChatMode
                    ? salesStageKey === tab.id
                    : chatBucket === (tab.id as ChatThreadBucket);
                  const count = salesChatMode
                    ? bucketCountsQuery.data?.sales_stages?.[tab.id as SalesStageKey] ?? 0
                    : tab.id === "transferred"
                      ? bucketCountsQuery.data?.transferred ?? 0
                      : tab.id === "own"
                        ? bucketCountsQuery.data?.own ?? 0
                        : tab.id === "sold"
                          ? bucketCountsQuery.data?.sold ?? 0
                          : bucketCountsQuery.data?.awaiting_reply ?? 0;
                  const stageColor =
                    salesChatMode && "color" in tab ? (tab as { color: string }).color : undefined;
                  return (
                    <button
                      key={tab.id}
                      type="button"
                      data-bucket={tab.id}
                      title={
                        salesChatMode
                          ? active
                            ? `${tab.hint} · нажмите ещё раз, чтобы снять фильтр`
                            : tab.hint
                          : tab.hint
                      }
                      onClick={() => {
                        if (salesChatMode) {
                          setReplyQueue(null);
                          setSalesStageKey((prev) =>
                            prev === (tab.id as SalesStageKey) ? null : (tab.id as SalesStageKey),
                          );
                        } else {
                          setChatBucket(tab.id as ChatThreadBucket);
                        }
                      }}
                      className={[
                        "chat-bucket-tab flex min-h-[2.85rem] flex-col items-center justify-center rounded-xl border px-1 py-1 text-center transition touch-manipulation sm:min-h-[3.25rem] sm:rounded-2xl sm:px-1.5 sm:py-1.5",
                        active ? "is-active" : "",
                      ].join(" ")}
                      style={
                        stageColor
                          ? ({
                              ["--chat-stage-color" as string]: stageColor,
                            } as CSSProperties)
                          : undefined
                      }
                    >
                      <span className="max-w-full truncate text-[9px] font-semibold leading-tight tracking-wide text-[var(--mo-text-muted)] sm:text-[10px]">
                        {tab.label}
                      </span>
                      <span
                        className="mt-0.5 text-sm font-bold tabular-nums leading-none text-[var(--mo-text)] sm:mt-1 sm:text-base"
                        title={String(count)}
                      >
                        {formatCompactCount(count)}
                      </span>
                    </button>
                  );
                })}
                {salesChatMode ? (
                  <button
                    type="button"
                    data-reply-queue="awaiting_reply"
                    data-bucket="awaiting_reply"
                    title={AWAITING_REPLY_HINT}
                    onClick={() => {
                      setSalesStageKey(null);
                      setReplyQueue((prev) => (prev === "awaiting_reply" ? null : "awaiting_reply"));
                    }}
                    className={[
                      "chat-bucket-tab chat-reply-tab flex min-h-[2.85rem] flex-col items-center justify-center rounded-xl border px-1 py-1 text-center transition touch-manipulation sm:min-h-[3.25rem] sm:rounded-2xl sm:px-1.5 sm:py-1.5",
                      replyQueue === "awaiting_reply" ? "is-active" : "",
                    ].join(" ")}
                  >
                    <span className="max-w-full truncate text-[9px] font-semibold leading-tight tracking-wide text-[var(--mo-text-muted)] sm:text-[10px]">
                      Ждут ответа
                    </span>
                    <span
                      className="mt-0.5 text-sm font-bold tabular-nums leading-none text-[var(--mo-text)] sm:mt-1 sm:text-base"
                      title={String(bucketCountsQuery.data?.awaiting_reply ?? 0)}
                    >
                      {formatCompactCount(bucketCountsQuery.data?.awaiting_reply ?? 0)}
                    </span>
                  </button>
                ) : null}
              </div>
            </div>
          ) : null}

          <input
            value={threadSearch}
            onChange={(e) => setThreadSearch(e.target.value)}
            placeholder="Поиск: имя, телефон, чат…"
            className="mb-2 w-full shrink-0 rounded-2xl border border-[var(--mo-border)] bg-[var(--mo-surface)] px-3.5 py-2.5 text-sm text-[var(--mo-text)] shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] placeholder:mo-muted max-lg:py-2"
          />
          {threadsQuery.isLoading && <p className="text-sm lux-caption">Загрузка…</p>}
          {threadsQuery.isError && !isServerUnavailableError(threadsQuery.error) && (
            <p className="text-sm text-[var(--mo-danger)]">{(threadsQuery.error as Error).message}</p>
          )}
          <div
            ref={threadsListRef}
            className="min-h-0 flex-1 space-y-1 overflow-y-auto overscroll-contain pr-1"
          >
            {displayThreads.map((t) => {
              const unread = t.unread_count ?? 0;
              const manager = (t.manager_name || "").trim();
              const phoneShown = threadPhoneForDisplay(t) !== "—";
              const saleLine = saleSummaryLine(t);
              // draftTick — чтобы список обновил превью при наборе / смене чата
              void draftTick;
              const draftLine =
                t.id !== threadId && hasChatDraft(t.id) ? chatDraftPreview(t.id) : null;
              return (
                <button
                  key={t.id}
                  type="button"
                  onClick={() => openThread(t)}
                  className={threadRowClasses(t, t.id === threadId)}
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex min-w-0 items-baseline gap-2">
                      <div className="min-w-0 truncate text-[13px] font-semibold leading-tight text-[var(--mo-text)]">
                        {threadDisplayTitle(t)}
                      </div>
                      {phoneShown ? (
                        <div className="shrink-0 truncate text-[11px] tabular-nums leading-tight mo-muted">
                          <PatientPhone
                            value={{
                              phone: t.lead_phone,
                              phone_display: t.lead_phone_display || threadPhoneForDisplay(t),
                              phone_can_view_full: t.lead_phone_can_view_full,
                            }}
                          />
                        </div>
                      ) : null}
                    </div>
                    {t.lead_stage_name || manager ? (
                      <div className="mt-0.5 truncate text-[11px] leading-tight mo-muted">
                        {t.lead_stage_name ? (
                          <span className="font-semibold" style={{ color: stageColorForThread(t) }}>
                            {stageLabelForDisplay(t.lead_stage_name)}
                          </span>
                        ) : null}
                        {t.lead_stage_name && manager ? <span className="mx-1 opacity-50">·</span> : null}
                        {manager || null}
                      </div>
                    ) : null}
                    {saleLine ? (
                      <div className="mt-0.5 truncate text-[10px] font-medium leading-tight text-[var(--mo-accent-hover)]">
                        {saleLine}
                      </div>
                    ) : null}
                    {draftLine ? (
                      <div
                        className="mt-0.5 truncate text-[11px] leading-tight mo-muted"
                        title={`Черновик: ${draftLine}`}
                      >
                        <span className="font-medium text-amber-600 dark:text-amber-400">Черновик:</span>{" "}
                        <span className="font-normal">{draftLine}</span>
                      </div>
                    ) : null}
                    {t.is_transferred && chatBucket !== "transferred" ? (
                      <div className="mt-0.5 text-[10px] font-medium leading-tight text-[var(--mo-warning)]">Передан вам</div>
                    ) : null}
                  </div>
                  {unread > 0 ? (
                    <span
                      className="mt-0.5 flex h-6 min-w-6 shrink-0 items-center justify-center rounded-full bg-emerald-500 px-1.5 text-[11px] font-bold leading-none text-white shadow-sm tabular-nums"
                      title={`Непрочитано: ${unread}`}
                    >
                      {unread > 99 ? "99+" : unread}
                    </span>
                  ) : draftLine ? (
                    <span
                      className="mt-0.5 shrink-0 rounded-md bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-semibold leading-tight text-amber-700 dark:text-amber-300"
                      title="Есть черновик"
                    >
                      ✎
                    </span>
                  ) : null}
                </button>
              );
            })}
            {!threadsQuery.isLoading && displayThreads.length === 0 && (
              <p className="text-sm mo-muted">
                {showManagerChatBuckets
                  ? salesChatMode
                    ? `Нет диалогов за ${formatChatMonthLabel(chatMonth)}${
                        salesStageKey
                          ? ` в «${stageTabs.find((t) => t.id === salesStageKey)?.label ?? salesStageKey}»`
                          : replyQueue === "awaiting_reply"
                            ? " · Ждут ответа"
                            : ""
                      }`
                    : chatBucket === "transferred"
                      ? "Нет переданных лидов"
                      : chatBucket === "own"
                        ? "Нет ваших диалогов"
                        : chatBucket === "sold"
                          ? "Нет проданных пациентов"
                          : "Нет диалогов, где ждут вашего ответа"
                  : "Пока нет диалогов"}
              </p>
            )}
            {threadsQuery.isFetchingNextPage && (
              <p className="py-1 text-center text-xs mo-muted">Загрузка ещё…</p>
            )}
            <div ref={threadsLoadMoreRef} className="h-1 w-full" aria-hidden />
          </div>
        </section>

        <section
          className={[
            "mo-section chat-thread-panel flex h-full min-h-0 min-w-0 flex-col overflow-hidden p-3 shadow-inner backdrop-blur-sm sm:p-4 lg:h-full",
            "max-lg:rounded-none max-lg:border-0 max-lg:shadow-none max-lg:p-2",
            threadId == null ? "hidden lg:flex" : "mo-panel-enter flex",
            "max-lg:h-full max-lg:min-h-0",
          ].join(" ")}
        >
          {threadId == null && (
            <p className="flex flex-1 items-center justify-center text-sm mo-muted lg:flex">
              Выберите диалог слева.
            </p>
          )}
          {threadId != null && (
            <>
              <div className="chat-thread-header flex shrink-0 items-start gap-1.5 border-b border-[var(--mo-border)] pb-2 pt-0.5 max-lg:gap-1 max-lg:pb-1.5">
                <button
                  type="button"
                  className="chat-thread-header-btn chat-thread-header-btn--back lg:hidden"
                  onClick={closeChat}
                  aria-label="Назад к списку диалогов"
                >
                  <span aria-hidden>←</span>
                  <span className="max-lg:hidden">Назад</span>
                </button>
                <div className="min-w-0 flex-1">
                  {activeThread?.lead_id ? (
                    <button
                      type="button"
                      className="lux-subheading block max-w-full truncate text-left text-sm text-sky-300 underline decoration-sky-400/35 underline-offset-4 transition hover:text-sky-200 sm:text-base max-lg:text-[13px]"
                      title="Открыть карточку клиента"
                      onClick={() => openLeadCard(navigate, Number(activeThread.lead_id))}
                    >
                      {threadDisplayTitle(activeThread)}
                    </button>
                  ) : (
                    <div className="lux-subheading truncate text-sm sm:text-base max-lg:text-[13px]">
                      {activeThread ? threadDisplayTitle(activeThread) : `Диалог #${threadId}`}
                    </div>
                  )}
                  {activeThread ? (
                    <>
                      <div className="mt-0.5 text-sm font-semibold tracking-wide text-[var(--mo-text)] tabular-nums max-lg:text-xs">
                        {threadPhoneForDisplay(activeThread) !== "—" ? (
                          <PatientPhone
                            value={{
                              phone: activeThread.lead_phone,
                              phone_display:
                                activeThread.lead_phone_display || threadPhoneForDisplay(activeThread),
                              phone_can_view_full: activeThread.lead_phone_can_view_full,
                            }}
                          />
                        ) : (
                          <span className="text-xs font-normal lux-caption">Номер не указан</span>
                        )}
                      </div>
                      <div className="chat-thread-meta">
                        {activeThread.lead_stage_name ? (
                          <div className="text-[11px] mo-muted sm:text-xs max-lg:text-[10px]">
                            Стадия:{" "}
                            <span
                              className="font-semibold"
                              style={{ color: stageColorForThread(activeThread) }}
                            >
                              {stageLabelForDisplay(activeThread.lead_stage_name)}
                            </span>
                          </div>
                        ) : null}
                        {saleSummaryLine(activeThread) ? (
                          <div className="text-xs font-medium text-[var(--mo-accent-hover)] sm:text-sm max-lg:text-[10px]">
                            {saleSummaryLine(activeThread)}
                          </div>
                        ) : null}
                        {(() => {
                          const providerLabel = threadProviderLabel(activeThread.provider);
                          if (!providerLabel && !selectedManagerLabel) return null;
                          return (
                            <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs lux-caption max-lg:text-[10px]">
                              {providerLabel ? <span>{providerLabel}</span> : null}
                              {providerLabel && selectedManagerLabel ? (
                                <span className="opacity-60">·</span>
                              ) : null}
                              {selectedManagerLabel ? (
                                <span>
                                  Ответственный:{" "}
                                  <span className="text-[var(--mo-text)]/90">{selectedManagerLabel}</span>
                                </span>
                              ) : null}
                            </div>
                          );
                        })()}
                      </div>
                    </>
                  ) : null}
                </div>
                <div className="chat-thread-header-actions flex shrink-0 flex-row items-center gap-1 lg:gap-1.5">
                  <button
                    type="button"
                    className="chat-thread-header-btn shrink-0"
                    disabled={repairMediaMutation.isPending}
                    onClick={() => repairMediaMutation.mutate()}
                    title="Догрузить голосовые и фото, если не отображаются"
                  >
                    <span className="lg:hidden">
                      {repairMediaMutation.isPending ? "…" : "Медиа"}
                    </span>
                    <span className="hidden lg:inline">
                      {repairMediaMutation.isPending ? "Догрузка…" : "Догрузить медиа"}
                    </span>
                  </button>
                  {salesChatMode && activeThread?.lead_id ? (
                    <button
                      type="button"
                      className="chat-thread-header-btn shrink-0"
                      onClick={() => setStatusOpen((v) => !v)}
                      title="Сменить стадию и взять лид на себя"
                    >
                      Статус
                    </button>
                  ) : null}
                </div>
              </div>

              {statusOpen && salesChatMode && activeThread?.lead_id ? (
                <div className="shrink-0 border-b border-[var(--mo-border)] py-2">
                  {userRole === "manager" ? null : (
                    <p className="mb-1.5 text-[11px] mo-muted">
                      Вручную: В работе / Не ответили / В ожидании / Удачно / Отказ. «Не ответили» и
                      «В ожидании» только вручную — чат сам туда не переводит. «Новый лид» — автоматически.
                    </p>
                  )}
                  <div className="flex flex-wrap gap-1.5">
                    {(statusStagesQuery.data ?? [])
                      .slice()
                      .filter((s) => {
                        const n = s.name.trim();
                        return (
                          n === "В обработке" ||
                          n === "В работе" ||
                          n === "Не ответили" ||
                          n === "В ожидании" ||
                          n === "Удачно" ||
                          n === "Отказ"
                        );
                      })
                      .sort((a, b) => a.order - b.order || a.id - b.id)
                      .map((s) => {
                        const current = activeThread.lead_status_id === s.id;
                        const label = s.name.trim() === "В обработке" ? "В работе" : s.name;
                        return (
                          <button
                            key={s.id}
                            type="button"
                            disabled={setLeadStatusMutation.isPending || current}
                            onClick={() => {
                              const leadId = Number(activeThread.lead_id);
                              if (isWaitingStageName(s.name)) {
                                setStatusOpen(false);
                                setWaitingModalLeadId(leadId);
                                return;
                              }
                              if (isRefusalStageName(s.name)) {
                                setStatusOpen(false);
                                setRefusalModal({
                                  leadId,
                                  statusId: s.id,
                                  stageName: s.name,
                                });
                                return;
                              }
                              setLeadStatusMutation.mutate({
                                leadId,
                                statusId: s.id,
                                stageName: s.name,
                              });
                            }}
                            className={[
                              "min-h-10 rounded-lg border px-3 py-2 text-sm transition sm:min-h-0 sm:px-2.5 sm:py-1.5 sm:text-xs",
                              current
                                ? "border-[var(--mo-accent)] bg-[var(--mo-accent-soft)] font-semibold text-[var(--mo-text)]"
                                : "border-[var(--mo-border)] text-[var(--mo-text)] hover:bg-[var(--mo-accent-soft)] disabled:opacity-50",
                            ].join(" ")}
                            style={{ borderLeftWidth: 3, borderLeftColor: s.color }}
                          >
                            {label}
                          </button>
                        );
                      })}
                    {statusStagesQuery.isLoading ||
                    (activeThread.pipeline_id == null && leadForStatusQuery.isLoading) ? (
                      <span className="text-xs mo-muted">Загрузка стадий…</span>
                    ) : null}
                    {!statusStagesQuery.isLoading &&
                    statusStagesPipelineId != null &&
                    (statusStagesQuery.data ?? []).every((s) => s.name.trim() !== "Удачно") ? (
                      <span className="text-xs text-[var(--mo-danger)]">
                        В воронке нет стадии «Удачно»
                      </span>
                    ) : null}
                    {statusOpen &&
                    activeThread.pipeline_id == null &&
                    leadForStatusQuery.isError ? (
                      <span className="text-xs text-[var(--mo-danger)]">
                        Не удалось определить воронку лида
                      </span>
                    ) : null}
                  </div>
                </div>
              ) : null}

              <div className="flex min-h-0 flex-1 flex-col">
              <div
                ref={messagesScrollRef}
                className="chat-thread min-h-0 flex-1 space-y-3 overflow-y-auto overscroll-contain px-1 py-3 sm:px-2"
                onScroll={() => {
                  const box = messagesScrollRef.current;
                  if (!box) return;
                  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
                  stickToBottomRef.current = nearBottom;
                  if (box.scrollTop < 70) void loadOlderMessages();
                }}
              >
                {messagesQuery.isPending && !messagesQuery.data && !messagesQuery.isError && (
                  <div className="space-y-2 py-2">
                    <p className="text-sm lux-caption">Загрузка сообщений…</p>
                    {messagesSlow ? (
                      <div className="space-y-2">
                        <p className="text-xs mo-muted">Долго нет ответа — можно повторить.</p>
                        <button
                          type="button"
                          className="chat-thread-header-btn min-h-10 px-3"
                          onClick={() => void messagesQuery.refetch()}
                        >
                          Повторить
                        </button>
                      </div>
                    ) : null}
                  </div>
                )}
                {messagesQuery.isError && !messagesQuery.data && (
                  <div className="space-y-2 py-2">
                    <p className="text-sm text-[var(--mo-danger,#ef4444)]">
                      {(messagesQuery.error as Error)?.message || "Не удалось загрузить сообщения"}
                    </p>
                    <button
                      type="button"
                      className="chat-thread-header-btn min-h-10 px-3"
                      onClick={() => void messagesQuery.refetch()}
                    >
                      Повторить
                    </button>
                  </div>
                )}
                {loadingOlder ? <p className="text-center text-xs mo-muted">Ранние сообщения…</p> : null}
                {shownMessages.map((m, idx, arr) => {
                  const isOut = m.direction === "out";
                  const time = formatChatTime(m.created_at);
                  const meta = isOut ? deliveryMeta(m.delivery_status) : null;
                  const dayKey = localDateKey(m.created_at);
                  const prevDayKey = idx > 0 ? localDateKey(arr[idx - 1]?.created_at) : "";
                  const showDateSep = !!dayKey && dayKey !== prevDayKey;

                  const metaToneClass =
                    meta?.tone === "seen"
                      ? "chat-msg-meta--seen"
                      : meta?.tone === "good"
                        ? "chat-msg-meta--good"
                        : meta?.tone === "bad"
                          ? "chat-msg-meta--bad"
                          : "chat-msg-meta";

                  const isMedia = isVisualMediaMessage(m);

                  return (
                    <Fragment key={m.id}>
                      {showDateSep ? (
                        <div className="chat-date-sep">
                          <span className="chat-date-sep__pill">
                            {formatChatDateSeparator(m.created_at)}
                          </span>
                        </div>
                      ) : null}
                      <div
                        className={[
                          "chat-msg",
                          isOut ? "chat-msg-out" : "chat-msg-in",
                          isMedia ? "chat-msg--media" : "chat-msg--text",
                        ].join(" ")}
                      >
                        <MessageBody m={m} />
                        <span className="chat-msg-footer">
                          {time ? (
                            <span title={formatChatDateSeparator(m.created_at)}>{time}</span>
                          ) : null}
                          {isOut && meta?.label ? <span className={metaToneClass}>{meta.label}</span> : null}
                        </span>
                      </div>
                    </Fragment>
                  );
                })}
                {!messagesQuery.isLoading && shownMessages.length === 0 && (
                  <p className="text-sm mo-muted">Нет сообщений.</p>
                )}
                <div ref={messagesEndRef} aria-hidden />
              </div>

              <form
                className="chat-composer shrink-0 border-t border-[var(--mo-border)] bg-[var(--mo-surface-elevated)] pt-2 pb-[max(0.35rem,env(safe-area-inset-bottom))] lg:rounded-2xl lg:border lg:bg-[var(--mo-surface-elevated)] lg:p-3 lg:pb-3"
                onSubmit={(e) => {
                  e.preventDefault();
                  if (isRecording || voiceFinishing) return;
                  if (voiceDraftFile) {
                    sendVoiceDraft();
                    return;
                  }
                  if (!text.trim() && !pendingFile) return;
                  sendMutation.mutate(undefined);
                }}
              >
                <input
                  ref={fileInputRef}
                  type="file"
                  accept="image/*,video/*,audio/*,.pdf,.doc,.docx,.zip"
                  className="hidden"
                  onChange={(e) => {
                    const f = e.target.files?.[0];
                    setPendingFile(f ?? null);
                  }}
                />
                {pendingFile && !isRecording ? (
                  <div className="chat-attach-chip mb-2">
                    <span className="chat-attach-chip__name" title={pendingFile.name}>
                      {pendingFile.name}
                    </span>
                    <button
                      type="button"
                      className="chat-attach-chip__remove"
                      onClick={clearPendingFile}
                      disabled={sendMutation.isPending}
                      title="Удалить вложение"
                      aria-label="Удалить вложение"
                    >
                      ×
                    </button>
                  </div>
                ) : null}
                {locOpen ? (
                  <div className="mb-2 rounded-xl border border-[var(--mo-border)] bg-[var(--mo-surface)] p-3">
                    <div className="mb-2 flex items-center justify-between gap-2">
                      <p className="text-sm font-medium text-[var(--mo-text)]">Локация</p>
                      <button
                        type="button"
                        className="text-xs mo-muted hover:text-[var(--mo-text)]"
                        onClick={() => {
                          setLocOpen(false);
                          setLocError("");
                        }}
                      >
                        Закрыть
                      </button>
                    </div>
                    {clinicLocationQuery.isLoading ? (
                      <p className="mt-2 text-sm mo-muted">Загрузка…</p>
                    ) : clinicLocationQuery.data ? (
                      <div className="mt-2 space-y-0.5 text-sm text-[var(--mo-text)]">
                        <div className="font-medium">📍 {clinicLocationQuery.data.name_location}</div>
                        {clinicLocationQuery.data.address ? (
                          <div className="mo-muted">{clinicLocationQuery.data.address}</div>
                        ) : null}
                      </div>
                    ) : (
                      <p className="mt-2 text-sm text-[var(--mo-text)]">
                        📍 Маркетинг
                        <span className="mt-0.5 block mo-muted">ул. Дилкушо, Душанбе</span>
                      </p>
                    )}
                    {locError ? <p className="mt-2 text-xs text-rose-400">{locError}</p> : null}
                    {threadId == null ? (
                      <p className="mt-2 text-xs text-amber-400">Откройте диалог WhatsApp, затем отправьте локацию.</p>
                    ) : null}
                    <div className="mt-3">
                      <button
                        type="button"
                        disabled={locBusy || threadId == null}
                        onClick={() => void sendLocation()}
                        className="rounded-xl bg-[var(--mo-accent)] px-3 py-1.5 text-xs font-semibold text-white disabled:opacity-50"
                      >
                        {locBusy ? "Отправка…" : "Отправить в WhatsApp"}
                      </button>
                    </div>
                  </div>
                ) : null}
                <div className="chat-composer__row flex items-end gap-2">
                  <div className="relative shrink-0" ref={attachMenuRef}>
                    {attachMenuOpen ? (
                      <div
                        className="absolute bottom-[calc(100%+0.35rem)] left-0 z-30 min-w-[7.5rem] overflow-hidden rounded-xl border border-[var(--mo-border)] bg-[var(--mo-surface-elevated)] py-0.5 shadow-lg"
                        role="menu"
                      >
                        <button
                          type="button"
                          role="menuitem"
                          className="flex w-full items-center gap-2 px-2.5 py-1.5 text-left text-xs text-[var(--mo-text)] transition hover:bg-[var(--mo-accent-soft)]"
                          onClick={() => openFilePicker("image/*")}
                        >
                          <GalleryIcon className="h-3.5 w-3.5 shrink-0 opacity-80" />
                          Фото
                        </button>
                        <button
                          type="button"
                          role="menuitem"
                          className="flex w-full items-center gap-2 px-2.5 py-1.5 text-left text-xs text-[var(--mo-text)] transition hover:bg-[var(--mo-accent-soft)]"
                          onClick={() => openFilePicker("image/*,video/*,audio/*,.pdf,.doc,.docx,.zip")}
                        >
                          <FileDocIcon className="h-3.5 w-3.5 shrink-0 opacity-80" />
                          Файл
                        </button>
                      </div>
                    ) : null}
                    <button
                      type="button"
                      onClick={() => setAttachMenuOpen((v) => !v)}
                      disabled={isRecording || voiceFinishing || sendMutation.isPending || locBusy}
                      className={[
                        "flex h-11 w-11 items-center justify-center rounded-full border shadow-sm transition disabled:opacity-50",
                        attachMenuOpen
                          ? "border-[var(--mo-accent)] bg-[var(--mo-accent-soft)] text-[var(--mo-accent)]"
                          : "border-[var(--mo-border)] bg-[var(--mo-surface)] text-[var(--mo-text)] hover:bg-[var(--mo-accent-soft)]",
                      ].join(" ")}
                      title="Прикрепить"
                      aria-label="Прикрепить"
                      aria-expanded={attachMenuOpen}
                      aria-haspopup="menu"
                    >
                      <PaperclipIcon className="h-5 w-5" />
                    </button>
                  </div>
                  <button
                    type="button"
                    onClick={() => {
                      setAttachMenuOpen(false);
                      setLocOpen((v) => !v);
                      setLocError("");
                    }}
                    disabled={isRecording || voiceFinishing || sendMutation.isPending || locBusy || threadId == null}
                    className={[
                      "flex h-11 w-11 shrink-0 items-center justify-center rounded-full border shadow-sm transition disabled:opacity-50",
                      locOpen
                        ? "border-[var(--mo-accent)] bg-[var(--mo-accent-soft)] text-[var(--mo-accent)]"
                        : "border-[var(--mo-border)] bg-[var(--mo-surface)] text-[var(--mo-text)] hover:bg-[var(--mo-accent-soft)]",
                    ].join(" ")}
                    title="Локация"
                    aria-label="Локация"
                  >
                    <MapPinIcon className="h-5 w-5" />
                  </button>
                  <textarea
                    ref={composerRef}
                    rows={1}
                    value={text}
                    onChange={(e) => {
                      setText(e.target.value);
                      const el = e.target;
                      el.style.height = "auto";
                      el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
                    }}
                    onKeyDown={(e) => {
                      if (e.key !== "Enter" || e.shiftKey) return;
                      e.preventDefault();
                      e.currentTarget.form?.requestSubmit();
                    }}
                    placeholder={
                      voiceFinishing
                        ? "Отправка голосового…"
                        : isRecording
                          ? "Идёт запись… нажмите ещё раз, чтобы остановить"
                          : voiceDraftFile
                            ? "Голосовое готово — прослушайте и отправьте"
                          : pendingFile
                            ? "Подпись (необязательно)…"
                            : "Сообщение…"
                    }
                    readOnly={isRecording || voiceFinishing}
                    className="chat-composer__input mo-input min-w-0 flex-1 read-only:opacity-80"
                  />
                  {canSendMessage && !isRecording ? (
                    <button
                      type="submit"
                      disabled={sendMutation.isPending || voiceFinishing}
                      title={voiceDraftFile ? "Отправить голосовое" : "Отправить"}
                      aria-label="Отправить"
                      className="flex h-11 w-11 shrink-0 items-center justify-center rounded-full bg-[var(--mo-accent)] text-white shadow-md transition hover:bg-[var(--mo-accent-hover)] disabled:opacity-50"
                    >
                      <SendPlaneIcon className="h-5 w-5 translate-x-px -translate-y-px" />
                    </button>
                  ) : (
                    <button
                      type="button"
                      onClick={toggleVoiceRecording}
                      disabled={sendMutation.isPending || (voiceFinishing && !isRecording) || !!voiceDraftFile}
                      title={
                        isRecording
                          ? "Нажмите ещё раз, чтобы остановить"
                          : "Записать голосовое сообщение"
                      }
                      className={[
                        "relative flex h-11 w-11 shrink-0 items-center justify-center rounded-full text-white shadow-md transition disabled:opacity-50",
                        isRecording
                          ? "animate-pulse bg-red-600 hover:bg-red-500"
                          : "bg-emerald-600 hover:bg-emerald-500",
                      ].join(" ")}
                      aria-label={isRecording ? "Остановить запись" : "Записать голосовое"}
                    >
                      {isRecording ? (
                        <span className="block h-3.5 w-3.5 rounded-sm bg-white" aria-hidden />
                      ) : (
                        <MicIcon className="h-6 w-6" />
                      )}
                    </button>
                  )}
                </div>
              </form>
              {isRecording && (
                <p className="mt-1 shrink-0 text-xs font-medium text-red-300/90">● Запись… нажмите круглую кнопку ещё раз, чтобы остановить</p>
              )}
              {voiceFinishing && !isRecording && (
                <p className="mt-1 shrink-0 text-xs lux-caption">Отправка голосового…</p>
              )}
              {voiceDraftUrl && voiceDraftFile && !isRecording && !voiceFinishing && (
                <div className="mt-2 shrink-0 rounded-xl border border-[var(--mo-border)] bg-[var(--mo-surface)] p-3">
                  <div className="text-xs font-semibold text-[var(--mo-text)]">Предпрослушивание голосового</div>
                  <audio src={voiceDraftUrl} controls className="chat-msg-audio mt-2 w-full max-w-md" />
                  <div className="mt-2 flex flex-wrap gap-2">
                    <button
                      type="button"
                      onClick={sendVoiceDraft}
                      disabled={sendMutation.isPending || voiceFinishing}
                      className="rounded-xl bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white disabled:opacity-50"
                    >
                      {sendMutation.isPending || voiceFinishing ? "Отправка…" : "Отправить"}
                    </button>
                    <button
                      type="button"
                      onClick={clearVoiceDraft}
                      disabled={sendMutation.isPending}
                      className="rounded-xl crm-modal-panel border/50 px-3 py-1.5 text-xs text-[var(--mo-text)] disabled:opacity-50"
                    >
                      Отменить
                    </button>
                  </div>
                </div>
              )}
              </div>
            </>
          )}
        </section>
      </div>
      {waitingModalLeadId != null ? (
        <WaitingCallbackModal
          leadId={waitingModalLeadId}
          open
          onClose={() => setWaitingModalLeadId(null)}
          onSaved={() => {
            void qc.invalidateQueries({ queryKey: ["chat-threads"] });
            void qc.invalidateQueries({ queryKey: ["chat-thread-bucket-counts"] });
            void qc.invalidateQueries({ queryKey: ["leads"] });
            void qc.invalidateQueries({ queryKey: ["tasks"] });
          }}
        />
      ) : null}
      {refusalModal != null ? (
        <RefusalReasonModal
          open
          busy={setLeadStatusMutation.isPending}
          onClose={() => {
            if (!setLeadStatusMutation.isPending) setRefusalModal(null);
          }}
          onConfirm={(reason) => {
            setLeadStatusMutation.mutate(
              {
                leadId: refusalModal.leadId,
                statusId: refusalModal.statusId,
                stageName: refusalModal.stageName,
                refusalReason: reason,
              },
              {
                onSuccess: () => setRefusalModal(null),
              },
            );
          }}
        />
      ) : null}
    </div>
  );
}
