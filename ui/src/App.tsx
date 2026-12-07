import { useEffect, useState, useSyncExternalStore } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider } from "@tanstack/react-router";
import { getSession } from "./lib/api";
import { getPortalSession } from "./portal/api";
import { router } from "./router";
import { ToastProvider } from "./components/ui";
import Login from "./auth/Login";
import TokenPage from "./auth/TokenPage";
import PublicDemo from "./pages/PublicDemo";
import { watchActivity } from "./lib/poll";

export const makeQueryClient = () => new QueryClient({ defaultOptions: { queries: { retry: 1, refetchOnWindowFocus: false, staleTime: 3000 } } });

// /try/<token>: the public demo page for prospects. It needs no sign-in, so it is decided before the operator login.
const demoToken = (): string | null => {
  const m = window.location.pathname.match(/^\/try\/([A-Za-z0-9_-]{16,100})\/?$/);
  return m ? m[1] : null;
};

const subscribe = (cb: () => void) => router.history.subscribe(cb);
const currentPath = () => router.history.location.pathname;
const isPortalPath = (p: string) => p === "/portal" || p.startsWith("/portal/");

/**
 * One app, three doors:
 *   /portal/…                         the agency portal (team members sign in with e-mail + password)
 *   /accept-invite, /reset-password   one-time links for agency team members
 *   everything else                   the Hooze operator console (platform key)
 */
export function App({ client }: { client: QueryClient }) {
  const path = useSyncExternalStore(subscribe, currentPath);
  const [opAuthed, setOpAuthed] = useState(!!getSession());
  const [portalAuthed, setPortalAuthed] = useState(!!getPortalSession());
  useEffect(() => watchActivity(client), [client]);   // idle tabs poll slowly, and refresh the moment someone is back
  useEffect(() => { const h = () => { client.clear(); setOpAuthed(false); }; window.addEventListener("hooze:logout", h); return () => window.removeEventListener("hooze:logout", h); }, [client]);
  useEffect(() => { const h = () => { client.clear(); setPortalAuthed(false); }; window.addEventListener("hooze:portal-logout", h); return () => window.removeEventListener("hooze:portal-logout", h); }, [client]);
  // a team member who opens the site's root while signed in to the portal goes to the portal
  useEffect(() => { if (path === "/" && portalAuthed && !opAuthed) router.history.replace("/portal"); }, [path, portalAuthed, opAuthed]);

  const token = demoToken();
  if (token) return <ToastProvider><PublicDemo token={token} /></ToastProvider>;
  if (path === "/accept-invite" || path === "/reset-password") {
    return <ToastProvider><TokenPage kind={path === "/accept-invite" ? "invite" : "reset"} onDone={() => router.history.replace("/portal")} /></ToastProvider>;
  }
  const inPortal = isPortalPath(path);
  const signedIn = inPortal ? portalAuthed : opAuthed;
  return (
    <QueryClientProvider client={client}>
      <ToastProvider>
        {signedIn ? <RouterProvider router={router} /> : (
          <Login
            onAgency={() => { setPortalAuthed(true); if (!inPortal) router.history.replace("/portal"); }}
            onOperator={() => { setOpAuthed(true); if (inPortal) router.history.replace("/"); }} />
        )}
      </ToastProvider>
    </QueryClientProvider>
  );
}
