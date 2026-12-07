import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, getRouteApi } from "@tanstack/react-router";
import { Badge, Button, ErrorBox, Field, Input, Loading, Modal, Select, Textarea, Toggle, useToast } from "../../components/ui";
import { cx } from "../../lib/util";
import { errMsg } from "../../lib/util";
import { portal, type Inspection } from "../api";
import { Segmented, cap, fmtDate, fmtDay, fmtTime, nouns, useMe, words, zonedIso, zonedParts } from "../common";
import { Icon } from "../icons";
import { live } from "../../lib/poll";

const route = getRouteApi("/portal/inspections");
type View = "pending" | "upcoming" | "past" | "cancelled";
const TONE: Record<string, "ok" | "warn" | "bad" | "mute"> = { pending: "warn", confirmed: "ok", completed: "ok", no_show: "bad", declined: "mute", cancelled: "mute" };

export default function Inspections() {
  const { me } = useMe();
  const n = nouns(me.branding);
  const s = route.useSearch();
  const nav = route.useNavigate();
  const view = (["pending", "upcoming", "past", "cancelled"].includes(s.view ?? "") ? s.view : "pending") as View;
  const mode = s.mode === "calendar" ? "calendar" : "list";
  const [mine, setMine] = useState(me.user.role === "agent");
  const q = useQuery({ queryKey: ["portal", "inspections", view, mine], queryFn: () => portal.inspections(view, mine), enabled: mode === "list", ...live(20_000) });
  const pending = useQuery({ queryKey: ["portal", "inspections", "pending", false], queryFn: () => portal.inspections("pending"), ...live(20_000) });
  const [scheduling, setScheduling] = useState<{ row: Inspection; reschedule: boolean } | null>(null);
  const [closing, setClosing] = useState<{ row: Inspection; action: "decline" | "cancel" } | null>(null);

  if (!me.branding.booking_enabled) return <div className="rounded-xl border border-dashed border-line px-6 py-12 text-center text-sm text-muted">{n.bookings} are not switched on for your agency.</div>;
  return (
    <>
      <div className="mb-5"><h1 className="font-display text-2xl font-bold">{n.bookings}</h1><p className="mt-1 text-sm text-muted">Requests from customers, waiting for a date and an agent. Confirming tells the customer on WhatsApp; double bookings are refused.</p></div>
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-3">
          <Segmented label="Show as" value={mode} onChange={(m) => nav({ search: (x) => ({ ...x, mode: m === "calendar" ? m : undefined }) })}
            options={[{ id: "list", label: "List" }, { id: "calendar", label: "Calendar" }]} />
          {mode === "list" && <Segmented label={`${n.bookings} view`} value={view} onChange={(v) => nav({ search: (x) => ({ ...x, view: v }) })}
            options={[{ id: "pending", label: "Requests", badge: pending.data?.total }, { id: "upcoming", label: "Upcoming" }, { id: "past", label: "Past" }, { id: "cancelled", label: "Cancelled" }]} />}
        </div>
        <Toggle checked={mine} onChange={setMine} label="Only mine" />
      </div>
      {mode === "calendar" ? (
        <Calendar mine={mine} month={s.month} onMonth={(m) => nav({ search: (x) => ({ ...x, month: m }), replace: true })}
          onSchedule={(row, reschedule) => setScheduling({ row, reschedule })} onClose={(row, action) => setClosing({ row, action })} />
      ) : q.isLoading ? <Loading /> : q.error ? <ErrorBox error={q.error} retry={() => q.refetch()} /> : q.data!.items.length === 0 ? (
        <div className="rounded-xl border border-dashed border-line px-6 py-12 text-center text-sm text-muted">
          {{ pending: `No ${n.booking} requests waiting.`, upcoming: `No upcoming ${n.bookings.toLowerCase()}.`, past: `No past ${n.bookings.toLowerCase()}.`, cancelled: "Nothing cancelled or declined." }[view]}
        </div>
      ) : (
        <ul className="grid gap-3 lg:grid-cols-2" aria-label={n.bookings}>
          {q.data!.items.map((r) => <Card key={r.id} r={r} past={view === "past"} onSchedule={(reschedule) => setScheduling({ row: r, reschedule })} onClose={(action) => setClosing({ row: r, action })} />)}
        </ul>
      )}
      {scheduling && <ScheduleModal row={scheduling.row} reschedule={scheduling.reschedule} onClose={() => setScheduling(null)} />}
      {closing && <ReasonModal row={closing.row} action={closing.action} onClose={() => setClosing(null)} />}
    </>
  );
}

