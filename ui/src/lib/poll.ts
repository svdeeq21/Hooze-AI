import type { QueryClient } from "@tanstack/react-query";

/**
 * Polling that follows whether anyone is looking (audit HZ-034).
 *
 * Hidden tabs already stop: TanStack Query skips interval refetches while the page is hidden.
 * On top of that, a tab nobody has touched for 2 minutes (a dashboard left open on a second screen) slows to one refresh every
 * 30 s, and the moment someone moves the mouse, scrolls or types, what is on screen is refreshed at once and the fast rate returns.
 */
export const IDLE_AFTER_MS = 2 * 60_000;
export const IDLE_POLL_MS = 30_000;

let lastActive = Date.now();

export const isIdle = (now = Date.now()) => now - lastActive > IDLE_AFTER_MS;

/** Spread into useQuery: `useQuery({ queryKey, queryFn, ...live(5000) })`. */
export function live(ms: number) {
  return { refetchInterval: () => (isIdle() ? Math.max(ms, IDLE_POLL_MS) : ms), meta: { live: true } };
}

const EVENTS = ["pointerdown", "pointermove", "keydown", "wheel", "touchstart"] as const;

/** Install once per QueryClient; returns the clean-up. */
export function watchActivity(client: QueryClient): () => void {
  const wake = () => {
    const wasIdle = isIdle();
    lastActive = Date.now();
    if (wasIdle) void client.refetchQueries({ type: "active", predicate: (q) => q.meta?.live === true });
  };
  const onVisible = () => { if (document.visibilityState === "visible") wake(); };
  for (const e of EVENTS) window.addEventListener(e, wake, { passive: true });
  document.addEventListener("visibilitychange", onVisible);
  return () => {
    for (const e of EVENTS) window.removeEventListener(e, wake);
    document.removeEventListener("visibilitychange", onVisible);
  };
}
