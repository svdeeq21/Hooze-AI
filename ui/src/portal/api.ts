// Agency portal client. Signs in with e-mail + password and sends `Authorization: Bearer <session token>`.
// The token lives in sessionStorage (gone when the tab closes) unless the person ticked "Keep me signed in", then localStorage.
// Every permission is enforced by the server; the UI only hides what a role can't do.
import { ApiError } from "../lib/api";

export type Role = "owner" | "admin" | "agent" | "viewer";
export interface PortalSession { baseUrl: string; token: string; remember: boolean }
const PK = "hooze.portal.session";
const BASE_KEY = "hooze.portal.base";

export const defaultApiBase = (): string =>
  ((import.meta.env.VITE_API_URL as string | undefined) || safeGet(localStorage, BASE_KEY) || "http://127.0.0.1:8000").replace(/\/+$/, "");

function safeGet(s: Storage, k: string): string | null { try { return s.getItem(k); } catch { return null; } }

export const getPortalSession = (): PortalSession | null => {
  for (const s of [sessionStorage, localStorage]) {
    try { const v = JSON.parse(s.getItem(PK) || "null"); if (v?.token && v?.baseUrl) return v; } catch { /* ignore */ }
  }
  return null;
};
export const setPortalSession = (s: PortalSession) => {
  const v = JSON.stringify({ ...s, baseUrl: s.baseUrl.replace(/\/+$/, "") });
  try {
    (s.remember ? sessionStorage : localStorage).removeItem(PK);
    (s.remember ? localStorage : sessionStorage).setItem(PK, v);
    localStorage.setItem(BASE_KEY, s.baseUrl.replace(/\/+$/, ""));
  } catch { /* private window: this tab only */ }
};
export const clearPortalSession = () => {
  try { sessionStorage.removeItem(PK); localStorage.removeItem(PK); } catch { /* ignore */ }
  window.dispatchEvent(new Event("hooze:portal-logout"));
};

function detailMessage(d: any, status: number): string {
  if (typeof d === "string") return d;
  if (d?.message) return d.message;
  if (Array.isArray(d)) return d.map((x: any) => `${(x.loc || []).slice(1).join(".")}: ${x.msg}`).join("; ");
  return status === 503 ? "The service is temporarily unavailable." : `Request failed (${status})`;
}

/** Unauthenticated calls (sign-in, invite, reset): the base URL is passed in. */
export async function publicPost<T>(baseUrl: string, path: string, body: unknown): Promise<T> {
  let res: Response;
  try {
    res = await fetch(baseUrl.replace(/\/+$/, "") + path, { method: "POST", headers: { "content-type": "application/json", "ngrok-skip-browser-warning": "1" }, body: JSON.stringify(body) });
  } catch {
    throw new ApiError(0, "Can't reach Hooze right now. Check your connection and try again.");
  }
  const data = await res.json().catch(() => null);
  if (!res.ok) throw new ApiError(res.status, detailMessage(data?.detail, res.status), data?.detail);
  return data as T;
}

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  const s = getPortalSession();
  if (!s) throw new ApiError(401, "Please sign in.");
  let res: Response;
  try {
    res = await fetch(s.baseUrl + path, {
      method,
      headers: { authorization: `Bearer ${s.token}`, "ngrok-skip-browser-warning": "1", ...(body !== undefined ? { "content-type": "application/json" } : {}) },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, "Can't reach Hooze right now. Check your connection and try again.");
  }
  const text = await res.text();
  let data: any = null;
  try { data = text ? JSON.parse(text) : null; } catch { /* non-JSON error page */ }
  if (res.status === 401) clearPortalSession();
  if (!res.ok) throw new ApiError(res.status, detailMessage(data?.detail, res.status), data?.detail);
  return data as T;
}
const get = <T,>(p: string) => req<T>("GET", p);
const post = <T,>(p: string, b: unknown = {}) => req<T>("POST", p, b);
const put = <T,>(p: string, b: unknown) => req<T>("PUT", p, b);
const patch = <T,>(p: string, b: unknown) => req<T>("PATCH", p, b);
const qs = (o: Record<string, string | number | boolean | undefined | null>) =>
  new URLSearchParams(Object.entries(o).filter(([, v]) => v !== undefined && v !== null && v !== "").map(([k, v]) => [k, String(v)])).toString();

