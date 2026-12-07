import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, api, type PortalAccount, type TenantDetail } from "../lib/api";
import { ago, errMsg } from "../lib/util";
import { Badge, Button, Card, CopyField, Empty, ErrorBox, Field, Input, Loading, Select, useToast } from "../components/ui";
import { WebsiteFeedPanel } from "../components/WebsiteFeedPanel";

/** Hooze staff: give a client's team access to their agency portal (/portal) and move their inventory to live listings. */
export default function PortalTab({ id, detail }: { id: string; detail: TenantDetail }) {
  const qc = useQueryClient();
  const toast = useToast();
  const users = useQuery({ queryKey: ["portal-users", id], queryFn: () => api.portalUsers(id), retry: false });
  const [f, setF] = useState({ name: "", email: "", role: "owner" as PortalAccount["role"] });
  const [link, setLink] = useState<{ who: string; path: string; kind: string } | null>(null);
  const cfg = detail.active_config?.config;
  const listingsOn = (cfg?.inventory as { source?: string } | undefined)?.source === "listings";
  const portalUrl = `${window.location.origin}/portal`;

  const create = useMutation({
    mutationFn: () => api.createPortalUser(id, { name: f.name.trim(), email: f.email.trim(), role: f.role }),
    onSuccess: (r) => { setLink({ who: r.user.email, path: r.invite_path, kind: "Invite link" }); setF({ name: "", email: "", role: "agent" }); qc.invalidateQueries({ queryKey: ["portal-users", id] }); },
    onError: (e) => toast("bad", errMsg(e)),
  });
  const mkLink = useMutation({
    mutationFn: (u: PortalAccount) => api.portalUserLink(id, u.id, u.invited ? "invite" : "reset").then((r) => ({ r, u })),
    onSuccess: ({ r, u }) => setLink({ who: u.email, path: r.path, kind: u.invited ? "Invite link" : "Password reset link" }),
    onError: (e) => toast("bad", errMsg(e)),
  });
  const enable = useMutation({
    mutationFn: () => api.enableListings(id, true),
    onSuccess: (r) => { toast("ok", `Live listings on: ${r.imported} imported${r.skipped ? `, ${r.skipped} already there` : ""}`); qc.invalidateQueries({ queryKey: ["tenant", id] }); },
    onError: (e) => toast("bad", errMsg(e)),
  });
  const migrationMissing = users.error instanceof ApiError && users.error.status === 503;

  return (
    <div className="space-y-6">
      <Card title="Agency portal">
        <p className="text-sm text-muted">The client's own team signs in here with their e-mail and a password they choose. Send the owner their invite link; they can then invite the rest of their team themselves.</p>
        <div className="mt-3"><CopyField value={portalUrl} label="Portal address" /></div>
      </Card>

      {migrationMissing ? <ErrorBox error={users.error} /> : (
        <Card title="Team accounts">
          {users.isLoading ? <Loading /> : users.error ? <ErrorBox error={users.error} retry={() => users.refetch()} /> : users.data!.length === 0 ? <Empty>No portal accounts yet. Create the owner's account below.</Empty> : (
            <ul className="divide-y divide-line/70 text-sm">
              {users.data!.map((u) => (
                <li key={u.id} className="flex flex-wrap items-center justify-between gap-3 py-2.5">
                  <span className="min-w-0"><span className="block truncate font-medium">{u.name || u.email}</span><span className="text-xs text-muted">{u.email} · last sign-in {u.last_login_at ? ago(u.last_login_at) : "never"}</span></span>
                  <span className="flex items-center gap-2"><Badge tone={u.role === "owner" ? "warn" : "mute"}>{u.role}</Badge>{!u.is_active ? <Badge tone="bad">deactivated</Badge> : u.invited && <Badge tone="warn">invite pending</Badge>}
                    {u.is_active && <Button size="sm" busy={mkLink.isPending && mkLink.variables?.id === u.id} onClick={() => mkLink.mutate(u)}>{u.invited ? "New invite link" : "Reset link"}</Button>}</span>
                </li>
              ))}
            </ul>
          )}
          {link && (
            <div className="mt-4 space-y-2 rounded-lg border border-amber/30 bg-amber/5 p-3 text-sm">
              <div>{link.kind} for <strong>{link.who}</strong>. Shown once; works once. Send it to them yourself.</div>
              <CopyField value={window.location.origin + link.path} />
            </div>
          )}
          <form className="mt-5 grid gap-3 border-t border-line pt-4 sm:grid-cols-[1fr_1fr_8rem_auto] sm:items-end" onSubmit={(e) => { e.preventDefault(); create.mutate(); }}>
            <Field label="Name"><Input value={f.name} onChange={(e) => setF({ ...f, name: e.target.value })} required maxLength={120} /></Field>
            <Field label="E-mail"><Input type="email" value={f.email} onChange={(e) => setF({ ...f, email: e.target.value })} required /></Field>
            <Field label="Role"><Select value={f.role} onChange={(e) => setF({ ...f, role: e.target.value as PortalAccount["role"] })}>{["owner", "admin", "agent", "viewer"].map((r) => <option key={r} value={r}>{r}</option>)}</Select></Field>
            <Button type="submit" variant="primary" busy={create.isPending}>Create + invite link</Button>
          </form>
        </Card>
      )}

      {cfg?.sales_process.goal === "consult_and_book" && (
        <Card title="Live listings">
          {listingsOn ? <p className="text-sm text-ok">On. The assistant reads this client's listings live from the portal's Properties page.</p> : (
            <div className="space-y-3 text-sm">
              <p className="text-muted">Today the assistant uses the offerings in this client's configuration. Switching on live listings copies those {cfg.offerings.length} offering(s) into the portal's Properties page (internal notes stay private) and activates a new configuration version that matches customers' requirements against live availability. The previous version stays in history for rollback. Safe to run twice.</p>
              <Button variant="primary" busy={enable.isPending} onClick={() => { if (window.confirm("Switch this client to live listings? A new configuration version is activated.")) enable.mutate(); }}>Switch on live listings</Button>
            </div>
          )}
        </Card>
      )}

      {listingsOn && (
        <Card title="Listings from the client's website">
          <WebsiteFeedPanel feedApi={api.websiteFeed(id)} queryKey={["website-feed", id]} who="the client's" />
        </Card>
      )}
    </div>
  );
}
