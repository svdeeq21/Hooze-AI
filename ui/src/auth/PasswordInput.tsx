import { useId, useState, type InputHTMLAttributes } from "react";
import { cx } from "../lib/util";

/** A password field with a show / hide button. The button is a real <button> with a label that says what it will do. */
export function PasswordInput({ className, invalid, ...p }: InputHTMLAttributes<HTMLInputElement> & { invalid?: boolean }) {
  const [shown, setShown] = useState(false);
  return (
    <div className="relative">
      <input {...p} type={shown ? "text" : "password"} aria-invalid={invalid || undefined}
        className={cx("w-full rounded-lg border bg-ink py-2.5 pl-3 pr-12 text-sm text-text placeholder:text-muted/60 focus:border-amber focus:outline-none",
          invalid ? "border-bad/70" : "border-line", className)} />
      <button type="button" onClick={() => setShown((s) => !s)} aria-label={shown ? "Hide password" : "Show password"} aria-pressed={shown}
        className="absolute inset-y-0 right-0 grid w-11 cursor-pointer place-items-center rounded-r-lg text-muted hover:text-text">
        {shown ? <EyeOff /> : <Eye />}
      </button>
    </div>
  );
}

const Eye = () => (
  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z" /><circle cx="12" cy="12" r="3" /></svg>
);
const EyeOff = () => (
  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true"><path d="M3 3l18 18M10.6 5.1A10.8 10.8 0 0 1 12 5c6.5 0 10 7 10 7a17 17 0 0 1-3.2 4.2M6.6 6.6C3.8 8.4 2 12 2 12s3.5 7 10 7a9.9 9.9 0 0 0 4.4-1" /><path d="M9.9 9.9a3 3 0 0 0 4.2 4.2" /></svg>
);

/** A labelled field whose error is announced and tied to the input (aria-describedby). */
export function FormField({ label, error, hint, children }: { label: string; error?: string; hint?: string; children: (props: { id: string; "aria-describedby"?: string }) => React.ReactNode }) {
  const id = useId();
  const describedBy = error ? `${id}-err` : hint ? `${id}-hint` : undefined;
  return (
    <div>
      <label htmlFor={id} className="mb-1.5 block text-xs font-medium text-muted">{label}</label>
      {children({ id, "aria-describedby": describedBy })}
      {error ? <p id={`${id}-err`} role="alert" className="mt-1.5 text-xs text-bad">{error}</p> : hint ? <p id={`${id}-hint`} className="mt-1.5 text-xs text-muted/80">{hint}</p> : null}
    </div>
  );
}

export const MIN_PASSWORD = 10;
/** Mirrors hooze/portal/auth.py password_problem (the server checks again; this only saves a round trip). */
export const passwordProblem = (pw: string): string | null =>
  pw.length < MIN_PASSWORD ? `Use at least ${MIN_PASSWORD} characters.` : pw.length > 200 ? "That password is too long."
    : new Set(pw).size < 4 || ["password123", "1234567890", "qwertyuiop", "hoozeagency", "password12"].includes(pw.toLowerCase()) ? "That password is too easy to guess." : null;
export const emailProblem = (e: string): string | null => (!e.trim() ? "Enter your e-mail address." : /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(e.trim()) ? null : "That doesn't look like an e-mail address.");
