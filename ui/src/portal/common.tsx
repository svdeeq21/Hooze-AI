import { createContext, useContext, useEffect, useRef, type ReactNode } from "react";
import { AnimatePresence, motion } from "framer-motion";
import type { Branding, Me, Priority, Stage } from "./api";
import { cx } from "../lib/util";

// ── who is signed in ─────────────────────────────────────────────────
export interface MeCtx { me: Me; can: (perm: string) => boolean; refresh: () => void }
const Ctx = createContext<MeCtx | null>(null);
export const MeProvider = Ctx.Provider;
export function useMe(): MeCtx {
  const v = useContext(Ctx);
  if (!v) throw new Error("useMe outside the portal");
  return v;
}

// ── words ────────────────────────────────────────────────────────────
export const cap = (s: string) => (s ? s[0].toUpperCase() + s.slice(1) : s);
export const plural = (noun: string) => (/[^aeiou]y$/i.test(noun) ? noun.slice(0, -1) + "ies" : /(s|x|ch|sh)$/i.test(noun) ? noun + "es" : noun + "s");
export const nouns = (b: Branding) => ({ one: b.noun || "listing", many: cap(plural(b.noun || "listing")), booking: b.booking_label || "inspection", bookings: cap(plural(b.booking_label || "inspection")) });
export const words = (s: string | null | undefined) => (s || "").replace(/_/g, " ");

const HANDOFF_WHY: Record<string, string> = {
  HUMAN_REQUESTED: "the customer asked for a person",
  HUMAN_REQUESTED_BY_MODEL: "the assistant asked a person to take over",
  QUALIFICATION_STUCK: "the assistant couldn't get the details it needed",
  DAILY_REPLY_CAP_REACHED: "the daily reply limit for this customer was reached",
  LLM_ALL_PROVIDERS_FAILED: "the assistant couldn't reply (AI service unavailable)",
};
/** Why a chat was handed to the team, in plain words. Codes are what's stored; a reason the assistant wrote itself is shown as written. */
export const handoffWhy = (r: string) => HANDOFF_WHY[r] ?? (/^[A-Z0-9_]+$/.test(r) ? words(r).toLowerCase() : r);
/** A system line in a chat ("Escalated to a human: CODE", as stored and read by the operator console) for an agency's team. */
export const systemText = (s: string) => { const m = /^Escalated to a human: ([\s\S]+)$/.exec(s); return m ? `Handed to your team: ${handoffWhy(m[1].trim())}.` : s; };

export const STAGES: { id: Stage; label: string }[] = [
  { id: "new", label: "New" }, { id: "qualified", label: "Qualified" }, { id: "matched", label: "Matched" }, { id: "engaged", label: "Engaged" },
  { id: "booking_requested", label: "Viewing requested" }, { id: "booking_scheduled", label: "Viewing booked" }, { id: "negotiation", label: "Negotiation" },
  { id: "won", label: "Won" }, { id: "lost", label: "Lost" },
];
export const stageLabel = (s: string, b?: Branding) => {
  const l = STAGES.find((x) => x.id === s)?.label ?? words(s);
  return b ? l.replace("Viewing", cap(b.booking_label || "inspection")) : l;
};
export const PRIORITIES: Priority[] = ["low", "normal", "high", "urgent"];
export const priorityTone = (p: string): "bad" | "warn" | "mute" | "ok" => (p === "urgent" ? "bad" : p === "high" ? "warn" : "mute");
export const stageTone = (s: string): "bad" | "warn" | "mute" | "ok" => (s === "won" ? "ok" : s === "lost" ? "bad" : ["booking_requested", "booking_scheduled", "negotiation"].includes(s) ? "warn" : "mute");
export const listingTone = (s: string): "bad" | "warn" | "mute" | "ok" => (s === "available" ? "ok" : s === "reserved" ? "warn" : s === "archived" || s === "unavailable" ? "mute" : "bad");
export const ROLE_LABEL: Record<string, string> = { owner: "Owner", admin: "Administrator", agent: "Agent", viewer: "Viewer" };
export const ROLE_HELP: Record<string, string> = {
  owner: "Everything, including other owners and administrators.",
  admin: "Runs the agency: properties, leads, inspections, team (not owners) and settings.",
  agent: "Works their own and unassigned leads and inspections; can change a property's availability.",
  viewer: "Can see everything, change nothing.",
};

