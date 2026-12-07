import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { ErrorBox, Loading } from "../../components/ui";
import { cx } from "../../lib/util";
import { portal } from "../api";
import { STAGES, fmtDay, fmtTime, nouns, stageLabel, useMe } from "../common";
import { Icon, type IconName } from "../icons";

function greeting(tz: string): string {
  const h = Number(new Intl.DateTimeFormat("en-GB", { timeZone: tz, hour: "numeric", hourCycle: "h23" }).format(new Date()));
  return h < 12 ? "Good morning" : h < 17 ? "Good afternoon" : "Good evening";
}

function Tile({ label, value, hint, to, icon, tone, search }: { label: string; value: number; hint: string; to: string; icon: IconName; tone?: "warn" | "bad"; search?: Record<string, string> }) {
  return (
    <Link to={to as "/portal"} search={search as never} className="group rounded-2xl border border-line bg-panel p-4 transition hover:border-amber/40 sm:p-5">
      <div className="flex items-center justify-between text-muted"><span className="text-xs uppercase tracking-wider">{label}</span><Icon name={icon} className="opacity-60 group-hover:text-amber group-hover:opacity-100" /></div>
      <div className={cx("mt-2 font-display text-3xl font-bold", tone === "bad" && value > 0 && "text-bad", tone === "warn" && value > 0 && "text-amber")}>{value}</div>
      <div className="mt-1 text-xs text-muted">{hint}</div>
    </Link>
  );
}

