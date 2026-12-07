import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useNavigate } from "@tanstack/react-router";
import { Button } from "../components/ui";
import { BrandMark } from "../brand/Brand";
import { cx } from "../lib/util";
import { portal } from "./api";
import { nouns, useMe } from "./common";
import type { PortalPath } from "./PortalShell";

/** Open the tour from anywhere (Settings -> "Show the tour again"). `restart` also resets the saved progress. */
export const startTour = (restart = false) => window.dispatchEvent(new CustomEvent("hooze:tour", { detail: { restart } }));

interface Step { id: string; title: string; body: string; to: PortalPath; target?: string }

function useSteps(): Step[] {
  const { me, can } = useMe();
  const n = nouns(me.branding);
  const name = (me.user.name || "").split(" ")[0];
  const steps: (Step | false)[] = [
    { id: "welcome", title: `Welcome to Hooze AI${name ? `, ${name}` : ""}`, to: "/portal",
      body: `This is ${me.tenant.name}'s workspace. Your assistant answers customers on WhatsApp day and night; everything it learns and books lands here for your team. Here's a quick look around (about two minutes).` },
    { id: "overview", title: "Overview", to: "/portal", target: "overview",
      body: `Your day at a glance: open leads, chats waiting for a person, ${n.booking} requests to confirm and what's coming up this week. Every number opens the list behind it.` },
    { id: "properties", title: n.many, to: "/portal/properties", target: "properties",
      body: can("listings.write")
        ? `Everything the assistant may offer. Add ${n.many.toLowerCase()} one by one or import your spreadsheet. Mark one reserved, let or sold and the assistant stops offering it from the next message. Internal notes are never shown to customers.`
        : `Everything the assistant may offer, with live availability.${can("listings.status") ? ` You can mark one reserved, let or sold, and the assistant stops offering it from the next message.` : ""}` },
    { id: "leads", title: "Leads", to: "/portal/leads", target: "leads",
      body: "Every customer who messages you becomes a lead, with what they're looking for written down by the assistant. Assign leads, set priority and follow-ups, add notes, and open the WhatsApp chat in one tap." },
    me.branding.booking_enabled && { id: "inspections", title: n.bookings, to: "/portal/inspections", target: "inspections",
      body: `When a customer asks to view, the request arrives here. Pick a time and an agent and confirm: the customer is told on WhatsApp, and double bookings are refused. Reschedule, cancel or mark it done afterwards.` },
    { id: "agents", title: "Agents", to: "/portal/agents", target: "agents",
      body: can("users.manage") ? "Invite your team with a one-time link and choose what each person can do: owner, administrator, agent or viewer. Deactivating someone signs them out everywhere at once." : "Your team, their roles and who is available right now." },
    { id: "availability", title: "Availability", to: "/portal/availability", target: "availability",
      body: `Set when ${n.bookings.toLowerCase()} can happen, add holidays and closures, and mark yourself away when you're off.` },
    { id: "settings", title: "Settings", to: "/portal/settings", target: "settings",
      body: "Your profile, password and which notifications you get. You can replay this tour from here at any time. That's it: you're ready." },
  ];
  return steps.filter(Boolean) as Step[];
}

function findTarget(key?: string): HTMLElement | null {
  if (!key) return null;
  const visible = (el: Element | null): el is HTMLElement => !!el && (el as HTMLElement).getClientRects().length > 0 && getComputedStyle(el).visibility !== "hidden";
  for (const sel of [`[data-tour="nav-${key}"]`, `[data-tour="tab-${key}"]`]) {
    const el = Array.from(document.querySelectorAll(sel)).find(visible);
    if (el) return el as HTMLElement;
  }
  const more = document.querySelector('[data-tour="tab-more"]');
  return visible(more) ? (more as HTMLElement) : null;
}

