/**
 * Drives the AGENCY PORTAL against the real hooze-core API over HTTP. The demo server (scripts/demo_server.py) seeds "Lagos Homes & Co":
 * one account per role, 8 listings, and conversations run through the real pipeline that produced 3 leads, one inspection request
 * (Chidi, 3-Bed Flat Admiralty Road), one confirmed inspection (Tunde, 2-Bed Flat Alagomeji) and one hand-off (Amaka).
 *
 * The tests in this file share that server and run in order; each says what it changes.
 */
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { App, makeQueryClient } from "../src/App";
import { ApiError } from "../src/lib/api";
import { portal, setPortalSession, type Role } from "../src/portal/api";
import { router } from "../src/router";

const BASE = "http://127.0.0.1:8765";
const ACCOUNTS: Record<Role, [string, string]> = {
  owner: ["owner@lagoshomes.test", "Owner-pass-2026"], admin: ["admin@lagoshomes.test", "Admin-pass-2026"],
  agent: ["agent@lagoshomes.test", "Agent-pass-2026"], viewer: ["viewer@lagoshomes.test", "Viewer-pass-2026"],
};

/** Sign in over the API (as the login form does). Unless the test is about the tour, mark it seen so it doesn't cover the page. */
async function signInAs(role: Role, { tour = false } = {}) {
  const [email, password] = ACCOUNTS[role];
  const r = await portal.login(BASE, email, password);
  setPortalSession({ baseUrl: BASE, token: r.token, remember: false });
  if (!tour) await portal.onboarding("skipped", 0);
}
async function openPortal(to: string) {
  render(<App client={makeQueryClient()} />);
  await act(async () => { await router.navigate({ to: to as "/portal" }); });
}
const table = (name: string) => screen.findByRole("table", { name });
afterEach(() => { localStorage.clear(); });

