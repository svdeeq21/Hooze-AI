import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Badge, Button, CopyField, ErrorBox, Field, Input, Loading, Modal, Select, Toggle, useToast } from "../../components/ui";
import { ago, errMsg } from "../../lib/util";
import { absoluteLink, portal, type Agent, type Role } from "../api";
import { ROLE_HELP, ROLE_LABEL, nouns, useMe } from "../common";
import { Icon } from "../icons";

const ROLES: Role[] = ["owner", "admin", "agent", "viewer"];
/** Mirrors hooze/portal/perms.py can_manage_user (the server enforces it). */
const canManage = (actor: Role, target: Role, next?: Role) => actor === "owner" || (actor === "admin" && target !== "owner" && (next ?? target) !== "owner");

export default function Agents() {
  const { me, can } = useMe();
  const n = nouns(me.branding);
  const q = useQuery({ queryKey: ["portal", "agents"], queryFn: portal.agents });
  const [inviting, setInviting] = useState(false);
  const [editing, setEditing] = useState<Agent | null>(null);
  const [link, setLink] = useState<{ who: string; path: string; expires: string; kind: "invite" | "reset" } | null>(null);
  const manage = can("users.manage");

  return (
    <>
      <div className="mb-5 flex flex-wrap items-end justify-between gap-3">
        <div><h1 className="font-display text-2xl font-bold">Agents</h1><p className="mt-1 text-sm text-muted">Your team, what each person can do, and who is available to take {n.bookings.toLowerCase()}.</p></div>
        {manage && <Button variant="primary" onClick={() => setInviting(true)}><Icon name="plus" size={16} />Invite someone</Button>}
      </div>
      {q.isLoading ? <Loading /> : q.error ? <ErrorBox error={q.error} retry={() => q.refetch()} /> : (
        <ul className="grid gap-3 lg:grid-cols-2 2xl:grid-cols-3" aria-label="Team">
          {q.data!.map((a) => (
            <li key={a.id} className="flex flex-col rounded-2xl border border-line bg-panel p-4">
              <div className="flex items-start gap-3">
                <span className="grid h-11 w-11 shrink-0 place-items-center rounded-full bg-raised font-display font-bold text-amber" aria-hidden="true">{(a.name || a.email)[0]?.toUpperCase()}</span>
                <div className="min-w-0 flex-1">
                  <div className="truncate font-medium">{a.name || a.email}{a.id === me.user.id && <span className="text-muted"> (you)</span>}</div>
                  <div className="truncate text-xs text-muted">{a.email}</div>
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    <Badge tone={a.role === "owner" || a.role === "admin" ? "warn" : "mute"}>{ROLE_LABEL[a.role]}</Badge>
                    {!a.is_active ? <Badge tone="bad">Deactivated</Badge> : a.invited ? <Badge tone="warn">Invite pending</Badge> : a.is_available ? <Badge tone="ok">Available</Badge> : <Badge>Away</Badge>}
                  </div>
                </div>
              </div>
              <dl className="mt-4 grid grid-cols-3 gap-2 border-t border-line pt-3 text-center text-xs">
                <div><dt className="text-muted">Open leads</dt><dd className="font-display text-base font-semibold">{a.open_leads}</dd></div>
                <div><dt className="text-muted">Upcoming</dt><dd className="font-display text-base font-semibold">{a.upcoming_inspections}</dd></div>
                <div><dt className="text-muted">Last seen</dt><dd className="mt-1">{a.last_login_at ? ago(a.last_login_at) : "never"}</dd></div>
              </dl>
              {manage && a.is_active && canManage(me.user.role, a.role) && (
                <div className="mt-3 flex flex-wrap justify-end gap-2 border-t border-line pt-3">
                  <LinkButton agent={a} onLink={setLink} />
                  <Button size="sm" onClick={() => setEditing(a)}>Edit</Button>
                </div>
              )}
              {manage && !a.is_active && canManage(me.user.role, a.role) && <div className="mt-3 flex justify-end border-t border-line pt-3"><Button size="sm" onClick={() => setEditing(a)}>Edit</Button></div>}
            </li>
          ))}
        </ul>
      )}
      {inviting && <InviteModal onClose={() => setInviting(false)} onLink={(l) => { setInviting(false); setLink(l); }} />}
      {editing && <EditModal agent={editing} onClose={() => setEditing(null)} />}
      {link && (
        <Modal open onClose={() => setLink(null)} title={link.kind === "invite" ? "Invite link ready" : "Password reset link ready"}>
          <div className="space-y-4 text-sm">
            <p>Send this link to <strong>{link.who}</strong> yourself (WhatsApp, e-mail…). It works once and expires in {link.expires}. {link.kind === "invite" ? "They choose their own password." : "Their other devices are signed out when they use it."}</p>
            <CopyField value={absoluteLink(link.path)} label="One-time link" />
            <p className="text-xs text-muted">For security this link is shown only now. If it's lost, create a new one: the old one stops working.</p>
            <div className="flex justify-end"><Button variant="primary" onClick={() => setLink(null)}>Done</Button></div>
          </div>
        </Modal>
      )}
    </>
  );
}

function LinkButton({ agent, onLink }: { agent: Agent; onLink: (l: { who: string; path: string; expires: string; kind: "invite" | "reset" }) => void }) {
  const toast = useToast();
  const kind = agent.invited ? "invite" : "reset";
  const m = useMutation({ mutationFn: () => portal.agentLink(agent.id, kind), onSuccess: (r) => onLink({ who: agent.name || agent.email, path: r.path, expires: r.expires, kind }), onError: (e) => toast("bad", errMsg(e)) });
  return <Button size="sm" variant="ghost" busy={m.isPending} onClick={() => m.mutate()}>{kind === "invite" ? "New invite link" : "Reset password link"}</Button>;
}

