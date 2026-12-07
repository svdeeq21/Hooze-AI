import { useEffect, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useRouterState } from "@tanstack/react-router";
import { AnimatePresence, motion } from "framer-motion";
import { BrandLockup, BrandMark } from "../brand/Brand";
import { getTheme, setTheme, type ThemeChoice } from "../lib/theme";
import { cx } from "../lib/util";
import { clearPortalSession, portal } from "./api";
import { ROLE_LABEL, nouns, useMe } from "./common";
import { Icon, type IconName } from "./icons";
import { WhatsAppBanner } from "./WhatsAppConnection";

export type PortalPath = "/portal" | "/portal/properties" | "/portal/leads" | "/portal/conversations" | "/portal/inspections" | "/portal/agents" | "/portal/availability" | "/portal/notifications" | "/portal/settings";
export interface NavItem { to: PortalPath; label: string; short?: string; icon: IconName; tour?: string; badge?: number; primary?: boolean }

/** The navigation for THIS person: what their agency has switched on. (Every action is still checked by the server.) */
export function useNav(): NavItem[] {
  const { me } = useMe();
  const n = nouns(me.branding);
  const unread = useQuery({ queryKey: ["portal", "notifications", "unread"], queryFn: () => portal.notifications(true), refetchInterval: 30_000 });
  const handoff = useQuery({ queryKey: ["portal", "conversations", "handoff-count"], queryFn: () => portal.conversations("handoff"), refetchInterval: 30_000 });
  const items: (NavItem | false)[] = [
    { to: "/portal", label: "Overview", icon: "home", tour: "overview", primary: true },
    { to: "/portal/properties", label: n.many, icon: "building", tour: "properties" },
    { to: "/portal/leads", label: "Leads", icon: "users", tour: "leads", primary: true },
    { to: "/portal/conversations", label: "Conversations", short: "Chats", icon: "chat", badge: handoff.data?.total || undefined, primary: true },
    me.branding.booking_enabled && { to: "/portal/inspections", label: n.bookings, icon: "calendar", tour: "inspections", primary: true },
    { to: "/portal/agents", label: "Agents", icon: "team", tour: "agents" },
    { to: "/portal/availability", label: "Availability", icon: "clock", tour: "availability" },
    { to: "/portal/notifications", label: "Notifications", icon: "bell", badge: unread.data?.unread || undefined },
    { to: "/portal/settings", label: "Settings", icon: "gear", tour: "settings" },
  ];
  return items.filter(Boolean) as NavItem[];
}

const isActive = (path: string, to: string) => (to === "/portal" ? path === "/portal" || path === "/portal/" : path === to || path.startsWith(to + "/"));

function ThemeSwitch() {
  const [t, setT] = useState<ThemeChoice>(getTheme);
  return (
    <div role="radiogroup" aria-label="Theme" className="grid grid-cols-3 gap-1 rounded-lg border border-line bg-ink p-1 text-[11px]">
      {(["system", "light", "dark"] as const).map((v) => (
        <button key={v} type="button" role="radio" aria-checked={t === v} onClick={() => { setTheme(v); setT(v); }}
          className={cx("cursor-pointer rounded-md py-1 capitalize transition", t === v ? "bg-raised text-amber" : "text-muted hover:text-text")}>{v === "system" ? "Auto" : v}</button>
      ))}
    </div>
  );
}

async function signOut() {
  try { await portal.logout(); } catch { /* the session ends locally either way */ }
  clearPortalSession();
}

function UserCard() {
  const { me } = useMe();
  return (
    <div className="flex items-center gap-3 rounded-xl border border-line bg-ink/40 p-3">
      <span className="grid h-9 w-9 shrink-0 place-items-center rounded-full bg-raised font-display text-sm font-bold text-amber" aria-hidden="true">{(me.user.name || me.user.email)[0]?.toUpperCase()}</span>
      <span className="min-w-0 flex-1 leading-tight">
        <span className="block truncate text-sm font-medium">{me.user.name || me.user.email}</span>
        <span className="block truncate text-[11px] text-muted">{ROLE_LABEL[me.user.role]} · {me.tenant.name}</span>
      </span>
    </div>
  );
}

function NavLink({ item, path, onPick, compact }: { item: NavItem; path: string; onPick?: () => void; compact?: boolean }) {
  const active = isActive(path, item.to);
  return (
    <Link to={item.to} onClick={onPick} data-tour={item.tour ? `nav-${item.tour}` : undefined} aria-current={active ? "page" : undefined}
      className={cx("group relative flex items-center gap-3 rounded-lg px-3 py-2.5 text-sm transition", active ? "bg-raised text-text" : "text-muted hover:bg-raised/60 hover:text-text", compact && "py-3")}>
      {active && <span className="absolute inset-y-2 left-0 w-[3px] rounded-r bg-amber" aria-hidden="true" />}
      <Icon name={item.icon} className={active ? "text-amber" : ""} />
      <span className="flex-1">{item.label}</span>
      {!!item.badge && <span className="rounded-full bg-amber px-1.5 py-0.5 text-[10px] font-semibold text-on-amber" aria-label={`${item.badge} new`}>{item.badge}</span>}
    </Link>
  );
}