// ── money + time (in the agency's own currency and time zone) ────────
export const money = (minor: number | null | undefined, currency = "NGN") =>
  minor == null ? "Price on request" : new Intl.NumberFormat("en-NG", { style: "currency", currency, maximumFractionDigits: minor % 100 ? 2 : 0 }).format(minor / 100);
export const PERIOD: Record<string, string> = { year: "/year", month: "/month", week: "/week", night: "/night", total: "" };
export const fmtDate = (iso: string | null | undefined, tz: string, opts: Intl.DateTimeFormatOptions = { dateStyle: "medium", timeStyle: "short" }) =>
  iso ? new Intl.DateTimeFormat("en-NG", { timeZone: tz, ...opts }).format(new Date(iso)) : "—";
export const fmtDay = (iso: string | null | undefined, tz: string) => fmtDate(iso, tz, { weekday: "short", day: "numeric", month: "short" });
export const fmtTime = (iso: string | null | undefined, tz: string) => fmtDate(iso, tz, { hour: "numeric", minute: "2-digit" });

/** "2026-10-20" + "15:00" in the agency's zone -> an ISO instant with that zone's offset (what the API stores). */
export function zonedIso(date: string, time: string, tz: string): string {
  const guess = new Date(`${date}T${time}:00Z`);
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-US", { timeZone: tz, hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" })
    .formatToParts(guess).filter((p) => p.type !== "literal").map((p) => [p.type, p.value]));
  const asIfUtc = Date.UTC(+parts.year, +parts.month - 1, +parts.day, +parts.hour, +parts.minute);
  const offsetMin = Math.round((asIfUtc - guess.getTime()) / 60000);
  return new Date(guess.getTime() - offsetMin * 60000).toISOString();
}
/** ISO instant -> { date, time } as the agency would read them (for prefilling a reschedule form). */
export function zonedParts(iso: string | null | undefined, tz: string): { date: string; time: string } {
  if (!iso) return { date: "", time: "" };
  const p = Object.fromEntries(new Intl.DateTimeFormat("en-CA", { timeZone: tz, hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" })
    .formatToParts(new Date(iso)).filter((x) => x.type !== "literal").map((x) => [x.type, x.value]));
  return { date: `${p.year}-${p.month}-${p.day}`, time: `${p.hour}:${p.minute}` };
}

// ── layout pieces ────────────────────────────────────────────────────
/** A side panel on desktop, a full-height sheet on phones. Esc and the backdrop close it; focus moves into it. */
export function Drawer({ open, onClose, title, children, footer }: { open: boolean; onClose: () => void; title: ReactNode; children: ReactNode; footer?: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const prev = document.activeElement as HTMLElement | null;
    const h = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", h);
    setTimeout(() => ref.current?.focus(), 30);
    return () => { window.removeEventListener("keydown", h); prev?.focus?.(); };
  }, [open, onClose]);
  return (
    <AnimatePresence>
      {open && (
        <motion.div className="fixed inset-0 z-50 flex justify-end bg-black/60" initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }} onMouseDown={onClose}>
          <motion.div ref={ref} tabIndex={-1} role="dialog" aria-modal="true" aria-label={typeof title === "string" ? title : undefined} onMouseDown={(e) => e.stopPropagation()}
            initial={{ x: 40, opacity: 0 }} animate={{ x: 0, opacity: 1 }} exit={{ x: 40, opacity: 0 }} transition={{ duration: 0.18 }}
            className="flex h-full w-full max-w-xl flex-col border-l border-line bg-panel shadow-2xl outline-none">
            <header className="flex items-center justify-between gap-3 border-b border-line px-5 py-4">
              <h2 className="min-w-0 truncate font-display text-base font-semibold">{title}</h2>
              <button onClick={onClose} className="grid h-9 w-9 cursor-pointer place-items-center rounded-lg text-muted hover:bg-raised hover:text-text" aria-label="Close">✕</button>
            </header>
            <div className="min-h-0 flex-1 overflow-y-auto p-5">{children}</div>
            {footer && <footer className="pb-safe flex flex-wrap justify-end gap-2 border-t border-line px-5 py-3">{footer}</footer>}
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}

export interface Column<T> { key: string; label: string; render: (row: T) => ReactNode; className?: string }
/** A table on wide screens; on phones each row becomes a card with the same fields (no sideways scrolling). */
export function ResponsiveTable<T extends { id: string }>({ rows, columns, onRow, cardTitle, cardMeta, empty, label }: {
  rows: T[]; columns: Column<T>[]; onRow?: (r: T) => void; cardTitle: (r: T) => ReactNode; cardMeta?: (r: T) => ReactNode; empty: ReactNode; label: string;
}) {
  if (!rows.length) return <div className="rounded-xl border border-dashed border-line px-6 py-12 text-center text-sm text-muted">{empty}</div>;
  return (
    <>
      <div className="hidden overflow-hidden rounded-xl border border-line bg-panel md:block">
        <table className="w-full text-sm" aria-label={label}>
          <thead><tr className="border-b border-line text-left text-xs uppercase tracking-wider text-muted">{columns.map((c) => <th key={c.key} scope="col" className={cx("px-4 py-3 font-medium", c.className)}>{c.label}</th>)}</tr></thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.id} onClick={onRow ? () => onRow(r) : undefined} className={cx("border-b border-line/60 last:border-0", onRow && "cursor-pointer hover:bg-raised/60")}>
                {columns.map((c, i) => (
                  <td key={c.key} className={cx("px-4 py-3 align-middle", c.className)}>
                    {i === 0 && onRow ? <button type="button" onClick={(e) => { e.stopPropagation(); onRow(r); }} className="cursor-pointer text-left hover:text-amber">{c.render(r)}</button> : c.render(r)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <ul className="space-y-3 md:hidden" aria-label={label}>
        {rows.map((r) => (
          <li key={r.id}>
            <button type="button" onClick={onRow ? () => onRow(r) : undefined} disabled={!onRow}
              className="block w-full cursor-pointer rounded-xl border border-line bg-panel p-4 text-left transition hover:border-amber/40 disabled:cursor-default">
              <div className="font-medium">{cardTitle(r)}</div>
              {cardMeta && <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-muted">{cardMeta(r)}</div>}
            </button>
          </li>
        ))}
      </ul>
    </>
  );
}

export function Segmented<T extends string>({ value, onChange, options, label }: { value: T; onChange: (v: T) => void; options: { id: T; label: string; badge?: number }[]; label: string }) {
  return (
    <div role="tablist" aria-label={label} className="flex max-w-full gap-1 overflow-x-auto rounded-xl border border-line bg-panel p-1">
      {options.map((o) => (
        <button key={o.id} type="button" role="tab" aria-selected={value === o.id} onClick={() => onChange(o.id)}
          className={cx("cursor-pointer whitespace-nowrap rounded-lg px-3 py-1.5 text-sm transition", value === o.id ? "bg-raised text-amber" : "text-muted hover:text-text")}>
          {o.label}{!!o.badge && <span className="ml-1.5 rounded-full bg-amber px-1.5 text-[10px] font-semibold text-on-amber">{o.badge}</span>}
        </button>
      ))}
    </div>
  );
}

export const Pager = ({ page, total, size, onPage }: { page: number; total: number; size: number; onPage: (p: number) => void }) =>
  total <= size ? null : (
    <div className="mt-4 flex items-center justify-between text-sm text-muted">
      <span>{(page - 1) * size + 1}–{Math.min(page * size, total)} of {total}</span>
      <div className="flex gap-2">
        <button type="button" disabled={page <= 1} onClick={() => onPage(page - 1)} className="cursor-pointer rounded-lg border border-line px-3 py-1.5 disabled:cursor-not-allowed disabled:opacity-40">Previous</button>
        <button type="button" disabled={page * size >= total} onClick={() => onPage(page + 1)} className="cursor-pointer rounded-lg border border-line px-3 py-1.5 disabled:cursor-not-allowed disabled:opacity-40">Next</button>
      </div>
    </div>
  );
