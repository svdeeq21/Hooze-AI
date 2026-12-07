import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, getRouteApi } from "@tanstack/react-router";
import { Badge, Button, ErrorBox, Field, Input, Loading, Select, Textarea, useToast } from "../../components/ui";
import { errMsg } from "../../lib/util";
import { portal, type LeadDetail, type LeadEvent, type Priority, type Stage } from "../api";
import { PERIOD, PRIORITIES, STAGES, cap, fmtDate, handoffWhy, listingTone, money, nouns, priorityTone, stageLabel, stageTone, useMe, words, zonedIso, zonedParts } from "../common";
import { Icon } from "../icons";
import { leadName } from "./Leads";

const route = getRouteApi("/portal/leads/$leadId");

function eventText(e: LeadEvent, d: LeadDetail, stage: (s: string) => string, booking: string): string {
  const who = e.actor_type === "user" ? e.actor_name || "A team member" : e.actor_type === "assistant" || e.actor_type === "system" ? "Assistant" : "Hooze";
  const x = e.data || {};
  switch (e.kind) {
    case "created": return x.returning ? "A past customer came back with a new enquiry" : "Lead created from a WhatsApp conversation";
    case "reopened": return `The customer came back, so the lead was reopened${x.from ? ` (it was ${stage(String(x.from))}${x.lost_reason ? `: ${x.lost_reason}` : ""})` : ""}`;
    case "handback": return "The team had gone quiet, so the assistant took the chat back";
    case "stage": return `${who} moved it ${x.from ? `from ${stage(x.from)} ` : ""}to ${stage(x.to)}`;
    case "assigned": return x.auto ? "Assigned automatically" : x.to ? `${who} assigned it` : `${who} unassigned it`;
    case "handoff": return x.reason ? `Handed to your team: ${handoffWhy(String(x.reason))}` : "Handed to your team";
    case "priority": return `${who} set priority to ${x.to}`;
    case "follow_up": return x.to ? `${who} set a follow-up` : `${who} cleared the follow-up`;
    case "note": return `${who}: ${x.text}`;
    case "booking": return `${cap(booking)} ${x.updated ? "request changed" : "requested"}${(() => { const bk = d.bookings.find((b) => b.id === x.booking_id); return bk ? `: ${bk.subject ?? ""}${bk.preferred_text ? ` (${bk.preferred_text})` : ""}` : ""; })()}`;
    case "listing_shown": return `Shown ${d.listings_shown.find((l) => l.id === x.listing_id)?.title ?? "an option"}`;
    default: return words(e.kind);
  }
}

