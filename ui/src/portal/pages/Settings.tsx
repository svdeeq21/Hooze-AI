import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button, ErrorBox, Field, Input, Loading, Toggle, useToast, Select } from "../../components/ui";
import { errMsg } from "../../lib/util";
import { PasswordInput, passwordProblem } from "../../auth/PasswordInput";
import { portal } from "../api";
import { ROLE_HELP, ROLE_LABEL, cap, fmtDate, nouns, useMe, words } from "../common";
import { startTour } from "../Tour";
import { WhatsAppSection } from "../WhatsAppConnection";

const KINDS = (booking: string) => [
  { id: "lead_new", label: "A new enquiry arrives" },
  { id: "lead_assigned", label: "A lead is assigned to me" },
  { id: "handoff", label: "A customer asks for a person" },
  { id: "customer_waiting", label: "A customer writes in a chat the team took over" },
  { id: "handoff_resumed", label: "The assistant takes a quiet chat back" },
  { id: "reply_overdue", label: "A customer in a taken-over chat waits past the reply target" },
  { id: "lead_returned", label: "A past customer comes back" },
  { id: "inspection_requested", label: `A ${booking} is requested` },
  { id: "inspection_assigned", label: `A ${booking} is assigned to me or moved` },
  { id: "listing_match", label: "Something new matches what an open lead asked for" },
  { id: "listing_unavailable_with_inspections", label: `Something with open ${booking}s goes off the market` },
  { id: "password_reset_request", label: "A team member asks for a password reset" },
];

const HANDBACK: [string, string][] = [["4", "Answer again after 4 hours"], ["12", "Answer again after 12 hours"], ["24", "Answer again after 24 hours"],
  ["48", "Answer again after 2 days"], ["72", "Answer again after 3 days"], ["0", "Never: the chat stays with the team until someone hands it back"]];

const REPLY_TARGET: [string, string][] = [["10", "10 minutes"], ["15", "15 minutes"], ["30", "30 minutes"], ["60", "1 hour"], ["120", "2 hours"], ["0", "Off: no reminder"]];

function Section({ title, children, id }: { title: string; children: React.ReactNode; id: string }) {
  return <section className="rounded-2xl border border-line bg-panel p-5" aria-labelledby={id}><h2 id={id} className="mb-4 font-display text-sm font-semibold tracking-wide">{title}</h2>{children}</section>;
}

