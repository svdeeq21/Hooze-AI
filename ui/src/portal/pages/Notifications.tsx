import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { Button, ErrorBox, Loading, useToast } from "../../components/ui";
import { ago, cx, errMsg } from "../../lib/util";
import { portal, type Notification } from "../api";
import { fmtDate, useMe } from "../common";
import type { PortalPath } from "../PortalShell";

const KNOWN: Record<string, PortalPath> = { "/inspections": "/portal/inspections", "/agents": "/portal/agents", "/leads": "/portal/leads", "/conversations": "/portal/conversations", "/properties": "/portal/properties" };

export default function Notifications() {
  const { me } = useMe();
  const qc = useQueryClient();
  const toast = useToast();
  const nav = useNavigate();
  const q = useQuery({ queryKey: ["portal", "notifications", "all"], queryFn: () => portal.notifications(), refetchInterval: 30_000 });
  const refresh = () => qc.invalidateQueries({ queryKey: ["portal", "notifications"] });
  const read = useMutation({ mutationFn: (id: string) => portal.readNotification(id), onSuccess: refresh, onError: (e) => toast("bad", errMsg(e)) });

  const open = (n: Notification) => {
    if (!n.read) read.mutate(n.id);
    const lead = n.link?.match(/^\/leads\/([0-9a-f-]{8,})$/i);
    const chat = n.link?.match(/^\/conversations\?c=([0-9a-f-]{8,})$/i);
    if (lead) nav({ to: "/portal/leads/$leadId", params: { leadId: lead[1] } });
    else if (chat) nav({ to: "/portal/conversations", search: { c: chat[1] } });
    else if (n.link && KNOWN[n.link]) nav({ to: KNOWN[n.link] });
  };

  return (
    <>
      <div className="mb-5 flex flex-wrap items-end justify-between gap-3">
        <div><h1 className="font-display text-2xl font-bold">Notifications</h1><p className="mt-1 text-sm text-muted">New enquiries, requests, hand-offs and changes that need someone. Choose which ones you get in Settings.</p></div>
        {!!q.data?.unread && <Button onClick={() => read.mutate("all")} busy={read.isPending && read.variables === "all"}>Mark all as read</Button>}
      </div>
      {q.isLoading ? <Loading /> : q.error ? <ErrorBox error={q.error} retry={() => q.refetch()} /> : q.data!.items.length === 0 ? (
        <div className="rounded-xl border border-dashed border-line px-6 py-12 text-center text-sm text-muted">You're all caught up.</div>
      ) : (
        <ul className="overflow-hidden rounded-2xl border border-line bg-panel" aria-label="Notifications">
          {q.data!.items.map((n) => (
            <li key={n.id} className="border-b border-line/70 last:border-0">
              <button type="button" onClick={() => open(n)} className={cx("flex w-full cursor-pointer gap-3 px-4 py-3.5 text-left transition hover:bg-raised/50", !n.read && "bg-amber/[0.04]")}>
                <span className={cx("mt-1.5 h-2 w-2 shrink-0 rounded-full", n.read ? "bg-transparent" : "bg-amber")} aria-hidden="true" />
                <span className="min-w-0 flex-1">
                  <span className={cx("block text-sm", !n.read && "font-medium")}>{n.title}{!n.read && <span className="sr-only"> (unread)</span>}</span>
                  {n.body && <span className="mt-0.5 block text-sm text-muted">{n.body}</span>}
                  <span className="mt-1 block text-xs text-muted" title={fmtDate(n.created_at, me.branding.timezone)}>{ago(n.created_at)}{n.user_id ? " · for you" : ""}</span>
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}
