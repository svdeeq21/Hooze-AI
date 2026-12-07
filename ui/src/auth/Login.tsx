import { useState } from "react";
import { api, dropSession, getSession, setSession, ApiError } from "../lib/api";
import { errMsg, cx } from "../lib/util";
import { Button, Field, Input } from "../components/ui";
import { BrandLogo, BrandMark } from "../brand/Brand";
import { defaultApiBase, portal, setPortalSession } from "../portal/api";
import { FormField, PasswordInput, emailProblem } from "./PasswordInput";

type Mode = "agency" | "platform";
/** Set by the invite / reset page so the sign-in form is prefilled (kept out of the URL). */
export const PREFILL_EMAIL = "hooze.login.email";

/**
 * One sign-in page for both audiences:
 *   - an agency's team (owner / admin / agent / viewer): e-mail + password -> the agency portal (/portal)
 *   - Hooze staff: the platform key -> the operator console (all clients)
 */
export default function Login({ onAgency, onOperator, initialMode = "agency", notice }: { onAgency: () => void; onOperator: () => void; initialMode?: Mode; notice?: string }) {
  const [mode, setMode] = useState<Mode>(initialMode);
  return (
    <div className="min-h-full lg:grid lg:grid-cols-[1.05fr_1fr]">
      <aside className="brand-plate relative hidden flex-col justify-between overflow-hidden p-12 text-[#ece8e1] lg:flex">
        <BrandLogo height={104} className="brand-rise" />
        <div className="brand-rise max-w-md" style={{ animationDelay: "60ms" }}>
          <p className="text-xs uppercase tracking-[0.3em] text-[#c9a066]">Hooze AI</p>
          <h1 className="mt-4 font-display text-4xl font-bold leading-[1.1]">Every enquiry answered. Every viewing organised.</h1>
          <p className="mt-4 text-[15px] leading-relaxed text-[#a29d95]">Your agency's workspace: properties, leads, inspections and every WhatsApp conversation the assistant has had, in one place.</p>
        </div>
        <p className="text-xs tracking-[0.2em] text-[#8d8a85]">BUILDERS OF THE 1%.</p>
        <div aria-hidden="true" className="pointer-events-none absolute -right-40 -top-40 h-[28rem] w-[28rem] rounded-full bg-[#c9a066]/10 blur-3xl" />
      </aside>

      <main className="flex min-h-full flex-col">
        <div className="brand-plate flex flex-col items-center px-6 pb-8 pt-10 text-[#ece8e1] lg:hidden">
          <BrandLogo height={84} />
          <p className="mt-3 text-xs tracking-[0.2em] text-[#a29d95]">BUILDERS OF THE 1%.</p>
        </div>
        <div className="grid flex-1 place-items-center px-5 py-8 sm:px-8">
          <div className="w-full max-w-sm">
            <div className="mb-6 hidden items-center gap-3 lg:flex"><BrandMark size={40} /><div><div className="font-display text-lg font-bold">Sign in</div><div className="text-xs text-muted">Welcome back.</div></div></div>
            <div role="tablist" aria-label="Who is signing in" className="mb-6 grid grid-cols-2 gap-1 rounded-xl border border-line bg-panel p-1 text-sm">
              {([["agency", "Agency team"], ["platform", "Hooze platform"]] as const).map(([id, label]) => (
                <button key={id} type="button" role="tab" aria-selected={mode === id} onClick={() => setMode(id)}
                  className={cx("cursor-pointer rounded-lg py-2 transition", mode === id ? "bg-raised font-medium text-amber" : "text-muted hover:text-text")}>{label}</button>
              ))}
            </div>
            {notice && <div role="status" className="mb-4 rounded-lg border border-ok/30 bg-ok/10 p-3 text-sm text-ok">{notice}</div>}
            {mode === "agency" ? <AgencySignIn onDone={onAgency} /> : <PlatformSignIn onDone={onOperator} />}
          </div>
        </div>
      </main>
    </div>
  );
}

