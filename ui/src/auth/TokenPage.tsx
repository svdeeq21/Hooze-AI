import { useEffect, useState } from "react";
import { Button, Field, Input } from "../components/ui";
import { BrandLogo } from "../brand/Brand";
import { defaultApiBase, portal } from "../portal/api";
import { errMsg } from "../lib/util";
import { router } from "../router";
import { FormField, PasswordInput, passwordProblem } from "./PasswordInput";
import { PREFILL_EMAIL } from "./Login";

/**
 * /accept-invite#token=…   (a new team member sets their name and password)
 * /reset-password#token=…  (a reset link from an administrator)
 * The token is in the URL FRAGMENT, which browsers never send to any server; it is read once and removed from the address bar.
 */
const readToken = (): string => new URLSearchParams(window.location.hash.replace(/^#/, "")).get("token") ?? "";

export default function TokenPage({ kind, onDone }: { kind: "invite" | "reset"; onDone: () => void }) {
  const [token] = useState(readToken);
  // the token leaves the address bar (and the browser history) once read; through the router's history so its own state stays intact
  useEffect(() => { if (window.location.hash) router.history.replace(window.location.pathname); }, []);
  const [baseUrl, setBase] = useState(defaultApiBase());
  const [name, setName] = useState("");
  const [pw, setPw] = useState("");
  const [pw2, setPw2] = useState("");
  const [tried, setTried] = useState(false);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [doneEmail, setDoneEmail] = useState<string | null>(null);
  const pErr = tried ? passwordProblem(pw) : null;
  const p2Err = tried && !pErr && pw !== pw2 ? "The two passwords don't match." : null;

  async function submit(e: React.FormEvent) {
    e.preventDefault(); setTried(true); setErr("");
    if (passwordProblem(pw) || pw !== pw2) return;
    setBusy(true);
    try {
      const r = await portal.redeem(baseUrl, kind, token, pw, kind === "invite" ? name.trim() : undefined);
      try { sessionStorage.setItem(PREFILL_EMAIL, r.email); } catch { /* ignore */ }
      setDoneEmail(r.email);
    } catch (x) { setErr(errMsg(x)); } finally { setBusy(false); }
  }

  const title = kind === "invite" ? "Join your agency on Hooze" : "Choose a new password";
  return (
    <div className="min-h-full">
      <div className="brand-plate flex flex-col items-center px-6 pb-8 pt-10 text-[#ece8e1]"><BrandLogo height={84} /><p className="mt-3 text-xs tracking-[0.2em] text-[#a29d95]">BUILDERS OF THE 1%.</p></div>
      <main className="mx-auto w-full max-w-sm px-5 py-8">
        <h1 className="font-display text-xl font-bold">{title}</h1>
        {!token ? (
          <div role="alert" className="mt-4 rounded-lg border border-bad/30 bg-bad/10 p-4 text-sm text-bad">
            This link is incomplete. Open the full link you were sent, or ask your agency's owner or administrator for a new one.
            <div className="mt-3"><Button size="sm" onClick={onDone}>Go to sign in</Button></div>
          </div>
        ) : doneEmail ? (
          <div role="status" className="mt-4 space-y-4">
            <div className="rounded-lg border border-ok/30 bg-ok/10 p-4 text-sm text-ok">{kind === "invite" ? "You're in." : "Password changed."} Sign in as <strong>{doneEmail}</strong>.</div>
            <Button variant="primary" className="w-full py-2.5" onClick={onDone}>Go to sign in</Button>
          </div>
        ) : (
          <form onSubmit={submit} noValidate className="mt-5 space-y-4">
            <p className="text-sm text-muted">{kind === "invite" ? "Set your name and a password. You'll use your e-mail address to sign in." : "Pick a new password. Other devices signed in to your account will be signed out."}</p>
            {kind === "invite" && <FormField label="Your name">{(a) => <Input {...a} value={name} onChange={(e) => setName(e.target.value)} autoComplete="name" maxLength={120} />}</FormField>}
            <FormField label="New password" error={pErr ?? undefined} hint="At least 10 characters. A short sentence works well.">
              {(a) => <PasswordInput {...a} value={pw} onChange={(e) => setPw(e.target.value)} autoComplete="new-password" invalid={!!pErr} autoFocus={kind === "reset"} />}
            </FormField>
            <FormField label="Repeat the password" error={p2Err ?? undefined}>{(a) => <PasswordInput {...a} value={pw2} onChange={(e) => setPw2(e.target.value)} autoComplete="new-password" invalid={!!p2Err} />}</FormField>
            {err && <div role="alert" className="rounded-lg border border-bad/30 bg-bad/10 p-3 text-sm text-bad">{err}</div>}
            <Button type="submit" variant="primary" busy={busy} className="w-full py-2.5">{kind === "invite" ? "Create my account" : "Save new password"}</Button>
            <details className="rounded-lg border border-line/70 px-3 py-2 text-xs text-muted">
              <summary className="cursor-pointer select-none">Connection</summary>
              <div className="mt-3"><Field label="Server address"><Input value={baseUrl} onChange={(e) => setBase(e.target.value)} inputMode="url" /></Field></div>
            </details>
          </form>
        )}
      </main>
    </div>
  );
}