export default function Settings() {
  const { me, can, refresh } = useMe();
  const n = nouns(me.branding);
  const qc = useQueryClient();
  const toast = useToast();
  const [profile, setProfile] = useState({ name: me.user.name ?? "", phone: me.user.phone ?? "" });
  const [pw, setPw] = useState({ current: "", next: "", again: "" });
  const [pwErr, setPwErr] = useState("");
  const muted = new Set(me.user.notification_prefs?.muted ?? []);
  const agency = useQuery({ queryKey: ["portal", "settings"], queryFn: portal.settings });
  const [esc, setEsc] = useState({ name: "", phone: "", email: "" });
  const [auto, setAuto] = useState(false);
  const [handback, setHandback] = useState("24");
  const [replyTarget, setReplyTarget] = useState("30");
  useEffect(() => {
    const s = agency.data?.settings;
    if (s) { setEsc({ name: s.escalation?.name ?? "", phone: s.escalation?.phone ?? "", email: s.escalation?.email ?? "" }); setAuto(!!s.auto_assign); setHandback(String(agency.data!.handback_hours)); setReplyTarget(String(agency.data!.reply_target_minutes ?? 30)); }
  }, [agency.data]);

  const saveProfile = useMutation({ mutationFn: () => portal.updateMe({ name: profile.name.trim(), phone: profile.phone.trim() }), onSuccess: () => { toast("ok", "Profile saved"); refresh(); }, onError: (e) => toast("bad", errMsg(e)) });
  const savePrefs = useMutation({ mutationFn: (m: string[]) => portal.updateMe({ notification_prefs: { muted: m } }), onSuccess: () => { refresh(); qc.invalidateQueries({ queryKey: ["portal", "notifications"] }); }, onError: (e) => toast("bad", errMsg(e)) });
  const changePw = useMutation({
    mutationFn: () => portal.changePassword(pw.current, pw.next),
    onSuccess: () => { setPw({ current: "", next: "", again: "" }); toast("ok", "Password changed. Your other devices have been signed out."); },
    onError: (e) => setPwErr(errMsg(e)),
  });
  const saveAgency = useMutation({
    mutationFn: () => portal.patchSettings({ escalation: { name: esc.name.trim(), phone: esc.phone.trim(), email: esc.email.trim() }, auto_assign: auto, handback_hours: Number(handback), reply_target_minutes: Number(replyTarget) }),
    onSuccess: () => { toast("ok", "Agency settings saved"); qc.invalidateQueries({ queryKey: ["portal", "settings"] }); },
    onError: (e) => toast("bad", errMsg(e)),
  });
  const audit = useQuery({ queryKey: ["portal", "audit"], queryFn: () => portal.audit(60), enabled: can("audit.read") });

  return (
    <>
      <div className="mb-5"><h1 className="font-display text-2xl font-bold">Settings</h1><p className="mt-1 text-sm text-muted">Your profile, your password and what you're notified about{can("settings.write") ? ", plus how the agency handles hand-offs" : ""}.</p></div>
      <div className="grid gap-6 lg:grid-cols-2">
        <Section title="Your profile" id="profile-h">
          <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); saveProfile.mutate(); }}>
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="Name"><Input value={profile.name} onChange={(e) => setProfile({ ...profile, name: e.target.value })} maxLength={120} /></Field>
              <Field label="Phone"><Input value={profile.phone} onChange={(e) => setProfile({ ...profile, phone: e.target.value })} inputMode="tel" maxLength={30} /></Field>
            </div>
            <dl className="grid gap-2 text-sm sm:grid-cols-2"><div><dt className="text-xs text-muted">E-mail (sign-in)</dt><dd>{me.user.email}</dd></div><div><dt className="text-xs text-muted">Role</dt><dd>{ROLE_LABEL[me.user.role]}</dd></div></dl>
            <p className="text-xs text-muted">{ROLE_HELP[me.user.role]}</p>
            <div className="flex justify-end"><Button type="submit" variant="primary" busy={saveProfile.isPending}>Save profile</Button></div>
          </form>
        </Section>

        <Section title="Password" id="pw-h">
          <form className="space-y-3" noValidate onSubmit={(e) => {
            e.preventDefault(); setPwErr("");
            const p = passwordProblem(pw.next);
            if (!pw.current) return setPwErr("Enter your current password.");
            if (p) return setPwErr(p);
            if (pw.next !== pw.again) return setPwErr("The two new passwords don't match.");
            changePw.mutate();
          }}>
            <Field label="Current password"><PasswordInput value={pw.current} onChange={(e) => setPw({ ...pw, current: e.target.value })} autoComplete="current-password" aria-label="Current password" /></Field>
            <Field label="New password" hint="At least 10 characters."><PasswordInput value={pw.next} onChange={(e) => setPw({ ...pw, next: e.target.value })} autoComplete="new-password" aria-label="New password" /></Field>
            <Field label="Repeat new password"><PasswordInput value={pw.again} onChange={(e) => setPw({ ...pw, again: e.target.value })} autoComplete="new-password" aria-label="Repeat new password" /></Field>
            {pwErr && <div role="alert" className="rounded-lg border border-bad/30 bg-bad/10 p-3 text-sm text-bad">{pwErr}</div>}
            <div className="flex justify-end"><Button type="submit" variant="primary" busy={changePw.isPending}>Change password</Button></div>
          </form>
        </Section>

        <Section title="Notify me when…" id="notif-h">
          <ul className="space-y-3">
            {KINDS(n.booking).filter((k) => k.id !== "password_reset_request" || can("users.manage")).map((k) => (
              <li key={k.id}><Toggle checked={!muted.has(k.id)} disabled={savePrefs.isPending} label={k.label}
                onChange={(on) => savePrefs.mutate(on ? [...muted].filter((x) => x !== k.id) : [...muted, k.id])} /></li>
            ))}
          </ul>
          <p className="mt-4 text-xs text-muted">Notifications appear in the portal. E-mail and SMS delivery are not set up yet.</p>
        </Section>

        <Section title="Product tour" id="tour-h">
          <p className="text-sm text-muted">A two-minute walk through the portal: {n.many.toLowerCase()}, leads, {n.bookings.toLowerCase()}, your team and availability.</p>
          <div className="mt-4"><Button onClick={() => startTour(true)}>Show the tour again</Button></div>
        </Section>

        {can("settings.write") && <Section title="WhatsApp" id="whatsapp-h"><WhatsAppSection /></Section>}

        {can("settings.write") && (
          <Section title="Hand-offs and assignment" id="agency-h">
            {agency.isLoading ? <Loading /> : agency.error ? <ErrorBox error={agency.error} /> : (
              <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); saveAgency.mutate(); }}>
                <p className="text-sm text-muted">Who the team should contact when a customer needs a person urgently.</p>
                <div className="grid gap-3 sm:grid-cols-3">
                  <Field label="Escalation contact"><Input value={esc.name} onChange={(e) => setEsc({ ...esc, name: e.target.value })} maxLength={120} /></Field>
                  <Field label="Phone"><Input value={esc.phone} onChange={(e) => setEsc({ ...esc, phone: e.target.value })} inputMode="tel" maxLength={120} /></Field>
                  <Field label="E-mail"><Input type="email" value={esc.email} onChange={(e) => setEsc({ ...esc, email: e.target.value })} maxLength={120} /></Field>
                </div>
                <Field label="When the team takes a chat over and then goes quiet" hint="If a customer writes again after this long with no reply from your team, the assistant answers them again and you're told. You can take the chat back at any time.">
                  <Select value={handback} onChange={(e) => setHandback(e.target.value)}>
                    {HANDBACK.concat(HANDBACK.some(([v]) => v === handback) ? [] : [[handback, `Answer again after ${handback} hours`]])
                      .map(([v, l]) => <option key={v} value={v}>{l}</option>)}
                  </Select>
                </Field>
                <Field label="Reply target for chats the team takes over" hint="If a customer waits longer than this for a person to answer, the team is reminded here and on the staff WhatsApp numbers. The customer is never messaged by it.">
                  <Select value={replyTarget} onChange={(e) => setReplyTarget(e.target.value)}>
                    {REPLY_TARGET.concat(REPLY_TARGET.some(([v]) => v === replyTarget) ? [] : [[replyTarget, `${replyTarget} minutes`]]).map(([v, l]) => <option key={v} value={v}>{l}</option>)}
                  </Select>
                </Field>
                <Toggle checked={auto} onChange={setAuto} label="Share new leads out automatically among available team members" />
                <p className="text-xs text-muted">WhatsApp alerts to staff numbers: {agency.data!.staff_alert_numbers} number(s) set up by Hooze. Assistant mode: {words(agency.data!.assistant_mode) || "—"}.</p>
                <div className="flex justify-end"><Button type="submit" variant="primary" busy={saveAgency.isPending}>Save</Button></div>
              </form>
            )}
          </Section>
        )}

        {can("audit.read") && (
          <section className="rounded-2xl border border-line bg-panel lg:col-span-2" aria-labelledby="audit-h">
            <h2 id="audit-h" className="border-b border-line px-5 py-4 font-display text-sm font-semibold tracking-wide">Activity log</h2>
            {audit.isLoading ? <div className="p-5"><Loading /></div> : audit.error ? <div className="p-5"><ErrorBox error={audit.error} /></div> : (audit.data ?? []).length === 0 ? <p className="px-5 py-8 text-center text-sm text-muted">Nothing recorded yet.</p> : (
              <ul className="max-h-[28rem] divide-y divide-line/70 overflow-y-auto text-sm">
                {audit.data!.map((a) => (
                  <li key={a.id} className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 px-5 py-2.5">
                    <span><span className="font-medium">{a.actor_name ? cap(String(a.actor_name)) : "System"}</span> <span className="text-muted">{words(a.action.replace(".", " · "))}</span></span>
                    <span className="text-xs text-muted">{fmtDate(a.created_at, me.branding.timezone)}</span>
                  </li>
                ))}
              </ul>
            )}
          </section>
        )}
      </div>
    </>
  );
}