// ── types (mirror hooze/api/portal.py) ───────────────────────────────
export interface Onboarding { status?: "in_progress" | "completed" | "skipped"; step?: number; at?: string }
export interface PortalUser {
  id: string; tenant_id: string; email: string; name: string | null; phone: string | null; role: Role; is_active: boolean; is_available: boolean;
  last_login_at: string | null; onboarding: Onboarding | null; notification_prefs: { muted?: string[] } | null; created_at: string; invited: boolean;
}
export interface Attribute { name: string; label: string; type: "number" | "text" | "enum" | "bool"; values: string[] | null; public: boolean }
export interface Branding {
  business_name: string; timezone: string; currency: string; inventory_source: "listings" | "config"; noun: string; booking_label: string; booking_enabled: boolean;
  categories: string[]; item_types: string[]; attributes: Attribute[]; features: string[];
}
export interface Me { user: PortalUser; tenant: { id: string; name: string; slug: string; status: string }; permissions: string[]; branding: Branding }
export interface ContactRef { id: string; phone: string; name: string | null; ai_paused?: boolean | null; opted_out?: boolean | null }

export type ListingStatus = "available" | "unavailable" | "reserved" | "sold" | "rented" | "archived";
export interface Listing {
  id: string; ref: string; title: string; description: string; category: string | null; item_type: string | null; status: ListingStatus;
  price_minor: number | null; currency: string; price_period: "total" | "year" | "month" | "week" | "night" | null; location: string | null; city: string | null;
  attributes: Record<string, string | number | boolean | null>; features: string[]; media: { type: string; url: string }[]; url: string | null;
  internal_notes: string | null; assigned_user_id: string | null; assignee: string | null; status_changed_at: string | null; created_at: string; updated_at: string;
}
export type ListingInput = Partial<Omit<Listing, "id" | "assignee" | "created_at" | "updated_at" | "status_changed_at">> & { title: string };
export interface ListingDetail extends Listing { inspections: { id: string; status: string; scheduled_at: string | null; contact_id: string; created_at: string }[] }

export type Stage = "new" | "qualified" | "matched" | "engaged" | "booking_requested" | "booking_scheduled" | "negotiation" | "won" | "lost";
export type Priority = "low" | "normal" | "high" | "urgent";
export interface Lead {
  id: string; contact_id: string; stage: Stage; stage_source: "auto" | "manual"; priority: Priority; score: number | null; assigned_user_id: string | null;
  requirements: Record<string, unknown> | null; summary: string | null; source: string | null; lost_reason: string | null; last_activity_at: string | null;
  next_follow_up_at: string | null; created_at: string; contact: ContactRef | null; assignee: string | null;
}
export interface LeadEvent { id: string; kind: string; data: Record<string, any>; actor_type: string; actor_id: string | null; actor_name: string | null; created_at: string }
export interface Booking {
  id: string; contact_id: string; status: "pending" | "confirmed" | "declined" | "cancelled" | "completed" | "no_show"; subject: string | null; preferred_text: string | null;
  suggested_at: string | null; scheduled_at: string | null; duration_minutes: number | null; staff_notes: string | null; cancel_reason: string | null;
  listing_id: string | null; lead_id: string | null; assigned_user_id: string | null; created_at: string; updated_at?: string;
}
export interface LeadDetail {
  lead: Lead; contact: { id: string; phone: string; name: string | null; ai_paused: boolean | null }; events: LeadEvent[]; bookings: Booking[];
  listings_shown: Pick<Listing, "id" | "ref" | "title" | "status" | "price_minor" | "price_period" | "location">[]; rejected_listing_ids: string[];
  conversation: { id: string; status: string; state: string; last_inbound_at: string | null } | null;
}
export interface Inspection extends Booking { contact: ContactRef | null; listing: Pick<Listing, "id" | "ref" | "title" | "location" | "status"> | null; assignee: string | null }
export interface Overview {
  listings: Partial<Record<ListingStatus, number>>; listings_total: number;
  leads: { open: number; new_7d: number; by_stage: Record<Stage, number>; urgent: number; unassigned: number; mine: number; follow_ups_due: number; won: number };
  inspections: { pending: number; upcoming: (Booking & { contact: ContactRef | null; listing_title: string | null })[] };
  conversations: { needs_person: number; inbound_24h: number; assistant_replies_24h: number };
}
export interface Conversation { id: string; contact_id: string; status: string; state: string; message_count?: number; last_inbound_at: string | null; updated_at: string; contact: ContactRef | null }
export interface Message { id: string; direction: "inbound" | "outbound"; sender_type: "contact" | "bot" | "human" | "system"; content: string; content_type: string; created_at: string }
export interface Agent extends PortalUser { open_leads: number; upcoming_inspections: number }
export interface AgencySettings {
  inspection_hours: Record<string, [string, string] | null>; slot_minutes: number; holidays: { date: string; label: string }[];
  closure: { from: string; to: string; message: string } | null; escalation: { name?: string; phone?: string; email?: string }; auto_assign: boolean;
}
export interface SettingsResponse { settings: AgencySettings; business_hours: Record<string, string[] | null>; assistant_mode: string | null; staff_alert_numbers: number }
export interface Notification { id: string; kind: string; title: string; body: string | null; link: string | null; user_id: string | null; created_at: string; read: boolean }
export interface AuditRow { id: number; action: string; entity_type: string | null; entity_id: string | null; data: Record<string, unknown> | null; actor_type: string; actor_name: string | null; created_at: string }
export interface Page<T> { items: T[]; total: number; page?: number }