function InviteModal({ onClose, onLink }: { onClose: () => void; onLink: (l: { who: string; path: string; expires: string; kind: "invite" }) => void }) {
  const { me } = useMe();
  const qc = useQueryClient();
  const [f, setF] = useState({ name: "", email: "", role: "agent" as Role, phone: "" });
  const [err, setErr] = useState("");
  const m = useMutation({
    mutationFn: () => portal.invite({ name: f.name.trim(), email: f.email.trim(), role: f.role, phone: f.phone.trim() || undefined }),
    onSuccess: (r) => { qc.invalidateQueries({ queryKey: ["portal", "agents"] }); onLink({ who: r.user.name || r.user.email, path: r.invite_path, expires: `${r.expires_in_days} days`, kind: "invite" }); },
    onError: (e) => setErr(errMsg(e)),
  });
  return (
    <Modal open onClose={onClose} title="Invite a team member">
      <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); setErr(""); if (!f.name.trim() || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(f.email.trim())) { setErr("Enter their name and a valid e-mail address."); return; } m.mutate(); }}>
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Name"><Input value={f.name} onChange={(e) => setF({ ...f, name: e.target.value })} required maxLength={120} autoFocus /></Field>
          <Field label="E-mail (they sign in with it)"><Input type="email" value={f.email} onChange={(e) => setF({ ...f, email: e.target.value })} required /></Field>
          <Field label="Phone (optional)"><Input value={f.phone} onChange={(e) => setF({ ...f, phone: e.target.value })} inputMode="tel" maxLength={30} /></Field>
          <Field label="Role"><Select value={f.role} onChange={(e) => setF({ ...f, role: e.target.value as Role })}>{ROLES.filter((r) => canManage(me.user.role, "agent", r)).map((r) => <option key={r} value={r}>{ROLE_LABEL[r]}</option>)}</Select></Field>
        </div>
        <p className="rounded-lg bg-ink/40 p-3 text-xs text-muted"><strong className="text-text">{ROLE_LABEL[f.role]}:</strong> {ROLE_HELP[f.role]}</p>
        {err && <div role="alert" className="rounded-lg border border-bad/30 bg-bad/10 p-3 text-sm text-bad">{err}</div>}
        <div className="flex justify-end gap-2"><Button type="button" variant="ghost" onClick={onClose}>Cancel</Button><Button type="submit" variant="primary" busy={m.isPending}>Create invite link</Button></div>
      </form>
    </Modal>
  );
}

function EditModal({ agent, onClose }: { agent: Agent; onClose: () => void }) {
  const { me } = useMe();
  const qc = useQueryClient();
  const toast = useToast();
  const self = agent.id === me.user.id;
  const [f, setF] = useState({ name: agent.name ?? "", phone: agent.phone ?? "", role: agent.role, is_active: agent.is_active, is_available: agent.is_available });
  const [err, setErr] = useState("");
  const m = useMutation({
    mutationFn: () => portal.updateAgent(agent.id, { name: f.name.trim() || undefined, phone: f.phone.trim(), role: self ? undefined : f.role, is_active: self ? undefined : f.is_active, is_available: f.is_available }),
    onSuccess: () => { toast("ok", "Saved"); qc.invalidateQueries({ queryKey: ["portal", "agents"] }); if (self) qc.invalidateQueries({ queryKey: ["portal", "me"] }); onClose(); },
    onError: (e) => setErr(errMsg(e)),
  });
  return (
    <Modal open onClose={onClose} title={`Edit ${agent.name || agent.email}`}>
      <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); setErr(""); m.mutate(); }}>
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Name"><Input value={f.name} onChange={(e) => setF({ ...f, name: e.target.value })} maxLength={120} /></Field>
          <Field label="Phone"><Input value={f.phone} onChange={(e) => setF({ ...f, phone: e.target.value })} inputMode="tel" maxLength={30} /></Field>
          <Field label="Role" hint={self ? "Ask another owner to change your role." : undefined}>
            <Select value={f.role} disabled={self} onChange={(e) => setF({ ...f, role: e.target.value as Role })}>{ROLES.filter((r) => r === agent.role || canManage(me.user.role, agent.role, r)).map((r) => <option key={r} value={r}>{ROLE_LABEL[r]}</option>)}</Select>
          </Field>
        </div>
        <p className="rounded-lg bg-ink/40 p-3 text-xs text-muted">{ROLE_HELP[f.role]}</p>
        <div className="space-y-3">
          <Toggle checked={f.is_available} onChange={(v) => setF({ ...f, is_available: v })} label="Available to take leads and inspections" />
          {!self && <Toggle checked={f.is_active} onChange={(v) => setF({ ...f, is_active: v })} label={f.is_active ? "Account active" : "Account deactivated: can't sign in"} />}
          {!self && agent.is_active && !f.is_active && <p className="text-xs text-bad">They'll be signed out everywhere immediately. Their leads stay assigned to them until you reassign them.</p>}
        </div>
        {err && <div role="alert" className="rounded-lg border border-bad/30 bg-bad/10 p-3 text-sm text-bad">{err}</div>}
        <div className="flex justify-end gap-2"><Button type="button" variant="ghost" onClick={onClose}>Cancel</Button><Button type="submit" variant="primary" busy={m.isPending}>Save</Button></div>
      </form>
    </Modal>
  );
}
