import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Badge, Button, CopyField, ErrorBox, Field, Input, Loading, useToast } from "./ui";
import { ago, errMsg } from "../lib/util";
import { deliverySummary, saveFile, type FeedApi, type FeedDelivery } from "../lib/websiteFeed";

/** The website listings feed: keys for the agency's web developer, the developer guide, and what the website has sent.
 *  Used by the agency portal (Properties -> Website) and by Hooze staff in the console. */
export function WebsiteFeedPanel({ feedApi, queryKey, who = "your" }: { feedApi: FeedApi; queryKey: readonly unknown[]; who?: "your" | "the client's" }) {
  const qc = useQueryClient();
  const toast = useToast();
  const ov = useQuery({ queryKey, queryFn: feedApi.overview, refetchInterval: 20_000 });
  const [label, setLabel] = useState("Website");
  const [fresh, setFresh] = useState<string | null>(null);
  const refresh = () => qc.invalidateQueries({ queryKey });
  const create = useMutation({ mutationFn: () => feedApi.createKey(label.trim() || "Website"), onSuccess: (r) => { setFresh(r.key); refresh(); }, onError: (e) => toast("bad", errMsg(e)) });
  const revoke = useMutation({ mutationFn: (id: string) => feedApi.revokeKey(id), onSuccess: () => { toast("ok", "Key revoked. It stopped working immediately."); refresh(); }, onError: (e) => toast("bad", errMsg(e)) });
  const guide = useMutation({
    mutationFn: (kind: "guide" | "schema") => feedApi.guide().then((g) => ({ g, kind })),
    onSuccess: ({ g, kind }) => kind === "guide" ? saveFile(`${g.filename}.md`, g.markdown, "text/markdown") : saveFile(`${g.filename}.schema.json`, JSON.stringify(g.schema, null, 2), "application/json"),
    onError: (e) => toast("bad", errMsg(e)),
  });

  if (ov.isLoading) return <Loading />;
  if (ov.error) return <ErrorBox error={ov.error} retry={() => ov.refetch()} />;
  const d = ov.data!;
  if (!d.available) return <div role="note" className="rounded-xl border border-amber/30 bg-amber/5 p-4 text-sm">{d.message}</div>;
  const active = d.keys.filter((k) => !k.revoked_at);
  const revoked = d.keys.filter((k) => k.revoked_at);

  return (
    <div className="space-y-6 text-sm">
      <p className="text-muted">
        The person who built {who} website can send {who === "your" ? "your" : "its"} properties to Hooze straight from the site: new ones, price changes, photos, and
        what's sold or let. Nobody types them in twice, and the assistant offers them on the very next message.
      </p>
      {!d.listings_enabled && <div role="note" className="rounded-xl border border-amber/30 bg-amber/5 p-3">{d.note}</div>}

      <ol className="grid gap-3 sm:grid-cols-3">
        {["Create a key below.", "Download the developer guide and send it, with the key, to your web developer.", "Their deliveries show up at the bottom of this page."].map((s, i) => (
          <li key={s} className="rounded-xl border border-line p-3"><span className="mb-1 block font-display text-lg font-bold text-amber">{i + 1}</span>{s}</li>
        ))}
      </ol>

      <section aria-labelledby="feed-keys" className="space-y-3">
        <h3 id="feed-keys" className="text-xs font-medium uppercase tracking-wider text-muted">Website keys</h3>
        {fresh && (
          <div role="status" className="space-y-2 rounded-xl border border-amber/40 bg-amber/5 p-3">
            <div><strong>Copy this key now.</strong> Hooze shows it only once. Treat it like a password: it lets whoever holds it change {who} listings. Send it to your developer privately.</div>
            <CopyField value={fresh} />
            <div className="flex justify-end"><Button size="sm" onClick={() => setFresh(null)}>I've copied it</Button></div>
          </div>
        )}
        {active.length === 0 ? <p className="text-muted">No active key yet.</p> : (
          <ul className="divide-y divide-line/70 rounded-xl border border-line">
            {active.map((k) => (
              <li key={k.id} className="flex flex-wrap items-center justify-between gap-3 px-4 py-2.5">
                <span className="min-w-0"><span className="block truncate font-medium">{k.label} <span className="font-mono text-xs text-muted">hzl_…{k.hint}</span></span>
                  <span className="text-xs text-muted">Created {ago(k.created_at)}{k.created_by === "platform" ? " by Hooze" : ""} · {k.last_used_at ? `last used ${ago(k.last_used_at)}` : "never used yet"}</span></span>
                <Button size="sm" variant="danger" busy={revoke.isPending && revoke.variables === k.id}
                  onClick={() => { if (window.confirm(`Revoke "${k.label}"? Anything using it stops working immediately. Listings already sent stay as they are.`)) revoke.mutate(k.id); }}>Revoke</Button>
              </li>
            ))}
          </ul>
        )}
        {active.length < d.max_keys ? (
          <form className="flex flex-wrap items-end gap-2" onSubmit={(e) => { e.preventDefault(); create.mutate(); }}>
            <Field label="Name it after the website or developer" className="min-w-[14rem] flex-1"><Input value={label} onChange={(e) => setLabel(e.target.value)} maxLength={80} required /></Field>
            <Button type="submit" variant="primary" busy={create.isPending}>Create a key</Button>
          </form>
        ) : <p className="text-muted">That's the most active keys at once ({d.max_keys}). Revoke one you no longer use to make another.</p>}
        {revoked.length > 0 && <p className="text-xs text-muted">{revoked.length} revoked key{revoked.length === 1 ? "" : "s"} kept for the record.</p>}
      </section>

      <section aria-labelledby="feed-dev" className="space-y-3">
        <h3 id="feed-dev" className="text-xs font-medium uppercase tracking-wider text-muted">For the developer</h3>
        <CopyField value={d.endpoint} label="Where the website sends listings (POST)" />
        <div className="flex flex-wrap gap-2">
          <Button busy={guide.isPending && guide.variables === "guide"} onClick={() => guide.mutate("guide")}>Download the developer guide</Button>
          <Button variant="ghost" busy={guide.isPending && guide.variables === "schema"} onClick={() => guide.mutate("schema")}>JSON schema</Button>
        </div>
        <p className="text-xs text-muted">The guide lists {who} own categories, property types and details, with examples in PHP, Node.js and curl. It contains no key.</p>
      </section>

      <section aria-labelledby="feed-history" className="space-y-2">
        <div className="flex items-baseline justify-between gap-2">
          <h3 id="feed-history" className="text-xs font-medium uppercase tracking-wider text-muted">What the website sent</h3>
          <span className="text-xs text-muted">{d.website_listings} listing{d.website_listings === 1 ? "" : "s"} from the website on offer</span>
        </div>
        {d.deliveries.length === 0 ? <p className="text-muted">Nothing yet. Deliveries appear here within seconds.</p> : (
          <ul className="space-y-2">{d.deliveries.map((x) => <Delivery key={x.id} d={x} />)}</ul>
        )}
      </section>

      <p className="text-xs text-muted">
        Each delivery updates the fields the website sends; anything it leaves out keeps its value. If {who === "your" ? "your team marks" : "the team marks"} a property sold or let here, it stays that way
        until the website's own status for it changes. Nothing is ever deleted: listings the website takes down are archived.
      </p>
    </div>
  );
}

function Delivery({ d }: { d: FeedDelivery }) {
  const [open, setOpen] = useState(false);
  const bad = d.status_code >= 400;
  const photoFails = d.photos?.failed ?? [];
  const detail = d.errors.length > 0 || photoFails.length > 0 || d.warning_samples.length > 0 || !!d.error;
  return (
    <li className="rounded-xl border border-line px-4 py-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="flex flex-wrap items-center gap-2">
          <Badge tone={bad ? "bad" : d.failed ? "warn" : "ok"}>{bad ? `HTTP ${d.status_code}` : d.failed ? "partly" : "ok"}</Badge>
          {d.dry_run && <Badge>test run</Badge>}
          <span>{deliverySummary(d)}</span>
        </span>
        <span className="text-xs text-muted">{ago(d.created_at)}</span>
      </div>
      {(d.photos?.copied || photoFails.length || d.photos?.retry_later || d.photos?.note || d.photos?.copying_for) ? (
        <div className="mt-1 text-xs text-muted">
          Photos: {d.photos?.note ?? (d.photos?.copied === undefined ? "copying…" : [`${d.photos.copied} copied`, photoFails.length ? `${photoFails.length} couldn't be used` : "",
            d.photos.retry_later ? `${d.photos.retry_later} to try again next delivery` : ""].filter(Boolean).join(" · "))}
        </div>
      ) : null}
      {detail && <button type="button" onClick={() => setOpen(!open)} aria-expanded={open} className="mt-1 cursor-pointer text-xs text-amber hover:underline">{open ? "Hide details" : "Show details"}</button>}
      {open && (
        <div className="mt-2 space-y-2 text-xs">
          {d.error && <p className="text-bad">{d.error}</p>}
          {d.errors.length > 0 && <ul className="space-y-1">{d.errors.map((e, i) => <li key={i}><span className="font-mono">{e.ref ?? `#${(e.index ?? 0) + 1}`}</span>: <span className="text-bad">{e.errors.join("; ")}</span></li>)}</ul>}
          {d.warning_samples.length > 0 && <ul className="space-y-1">{d.warning_samples.map((w, i) => <li key={i}><span className="font-mono">{w.ref}</span>: <span className="text-muted">{w.warnings.join("; ")}</span></li>)}</ul>}
          {photoFails.length > 0 && <ul className="space-y-1">{photoFails.map((p, i) => <li key={i} className="break-all"><span className="font-mono">{p.ref}</span>: {p.url} <span className="text-bad">({p.error})</span></li>)}</ul>}
        </div>
      )}
    </li>
  );
}