function Card({ r, past, onSchedule, onClose }: { r: Inspection; past: boolean; onSchedule: (reschedule: boolean) => void; onClose: (a: "decline" | "cancel") => void }) {
  const { me, can } = useMe();
  const tz = me.branding.timezone;
  const qc = useQueryClient();
  const toast = useToast();
  const mineOrFree = can("leads.assign") || !r.assigned_user_id || r.assigned_user_id === me.user.id;
  const may = can("inspections.write") && mineOrFree;
  const isPast = past;                     // the server decides what is past (its clock, the agency's time zone)
  const mark = useMutation({
    mutationFn: (a: "complete" | "no-show") => portal.inspectionStatus(r.id, a, undefined, false),
    onSuccess: (_, a) => { toast("ok", a === "complete" ? "Marked as done" : "Marked as no-show"); qc.invalidateQueries({ queryKey: ["portal", "inspections"] }); qc.invalidateQueries({ queryKey: ["portal", "overview"] }); },
    onError: (e) => toast("bad", errMsg(e)),
  });
  const customer = r.contact?.name || (r.contact?.phone ? `+${r.contact.phone}` : "Customer");
  return (
    <li className="flex flex-col rounded-2xl border border-line bg-panel p-4">
      <div className="flex items-start gap-4">
        <div className="w-16 shrink-0 rounded-xl border border-line bg-ink/40 py-2 text-center">
          {r.scheduled_at ? <><div className="text-[11px] uppercase text-muted">{fmtDay(r.scheduled_at, tz)}</div><div className="font-display text-sm font-semibold">{fmtTime(r.scheduled_at, tz)}</div></>
            : <><div className="text-[11px] uppercase text-muted">Asked</div><Icon name="calendar" className="mx-auto mt-1 text-amber" /></>}
        </div>
        <div className="min-w-0 flex-1">
          <div className="flex items-start justify-between gap-2"><h3 className="truncate font-medium">{r.listing?.title || r.subject || cap(me.branding.booking_label)}</h3><Badge tone={TONE[r.status] ?? "mute"}>{words(r.status)}</Badge></div>
          <p className="mt-0.5 text-sm text-muted">{customer}{r.contact?.name && r.contact.phone ? ` · +${r.contact.phone}` : ""}</p>
          {r.status === "pending" && r.preferred_text && <p className="mt-2 text-sm">Asked for: <span className="text-amber">“{r.preferred_text}”</span>{r.suggested_at && <span className="text-muted"> (≈ {fmtDate(r.suggested_at, tz)})</span>}</p>}
          <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted">
            <span>{r.assigned_user_id === me.user.id ? "You're attending" : r.assignee ? `${r.assignee} attending` : "No agent yet"}</span>
            {r.listing?.status && r.listing.status !== "available" && <span className="text-bad">{r.listing.title} is now {words(r.listing.status)}</span>}
            {r.cancel_reason && <span>Reason: {r.cancel_reason}</span>}
            {r.lead_id && <Link to="/portal/leads/$leadId" params={{ leadId: r.lead_id }} className="hover:text-amber">Open lead</Link>}
          </div>
          {r.staff_notes && <p className="mt-2 rounded-lg bg-ink/40 p-2 text-xs text-muted">{r.staff_notes}</p>}
        </div>
      </div>
      {may && (r.status === "pending" || r.status === "confirmed") && (
        <div className="mt-4 flex flex-wrap justify-end gap-2 border-t border-line pt-3">
          {r.status === "pending" && <><Button size="sm" variant="ghost" onClick={() => onClose("decline")}>Decline</Button><Button size="sm" variant="primary" onClick={() => onSchedule(false)}>Confirm a time</Button></>}
          {r.status === "confirmed" && !isPast && <><Button size="sm" variant="ghost" onClick={() => onClose("cancel")}>Cancel</Button><Button size="sm" onClick={() => onSchedule(true)}>Reschedule</Button></>}
          {r.status === "confirmed" && isPast && <><Button size="sm" variant="ghost" busy={mark.isPending && mark.variables === "no-show"} onClick={() => mark.mutate("no-show")}>No-show</Button><Button size="sm" variant="primary" busy={mark.isPending && mark.variables === "complete"} onClick={() => mark.mutate("complete")}>Mark done</Button></>}
        </div>
      )}
    </li>
  );
}

// ── calendar ─────────────────────────────────────────────────────────
const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
/** Plain calendar-date arithmetic (no time zone involved): "2026-12-07" + 3 days. */
const addDays = (d: string, n: number) => { const [y, m, x] = d.split("-").map(Number); return new Date(Date.UTC(y, m - 1, x + n)).toISOString().slice(0, 10); };
const weekdayIdx = (d: string) => { const [y, m, x] = d.split("-").map(Number); return (new Date(Date.UTC(y, m - 1, x)).getUTCDay() + 6) % 7; };   // Monday = 0
const when = (r: Inspection) => r.scheduled_at ?? r.suggested_at ?? null;