describe("signing in", () => {
  it("a team member signs in with e-mail and password; mistakes are explained plainly; the first-visit tour can be skipped", async () => {
    const user = userEvent.setup();
    render(<App client={makeQueryClient()} />);
    act(() => { router.history.push("/portal"); });             // (not router.navigate: no router is mounted behind the sign-in page)
    expect(screen.getByRole("tab", { name: /agency team/i })).toHaveAttribute("aria-selected", "true");      // the agency form is the default

    await user.click(screen.getByRole("button", { name: /^sign in$/i }));                                       // nothing typed yet
    expect(await screen.findByText("Enter your e-mail address.")).toBeInTheDocument();
    expect(screen.getByText("Enter your password.")).toBeInTheDocument();

    await user.click(screen.getByText("Connection"));
    const server = screen.getByLabelText(/server address/i);
    await user.clear(server); await user.type(server, BASE);
    await user.type(screen.getByLabelText("E-mail"), ACCOUNTS.viewer[0]);
    const pw = screen.getByLabelText("Password");
    await user.type(pw, "not-the-password");
    await user.click(screen.getByRole("button", { name: /^sign in$/i }));
    expect(await screen.findByText(/don't match an account/i)).toBeInTheDocument();                          // never says which half was wrong

    expect(pw).toHaveAttribute("type", "password");                                                            // show / hide what was typed
    await user.click(screen.getByRole("button", { name: /show password/i }));
    expect(pw).toHaveAttribute("type", "text");
    await user.clear(pw); await user.type(pw, ACCOUNTS.viewer[1]);
    await user.click(screen.getByRole("button", { name: /^sign in$/i }));

    const tour = await screen.findByRole("dialog", { name: /welcome to hooze ai, viewer/i });                  // first sign-in: the tour
    await user.click(within(tour).getByRole("button", { name: /skip tour/i }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(await screen.findByText("Lagos Homes & Co", { selector: "p" })).toBeInTheDocument();
    await waitFor(async () => expect((await portal.me()).user.onboarding?.status).toBe("skipped"));           // remembered on the server
  });
});

describe("first-login tour", () => {
  it("walks through the portal, resumes where it was left, finishes for good, and can be replayed from Settings", async () => {
    await signInAs("owner", { tour: true });                    // the owner has never seen it
    const user = userEvent.setup();
    await openPortal("/portal");
    const welcome = await screen.findByRole("dialog", { name: /welcome to hooze ai, owner/i });
    expect(within(welcome).getByText(/step 1 of 8/i)).toBeInTheDocument();
    expect(within(welcome).getByRole("button", { name: "Back" })).toBeDisabled();
    await user.click(within(welcome).getByRole("button", { name: /start the tour/i }));
    expect(await screen.findByRole("dialog", { name: "Overview" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Continue" }));
    expect(await screen.findByRole("dialog", { name: "Properties" })).toBeInTheDocument();
    await waitFor(() => expect(router.state.location.pathname).toBe("/portal/properties"));                   // each step opens its page
    await user.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByRole("dialog", { name: "Overview" })).toBeInTheDocument();
    await waitFor(async () => expect((await portal.me()).user.onboarding).toMatchObject({ status: "in_progress", step: 1 }));

    cleanup();                                                   // close the tab, come back later: it picks up at the same step
    await openPortal("/portal");
    expect(await screen.findByRole("dialog", { name: "Overview" })).toBeInTheDocument();
    for (const title of ["Properties", "Leads", "Inspections", "Agents", "Availability", "Settings"]) {
      await user.click(screen.getByRole("button", { name: "Continue" }));
      expect(await screen.findByRole("dialog", { name: title })).toBeInTheDocument();
    }
    await user.click(screen.getByRole("button", { name: "Finish" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(async () => expect((await portal.me()).user.onboarding?.status).toBe("completed"));

    cleanup();                                                   // not shown again on the next visit...
    await openPortal("/portal/settings");
    const replay = await screen.findByRole("button", { name: /show the tour again/i });
    expect(screen.queryByRole("dialog")).toBeNull();
    await user.click(replay);                                    // ...unless asked for
    expect(await screen.findByRole("dialog", { name: /welcome to hooze ai/i })).toBeInTheDocument();
    await user.keyboard("{Escape}");                             // Esc skips
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });
});

describe("the agency's day", () => {
  it("overview: real numbers from the agency's own data, each opening the list behind it", async () => {
    await signInAs("owner");
    await openPortal("/portal");
    const glance = await screen.findByRole("region", { name: "At a glance" });
    const tile = (label: RegExp) => within(glance).getByRole("link", { name: label });
    await waitFor(() => expect(within(tile(/open leads/i)).getByText("3")).toBeInTheDocument());
    expect(within(tile(/needs a person/i)).getByText("1")).toBeInTheDocument();                              // Amaka asked for a person
    expect(within(tile(/inspection requests/i)).getByText("1")).toBeInTheDocument();                         // Chidi's request
    expect(within(tile(/available properties/i)).getByText("7")).toBeInTheDocument();
    expect(within(tile(/available properties/i)).getByText("8 listed in total")).toBeInTheDocument();
    const upcoming = screen.getByRole("region", { name: /upcoming inspections/i });
    expect(within(upcoming).getByText("2-Bed Flat, Alagomeji")).toBeInTheDocument();                         // Tunde's confirmed inspection
    expect(within(upcoming).getByText("Tunde Bello")).toBeInTheDocument();
  });

  it("properties: search, open one, mark it reserved (the assistant stops offering it) and back", async () => {
    await signInAs("owner");
    const user = userEvent.setup();
    await openPortal("/portal/properties");
    const rows = await table("Properties");
    expect(within(rows).getAllByRole("row")).toHaveLength(1 + 8);                                             // "all active": 7 available + 1 reserved
    await user.type(screen.getByLabelText(/search properties/i), "Alagomeji");
    await waitFor(() => expect(within(screen.getByRole("table", { name: "Properties" })).getAllByRole("row")).toHaveLength(2));

    await user.click(within(screen.getByRole("table", { name: "Properties" })).getByRole("button", { name: /2-Bed Flat, Alagomeji/ }));
    const drawer = await screen.findByRole("dialog", { name: "2-Bed Flat, Alagomeji" });
    await user.click(within(drawer).getByRole("button", { name: "Mark reserved" }));
    expect(await screen.findByText("Marked reserved")).toBeInTheDocument();
    expect((await portal.listings({ q: "Alagomeji" })).items[0].status).toBe("reserved");
    await user.click(await within(drawer).findByRole("button", { name: "Mark available" }));
    await waitFor(async () => expect((await portal.listings({ q: "Alagomeji" })).items[0].status).toBe("available"));
  });

  it("leads: the assistant's notes on what each customer wants; the team adds its own", async () => {
    await signInAs("owner");
    const user = userEvent.setup();
    await openPortal("/portal/leads");
    const rows = await table("Leads");
    for (const who of ["Chidi Okafor", "Amaka Eze", "Tunde Bello"]) expect(within(rows).getByText(who)).toBeInTheDocument();
    await user.click(within(rows).getByRole("button", { name: /Chidi Okafor/ }));
    expect(await screen.findByRole("heading", { level: 1, name: "Chidi Okafor" })).toBeInTheDocument();
    expect(await screen.findByText(/at least 3 bedrooms · in Lekki · up to ₦5,000,000/)).toBeInTheDocument();
    const shown = screen.getByRole("region", { name: /properties shown/i });
    expect(within(shown).getByText("3-Bed Flat, Admiralty Road")).toBeInTheDocument();                      // what the assistant actually sent
    await user.type(screen.getByLabelText("Note"), "Called him: wants to move in by November.");
    await user.click(screen.getByRole("button", { name: "Add note" }));
    expect(await screen.findByText("Owner Person: Called him: wants to move in by November.")).toBeInTheDocument();
  });

  it("inspections: confirm a request; the customer is told and the lead moves to scheduled (changes Chidi's request)", async () => {
    await signInAs("owner");
    const user = userEvent.setup();
    await openPortal("/portal/inspections");
    const list = await screen.findByRole("list", { name: "Inspections" });
    const card = within(list).getByText("3-Bed Flat, Admiralty Road").closest("li")!;
    expect(within(card).getByText(/Saturday 11am/)).toBeInTheDocument();                                    // what the customer asked for
    await user.click(within(card).getByRole("button", { name: "Confirm a time" }));
    const modal = await screen.findByRole("dialog", { name: /confirm: 3-Bed Flat, Admiralty Road/i });
    expect(within(modal).getByLabelText("Date")).toHaveValue("2026-09-26");                                  // pre-filled from "Saturday 11am"
    expect(within(modal).getByLabelText("Time")).toHaveValue("11:00");
    await user.click(within(modal).getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText(/confirmed\. the customer has been told on whatsapp/i)).toBeInTheDocument();
    await waitFor(async () => expect((await portal.inspections("pending")).total).toBe(0));
    const chidi = (await portal.leads({ stage: "open" })).items.find((l) => l.contact?.name === "Chidi Okafor")!;
    expect(chidi.stage).toBe("booking_scheduled");
  });
});

describe("roles", () => {
  it("a viewer sees everything but changes nothing; the server refuses even if the screen were bypassed", async () => {
    await signInAs("viewer");
    const user = userEvent.setup();
    await openPortal("/portal/properties");
    const rows = await table("Properties");
    expect(screen.queryByRole("button", { name: /add property/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /import/i })).toBeNull();
    await user.click(within(rows).getByRole("button", { name: /3-Bed Flat, Admiralty Road/ }));
    const drawer = await screen.findByRole("dialog", { name: "3-Bed Flat, Admiralty Road" });
    expect(within(drawer).queryByRole("button", { name: "Edit" })).toBeNull();
    expect(within(drawer).queryByRole("button", { name: /^mark /i })).toBeNull();

    await act(async () => { await router.navigate({ to: "/portal/agents" }); });
    expect(await screen.findByText("Owner Person")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /invite someone/i })).toBeNull();

    const refused = await portal.createListing({ title: "Sneaky listing" }).catch((e) => e);
    expect(refused).toBeInstanceOf(ApiError);
    expect((refused as ApiError).status).toBe(403);
  });

  it("an owner invites a new agent; the one-time link sets their password and signs them in to their own tour", async () => {
    await signInAs("owner");
    const user = userEvent.setup();
    await openPortal("/portal/agents");
    await user.click(await screen.findByRole("button", { name: /invite someone/i }));
    const modal = await screen.findByRole("dialog");
    await user.type(within(modal).getByLabelText("Name"), "Ngozi Adeyemi");
    await user.type(within(modal).getByLabelText(/e-mail/i), "ngozi@lagoshomes.test");
    await user.click(within(modal).getByRole("button", { name: /create invite link/i }));
    const ready = await screen.findByRole("dialog", { name: /invite link ready/i });
    const link = within(ready).getByText(/\/accept-invite#token=/).textContent!;                                // shown once, to send yourself
    cleanup(); sessionStorage.clear();

    // Ngozi opens the link
    await act(async () => { router.history.push(new URL(link).pathname + new URL(link).hash); });
    localStorage.setItem("hooze.portal.base", BASE);
    render(<App client={makeQueryClient()} />);
    expect(await screen.findByRole("heading", { name: /join your agency on hooze/i })).toBeInTheDocument();
    await waitFor(() => expect(window.location.hash).toBe(""));                                                  // the token leaves the address bar
    await user.type(screen.getByLabelText(/new password/i), "short");
    await user.click(screen.getByRole("button", { name: /create my account/i }));
    expect(await screen.findByText(/at least 10 characters\./i, { selector: "[role=alert]" })).toBeInTheDocument();
    await user.clear(screen.getByLabelText(/new password/i)); await user.type(screen.getByLabelText(/new password/i), "Ngozi-strong-2026");
    await user.type(screen.getByLabelText(/repeat/i), "Ngozi-strong-2026");
    await user.click(screen.getByRole("button", { name: /create my account/i }));
    await user.click(await screen.findByRole("button", { name: /go to sign in/i }));
    const prefilled = await screen.findByLabelText("E-mail");
    expect(prefilled).toHaveValue("ngozi@lagoshomes.test");
    await user.type(screen.getByLabelText("Password"), "Ngozi-strong-2026");
    await user.click(screen.getByRole("button", { name: /^sign in$/i }));
    expect(await screen.findByRole("dialog", { name: /welcome to hooze ai, ngozi/i })).toBeInTheDocument();
    const reuse = await portal.redeem(BASE, "invite", new URL(link).hash.slice(1).replace(/^token=/, ""), "Another-pass-2026").catch((e) => e);
    expect(reuse).toBeInstanceOf(ApiError);                                                                    // works once
  });
});