export interface LoginResult { token: string; user: PortalUser; tenant: { id: string; name: string; slug: string } }

export const portal = {
  login: (baseUrl: string, email: string, password: string) => publicPost<LoginResult>(baseUrl, "/v1/portal/auth/login", { email, password }),
  forgot: (baseUrl: string, email: string) => publicPost<{ ok: boolean; message: string }>(baseUrl, "/v1/portal/auth/forgot", { email }),
  redeem: (baseUrl: string, kind: "invite" | "reset", token: string, password: string, name?: string) =>
    publicPost<{ ok: boolean; email: string }>(baseUrl, kind === "invite" ? "/v1/portal/auth/accept-invite" : "/v1/portal/auth/reset", { token, password, name: name || null }),
  logout: () => post<{ ok: boolean }>("/v1/portal/auth/logout"),

  me: () => get<Me>("/v1/portal/me"),
  updateMe: (b: { name?: string; phone?: string; is_available?: boolean; notification_prefs?: { muted: string[] } }) => patch<{ user: PortalUser }>("/v1/portal/me", b),
  changePassword: (current: string, next: string) => post<{ ok: boolean }>("/v1/portal/me/password", { current, new: next }),
  onboarding: (status: "in_progress" | "completed" | "skipped" | "restart", step = 0) => put<{ onboarding: Onboarding }>("/v1/portal/me/onboarding", { status, step }),

  overview: () => get<Overview>("/v1/portal/overview"),

  listings: (q: { status?: string; category?: string; q?: string; page?: number; page_size?: number }) => get<Page<Listing>>(`/v1/portal/listings?${qs(q)}`),
  listing: (id: string) => get<ListingDetail>(`/v1/portal/listings/${id}`),
  createListing: (b: ListingInput) => post<Listing>("/v1/portal/listings", b),
  updateListing: (id: string, b: Partial<ListingInput>) => patch<Listing>(`/v1/portal/listings/${id}`, b),
  setListingStatus: (id: string, status: ListingStatus, note?: string) => post<Listing>(`/v1/portal/listings/${id}/status`, { status, note: note || null }),
  bulkListings: (items: ListingInput[]) => post<{ created: number; updated: number; errors: string[] }>("/v1/portal/listings/bulk", { items }),

  leads: (q: { stage?: string; assigned?: string; priority?: string; page?: number; page_size?: number }) => get<Page<Lead>>(`/v1/portal/leads?${qs(q)}`),
  lead: (id: string) => get<LeadDetail>(`/v1/portal/leads/${id}`),
  updateLead: (id: string, b: { stage?: Stage; priority?: Priority; assigned_user_id?: string; unassign?: boolean; next_follow_up_at?: string; clear_follow_up?: boolean; lost_reason?: string }) =>
    patch<Lead>(`/v1/portal/leads/${id}`, b),
  addNote: (id: string, text: string) => post<{ ok: boolean }>(`/v1/portal/leads/${id}/notes`, { text }),

  inspections: (view: "pending" | "upcoming" | "past" | "cancelled" | "all", mine = false) => get<Page<Inspection>>(`/v1/portal/inspections?${qs({ view, mine: mine || undefined })}`),
  schedule: (id: string, reschedule: boolean, b: { scheduled_at: string; duration_minutes: number; assigned_user_id?: string | null; notes?: string | null; ignore_hours?: boolean }) =>
    post<Booking>(`/v1/portal/inspections/${id}/${reschedule ? "reschedule" : "confirm"}`, b),
  inspectionStatus: (id: string, action: "decline" | "cancel" | "complete" | "no-show", reason?: string, notify_customer = true) =>
    post<Booking>(`/v1/portal/inspections/${id}/${action}`, { reason: reason || null, notify_customer }),

  conversations: (status?: string) => get<Page<Conversation>>(`/v1/portal/conversations?${qs({ status })}`),
  messages: (id: string) => get<{ conversation: Conversation; contact: ContactRef | null; lead: Pick<Lead, "id" | "stage" | "priority" | "summary"> | null; messages: Message[] }>(`/v1/portal/conversations/${id}/messages`),
  send: (id: string, text: string) => post<{ sent: boolean; assistant_paused: boolean }>(`/v1/portal/conversations/${id}/send`, { text }),
  assistant: (id: string, action: "pause" | "resume") => post<{ status: string }>(`/v1/portal/conversations/${id}/assistant/${action}`),

  agents: () => get<{ items: Agent[] }>("/v1/portal/agents").then((r) => r.items),
  invite: (b: { email: string; name: string; role: Role; phone?: string }) => post<{ user: PortalUser; invite_path: string; expires_in_days: number }>("/v1/portal/agents", b),
  updateAgent: (id: string, b: { name?: string; phone?: string; role?: Role; is_active?: boolean; is_available?: boolean }) => patch<{ user: PortalUser }>(`/v1/portal/agents/${id}`, b),
  agentLink: (id: string, kind: "invite" | "reset") => post<{ path: string; expires: string }>(`/v1/portal/agents/${id}/${kind}-link`),

  settings: () => get<SettingsResponse>("/v1/portal/settings"),
  saveSettings: (s: AgencySettings) => put<{ settings: AgencySettings }>("/v1/portal/settings", s),
  /** Change part of the agency settings. Re-reads first, so a page never writes back stale values it didn't touch. */
  patchSettings: async (p: Partial<AgencySettings>) => {
    const cur = (await get<SettingsResponse>("/v1/portal/settings")).settings;
    const { inspection_hours, slot_minutes, holidays, closure, escalation, auto_assign } = { ...cur, ...p };
    return put<{ settings: AgencySettings }>("/v1/portal/settings", { inspection_hours, slot_minutes, holidays, closure, escalation, auto_assign });
  },

  notifications: (unread = false) => get<{ items: Notification[]; unread: number }>(`/v1/portal/notifications?${qs({ unread: unread || undefined })}`),
  readNotification: (id: string | "all") => post<{ ok: boolean; marked: number }>(`/v1/portal/notifications/${id}/read`),
  audit: (limit = 100) => get<{ items: AuditRow[] }>(`/v1/portal/audit?limit=${limit}`).then((r) => r.items),
};

/** "/accept-invite#token=…" from the API -> a full link on THIS site (the portal and the operator console are one app). */
export const absoluteLink = (path: string) => window.location.origin + path;