/** A month at a glance in the agency's time zone. Confirmed visits show on their date and time; requests still waiting show (dashed)
 *  on the date the customer suggested, so nobody mistakes one for a confirmed visit. Pick a day to act on its inspections. */
function Calendar({ mine, month, onMonth, onSchedule, onClose }: {
  mine: boolean; month?: string; onMonth: (m: string) => void;
  onSchedule: (row: Inspection, reschedule: boolean) => void; onClose: (row: Inspection, a: "decline" | "cancel") => void;
}) {
  const { me } = useMe();
  const tz = me.branding.timezone;
  const n = nouns(me.branding);
  const today = zonedParts(new Date().toISOString(), tz).date;
  const ym = /^\d{4}-\d{2}$/.test(month ?? "") ? month! : today.slice(0, 7);
  const first = `${ym}-01`;
  const gridStart = addDays(first, -weekdayIdx(first));
  const days = useMemo(() => Array.from({ length: 42 }, (_, i) => addDays(gridStart, i)), [gridStart]);
  const start = zonedIso(gridStart, "00:00", tz), end = zonedIso(addDays(gridStart, 42), "00:00", tz);
  const cal = useQuery({ queryKey: ["portal", "inspections", "calendar", start, mine], queryFn: () => portal.inspectionsCalendar(start, end, mine), ...live(30_000) });
  const byDay = useMemo(() => {
    const m = new Map<string, Inspection[]>();
    for (const r of cal.data?.items ?? []) { const d = zonedParts(when(r), tz).date; if (d) m.set(d, [...(m.get(d) ?? []), r]); }
    return m;
  }, [cal.data, tz]);
  const [picked, setPicked] = useState<string | null>(null);
  const day = picked && picked.slice(0, 7) === ym ? picked : ym === today.slice(0, 7) ? today : null;
  const shift = (k: number) => { const [y, m] = ym.split("-").map(Number); const d = new Date(Date.UTC(y, m - 1 + k, 1)); onMonth(d.toISOString().slice(0, 7)); setPicked(null); };
  const title = new Intl.DateTimeFormat("en-GB", { month: "long", year: "numeric", timeZone: "UTC" }).format(new Date(`${first}T12:00:00Z`));
  const longDay = (d: string) => new Intl.DateTimeFormat("en-GB", { weekday: "long", day: "numeric", month: "long", timeZone: "UTC" }).format(new Date(`${d}T12:00:00Z`));
  const now = Date.now();
  const list = day ? byDay.get(day) ?? [] : [];

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-display text-lg font-semibold" aria-live="polite">{title}</h2>
        <div className="flex gap-2">
          <Button size="sm" variant="ghost" onClick={() => shift(-1)} aria-label="Previous month">‹</Button>
          <Button size="sm" onClick={() => { onMonth(today.slice(0, 7)); setPicked(today); }}>Today</Button>
          <Button size="sm" variant="ghost" onClick={() => shift(1)} aria-label="Next month">›</Button>
        </div>
      </div>
      {cal.error ? <ErrorBox error={cal.error} retry={() => cal.refetch()} /> : (
        <div className={cx("overflow-hidden rounded-2xl border border-line", cal.isLoading && "opacity-60")}>
          <div className="grid grid-cols-7 border-b border-line bg-ink/40 text-center text-[11px] uppercase tracking-wider text-muted">{WEEKDAYS.map((d) => <div key={d} className="py-2">{d}</div>)}</div>
          <div className="grid grid-cols-7">
            {days.map((d) => {
              const items = byDay.get(d) ?? [];
              const out = d.slice(0, 7) !== ym;
              const waiting = items.filter((r) => r.status === "pending").length;
              return (
                <button key={d} type="button" onClick={() => setPicked(d)} aria-pressed={day === d}
                  aria-label={`${longDay(d)}: ${items.length ? `${items.length} ${items.length === 1 ? n.booking : n.bookings.toLowerCase()}${waiting ? `, ${waiting} waiting for a time` : ""}` : `no ${n.bookings.toLowerCase()}`}`}
                  className={cx("min-h-[4.5rem] cursor-pointer border-b border-r border-line/70 p-1.5 text-left align-top transition hover:bg-raised/60 sm:min-h-[6.5rem]",
                    out && "bg-ink/30 text-muted", day === d && "bg-amber/10 outline outline-2 -outline-offset-2 outline-amber")}>
                  <span className={cx("inline-grid h-6 min-w-6 place-items-center rounded-full px-1 text-xs", d === today && "bg-amber font-semibold text-on-amber")}>{Number(d.slice(8))}</span>
                  {items.length > 0 && (
                    <>
                      <span className="mt-1 flex flex-wrap gap-1 sm:hidden">{items.slice(0, 4).map((r) => <span key={r.id} className={cx("h-1.5 w-1.5 rounded-full", r.status === "pending" ? "bg-amber/60" : TONE_DOT[r.status] ?? "bg-muted")} />)}</span>
                      <ul className="mt-1 hidden space-y-0.5 sm:block">
                        {items.slice(0, 3).map((r) => (
                          <li key={r.id} className={cx("truncate rounded px-1 py-0.5 text-[11px]", r.status === "pending" ? "border border-dashed border-amber/60 text-amber" : TONE_CHIP[r.status] ?? "bg-raised")}>
                            {r.status === "pending" ? "Asked · " : `${fmtTime(r.scheduled_at, tz)} · `}{r.listing?.title || r.subject || cap(n.booking)}
                          </li>
                        ))}
                        {items.length > 3 && <li className="px-1 text-[11px] text-muted">+{items.length - 3} more</li>}
                      </ul>
                    </>
                  )}
                </button>
              );
            })}
          </div>
        </div>
      )}
      {cal.data?.truncated && <p role="note" className="text-xs text-amber">This month has more {n.bookings.toLowerCase()} than the calendar shows at once. Use the list (or "Only mine") to see them all.</p>}
      <p className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted">
        <span><span className="mr-1 inline-block h-2 w-2 rounded-full bg-ok" />Confirmed or done</span>
        <span><span className="mr-1 inline-block h-2 w-2 rounded-full border border-dashed border-amber" />Requested, no time yet (on the day the customer asked for)</span>
        <span><span className="mr-1 inline-block h-2 w-2 rounded-full bg-bad" />No-show</span>
        <span>Times in {tz.replace("_", " ")}</span>
      </p>
      {day && (
        <section aria-label={`${n.bookings} on ${longDay(day)}`}>
          <h3 className="mb-2 text-sm font-medium">{longDay(day)}</h3>
          {list.length === 0 ? <p className="rounded-xl border border-dashed border-line px-4 py-6 text-center text-sm text-muted">Nothing on this day.</p> : (
            <ul className="grid gap-3 lg:grid-cols-2">
              {list.map((r) => <Card key={r.id} r={r} past={!!r.scheduled_at && new Date(r.scheduled_at).getTime() < now} onSchedule={(re) => onSchedule(r, re)} onClose={(a) => onClose(r, a)} />)}
            </ul>
          )}
        </section>
      )}
    </div>
  );
}
const TONE_DOT: Record<string, string> = { confirmed: "bg-ok", completed: "bg-ok/60", no_show: "bg-bad" };
const TONE_CHIP: Record<string, string> = { confirmed: "bg-ok/15 text-ok", completed: "bg-raised text-muted line-through decoration-muted/40", no_show: "bg-bad/15 text-bad" };

