import { createRootRoute, createRoute, createRouter, lazyRouteComponent, useRouterState } from "@tanstack/react-router";
import Shell from "./pages/Shell";
import PortalRoot from "./portal/PortalRoot";

// Each page is its own file the browser downloads when it is first opened (and on hover, ahead of the click). An agency user never
// downloads the operator console, and a phone on a slow connection starts the portal from a fraction of the old single bundle.
const Overview = lazyRouteComponent(() => import("./pages/Overview"));
const Clients = lazyRouteComponent(() => import("./pages/Clients"));
const Events = lazyRouteComponent(() => import("./pages/Events"));
const ClientPage = lazyRouteComponent(() => import("./client/ClientPage"));
const PortalOverview = lazyRouteComponent(() => import("./portal/pages/Overview"));
const Properties = lazyRouteComponent(() => import("./portal/pages/Properties"));
const Leads = lazyRouteComponent(() => import("./portal/pages/Leads"));
const LeadPage = lazyRouteComponent(() => import("./portal/pages/LeadPage"));
const Conversations = lazyRouteComponent(() => import("./portal/pages/Conversations"));
const Inspections = lazyRouteComponent(() => import("./portal/pages/Inspections"));
const Agents = lazyRouteComponent(() => import("./portal/pages/Agents"));
const Availability = lazyRouteComponent(() => import("./portal/pages/Availability"));
const Notifications = lazyRouteComponent(() => import("./portal/pages/Notifications"));
const PortalSettings = lazyRouteComponent(() => import("./portal/pages/Settings"));

/** One route tree, two layouts: /portal/… is the agency portal, everything else the operator console. */
function RootLayout() {
  const path = useRouterState({ select: (r) => r.location.pathname });
  return path === "/portal" || path.startsWith("/portal/") ? <PortalRoot /> : <Shell />;
}

const str = (v: unknown) => (typeof v === "string" ? v : undefined);
const root = createRootRoute({ component: RootLayout });

// ── operator console ──
const index = createRoute({ getParentRoute: () => root, path: "/", component: Overview });
const clients = createRoute({ getParentRoute: () => root, path: "/clients", component: Clients });
const client = createRoute({
  getParentRoute: () => root, path: "/clients/$tenantId", component: ClientPage,
  validateSearch: (s: Record<string, unknown>): { tab: string } => ({ tab: typeof s.tab === "string" ? s.tab : "overview" }),
});
const events = createRoute({ getParentRoute: () => root, path: "/events", component: Events });

// ── agency portal ──
const pOverview = createRoute({ getParentRoute: () => root, path: "/portal", component: PortalOverview });
const pProperties = createRoute({ getParentRoute: () => root, path: "/portal/properties", component: Properties,
  validateSearch: (s: Record<string, unknown>): { status?: string; q?: string; open?: string } => ({ status: str(s.status), q: str(s.q), open: str(s.open) }) });
const pLeads = createRoute({ getParentRoute: () => root, path: "/portal/leads", component: Leads,
  validateSearch: (s: Record<string, unknown>): { stage?: string; assigned?: string; priority?: string } => ({ stage: str(s.stage), assigned: str(s.assigned), priority: str(s.priority) }) });
const pLead = createRoute({ getParentRoute: () => root, path: "/portal/leads/$leadId", component: LeadPage });
const pConversations = createRoute({ getParentRoute: () => root, path: "/portal/conversations", component: Conversations,
  validateSearch: (s: Record<string, unknown>): { c?: string; status?: string } => ({ c: str(s.c), status: str(s.status) }) });
const pInspections = createRoute({ getParentRoute: () => root, path: "/portal/inspections", component: Inspections,
  validateSearch: (s: Record<string, unknown>): { view?: string; mode?: string; month?: string } => ({ view: str(s.view), mode: str(s.mode), month: str(s.month) }) });
const pAgents = createRoute({ getParentRoute: () => root, path: "/portal/agents", component: Agents });
const pAvailability = createRoute({ getParentRoute: () => root, path: "/portal/availability", component: Availability });
const pNotifications = createRoute({ getParentRoute: () => root, path: "/portal/notifications", component: Notifications });
const pSettings = createRoute({ getParentRoute: () => root, path: "/portal/settings", component: PortalSettings });

export const router = createRouter({
  defaultPreload: "intent",
  routeTree: root.addChildren([index, clients, client, events, pOverview, pProperties, pLeads, pLead, pConversations, pInspections, pAgents, pAvailability, pNotifications, pSettings]),
});
declare module "@tanstack/react-router" { interface Register { router: typeof router } }