export default function PortalShell({ children }: { children: ReactNode }) {
  const { me } = useMe();
  const nav = useNav();
  const path = useRouterState({ select: (r) => r.location.pathname });
  const [more, setMore] = useState(false);
  useEffect(() => setMore(false), [path]);
  useEffect(() => { if (!more) return; const h = (e: KeyboardEvent) => e.key === "Escape" && setMore(false); window.addEventListener("keydown", h); return () => window.removeEventListener("keydown", h); }, [more]);
  const primary = nav.filter((n) => n.primary);
  const rest = nav.filter((n) => !n.primary);
  const current = nav.find((n) => isActive(path, n.to));
  const unread = nav.find((n) => n.to === "/portal/notifications")?.badge;

  return (
    <div className="flex h-full">
      {/* desktop sidebar */}
      <aside className="hidden w-64 shrink-0 flex-col border-r border-line bg-panel px-3 py-5 md:flex">
        <div className="mb-7 px-2"><BrandLockup sub={me.tenant.name} /></div>
        <nav aria-label="Portal" className="flex flex-col gap-0.5">{nav.map((n) => <NavLink key={n.to} item={n} path={path} />)}</nav>
        <div className="mt-auto space-y-3 px-1 pt-6">
          <UserCard />
          <ThemeSwitch />
          <button type="button" onClick={signOut} className="flex w-full cursor-pointer items-center gap-2 rounded-lg px-3 py-2 text-sm text-muted hover:bg-raised hover:text-text"><Icon name="out" />Sign out</button>
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        {/* phone header */}
        <header className="sticky top-0 z-30 flex items-center justify-between gap-3 border-b border-line bg-panel/95 px-4 py-2.5 backdrop-blur md:hidden">
          <Link to="/portal" className="flex min-w-0 items-center gap-2.5" aria-label="Overview"><BrandMark size={32} /><span className="min-w-0 truncate font-display text-sm font-semibold">{current?.label ?? me.tenant.name}</span></Link>
          <Link to="/portal/notifications" className="relative grid h-10 w-10 place-items-center rounded-lg border border-line text-muted" aria-label={unread ? `Notifications, ${unread} unread` : "Notifications"}>
            <Icon name="bell" />{!!unread && <span className="absolute right-1.5 top-1.5 h-2 w-2 rounded-full bg-amber" aria-hidden="true" />}
          </Link>
        </header>
        <main className="min-w-0 flex-1 overflow-y-auto px-4 pb-28 pt-5 md:px-8 md:pb-10 md:pt-8"><div className="mx-auto max-w-6xl"><WhatsAppBanner />{children}</div></main>

        {/* phone bottom navigation */}
        <nav aria-label="Portal" className="pb-safe fixed inset-x-0 bottom-0 z-40 border-t border-line bg-panel/95 backdrop-blur md:hidden">
          <ul className="grid" style={{ gridTemplateColumns: `repeat(${primary.length + 1}, minmax(0, 1fr))` }}>
            {primary.map((n) => {
              const active = isActive(path, n.to);
              return (
                <li key={n.to}>
                  <Link to={n.to} data-tour={n.tour ? `tab-${n.tour}` : undefined} aria-current={active ? "page" : undefined}
                    className={cx("relative flex min-h-[56px] flex-col items-center justify-center gap-1 text-[11px]", active ? "text-amber" : "text-muted")}>
                    <Icon name={n.icon} size={20} /><span className="max-w-full truncate px-1">{n.short ?? n.label}</span>
                    {!!n.badge && <span className="absolute right-[22%] top-2 h-2 w-2 rounded-full bg-amber" aria-hidden="true" />}
                  </Link>
                </li>
              );
            })}
            <li>
              <button type="button" onClick={() => setMore(true)} aria-expanded={more} aria-controls="portal-more" data-tour="tab-more"
                className={cx("flex min-h-[56px] w-full cursor-pointer flex-col items-center justify-center gap-1 text-[11px]", rest.some((n) => isActive(path, n.to)) ? "text-amber" : "text-muted")}>
                <Icon name="more" size={20} />More
              </button>
            </li>
          </ul>
        </nav>
        <AnimatePresence>
          {more && (
            <motion.div className="fixed inset-0 z-50 flex items-end bg-black/60 md:hidden" initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }} onClick={() => setMore(false)}>
              <motion.div id="portal-more" role="dialog" aria-modal="true" aria-label="More" onClick={(e) => e.stopPropagation()}
                initial={{ y: 40 }} animate={{ y: 0 }} exit={{ y: 40 }} transition={{ duration: 0.18 }} className="pb-safe w-full rounded-t-2xl border-t border-line bg-panel p-4">
                <div className="mx-auto mb-4 h-1 w-10 rounded-full bg-line" aria-hidden="true" />
                <nav aria-label="More pages" className="grid gap-0.5">{rest.map((n) => <NavLink key={n.to} item={n} path={path} compact onPick={() => setMore(false)} />)}</nav>
                <div className="mt-4 space-y-3 border-t border-line pt-4">
                  <UserCard />
                  <ThemeSwitch />
                  <button type="button" onClick={signOut} className="flex w-full cursor-pointer items-center gap-2 rounded-lg px-3 py-3 text-sm text-muted hover:bg-raised"><Icon name="out" />Sign out</button>
                </div>
              </motion.div>
            </motion.div>
          )}
        </AnimatePresence>
      </div>
    </div>
  );
}