function AgencySignIn({ onDone }: { onDone: () => void }) {
  const [view, setView] = useState<"signin" | "forgot">("signin");
  const [baseUrl, setBase] = useState(defaultApiBase());
  const [email, setEmail] = useState(() => { try { return sessionStorage.getItem(PREFILL_EMAIL) ?? ""; } catch { return ""; } });
  const [password, setPassword] = useState("");
  const [remember, setRemember] = useState(false);
  const [tried, setTried] = useState(false);
  const [err, setErr] = useState("");
  const [info, setInfo] = useState("");
  const [busy, setBusy] = useState(false);
  const eErr = tried ? emailProblem(email) : null;
  const pErr = tried && view === "signin" && !password ? "Enter your password." : null;

  async function signIn(e: React.FormEvent) {
    e.preventDefault(); setTried(true); setErr("");
    if (emailProblem(email) || !password) return;
    setBusy(true);
    try {
      const r = await portal.login(baseUrl, email.trim(), password);
      setPortalSession({ baseUrl, token: r.token, remember });
      onDone();
    } catch (x) {
      setErr(x instanceof ApiError && x.status === 0 ? `${x.message} (server: ${baseUrl})` : errMsg(x));
    } finally { setBusy(false); }
  }
  async function forgot(e: React.FormEvent) {
    e.preventDefault(); setTried(true); setErr(""); setInfo("");
    if (emailProblem(email)) return;
    setBusy(true);
    try { setInfo((await portal.forgot(baseUrl, email.trim())).message); } catch (x) { setErr(errMsg(x)); } finally { setBusy(false); }
  }

  const connection = (
    <details className="group rounded-lg border border-line/70 px-3 py-2 text-xs text-muted">
      <summary className="cursor-pointer select-none">Connection</summary>
      <div className="mt-3"><Field label="Server address" hint="Only change this if Hooze support asked you to."><Input value={baseUrl} onChange={(e) => setBase(e.target.value)} inputMode="url" /></Field></div>
    </details>
  );

  if (view === "forgot") {
    return (
      <form onSubmit={forgot} noValidate className="space-y-4">
        <div><h2 className="font-display text-lg font-semibold">Reset your password</h2><p className="mt-1 text-sm text-muted">Enter the e-mail you sign in with. Your agency's owner or administrator will be asked to send you a reset link.</p></div>
        <FormField label="E-mail" error={eErr ?? undefined}>{(a) => <Input {...a} type="email" autoComplete="username" value={email} onChange={(e) => setEmail(e.target.value)} aria-invalid={!!eErr || undefined} autoFocus />}</FormField>
        {info && <div role="status" className="rounded-lg border border-ok/30 bg-ok/10 p-3 text-sm text-ok">{info}</div>}
        {err && <div role="alert" className="rounded-lg border border-bad/30 bg-bad/10 p-3 text-sm text-bad">{err}</div>}
        <Button type="submit" variant="primary" busy={busy} className="w-full py-2.5">Ask for a reset link</Button>
        <button type="button" onClick={() => { setView("signin"); setInfo(""); setErr(""); setTried(false); }} className="w-full cursor-pointer text-center text-sm text-muted hover:text-amber">Back to sign in</button>
        {connection}
      </form>
    );
  }
  return (
    <form onSubmit={signIn} noValidate className="space-y-4" aria-label="Agency sign in">
      <FormField label="E-mail" error={eErr ?? undefined}>{(a) => <Input {...a} type="email" autoComplete="username" value={email} onChange={(e) => setEmail(e.target.value)} aria-invalid={!!eErr || undefined} autoFocus />}</FormField>
      <FormField label="Password" error={pErr ?? undefined}>{(a) => <PasswordInput {...a} autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} invalid={!!pErr} />}</FormField>
      <div className="flex items-center justify-between gap-3 text-sm">
        <label className="flex cursor-pointer items-center gap-2 text-muted"><input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} className="h-4 w-4 accent-[var(--color-amber)]" />Keep me signed in</label>
        <button type="button" onClick={() => { setView("forgot"); setErr(""); setTried(false); }} className="cursor-pointer text-muted hover:text-amber">Forgot password?</button>
      </div>
      {err && <div role="alert" className="rounded-lg border border-bad/30 bg-bad/10 p-3 text-sm text-bad">{err}</div>}
      <Button type="submit" variant="primary" busy={busy} className="w-full py-2.5">{busy ? "Signing in…" : "Sign in"}</Button>
      <p className="text-center text-xs text-muted">New to the team? Use the invite link your agency sent you.</p>
      {connection}
    </form>
  );
}

function PlatformSignIn({ onDone }: { onDone: () => void }) {
  const prev = getSession();
  const [baseUrl, setBase] = useState(prev?.baseUrl ?? (import.meta.env.VITE_API_URL as string | undefined) ?? "http://127.0.0.1:8000");
  const [key, setKey] = useState("");
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  async function go(e: React.FormEvent) {
    e.preventDefault(); setBusy(true); setErr("");
    setSession({ baseUrl, key });
    try { await api.overview(); onDone(); }
    catch (x) { dropSession(); setErr(errMsg(x)); } finally { setBusy(false); }
  }
  return (
    <form onSubmit={go} className="space-y-4" aria-label="Platform sign in">
      <p className="text-sm text-muted">For Hooze staff running client accounts.</p>
      <Field label="API address" hint="Your hooze-core server (or ngrok address)."><Input value={baseUrl} onChange={(e) => setBase(e.target.value)} placeholder="https://…" required /></Field>
      <Field label="Platform key" hint="Kept in this tab only; gone when you close it."><Input type="password" value={key} onChange={(e) => setKey(e.target.value)} required autoFocus /></Field>
      {err && <div role="alert" className="rounded-lg border border-bad/30 bg-bad/10 p-3 text-sm text-bad">{err}</div>}
      <Button type="submit" variant="primary" busy={busy} className="w-full py-2.5">Sign in</Button>
    </form>
  );
}