function ScheduleModal({ row, reschedule, onClose }: { row: Inspection; reschedule: boolean; onClose: () => void }) {
  const { me, can } = useMe();
  const tz = me.branding.timezone;
  const n = nouns(me.branding);
  const qc = useQueryClient();
  const toast = useToast();
  const settings = useQuery({ queryKey: ["portal", "settings"], queryFn: portal.settings });
  const agents = useQuery({ queryKey: ["portal", "agents"], queryFn: portal.agents });
  const start = zonedParts(row.scheduled_at ?? row.suggested_at, tz);
  const [date, setDate] = useState(start.date);
  const [time, setTime] = useState(start.time || "10:00");
  const [duration, setDuration] = useState<number | null>(row.duration_minutes ?? null);
  const [agent, setAgent] = useState(row.assigned_user_id ?? (me.user.role === "agent" ? me.user.id : ""));
  const [notes, setNotes] = useState(row.staff_notes ?? "");
  const [ignoreHours, setIgnoreHours] = useState(false);
  const [err, setErr] = useState("");
  const mins = duration ?? settings.data?.settings.slot_minutes ?? 60;
  const go = useMutation({
    mutationFn: () => portal.schedule(row.id, reschedule, { scheduled_at: zonedIso(date, time, tz), duration_minutes: mins, assigned_user_id: agent || null, notes: notes.trim() || null, ignore_hours: ignoreHours }),
    onSuccess: () => { toast("ok", reschedule ? "Rescheduled. The customer has been told." : "Confirmed. The customer has been told on WhatsApp."); qc.invalidateQueries({ queryKey: ["portal", "inspections"] }); qc.invalidateQueries({ queryKey: ["portal", "overview"] }); onClose(); },
    onError: (e) => setErr(errMsg(e)),
  });
  return (
    <Modal open onClose={onClose} title={`${reschedule ? "Reschedule" : "Confirm"}: ${row.listing?.title || row.subject || cap(n.booking)}`}>
      <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); setErr(""); if (!date || !time) { setErr("Choose a date and a time."); return; } go.mutate(); }}>
        {row.preferred_text && <p className="rounded-lg bg-ink/40 p-3 text-sm">The customer asked for <span className="text-amber">“{row.preferred_text}”</span>.</p>}
        <div className="grid grid-cols-2 gap-3">
          <Field label="Date"><Input type="date" value={date} onChange={(e) => setDate(e.target.value)} required /></Field>
          <Field label="Time"><Input type="time" value={time} onChange={(e) => setTime(e.target.value)} required step={900} /></Field>
          <Field label="Length"><Select value={mins} onChange={(e) => setDuration(Number(e.target.value))}>{[15, 30, 45, 60, 90, 120].map((m) => <option key={m} value={m}>{m < 60 ? `${m} min` : `${m / 60} hour${m > 60 ? "s" : ""}`}</option>)}</Select></Field>
          <Field label="Agent attending">
            <Select value={agent} onChange={(e) => setAgent(e.target.value)} disabled={!can("leads.assign")}>
              <option value="">Not decided</option>
              {(agents.data ?? []).filter((a) => a.is_active && a.role !== "viewer").map((a) => <option key={a.id} value={a.id}>{a.name || a.email}{a.id === me.user.id ? " (you)" : ""}{!a.is_available ? " · away" : ""}</option>)}
            </Select>
          </Field>
        </div>
        <Field label="Notes for the team" hint="Not sent to the customer."><Textarea value={notes} onChange={(e) => setNotes(e.target.value)} maxLength={1000} /></Field>
        {can("settings.write") && <label className="flex cursor-pointer items-center gap-2 text-sm text-muted"><input type="checkbox" checked={ignoreHours} onChange={(e) => setIgnoreHours(e.target.checked)} className="h-4 w-4 accent-[var(--color-amber)]" />Allow outside {n.booking} hours</label>}
        <p className="text-xs text-muted">Times are in {tz.replace("_", " ")}. The customer gets a WhatsApp message with the date and time.</p>
        {err && <div role="alert" className="rounded-lg border border-bad/30 bg-bad/10 p-3 text-sm text-bad">{err}</div>}
        <div className="flex justify-end gap-2"><Button type="button" variant="ghost" onClick={onClose}>Cancel</Button><Button type="submit" variant="primary" busy={go.isPending}>{reschedule ? "Reschedule" : "Confirm"}</Button></div>
      </form>
    </Modal>
  );
}

