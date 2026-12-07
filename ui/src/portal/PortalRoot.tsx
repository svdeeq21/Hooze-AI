import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { Outlet, useRouterState } from "@tanstack/react-router";
import { ApiError } from "../lib/api";
import { LoadingScreen, BrandLogo } from "../brand/Brand";
import { Button } from "../components/ui";
import { ErrorBoundary } from "../components/ErrorBoundary";
import { clearPortalSession, portal } from "./api";
import { MeProvider } from "./common";
import PortalShell from "./PortalShell";
import Tour from "./Tour";

/** Loads who is signed in (one real request) behind the branded loading screen, then the portal. */
export default function PortalRoot() {
  const path = useRouterState({ select: (r) => r.location.pathname });
  const me = useQuery({ queryKey: ["portal", "me"], queryFn: portal.me, retry: (n, e) => !(e instanceof ApiError && e.status < 500 && e.status > 0) && n < 1, staleTime: 60_000 });
  const ctx = useMemo(() => me.data ? { me: me.data, can: (p: string) => me.data!.permissions.includes(p), refresh: () => { me.refetch(); } } : null, [me.data]);

  if (me.isLoading) return <LoadingScreen />;
  if (me.error || !ctx) {
    const e = me.error;
    const migration = e instanceof ApiError && e.status === 503;
    return (
      <div className="brand-plate grid min-h-full place-items-center px-6 text-[#ece8e1]">
        <div className="max-w-md text-center">
          <BrandLogo height={84} className="mx-auto" />
          <h1 className="mt-6 font-display text-xl font-bold">{migration ? "The portal isn't switched on yet" : "We couldn't open your workspace"}</h1>
          <p className="mt-2 text-sm text-[#a29d95]">{e instanceof Error ? e.message : "Something went wrong."}</p>
          <div className="mt-6 flex justify-center gap-2">
            <Button variant="primary" onClick={() => me.refetch()}>Try again</Button>
            <Button variant="ghost" onClick={clearPortalSession} className="!text-[#a29d95]">Sign out</Button>
          </div>
        </div>
      </div>
    );
  }
  return (
    <MeProvider value={ctx}>
      <PortalShell>
        <ErrorBoundary label="This page" resetKey={path}><Outlet /></ErrorBoundary>
      </PortalShell>
      <Tour />
    </MeProvider>
  );
}
