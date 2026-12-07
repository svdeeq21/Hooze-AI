import { createRootRoute, createRoute, createRouter, useRouterState } from "@tanstack/react-router";
import Shell from "./pages/Shell";
import Overview from "./pages/Overview";
import Clients from "./pages/Clients";
import Events from "./pages/Events";
import ClientPage from "./client/ClientPage";
import PortalRoot from "./portal/PortalRoot";
import PortalOverview from "./portal/pages/Overview";
import Properties from "./portal/pages/Properties";
import Leads from "./portal/pages/Leads";
import LeadPage from "./portal/pages/LeadPage";
import Conversations from "./portal/pages/Conversations";
import Inspections from "./portal/pages/Inspections";
import Agents from "./portal/pages/Agents";
import Availability from "./portal/pages/Availability";
import Notifications from "./portal/pages/Notifications";
import PortalSettings from "./portal/pages/Settings";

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
  validateSearch: (s: Record<string, unknown>): { view?: string } => ({ view: str(s.view) }) });
const pAgents = createRoute({ getParentRoute: () => root, path: "/portal/agents", component: Agents });
const pAvailability = createRoute({ getParentRoute: () => root, path: "/portal/availability", component: Availability });
const pNotifications = createRoute({ getParentRoute: () => root, path: "/portal/notifications", component: Notifications });
const pSettings = createRoute({ getParentRoute: () => root, path: "/portal/settings", component: PortalSettings });

export const router = createRouter({
  routeTree: root.addChildren([index, clients, client, events, pOverview, pProperties, pLeads, pLead, pConversations, pInspections, pAgents, pAvailability, pNotifications, pSettings]),
});
declare module "@tanstack/react-router" { interface Register { router: typeof router } }
