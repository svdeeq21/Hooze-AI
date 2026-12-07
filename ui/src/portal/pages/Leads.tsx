import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { getRouteApi, useNavigate } from "@tanstack/react-router";
import { Badge, ErrorBox, Loading, Select } from "../../components/ui";
import { ago } from "../../lib/util";
import { portal, type Lead } from "../api";
import { PRIORITIES, Pager, ResponsiveTable, STAGES, cap, fmtDate, priorityTone, stageLabel, stageTone, useMe } from "../common";

const route = getRouteApi("/portal/leads");
const PAGE = 25;

export const leadName = (l: Pick<Lead, "contact">) => l.contact?.name || l.contact?.phone || "Unknown customer";

export default function Leads() {
  const { me } = useMe();
  const b = me.branding;
  const s = route.useSearch();
  const nav = route.useNavigate();
  const go = useNavigate();
  const [page, setPage] = useState(1);
  const stage = s.stage ?? "open";
  const agents = useQuery({ queryKey: ["portal", "agents"], queryFn: portal.agents });
  const q = useQuery({ queryKey: ["portal", "leads", stage, s.assigned ?? "", s.priority ?? "", page], queryFn: () => portal.leads({ stage, assigned: s.assigned, priority: s.priority, page, page_size: PAGE }), refetchInterval: 30_000 });
  const setFilter = (k: "stage" | "assigned" | "priority", v: string) => { setPage(1); nav({ search: (x) => ({ ...x, [k]: v || undefined }) }); };

  return (
    <>
      <div className="mb-5"><h1 className="font-display text-2xl font-bold">Leads</h1><p className="mt-1 text-sm text-muted">Every customer who has messaged you, what they asked for, and where they are. The assistant keeps these up to date.</p></div>
      <div className="mb-4 grid grid-cols-1 gap-3 sm:grid-cols-3">
        <Select aria-label="Stage" value={stage} onChange={(e) => setFilter("stage", e.target.value)}>
          <option value="open">All open leads</option><option value="all">Every lead</option>
          {STAGES.map((x) => <option key={x.id} value={x.id}>{stageLabel(x.id, b)}</option>)}
        </Select>
        <Select aria-label="Assigned to" value={s.assigned ?? ""} onChange={(e) => setFilter("assigned", e.target.value)}>
          <option value="">Anyone</option><option value="me">Assigned to me</option><option value="unassigned">Unassigned</option>
          {(agents.data ?? []).filter((a) => a.id !== me.user.id && a.role !== "viewer").map((a) => <option key={a.id} value={a.id}>{a.name || a.email}</option>)}
        </Select>
        <Select aria-label="Priority" value={s.priority ?? ""} onChange={(e) => setFilter("priority", e.target.value)}>
          <option value="">Any priority</option>{PRIORITIES.map((p) => <option key={p} value={p}>{cap(p)}</option>)}
        </Select>
      </div>
      {q.isLoading ? <Loading /> : q.error ? <ErrorBox error={q.error} retry={() => q.refetch()} /> : (
        <>
          <ResponsiveTable<Lead> label="Leads" rows={q.data!.items} onRow={(l) => go({ to: "/portal/leads/$leadId", params: { leadId: l.id } })}
            empty={stage === "open" && !s.assigned && !s.priority ? "No open leads yet. They appear as soon as a customer messages your WhatsApp number." : "No leads match these filters."}
            columns={[
              { key: "who", label: "Customer", render: (l) => <span><span className="block font-medium">{leadName(l)}</span>{l.contact?.name && <span className="text-xs text-muted">{l.contact.phone}</span>}</span> },
              { key: "want", label: "Looking for", className: "max-w-xs", render: (l) => <span className="line-clamp-2 text-muted">{l.summary || "—"}</span> },
              { key: "stage", label: "Stage", render: (l) => <Badge tone={stageTone(l.stage)}>{stageLabel(l.stage, b)}</Badge> },
              { key: "prio", label: "Priority", render: (l) => l.priority === "normal" ? <span className="text-muted">Normal</span> : <Badge tone={priorityTone(l.priority)}>{cap(l.priority)}</Badge> },
              { key: "owner", label: "Assigned", render: (l) => <span className={l.assignee ? "" : "text-muted"}>{l.assigned_user_id === me.user.id ? "You" : l.assignee ?? "Unassigned"}</span> },
              { key: "when", label: "Last activity", render: (l) => <span className="text-muted" title={fmtDate(l.last_activity_at, b.timezone)}>{ago(l.last_activity_at)}</span> },
            ]}
            cardTitle={(l) => <span className="flex items-start justify-between gap-3"><span>{leadName(l)}</span><Badge tone={stageTone(l.stage)}>{stageLabel(l.stage, b)}</Badge></span>}
            cardMeta={(l) => <>
              {l.summary && <span className="w-full text-text/80">{l.summary}</span>}
              {l.priority !== "normal" && <Badge tone={priorityTone(l.priority)}>{cap(l.priority)}</Badge>}
              <span>{l.assigned_user_id === me.user.id ? "Yours" : l.assignee ?? "Unassigned"}</span><span>·</span><span>{ago(l.last_activity_at)}</span>
            </>} />
          <Pager page={page} total={q.data!.total} size={PAGE} onPage={setPage} />
        </>
      )}
    </>
  );
}