export default function Overview() {
  const { me } = useMe();
  const b = me.branding;
  const n = nouns(b);
  const tz = b.timezone;
  const q = useQuery({ queryKey: ["portal", "overview"], queryFn: portal.overview, refetchInterval: 30_000 });
  const first = (me.user.name || "").split(" ")[0];

  return (
    <>
      <div className="mb-6">
        <p className="text-xs uppercase tracking-[0.25em] text-amber">{me.tenant.name}</p>
        <h1 className="mt-1 font-display text-2xl font-bold sm:text-3xl">{greeting(tz)}{first ? `, ${first}` : ""}.</h1>
      </div>
      {q.isLoading ? <Loading /> : q.error ? <ErrorBox error={q.error} retry={() => q.refetch()} /> : (() => {
        const d = q.data!;
        const maxStage = Math.max(1, ...STAGES.map((s) => d.leads.by_stage[s.id] ?? 0));
        const nothingYet = d.leads.open === 0 && d.listings_total === 0 && d.inspections.pending === 0 && d.conversations.inbound_24h === 0;
        return (
          <div className="space-y-6">
            {nothingYet && (
              <div className="rounded-2xl border border-amber/30 bg-amber/5 p-5 text-sm">
                <div className="font-display text-base font-semibold">Your workspace is ready.</div>
                <p className="mt-1 text-muted">Nothing has come in yet. {me.permissions.includes("listings.write") ? `Start by adding your ${n.many.toLowerCase()}: the assistant only ever offers what is listed here.` : "New leads and requests will appear here as customers message your WhatsApp number."}</p>
                {me.permissions.includes("listings.write") && <Link to="/portal/properties" className="mt-3 inline-flex items-center gap-1.5 text-amber hover:underline">Add {n.many.toLowerCase()} <Icon name="arrow" size={14} /></Link>}
              </div>
            )}
            <section aria-label="At a glance" className="grid grid-cols-2 gap-3 lg:grid-cols-4">
              <Tile label="Open leads" value={d.leads.open} hint={`${d.leads.new_7d} new this week`} to="/portal/leads" search={{ stage: "open" }} icon="users" />
              <Tile label="Needs a person" value={d.conversations.needs_person} hint="Chats waiting for your team" to="/portal/conversations" search={{ status: "handoff" }} icon="chat" tone="bad" />
              {b.booking_enabled
                ? <Tile label={`${n.booking} requests`} value={d.inspections.pending} hint="Waiting to be confirmed" to="/portal/inspections" search={{ view: "pending" }} icon="calendar" tone="warn" />
                : <Tile label="Follow-ups due" value={d.leads.follow_ups_due} hint="Leads to call back" to="/portal/leads" search={{ stage: "open" }} icon="clock" tone="warn" />}
              <Tile label={`Available ${n.many.toLowerCase()}`} value={d.listings.available ?? 0} hint={`${d.listings_total} listed in total`} to="/portal/properties" search={{ status: "available" }} icon="building" />
            </section>

            <div className="grid gap-6 lg:grid-cols-5">
              {b.booking_enabled && (
                <section className="rounded-2xl border border-line bg-panel lg:col-span-3" aria-labelledby="upcoming-h">
                  <header className="flex items-center justify-between border-b border-line px-5 py-4">
                    <h2 id="upcoming-h" className="font-display text-sm font-semibold tracking-wide">Upcoming {n.bookings.toLowerCase()} · next 7 days</h2>
                    <Link to="/portal/inspections" search={{ view: "upcoming" }} className="text-xs text-muted hover:text-amber">See all</Link>
                  </header>
                  {d.inspections.upcoming.length === 0 ? <p className="px-5 py-10 text-center text-sm text-muted">No confirmed {n.bookings.toLowerCase()} in the next 7 days.</p> : (
                    <ul className="divide-y divide-line/70">
                      {d.inspections.upcoming.map((u) => (
                        <li key={u.id} className="flex items-center gap-4 px-5 py-3">
                          <div className="w-16 shrink-0 text-center"><div className="text-[11px] uppercase text-muted">{fmtDay(u.scheduled_at, tz)}</div><div className="font-display text-sm font-semibold">{fmtTime(u.scheduled_at, tz)}</div></div>
                          <div className="min-w-0 flex-1"><div className="truncate text-sm font-medium">{u.listing_title || u.subject || n.booking}</div><div className="truncate text-xs text-muted">{u.contact?.name || u.contact?.phone || "Customer"}</div></div>
                        </li>
                      ))}
                    </ul>
                  )}
                </section>
              )}
              <section className={cx("rounded-2xl border border-line bg-panel", b.booking_enabled ? "lg:col-span-2" : "lg:col-span-5")} aria-labelledby="pipeline-h">
                <header className="flex items-center justify-between border-b border-line px-5 py-4">
                  <h2 id="pipeline-h" className="font-display text-sm font-semibold tracking-wide">Lead pipeline</h2>
                  <span className="text-xs text-muted">{d.leads.won} won</span>
                </header>
                <ul className="space-y-2.5 px-5 py-4">
                  {STAGES.map((s) => {
                    const v = d.leads.by_stage[s.id] ?? 0;
                    return (
                      <li key={s.id}>
                        <Link to="/portal/leads" search={{ stage: s.id }} className="group grid grid-cols-[8.5rem_1fr_2rem] items-center gap-3 text-xs">
                          <span className="truncate text-muted group-hover:text-text">{stageLabel(s.id, b)}</span>
                          <span className="h-2 overflow-hidden rounded-full bg-raised" aria-hidden="true"><span className={cx("block h-full rounded-full", s.id === "lost" ? "bg-bad/60" : "bg-amber")} style={{ width: `${(v / maxStage) * 100}%` }} /></span>
                          <span className="text-right tabular-nums">{v}</span>
                        </Link>
                      </li>
                    );
                  })}
                </ul>
                <div className="grid grid-cols-3 border-t border-line text-center text-xs">
                  <Link to="/portal/leads" search={{ assigned: "unassigned", stage: "open" }} className="px-2 py-3 hover:bg-raised/60"><div className="font-display text-lg font-bold">{d.leads.unassigned}</div><div className="text-muted">Unassigned</div></Link>
                  <Link to="/portal/leads" search={{ priority: "urgent", stage: "open" }} className="border-x border-line px-2 py-3 hover:bg-raised/60"><div className={cx("font-display text-lg font-bold", d.leads.urgent > 0 && "text-bad")}>{d.leads.urgent}</div><div className="text-muted">Urgent</div></Link>
                  <Link to="/portal/leads" search={{ assigned: "me", stage: "open" }} className="px-2 py-3 hover:bg-raised/60"><div className="font-display text-lg font-bold">{d.leads.mine}</div><div className="text-muted">Yours</div></Link>
                </div>
              </section>
            </div>

            <section className="grid grid-cols-2 gap-3 sm:grid-cols-3" aria-label="Last 24 hours">
              <div className="rounded-2xl border border-line bg-panel p-4"><div className="text-xs uppercase tracking-wider text-muted">Messages in · 24h</div><div className="mt-1 font-display text-2xl font-bold">{d.conversations.inbound_24h}</div></div>
              <div className="rounded-2xl border border-line bg-panel p-4"><div className="text-xs uppercase tracking-wider text-muted">Assistant replies · 24h</div><div className="mt-1 font-display text-2xl font-bold">{d.conversations.assistant_replies_24h}</div></div>
              <div className="col-span-2 rounded-2xl border border-line bg-panel p-4 sm:col-span-1"><div className="text-xs uppercase tracking-wider text-muted">Follow-ups due</div><div className={cx("mt-1 font-display text-2xl font-bold", d.leads.follow_ups_due > 0 && "text-amber")}>{d.leads.follow_ups_due}</div></div>
            </section>
          </div>
        );
      })()}
    </>
  );
}