export default function LeadPage() {
  const { leadId } = route.useParams();
  const { me, can } = useMe();
  const b = me.branding;
  const n = nouns(b);
  const tz = b.timezone;
  const qc = useQueryClient();
  const toast = useToast();
  const q = useQuery({ queryKey: ["portal", "lead", leadId], queryFn: () => portal.lead(leadId) });
  const agents = useQuery({ queryKey: ["portal", "agents"], queryFn: portal.agents });
  const [note, setNote] = useState("");
  const [fu, setFu] = useState<{ date: string; time: string } | null>(null);
  const [lostReason, setLostReason] = useState("");

  const refresh = () => { qc.invalidateQueries({ queryKey: ["portal", "lead", leadId] }); qc.invalidateQueries({ queryKey: ["portal", "leads"] }); qc.invalidateQueries({ queryKey: ["portal", "overview"] }); };
  const update = useMutation({ mutationFn: (body: Parameters<typeof portal.updateLead>[1]) => portal.updateLead(leadId, body), onSuccess: () => { toast("ok", "Saved"); refresh(); }, onError: (e) => toast("bad", errMsg(e)) });
  const addNote = useMutation({ mutationFn: () => portal.addNote(leadId, note.trim()), onSuccess: () => { setNote(""); toast("ok", "Note added"); refresh(); }, onError: (e) => toast("bad", errMsg(e)) });

  if (q.isLoading) return <Loading />;
  if (q.error) return <ErrorBox error={q.error} retry={() => q.refetch()} />;
  const d = q.data!;
  const l = d.lead;
  const customerName = leadName({ contact: d.contact });          // the customer comes with the detail, not inside the lead row
  const mineOrFree = can("leads.assign") || !l.assigned_user_id || l.assigned_user_id === me.user.id;
  const canEdit = can("leads.write") && mineOrFree;
  const slots = Object.entries(((l.requirements ?? {}) as { slots?: Record<string, unknown> }).slots ?? {}).filter(([, v]) => v !== null && v !== "");
  const followParts = zonedParts(l.next_follow_up_at, tz);
  const stageName = (s: string) => stageLabel(s, b);

  return (
    <>
      <div className="mb-1 text-xs text-muted"><Link to="/portal/leads" className="hover:text-amber">Leads</Link> / {customerName}</div>
      <div className="mb-6 flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="font-display text-2xl font-bold">{customerName}</h1>
          <div className="mt-2 flex flex-wrap items-center gap-2 text-sm">
            <Badge tone={stageTone(l.stage)}>{stageName(l.stage)}</Badge>
            {l.priority !== "normal" && <Badge tone={priorityTone(l.priority)}>{cap(l.priority)} priority</Badge>}
            <span className="text-muted">{l.assigned_user_id === me.user.id ? "Assigned to you" : l.assignee ? `Assigned to ${l.assignee}` : "Unassigned"}</span>
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          {d.contact.phone && <a href={`tel:+${d.contact.phone}`} className="inline-flex items-center gap-2 rounded-lg border border-line bg-raised px-3.5 py-2 text-sm hover:bg-line"><Icon name="phone" size={16} />Call</a>}
          {d.conversation && <Link to="/portal/conversations" search={{ c: d.conversation.id }} className="inline-flex items-center gap-2 rounded-lg border border-line bg-raised px-3.5 py-2 text-sm hover:bg-line"><Icon name="chat" size={16} />Open chat</Link>}
          {can("leads.write") && !l.assigned_user_id && !can("leads.assign") && <Button variant="primary" busy={update.isPending} onClick={() => update.mutate({ assigned_user_id: me.user.id })}>Take this lead</Button>}
        </div>
      </div>

      <div className="grid gap-6 lg:grid-cols-3">
        <div className="space-y-6 lg:col-span-2">
          <section className="rounded-2xl border border-line bg-panel p-5" aria-labelledby="wants-h">
            <h2 id="wants-h" className="mb-3 font-display text-sm font-semibold tracking-wide">What they're looking for</h2>
            {l.summary ? <p className="text-[15px] leading-relaxed">{l.summary}</p> : <p className="text-sm text-muted">Not captured yet. The assistant fills this in as the customer describes what they want.</p>}
            {slots.length > 0 && (
              <dl className="mt-4 grid grid-cols-2 gap-x-4 gap-y-3 border-t border-line pt-4 text-sm sm:grid-cols-3">
                {slots.map(([k, v]) => <div key={k}><dt className="text-xs text-muted">{cap(words(k))}</dt><dd>{k === "budget" && typeof v === "number" ? money(v * 100, b.currency) : String(v)}</dd></div>)}
              </dl>
            )}
          </section>

          {d.listings_shown.length > 0 && (
            <section className="rounded-2xl border border-line bg-panel" aria-labelledby="shown-h">
              <h2 id="shown-h" className="border-b border-line px-5 py-4 font-display text-sm font-semibold tracking-wide">{n.many} shown</h2>
              <ul className="divide-y divide-line/70">
                {d.listings_shown.map((x) => (
                  <li key={x.id} className="flex items-center gap-3 px-5 py-3 text-sm">
                    <Link to="/portal/properties" search={{ open: x.id }} className="min-w-0 flex-1 truncate hover:text-amber">{x.title}<span className="text-muted"> · {money(x.price_minor)}{PERIOD[x.price_period ?? ""] ?? ""}</span></Link>
                    {d.rejected_listing_ids.includes(x.id) && <Badge tone="bad">Not interested</Badge>}
                    <Badge tone={listingTone(x.status)}>{words(x.status)}</Badge>
                  </li>
                ))}
              </ul>
            </section>
          )}

          <section className="rounded-2xl border border-line bg-panel" aria-labelledby="activity-h">
            <h2 id="activity-h" className="border-b border-line px-5 py-4 font-display text-sm font-semibold tracking-wide">Activity</h2>
            {can("leads.write") && (
              <form className="border-b border-line p-5" onSubmit={(e) => { e.preventDefault(); if (note.trim()) addNote.mutate(); }}>
                <Textarea value={note} onChange={(e) => setNote(e.target.value)} placeholder="Add a note for the team (only your agency sees it)…" aria-label="Note" maxLength={4000} />
                <div className="mt-2 flex justify-end"><Button type="submit" size="sm" variant="primary" disabled={!note.trim()} busy={addNote.isPending}>Add note</Button></div>
              </form>
            )}
            {d.events.length === 0 ? <p className="px-5 py-8 text-center text-sm text-muted">No activity yet.</p> : (
              <ol className="space-y-4 p-5">
                {d.events.map((e) => (
                  <li key={e.id} className="flex gap-3 text-sm">
                    <span className="mt-1.5 h-2 w-2 shrink-0 rounded-full bg-amber/70" aria-hidden="true" />
                    <div className="min-w-0"><p className={e.kind === "note" ? "whitespace-pre-line" : ""}>{eventText(e, d, stageName, n.booking)}</p><p className="text-xs text-muted">{fmtDate(e.created_at, tz)}</p></div>
                  </li>
                ))}
              </ol>
            )}
          </section>
        </div>

        <aside className="space-y-6">
          <section className="space-y-4 rounded-2xl border border-line bg-panel p-5" aria-labelledby="manage-h">
            <h2 id="manage-h" className="font-display text-sm font-semibold tracking-wide">Manage</h2>
            {!canEdit && <p className="text-xs text-muted">{can("leads.write") ? "This lead is assigned to someone else. An administrator can reassign it." : "You can view this lead but not change it."}</p>}
            <Field label="Stage">
              <Select value={l.stage} disabled={!canEdit || update.isPending} onChange={(e) => { const s = e.target.value as Stage; if (s !== "lost") update.mutate({ stage: s }); else update.mutate({ stage: s, lost_reason: lostReason || undefined }); }}>
                {STAGES.map((s) => <option key={s.id} value={s.id}>{stageName(s.id)}</option>)}
              </Select>
            </Field>
            {l.stage === "lost" && (l.lost_reason ? <p className="text-xs text-muted">Reason: {l.lost_reason}</p> : canEdit && (
              <div className="flex gap-2"><Input value={lostReason} onChange={(e) => setLostReason(e.target.value)} placeholder="Why was it lost?" aria-label="Reason lost" maxLength={300} />
                <Button size="sm" disabled={!lostReason.trim()} onClick={() => update.mutate({ stage: "lost", lost_reason: lostReason.trim() })}>Save</Button></div>
            ))}
            <Field label="Priority">
              <Select value={l.priority} disabled={!canEdit || update.isPending} onChange={(e) => update.mutate({ priority: e.target.value as Priority })}>{PRIORITIES.map((p) => <option key={p} value={p}>{cap(p)}</option>)}</Select>
            </Field>
            {can("leads.assign") && (
              <Field label="Assigned to">
                <Select value={l.assigned_user_id ?? ""} disabled={update.isPending} onChange={(e) => update.mutate(e.target.value ? { assigned_user_id: e.target.value } : { unassign: true })}>
                  <option value="">Unassigned</option>
                  {(agents.data ?? []).filter((a) => a.is_active && a.role !== "viewer").map((a) => <option key={a.id} value={a.id}>{a.name || a.email}{a.id === me.user.id ? " (you)" : ""}{!a.is_available ? " · away" : ""}</option>)}
                </Select>
              </Field>
            )}
            <div>
              <div className="mb-1 text-xs font-medium text-muted">Follow up</div>
              {l.next_follow_up_at && !fu ? (
                <div className="flex items-center justify-between gap-2 text-sm"><span>{fmtDate(l.next_follow_up_at, tz)}</span>
                  {canEdit && <span className="flex gap-1"><Button size="sm" variant="ghost" onClick={() => setFu(followParts)}>Change</Button><Button size="sm" variant="ghost" onClick={() => update.mutate({ clear_follow_up: true })}>Clear</Button></span>}</div>
              ) : fu ? (
                <form className="space-y-2" onSubmit={(e) => { e.preventDefault(); if (fu.date && fu.time) update.mutate({ next_follow_up_at: zonedIso(fu.date, fu.time, tz) }, { onSuccess: () => setFu(null) }); }}>
                  <div className="grid grid-cols-2 gap-2"><Input type="date" value={fu.date} onChange={(e) => setFu({ ...fu, date: e.target.value })} aria-label="Follow-up date" required /><Input type="time" value={fu.time} onChange={(e) => setFu({ ...fu, time: e.target.value })} aria-label="Follow-up time" required /></div>
                  <div className="flex justify-end gap-2"><Button size="sm" variant="ghost" type="button" onClick={() => setFu(null)}>Cancel</Button><Button size="sm" variant="primary" type="submit" busy={update.isPending}>Set</Button></div>
                </form>
              ) : canEdit ? <Button size="sm" onClick={() => setFu({ date: new Date().toISOString().slice(0, 10), time: "10:00" })}>Set a follow-up</Button> : <span className="text-sm text-muted">None</span>}
            </div>
          </section>

          <section className="rounded-2xl border border-line bg-panel p-5 text-sm" aria-labelledby="contact-h">
            <h2 id="contact-h" className="mb-3 font-display text-sm font-semibold tracking-wide">Customer</h2>
            <dl className="space-y-2">
              <div className="flex justify-between gap-3"><dt className="text-muted">WhatsApp</dt><dd>+{d.contact.phone}</dd></div>
              {d.contact.name && <div className="flex justify-between gap-3"><dt className="text-muted">Name</dt><dd>{d.contact.name}</dd></div>}
              <div className="flex justify-between gap-3"><dt className="text-muted">Assistant</dt><dd>{d.contact.ai_paused ? "Paused for this chat" : "Replying"}</dd></div>
              <div className="flex justify-between gap-3"><dt className="text-muted">First contact</dt><dd>{fmtDate(l.created_at, tz, { dateStyle: "medium" })}</dd></div>
              {l.score != null && <div className="flex justify-between gap-3"><dt className="text-muted">Lead score</dt><dd>{l.score}/100</dd></div>}
            </dl>
          </section>

          {d.bookings.length > 0 && (
            <section className="rounded-2xl border border-line bg-panel" aria-labelledby="bk-h">
              <h2 id="bk-h" className="border-b border-line px-5 py-4 font-display text-sm font-semibold tracking-wide">{n.bookings}</h2>
              <ul className="divide-y divide-line/70 text-sm">{d.bookings.map((x) => (
                <li key={x.id} className="px-5 py-3"><div className="flex items-center justify-between gap-2"><span className="truncate">{x.subject || cap(n.booking)}</span><Badge tone={x.status === "confirmed" || x.status === "completed" ? "ok" : x.status === "pending" ? "warn" : "mute"}>{words(x.status)}</Badge></div>
                  <div className="text-xs text-muted">{x.scheduled_at ? fmtDate(x.scheduled_at, tz) : x.preferred_text ? `Asked for: ${x.preferred_text}` : fmtDate(x.created_at, tz)}</div></li>
              ))}</ul>
              {b.booking_enabled && <div className="border-t border-line px-5 py-3"><Link to="/portal/inspections" search={{ view: "pending" }} className="text-xs text-amber hover:underline">Manage in {n.bookings}</Link></div>}
            </section>
          )}
        </aside>
      </div>
    </>
  );
}
