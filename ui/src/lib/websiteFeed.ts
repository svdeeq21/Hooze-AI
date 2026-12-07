// The website listings feed (hooze/api/ingest.py): shapes shared by the agency portal and the Hooze console.
export interface FeedKey { id: string; label: string; hint: string; created_by: string | null; created_at: string; last_used_at: string | null; revoked_at: string | null }
export interface FeedPhotoFailure { ref: string | null; url: string; error: string }
export interface FeedDelivery {
  id: string; action: "upsert" | "delete" | "complete"; dry_run: boolean; status_code: number; created_at: string; warnings: number;
  error: string | null; warning_samples: { ref: string | null; warnings: string[] }[];
  received: number; created: number; updated: number; unchanged: number; skipped: number; failed: number; archived: number;
  errors: { ref: string | null; index: number | null; errors: string[] }[];
  /** `note` is set only when the server has no file storage (photos stay linked from the website). */
  photos: { copied?: number; failed?: FeedPhotoFailure[]; retry_later?: number; note?: string; copying_for?: number } | null;
}
export type FeedOverview =
  | { available: false; message: string }
  | { available: true; listings_enabled: boolean; endpoint: string; schema_url: string; keys: FeedKey[]; active_keys: number; max_keys: number;
      website_listings: number; deliveries: FeedDelivery[]; note?: string };
export interface FeedGuide { markdown: string; schema: unknown; filename: string; listings_enabled: boolean }
export interface NewFeedKey { key: string; item: FeedKey; note: string }

/** What the panel needs: the portal calls /v1/portal/website-feed, the console /v1/platform/tenants/{id}/website-feed. */
export interface FeedApi {
  overview: () => Promise<FeedOverview>;
  createKey: (label: string) => Promise<NewFeedKey>;
  revokeKey: (id: string) => Promise<{ item: FeedKey }>;
  guide: () => Promise<FeedGuide>;
}

/** Save text as a file (the developer guide, the JSON schema). Nothing leaves the browser. */
export function saveFile(name: string, text: string, type: string): void {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/** One line for a delivery in the history: what it did, in plain words. */
export function deliverySummary(d: FeedDelivery): string {
  if (d.status_code >= 400 && d.received === 0 && !d.archived) return `Refused (HTTP ${d.status_code})`;
  if (d.action === "delete") return d.archived ? "1 listing taken down" : "Take-down: already archived";
  if (d.action === "complete") return `${d.received} refs checked · ${d.archived} archived`;
  const parts = [d.created && `${d.created} new`, d.updated && `${d.updated} updated`, d.unchanged && `${d.unchanged} unchanged`,
    d.skipped && `${d.skipped} older copies skipped`, d.failed && `${d.failed} failed`].filter(Boolean);
  return `${d.received} sent${parts.length ? ` · ${parts.join(" · ")}` : ""}`;
}
