import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Badge, Button, ErrorBox, Field, Input, Loading, Select, Toggle, useToast } from "../../components/ui";
import { cx, errMsg } from "../../lib/util";
import { portal, type AgencySettings } from "../api";
import { fmtDate, nouns, useMe } from "../common";

const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
type Day = { open: boolean; from: string; to: string };

const toDays = (h: AgencySettings["inspection_hours"]): Day[] => DAYS.map((_, i) => {
  const w = Object.prototype.hasOwnProperty.call(h, String(i)) ? h[String(i)] : h.default;
  return w ? { open: true, from: w[0], to: w[1] } : { open: w === undefined, from: "09:00", to: "17:00" };      // undefined = no rule for that day
});

export default function Availability() {
  const { me, can } = useMe();
  const n = nouns(me.branding);
  const tz = me.branding.timezone;
  const qc = useQueryClient();
  const toast = useToast();
  const edit = can("settings.write");
  const q = useQuery({ queryKey: ["portal", "settings"], queryFn: portal.settings });
  const agents = useQuery({ queryKey: ["portal", "agents"], queryFn: portal.agents });
  const [limit, setLimit] = useState(false);
  const [days, setDays] = useState<Day[]>(toDays({}));
  const [slot, setSlot] = useState(60);
  const [holidays, setHolidays] = useState<{ date: string; label: string }[]>([]);
  const [closure, setClosure] = useState<{ from: string; to: string; message: string } | null>(null);
  const [newDay, setNewDay] = useState({ date: "", label: "" });
  useEffect(() => {
    const s = q.data?.settings;
    if (!s) return;
    setLimit(Object.keys(s.inspection_hours ?? {}).length > 0); setDays(toDays(s.inspection_hours ?? {})); setSlot(s.slot_minutes ?? 60);
    setHolidays([...(s.holidays ?? [])].sort((a, b) => a.date.localeCompare(b.date))); setClosure(s.closure ? { from: s.closure.from.slice(0, 10), to: s.closure.to.slice(0, 10), message: s.closure.message ?? "" } : null);
  }, [q.data]);

  const save = useMutation({
    mutationFn: () => {
      for (const [i, d] of days.entries()) if (limit && d.open && d.from >= d.to) throw new Error(`${DAYS[i]}: the closing time must be after the opening time.`);
      if (closure && (!closure.from || !closure.to || closure.from > closure.to)) throw new Error("A closure needs a start and an end date, the end on or after the start.");
      return portal.patchSettings({ inspection_hours: limit ? Object.fromEntries(days.map((d, i) => [String(i), d.open ? [d.from, d.to] as [string, string] : null])) : {}, slot_minutes: slot, holidays, closure });
    },
    onSuccess: () => { toast("ok", "Availability saved. It applies to the next booking."); qc.invalidateQueries({ queryKey: ["portal", "settings"] }); },
    onError: (e) => toast("bad", errMsg(e)),
  });
  const avail = useMutation({
    mutationFn: ({ id, v }: { id: string; v: boolean }) => (id === me.user.id ? portal.updateMe({ is_available: v }) : portal.updateAgent(id, { is_available: v })),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["portal", "agents"] }); qc.invalidateQueries({ queryKey: ["portal", "me"] }); },
    onError: (e) => toast("bad", errMsg(e)),
  });

  if (q.isLoading) return <Loading />;
  if (q.error) return <ErrorBox error={q.error} retry={() => q.refetch()} />;
  return (
    <>
      <div className="mb-5"><h1 className="font-display text-2xl font-bold">Availability</h1><p className="mt-1 text-sm text-muted">When {n.bookings.toLowerCase()} can be booked, days you're closed, and who on the team is available.</p></div>
      {!edit && <p className="mb-4 rounded-xl border border-line bg-panel p-3 text-sm text-muted">Only owners and administrators can change the agency's hours. You can set your own availability below.</p>}
      <div className="grid gap-6 lg:grid-cols-5">
        <div className="space-y-6 lg:col-span-3">
          <section className="rounded-2xl border border-line bg-panel p-5" aria-labelledby="hours-h">
            <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
              <h2 id="hours-h" className="font-display text-sm font-semibold tracking-wide">{n.bookings} hours</h2>
              <Toggle checked={limit} disabled={!edit} onChange={setLimit} label={limit ? "Only these times" : "Any time"} />
            </div>
            {!limit ? <p className="text-sm text-muted">No limit: your team can confirm a {n.booking} at any time. Switch on to set opening times per day.</p> : (
              <ul className="divide-y divide-line/70">
                {days.map((d, i) => (
                  <li key={DAYS[i]} className="flex flex-wrap items-center gap-3 py-2.5">
                    <span className="w-24 text-sm">{DAYS[i]}</span>
                    <Toggle checked={d.open} disabled={!edit} onChange={(v) => setDays(days.map((x, j) => (j === i ? { ...x, open: v } : x)))} label={<span className="w-12 text-xs text-muted">{d.open ? "Open" : "Closed"}</span>} />
                    {d.open && <span className="flex items-center gap-2"><Input type="time" value={d.from} disabled={!edit} aria-label={`${DAYS[i]} opens`} className="w-28" onChange={(e) => setDays(days.map((x, j) => (j === i ? { ...x, from: e.target.value } : x)))} />
                      <span className="text-muted">–</span><Input type="time" value={d.to} disabled={!edit} aria-label={`${DAYS[i]} closes`} className="w-28" onChange={(e) => setDays(days.map((x, j) => (j === i ? { ...x, to: e.target.value } : x)))} /></span>}
                  </li>
                ))}
              </ul>
            )}
            <div className="mt-4 max-w-xs"><Field label={`Usual ${n.booking} length`}><Select value={slot} disabled={!edit} onChange={(e) => setSlot(Number(e.target.value))}>{[15, 30, 45, 60, 90, 120].map((m) => <option key={m} value={m}>{m < 60 ? `${m} minutes` : `${m / 60} hour${m > 60 ? "s" : ""}`}</option>)}</Select></Field></div>
            <p className="mt-3 text-xs text-muted">Times are in {tz.replace("_", " ")}.</p>
          </section>

          <section className="rounded-2xl border border-line bg-panel p-5" aria-labelledby="hol-h">
            <h2 id="hol-h" className="mb-3 font-display text-sm font-semibold tracking-wide">Holidays and closed days</h2>
            {holidays.length === 0 ? <p className="text-sm text-muted">None set.</p> : (
              <ul className="mb-3 divide-y divide-line/70 text-sm">{holidays.map((h) => (
                <li key={h.date} className="flex items-center justify-between gap-3 py-2"><span><span className="font-medium">{fmtDate(h.date + "T12:00:00Z", tz, { weekday: "short", day: "numeric", month: "short", year: "numeric" })}</span>{h.label && <span className="text-muted"> · {h.label}</span>}</span>
                  {edit && <Button size="sm" variant="ghost" onClick={() => setHolidays(holidays.filter((x) => x.date !== h.date))} aria-label={`Remove ${h.label || h.date}`}>Remove</Button>}</li>
              ))}</ul>
            )}
            {edit && (
              <form className="flex flex-wrap items-end gap-2" onSubmit={(e) => { e.preventDefault(); if (!newDay.date || holidays.some((h) => h.date === newDay.date)) return; setHolidays([...holidays, { date: newDay.date, label: newDay.label.trim() }].sort((a, b) => a.date.localeCompare(b.date))); setNewDay({ date: "", label: "" }); }}>
                <Field label="Date"><Input type="date" value={newDay.date} onChange={(e) => setNewDay({ ...newDay, date: e.target.value })} required /></Field>
                <Field label="Name (optional)" className="min-w-[10rem] flex-1"><Input value={newDay.label} onChange={(e) => setNewDay({ ...newDay, label: e.target.value })} maxLength={80} placeholder="e.g. Independence Day" /></Field>
                <Button type="submit">Add</Button>
              </form>
            )}
          </section>

          <section className="rounded-2xl border border-line bg-panel p-5" aria-labelledby="cl-h">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-3"><h2 id="cl-h" className="font-display text-sm font-semibold tracking-wide">Temporary closure</h2>
              <Toggle checked={!!closure} disabled={!edit} onChange={(v) => setClosure(v ? { from: "", to: "", message: "" } : null)} label={closure ? "On" : "Off"} /></div>
            {!closure ? <p className="text-sm text-muted">Use this for an office move, a team retreat or a long break. No {n.bookings.toLowerCase()} can be confirmed in that period.</p> : (
              <div className="grid gap-3 sm:grid-cols-2">
                <Field label="From"><Input type="date" value={closure.from} disabled={!edit} onChange={(e) => setClosure({ ...closure, from: e.target.value })} /></Field>
                <Field label="Until (inclusive)"><Input type="date" value={closure.to} disabled={!edit} onChange={(e) => setClosure({ ...closure, to: e.target.value })} /></Field>
                <Field label="Note for the team" className="sm:col-span-2"><Input value={closure.message} disabled={!edit} onChange={(e) => setClosure({ ...closure, message: e.target.value })} maxLength={300} /></Field>
              </div>
            )}
          </section>
          {edit && <div className="flex justify-end"><Button variant="primary" busy={save.isPending} onClick={() => save.mutate()}>Save availability</Button></div>}
        </div>

        <section className="h-fit rounded-2xl border border-line bg-panel lg:col-span-2" aria-labelledby="team-h" data-tour="team-availability">
          <h2 id="team-h" className="border-b border-line px-5 py-4 font-display text-sm font-semibold tracking-wide">Team availability</h2>
          {agents.isLoading ? <div className="p-5"><Loading /></div> : (
            <ul className="divide-y divide-line/70">
              {(agents.data ?? []).filter((a) => a.is_active && a.role !== "viewer").map((a) => {
                const mayToggle = a.id === me.user.id || can("users.manage");
                return (
                  <li key={a.id} className="flex items-center justify-between gap-3 px-5 py-3">
                    <span className="min-w-0"><span className="block truncate text-sm">{a.name || a.email}{a.id === me.user.id && <span className="text-muted"> (you)</span>}</span>
                      <span className="text-xs text-muted">{a.upcoming_inspections} upcoming · {a.open_leads} open leads</span></span>
                    {mayToggle ? <Toggle checked={a.is_available} disabled={avail.isPending} onChange={(v) => avail.mutate({ id: a.id, v })} label={<span className={cx("w-16 text-xs", a.is_available ? "text-ok" : "text-muted")}>{a.is_available ? "Available" : "Away"}</span>} />
                      : <Badge tone={a.is_available ? "ok" : "mute"}>{a.is_available ? "Available" : "Away"}</Badge>}
                  </li>
                );
              })}
            </ul>
          )}
          <p className="border-t border-line px-5 py-3 text-xs text-muted">People marked away get no automatic lead assignments, and are flagged when you assign leads or {n.bookings.toLowerCase()} by hand.</p>
        </section>
      </div>
    </>
  );
}