function ReasonModal({ row, action, onClose }: { row: Inspection; action: "decline" | "cancel"; onClose: () => void }) {
  const { me } = useMe();
  const n = nouns(me.branding);
  const qc = useQueryClient();
  const toast = useToast();
  const [reason, setReason] = useState("");
  const [tell, setTell] = useState(true);
  const go = useMutation({
    mutationFn: () => portal.inspectionStatus(row.id, action, reason.trim() || undefined, tell),
    onSuccess: () => { toast("ok", action === "decline" ? "Request declined" : `${cap(n.booking)} cancelled`); qc.invalidateQueries({ queryKey: ["portal", "inspections"] }); qc.invalidateQueries({ queryKey: ["portal", "overview"] }); onClose(); },
    onError: (e) => toast("bad", errMsg(e)),
  });
  return (
    <Modal open onClose={onClose} title={action === "decline" ? `Decline this ${n.booking} request?` : `Cancel this ${n.booking}?`}>
      <div className="space-y-4">
        <Field label="Reason (optional)"><Input value={reason} onChange={(e) => setReason(e.target.value)} maxLength={300} placeholder={action === "decline" ? "e.g. already let" : "e.g. landlord unavailable"} /></Field>
        <Toggle checked={tell} onChange={setTell} label="Tell the customer on WhatsApp" />
        <div className="flex justify-end gap-2"><Button variant="ghost" onClick={onClose}>Keep it</Button><Button variant="danger" busy={go.isPending} onClick={() => go.mutate()}>{action === "decline" ? "Decline" : "Cancel it"}</Button></div>
      </div>
    </Modal>
  );
}