export default function Tour() {
  const { me, refresh } = useMe();
  const steps = useSteps();
  const nav = useNavigate();
  const saved = me.user.onboarding ?? {};
  const [open, setOpen] = useState(!saved.status || saved.status === "in_progress");
  const [i, setI] = useState(Math.min(saved.status === "in_progress" ? saved.step ?? 0 : 0, steps.length - 1));
  const [rect, setRect] = useState<DOMRect | null>(null);
  const card = useRef<HTMLDivElement>(null);
  const step = steps[i];

  const persist = useCallback((status: "in_progress" | "completed" | "skipped" | "restart", s: number) => {
    portal.onboarding(status, s).then(() => { if (status !== "in_progress") refresh(); }).catch((e) => console.warn("tour progress not saved", e));
  }, [refresh]);

  // first time: record that the tour started (so it resumes where it was left, and never starts over by itself)
  const started = useRef(false);
  useEffect(() => { if (!started.current && open && !saved.status) { started.current = true; persist("in_progress", 0); } }, [open, saved.status, persist]);
  useEffect(() => {
    const h = (e: Event) => { const restart = (e as CustomEvent).detail?.restart; if (restart) persist("restart", 0); setI(0); setOpen(true); };
    window.addEventListener("hooze:tour", h);
    return () => window.removeEventListener("hooze:tour", h);
  }, [persist]);

  // go to the step's page, then find and measure what it points at
  const stepTo = step?.to;
  useEffect(() => { if (open && stepTo) nav({ to: stepTo }); }, [open, stepTo, nav]);
  useLayoutEffect(() => {
    if (!open) return;
    let raf = 0;
    const measure = () => { const el = findTarget(step?.target); setRect(el ? el.getBoundingClientRect() : null); };
    const later = () => { cancelAnimationFrame(raf); raf = requestAnimationFrame(measure); };
    later();
    const t = setTimeout(measure, 120);
    window.addEventListener("resize", later); window.addEventListener("scroll", later, true);
    return () => { cancelAnimationFrame(raf); clearTimeout(t); window.removeEventListener("resize", later); window.removeEventListener("scroll", later, true); };
  }, [open, i, step?.target]);
  useEffect(() => { if (open) card.current?.querySelector<HTMLElement>("h2")?.focus(); }, [open, i]);

  const go = (to: number) => { setI(to); persist("in_progress", to); };
  const finish = () => { setOpen(false); persist("completed", i); };
  const skip = () => { setOpen(false); persist("skipped", i); };
  useEffect(() => {
    if (!open) return;
    const h = (e: KeyboardEvent) => { if (e.key === "Escape") skip(); if (e.key === "ArrowRight" && i < steps.length - 1) go(i + 1); if (e.key === "ArrowLeft" && i > 0) go(i - 1); };
    window.addEventListener("keydown", h);
    return () => window.removeEventListener("keydown", h);
  });

  if (!open || !step) return null;
  const last = i === steps.length - 1;
  const pad = 6;
  const wide = typeof window !== "undefined" && window.innerWidth >= 768;
  // card placement: beside a sidebar item on wide screens, above the bottom bar on phones, centred when there's nothing to point at
  let style: React.CSSProperties;
  if (rect && wide) style = { top: Math.max(16, Math.min(rect.top - 12, window.innerHeight - 300)), left: rect.right + 20 };
  else if (rect) style = { left: 12, right: 12, bottom: window.innerHeight - rect.top + 14 };
  else style = { top: "50%", left: "50%", transform: "translate(-50%, -50%)" };

  return (
    <div className="fixed inset-0 z-[90]">
      {rect ? (
        <>
          {/* dim everything except a hole over what the step points at (an SVG mask: a 9999px box-shadow didn't paint in every browser) */}
          <svg className="pointer-events-none absolute inset-0 h-full w-full" aria-hidden="true">
            <defs>
              <mask id="tour-hole">
                <rect width="100%" height="100%" fill="white" />
                <rect x={rect.left - pad} y={rect.top - pad} width={rect.width + pad * 2} height={rect.height + pad * 2} rx={12} fill="black" />
              </mask>
            </defs>
            <rect width="100%" height="100%" fill="rgba(0,0,0,.62)" mask="url(#tour-hole)" />
          </svg>
          <div className="pointer-events-none absolute rounded-xl ring-2 ring-amber"
            style={{ top: rect.top - pad, left: rect.left - pad, width: rect.width + pad * 2, height: rect.height + pad * 2 }} />
        </>
      ) : <div className="absolute inset-0 bg-black/65" />}
      <div ref={card} role="dialog" aria-modal="true" aria-labelledby="tour-title" aria-describedby="tour-body" style={style}
        className={cx("absolute w-auto rounded-2xl border border-line bg-panel p-5 shadow-2xl md:w-[22rem]", !rect && "w-[calc(100%-24px)] max-w-md")}>
        <div className="mb-3 flex items-center justify-between gap-3">
          <span className="flex items-center gap-2"><BrandMark size={26} /><span className="text-xs text-muted">Step {i + 1} of {steps.length}</span></span>
          <button type="button" onClick={skip} className="cursor-pointer text-xs text-muted hover:text-text">Skip tour</button>
        </div>
        <h2 id="tour-title" tabIndex={-1} className="font-display text-lg font-bold outline-none">{step.title}</h2>
        <p id="tour-body" className="mt-2 text-sm leading-relaxed text-muted">{step.body}</p>
        <div className="mt-4 flex gap-1.5" aria-hidden="true">{steps.map((s, j) => <span key={s.id} className={cx("h-1 flex-1 rounded-full", j <= i ? "bg-amber" : "bg-line")} />)}</div>
        <div className="mt-5 flex items-center justify-between gap-2">
          <Button variant="ghost" size="sm" onClick={() => go(i - 1)} disabled={i === 0}>Back</Button>
          {last ? <Button variant="primary" onClick={finish}>Finish</Button> : <Button variant="primary" onClick={() => go(i + 1)}>{i === 0 ? "Start the tour" : "Continue"}</Button>}
        </div>
      </div>
    </div>
  );
}
