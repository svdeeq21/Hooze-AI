import { useEffect, useMemo, useState, type DragEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { Badge, Button, ErrorBox, Field, Input, Loading, Modal, Select, Textarea, useToast } from "../../components/ui";
import { WebsiteFeedPanel } from "../../components/WebsiteFeedPanel";
import { cx, errMsg } from "../../lib/util";
import { portal, type Listing, type ListingInput, type ListingStatus } from "../api";
import { Drawer, PERIOD, Pager, ResponsiveTable, Segmented, cap, fmtDate, listingTone, money, nouns, useMe, words } from "../common";
import { Icon } from "../icons";
import { FIELD_LABEL, LISTING_CSV_TEMPLATE, detectColumns, rowsToListings, type ColumnTarget, type ListingImport } from "../listingCsv";
import { parseCsv } from "../../lib/csvImport";

const route = getRouteApi("/portal/properties");
const STATUSES: ListingStatus[] = ["available", "reserved", "unavailable", "rented", "sold", "archived"];
const PAGE = 25;

export default function Properties() {
  const { me, can } = useMe();
  const b = me.branding;
  const n = nouns(b);
  const search = route.useSearch();
  const nav = route.useNavigate();
  const [q, setQ] = useState(search.q ?? "");
  const [category, setCategory] = useState("");
  const [page, setPage] = useState(1);
  const [editing, setEditing] = useState<Listing | "new" | null>(null);
  const [importing, setImporting] = useState(false);
  const [website, setWebsite] = useState(false);
  const status = search.status ?? "";
  useEffect(() => { const t = setTimeout(() => { setPage(1); nav({ search: (s) => ({ ...s, q: q || undefined }), replace: true }); }, 300); return () => clearTimeout(t); }, [q]);

  const list = useQuery({ queryKey: ["portal", "listings", status, category, search.q ?? "", page], queryFn: () => portal.listings({ status: status || undefined, category: category || undefined, q: search.q, page, page_size: PAGE }) });
  const opened = useQuery({ queryKey: ["portal", "listing", search.open], queryFn: () => portal.listing(search.open!), enabled: !!search.open });
  useEffect(() => { if (opened.data && !editing) setEditing(opened.data); }, [opened.data]);

  const close = () => { setEditing(null); if (search.open) nav({ search: (s) => ({ ...s, open: undefined }), replace: true }); };

  return (
    <>
      <div className="mb-5 flex flex-wrap items-end justify-between gap-3">
        <div><h1 className="font-display text-2xl font-bold">{n.many}</h1><p className="mt-1 text-sm text-muted">What the assistant can offer. Changes reach it on the very next customer message.</p></div>
        {can("listings.write") && (
          <div className="flex flex-wrap gap-2">
            {can("settings.write") && <Button onClick={() => setWebsite(true)}><Icon name="globe" size={16} />Website</Button>}
            <Button onClick={() => setImporting(true)}><Icon name="upload" size={16} />Import</Button>
            <Button variant="primary" onClick={() => setEditing("new")} data-tour="add-listing"><Icon name="plus" size={16} />Add {n.one}</Button>
          </div>
        )}
      </div>
      {b.inventory_source !== "listings" && (
        <div role="note" className="mb-4 rounded-xl border border-amber/30 bg-amber/5 p-4 text-sm">
          <strong className="font-medium">Your assistant isn't reading this list yet.</strong>
          <span className="text-muted"> It still uses the catalogue Hooze set up for you. Ask Hooze support to switch on live {n.many.toLowerCase()} so the changes you make here reach your customers.</span>
        </div>
      )}
      <div className="mb-4 flex flex-col gap-3 lg:flex-row lg:items-center">
        <div className="relative flex-1">
          <Icon name="search" size={16} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-muted" />
          <Input value={q} onChange={(e) => setQ(e.target.value)} placeholder={`Search ${n.many.toLowerCase()} by title`} aria-label={`Search ${n.many.toLowerCase()}`} className="pl-9" />
        </div>
        {b.categories.length > 0 && (
          <Select value={category} onChange={(e) => { setCategory(e.target.value); setPage(1); }} aria-label="Category" className="lg:w-44">
            <option value="">All categories</option>{b.categories.map((c) => <option key={c} value={c}>{cap(c)}</option>)}
          </Select>
        )}
      </div>
      <div className="mb-4">
        <Segmented label="Availability" value={status} onChange={(v) => { setPage(1); nav({ search: (s) => ({ ...s, status: v || undefined }) }); }}
          options={[{ id: "", label: "All active" }, ...STATUSES.map((s) => ({ id: s, label: cap(s) }))]} />
      </div>
      {list.isLoading ? <Loading /> : list.error ? <ErrorBox error={list.error} retry={() => list.refetch()} /> : (
        <>
          <ResponsiveTable<Listing> label={n.many} rows={list.data!.items} onRow={setEditing}
            empty={search.q || status || category ? `No ${n.many.toLowerCase()} match these filters.` : can("listings.write") ? `No ${n.many.toLowerCase()} yet. Add one, or import your spreadsheet.` : `No ${n.many.toLowerCase()} yet.`}
            columns={[
              { key: "title", label: cap(n.one), render: (r) => <span><span className="block font-medium">{r.title}</span><span className="text-xs text-muted">{r.ref}{r.item_type ? ` · ${cap(r.item_type)}` : ""}{r.source === "website" ? " · from your website" : ""}</span></span> },
              { key: "loc", label: "Location", render: (r) => <span className="text-muted">{[r.location, r.city].filter(Boolean).join(", ") || "—"}</span> },
              { key: "price", label: "Price", render: (r) => <span className="tabular-nums">{money(r.price_minor, r.currency)}<span className="text-muted">{PERIOD[r.price_period ?? ""] ?? ""}</span></span> },
              { key: "cat", label: "For", render: (r) => <span className="text-muted">{r.category ? cap(r.category) : "—"}</span> },
              { key: "status", label: "Status", render: (r) => <Badge tone={listingTone(r.status)}>{words(r.status)}</Badge> },
            ]}
            cardTitle={(r) => <span className="flex items-start justify-between gap-3"><span>{r.title}</span><Badge tone={listingTone(r.status)}>{words(r.status)}</Badge></span>}
            cardMeta={(r) => <><span>{money(r.price_minor, r.currency)}{PERIOD[r.price_period ?? ""] ?? ""}</span><span>·</span><span>{[r.location, r.city].filter(Boolean).join(", ") || "No location"}</span><span>·</span><span>{r.ref}</span></>} />
          <Pager page={page} total={list.data!.total} size={PAGE} onPage={setPage} />
        </>
      )}
      <ListingDrawer listing={editing} onClose={close} />
      <ImportModal open={importing} onClose={() => setImporting(false)} />
      <Modal open={website} onClose={() => setWebsite(false)} title={`${n.many} from your website`} wide>
        {website && <WebsiteFeedPanel feedApi={portal.websiteFeed} queryKey={["portal", "website-feed"]} />}
      </Modal>
    </>
  );
}

// ── one listing: view, edit, change availability ─────────────────────
type MediaItem = { type: string; url: string };
const MAX_MEDIA = 30;                    // the server keeps at most 30 per listing
type Form = { ref: string; title: string; description: string; category: string; item_type: string; status: ListingStatus; price: string; price_period: string; location: string; city: string;
  attributes: Record<string, string | boolean>; features: string[]; media: MediaItem[]; url: string; internal_notes: string; assigned_user_id: string };

const toForm = (l: Listing | null): Form => ({
  ref: l?.ref ?? "", title: l?.title ?? "", description: l?.description ?? "", category: l?.category ?? "", item_type: l?.item_type ?? "", status: l?.status ?? "available",
  price: l?.price_minor != null ? String(l.price_minor / 100) : "", price_period: l?.price_period ?? "", location: l?.location ?? "", city: l?.city ?? "",
  attributes: Object.fromEntries(Object.entries(l?.attributes ?? {}).map(([k, v]) => [k, typeof v === "boolean" ? v : v == null ? "" : String(v)])),
  features: l?.features ?? [], media: (l?.media ?? []).flatMap((m) => (m.url ? [{ type: m.type, url: m.url }] : [])), url: l?.url ?? "", internal_notes: l?.internal_notes ?? "", assigned_user_id: l?.assigned_user_id ?? "",
});

function ListingDrawer({ listing, onClose }: { listing: Listing | "new" | null; onClose: () => void }) {
  const { me, can } = useMe();
  const b = me.branding;
  const n = nouns(b);
  const qc = useQueryClient();
  const toast = useToast();
  const isNew = listing === "new";
  const current = listing && listing !== "new" ? listing : null;
  const [mode, setMode] = useState<"view" | "edit">("view");
  const [f, setF] = useState<Form>(toForm(null));
  const [err, setErr] = useState("");
  const [uploading, setUploading] = useState(false);
  const agents = useQuery({ queryKey: ["portal", "agents"], queryFn: portal.agents, enabled: !!listing && can("listings.write") });
  const detail = useQuery({ queryKey: ["portal", "listing", current?.id], queryFn: () => portal.listing(current!.id), enabled: !!current });
  const live = detail.data ?? current;
  const shown = (live?.media ?? []).filter((m): m is typeof m & { url: string } => !!m.url);
  const brokenPhotos = (live?.media ?? []).filter((m) => m.failed && !m.url).length;
  useEffect(() => { setF(toForm(current)); setMode(isNew ? "edit" : "view"); setErr(""); }, [listing]);
  const set = <K extends keyof Form>(k: K, v: Form[K]) => setF((s) => ({ ...s, [k]: v }));

  const save = useMutation({
    mutationFn: async () => {
      const price = f.price.trim() ? Math.round(Number(f.price.replace(/[,\s]/g, "")) * 100) : null;
      if (f.price.trim() && !Number.isFinite(price)) throw new Error("The price must be a number, e.g. 4500000.");
      if (!f.title.trim()) throw new Error("Give it a title.");
      const attributes: ListingInput["attributes"] = {};
      for (const a of b.attributes) {
        const v = f.attributes[a.name];
        if (v === undefined || v === "") continue;
        attributes[a.name] = a.type === "number" && typeof v === "string" && /^-?\d+(\.\d+)?$/.test(v.trim()) ? Number(v) : v;
      }
      const body: ListingInput = {
        ref: f.ref.trim() || undefined, title: f.title.trim(), description: f.description, category: f.category || null, item_type: f.item_type.trim() || null, status: f.status,
        price_minor: price, currency: current?.currency ?? b.currency, price_period: (f.price_period || null) as ListingInput["price_period"], location: f.location.trim() || null, city: f.city.trim() || null,
        attributes, features: f.features, media: f.media,
        url: f.url.trim() || null, internal_notes: f.internal_notes.trim() || null, assigned_user_id: f.assigned_user_id || null,
      };
      return isNew ? portal.createListing(body) : portal.updateListing(current!.id, body);
    },
    onSuccess: (l) => { toast("ok", isNew ? `${cap(n.one)} added` : "Saved"); qc.invalidateQueries({ queryKey: ["portal", "listings"] }); qc.invalidateQueries({ queryKey: ["portal", "listing"] }); qc.invalidateQueries({ queryKey: ["portal", "overview"] }); if (isNew) onClose(); else { setMode("view"); setF(toForm(l)); } },
    onError: (e) => setErr(errMsg(e)),
  });
  const setStatus = useMutation({
    mutationFn: (s: ListingStatus) => portal.setListingStatus(current!.id, s),
    onSuccess: (l) => { toast("ok", `Marked ${words(l.status)}`); qc.invalidateQueries({ queryKey: ["portal", "listings"] }); qc.invalidateQueries({ queryKey: ["portal", "listing"] }); qc.invalidateQueries({ queryKey: ["portal", "overview"] }); },
    onError: (e) => toast("bad", errMsg(e)),
  });

  const title = isNew ? `New ${n.one}` : live?.title ?? "";
  const footer = mode === "edit"
    ? <><Button variant="ghost" onClick={() => (isNew ? onClose() : setMode("view"))}>Cancel</Button><Button variant="primary" busy={save.isPending} disabled={uploading} title={uploading ? "Wait for the uploads to finish" : undefined} onClick={() => { setErr(""); save.mutate(); }}>{uploading ? "Uploading…" : isNew ? `Add ${n.one}` : "Save changes"}</Button></>
    : can("listings.write") ? <Button variant="primary" onClick={() => setMode("edit")}>Edit</Button> : undefined;

  return (
    <Drawer open={!!listing} onClose={onClose} title={title} footer={footer}>
      {mode === "view" && live ? (
        <div className="space-y-5">
          <div className="flex flex-wrap items-center gap-2"><Badge tone={listingTone(live.status)}>{words(live.status)}</Badge><span className="text-xs text-muted">{live.ref}</span>{live.category && <Badge>{cap(live.category)}</Badge>}{live.item_type && <Badge>{cap(live.item_type)}</Badge>}{live.source === "website" && <Badge tone="warn">From your website</Badge>}</div>
          <div><div className="font-display text-2xl font-bold">{money(live.price_minor, live.currency)}<span className="text-base font-normal text-muted">{PERIOD[live.price_period ?? ""] ?? ""}</span></div>
            <div className="mt-1 flex items-center gap-1.5 text-sm text-muted"><Icon name="pin" size={14} />{[live.location, live.city].filter(Boolean).join(", ") || "No location set"}</div></div>
          {shown.length > 0 && (
            <div className="grid grid-cols-3 gap-2">{shown.slice(0, 6).map((m) => m.type === "image"
              ? <a key={m.url} href={m.url} target="_blank" rel="noreferrer noopener" className="block aspect-[4/3] overflow-hidden rounded-lg border border-line bg-raised"><img src={m.url} alt="" loading="lazy" className="h-full w-full object-cover" /></a>
              : <a key={m.url} href={m.url} target="_blank" rel="noreferrer noopener" className="grid aspect-[4/3] place-items-center rounded-lg border border-line bg-raised text-xs text-muted">{m.type}</a>)}</div>
          )}
          {brokenPhotos > 0 && <p className="text-xs text-muted">{brokenPhotos} photo{brokenPhotos === 1 ? "" : "s"} from your website couldn't be used (Website → what the website sent shows why).</p>}
          {live.description && <p className="whitespace-pre-line text-sm leading-relaxed">{live.description}</p>}
          {(b.attributes.some((a) => live.attributes[a.name] != null && live.attributes[a.name] !== "") || live.features.length > 0) && (
            <dl className="grid grid-cols-2 gap-x-4 gap-y-3 rounded-xl border border-line p-4 text-sm">
              {b.attributes.filter((a) => live.attributes[a.name] != null && live.attributes[a.name] !== "").map((a) => (
                <div key={a.name}><dt className="text-xs text-muted">{a.label}{!a.public && " · staff only"}</dt><dd>{typeof live.attributes[a.name] === "boolean" ? (live.attributes[a.name] ? "Yes" : "No") : String(live.attributes[a.name])}</dd></div>
              ))}
              {live.features.length > 0 && <div className="col-span-2"><dt className="text-xs text-muted">Features</dt><dd className="mt-1 flex flex-wrap gap-1.5">{live.features.map((x) => <Badge key={x}>{words(x)}</Badge>)}</dd></div>}
            </dl>
          )}
          {live.internal_notes && <div className="rounded-xl border border-line bg-ink/40 p-4 text-sm"><div className="mb-1 text-xs text-muted">Internal notes · never shown to customers or the assistant</div><p className="whitespace-pre-line">{live.internal_notes}</p></div>}
          <TeamDocuments listingId={live.id} />
          {live.url && <a href={live.url} target="_blank" rel="noreferrer noopener" className="inline-flex items-center gap-1.5 text-sm text-amber hover:underline">Open link <Icon name="arrow" size={14} /></a>}
          {can("listings.status") && (
            <section aria-label="Change availability">
              <h3 className="mb-2 text-xs font-medium uppercase tracking-wider text-muted">Availability</h3>
              <div className="flex flex-wrap gap-2">
                {STATUSES.filter((s) => s !== live.status && (s !== "archived" || can("listings.write"))).map((s) => (
                  <Button key={s} size="sm" variant={s === "available" ? "primary" : s === "archived" ? "danger" : "subtle"} busy={setStatus.isPending && setStatus.variables === s} onClick={() => setStatus.mutate(s)}>Mark {words(s)}</Button>
                ))}
              </div>
              <p className="mt-2 text-xs text-muted">The assistant stops offering anything that isn't available from the next message on.</p>
            </section>
          )}
          {detail.data && detail.data.inspections.length > 0 && (
            <section><h3 className="mb-2 text-xs font-medium uppercase tracking-wider text-muted">{n.bookings}</h3>
              <ul className="divide-y divide-line/70 rounded-xl border border-line text-sm">{detail.data.inspections.map((i) => <li key={i.id} className="flex justify-between px-4 py-2.5"><span>{fmtDate(i.scheduled_at ?? i.created_at, b.timezone)}</span><Badge tone={i.status === "confirmed" ? "ok" : i.status === "pending" ? "warn" : "mute"}>{words(i.status)}</Badge></li>)}</ul>
            </section>
          )}
          <p className="text-xs text-muted">Updated {fmtDate(live.updated_at, b.timezone)}{live.assignee ? ` · handled by ${live.assignee}` : ""}</p>
        </div>
      ) : (
        <form onSubmit={(e) => { e.preventDefault(); if (!uploading) save.mutate(); }} className="space-y-4" aria-label={title}>
          {current?.source === "website" && <div role="note" className="rounded-lg border border-amber/30 bg-amber/5 p-3 text-xs">This {n.one} comes from your website. Fields the website sends are replaced on its next delivery, so change those on the website. A status you set here (e.g. sold) stays until the website's own status changes.</div>}
          <Field label="Title"><Input value={f.title} onChange={(e) => set("title", e.target.value)} required maxLength={300} placeholder="3-Bed Flat, Admiralty Road" /></Field>
          <div className="grid grid-cols-2 gap-3">
            <Field label="Reference" hint={isNew ? "Leave empty to generate one." : undefined}><Input value={f.ref} onChange={(e) => set("ref", e.target.value)} maxLength={80} /></Field>
            <Field label="Status"><Select value={f.status} onChange={(e) => set("status", e.target.value as ListingStatus)}>{STATUSES.map((s) => <option key={s} value={s}>{cap(s)}</option>)}</Select></Field>
            <Field label="Category"><Select value={f.category} onChange={(e) => set("category", e.target.value)}><option value="">—</option>{b.categories.map((c) => <option key={c} value={c}>{cap(c)}</option>)}</Select></Field>
            <Field label="Type"><Input value={f.item_type} onChange={(e) => set("item_type", e.target.value)} list="item-types" maxLength={60} /><datalist id="item-types">{b.item_types.map((t) => <option key={t} value={t} />)}</datalist></Field>
            <Field label={`Price (${b.currency})`}><Input value={f.price} onChange={(e) => set("price", e.target.value)} inputMode="decimal" placeholder="4500000" /></Field>
            <Field label="Per"><Select value={f.price_period} onChange={(e) => set("price_period", e.target.value)}><option value="">—</option>{["total", "year", "month", "week", "night"].map((p) => <option key={p} value={p}>{p === "total" ? "One-off total" : cap(p)}</option>)}</Select></Field>
            <Field label="Location / area"><Input value={f.location} onChange={(e) => set("location", e.target.value)} maxLength={120} /></Field>
            <Field label="City"><Input value={f.city} onChange={(e) => set("city", e.target.value)} maxLength={120} /></Field>
          </div>
          <Field label="Description" hint="Customers may be told anything written here."><Textarea value={f.description} onChange={(e) => set("description", e.target.value)} maxLength={5000} /></Field>
          {b.attributes.length > 0 && (
            <fieldset className="rounded-xl border border-line p-4"><legend className="px-1 text-xs text-muted">Details</legend>
              <div className="grid grid-cols-2 gap-3">
                {b.attributes.map((a) => (
                  <Field key={a.name} label={`${a.label}${a.public ? "" : " (staff only)"}`}>
                    {a.type === "bool" ? (
                      <Select value={f.attributes[a.name] === true ? "yes" : f.attributes[a.name] === false ? "no" : ""} onChange={(e) => set("attributes", { ...f.attributes, [a.name]: e.target.value === "" ? "" : e.target.value === "yes" })}><option value="">—</option><option value="yes">Yes</option><option value="no">No</option></Select>
                    ) : a.type === "enum" && a.values?.length ? (
                      <Select value={String(f.attributes[a.name] ?? "")} onChange={(e) => set("attributes", { ...f.attributes, [a.name]: e.target.value })}><option value="">—</option>{a.values.map((v) => <option key={v} value={v}>{cap(v)}</option>)}</Select>
                    ) : (
                      <Input value={String(f.attributes[a.name] ?? "")} inputMode={a.type === "number" ? "decimal" : undefined} onChange={(e) => set("attributes", { ...f.attributes, [a.name]: e.target.value })} />
                    )}
                  </Field>
                ))}
              </div>
            </fieldset>
          )}
          {b.features.length > 0 && (
            <fieldset><legend className="mb-2 text-xs font-medium text-muted">Features</legend>
              <div className="flex flex-wrap gap-2">{b.features.map((x) => {
                const on = f.features.includes(x);
                return <button key={x} type="button" aria-pressed={on} onClick={() => set("features", on ? f.features.filter((y) => y !== x) : [...f.features, x])}
                  className={cx("cursor-pointer rounded-full border px-3 py-1 text-xs transition", on ? "border-amber bg-amber/10 text-amber" : "border-line text-muted hover:text-text")}>{on && "✓ "}{words(x)}</button>;
              })}</div>
            </fieldset>
          )}
          <MediaEditor value={f.media} update={(fn) => setF((s) => ({ ...s, media: fn(s.media) }))} onBusy={setUploading} noun={n.one} />
          <Field label="Web page or virtual tour"><Input value={f.url} onChange={(e) => set("url", e.target.value)} inputMode="url" placeholder="https://…" /></Field>
          <Field label="Internal notes" hint="Landlord contacts, commission, keys… Never shown to customers and never given to the assistant."><Textarea value={f.internal_notes} onChange={(e) => set("internal_notes", e.target.value)} maxLength={5000} /></Field>
          {agents.data && <Field label="Handled by"><Select value={f.assigned_user_id} onChange={(e) => set("assigned_user_id", e.target.value)}><option value="">Nobody in particular</option>{agents.data.filter((a) => a.is_active && a.role !== "viewer").map((a) => <option key={a.id} value={a.id}>{a.name || a.email}</option>)}</Select></Field>}
          {err && <div role="alert" className="rounded-lg border border-bad/30 bg-bad/10 p-3 text-sm text-bad">{err}</div>}
          <button type="submit" className="hidden" aria-hidden="true" tabIndex={-1} />
        </form>
      )}
    </Drawer>
  );
}

/** Photos and videos customers see. Uploaded from the phone or computer (checked, turned upright, shrunk, location data removed), or
 *  linked if they already live online. The first one is the cover: the assistant sends them in this order. */
function MediaEditor({ value, update, onBusy, noun }: { value: MediaItem[]; update: (fn: (v: MediaItem[]) => MediaItem[]) => void; onBusy: (b: boolean) => void; noun: string }) {
  const toast = useToast();
  const [progress, setProgress] = useState<{ done: number; total: number } | null>(null);
  const [link, setLink] = useState("");
  const [over, setOver] = useState(false);
  const room = MAX_MEDIA - value.length;

  const upload = async (files: File[]) => {
    if (!files.length || progress) return;
    if (room <= 0) { toast("bad", `A listing holds up to ${MAX_MEDIA} photos and videos. Remove one first.`); return; }
    const take = files.slice(0, room);
    if (files.length > room) toast("bad", `Only the first ${room} were added: a listing holds up to ${MAX_MEDIA}.`);
    onBusy(true);
    setProgress({ done: 0, total: take.length });
    const failed: string[] = [];
    for (let i = 0; i < take.length; i++) {          // one at a time: a phone on a slow connection uploads them in order, and one bad file doesn't stop the rest
      try {
        const r = await portal.uploadListingMedia(take[i]);
        update((v) => (v.length < MAX_MEDIA ? [...v, { type: r.type, url: r.url }] : v));
      } catch (e) {
        failed.push(`${take[i].name}: ${errMsg(e)}`);
      }
      setProgress({ done: i + 1, total: take.length });
    }
    setProgress(null);
    onBusy(false);
    if (failed.length) toast("bad", failed.join(" · "));
    else toast("ok", `${take.length} added. Save to keep ${take.length === 1 ? "it" : "them"}.`);
  };
  const addLink = () => {
    const u = link.trim();
    if (!/^https:\/\/\S+$/.test(u)) { toast("bad", "Links must start with https://"); return; }
    if (value.some((m) => m.url === u)) { setLink(""); return; }
    if (room <= 0) { toast("bad", `A listing holds up to ${MAX_MEDIA} photos and videos.`); return; }
    update((v) => [...v, { type: /\.(mp4|webm)(\?|$)/i.test(u) ? "video" : "image", url: u }]);
    setLink("");
  };
  const move = (i: number) => update((v) => { const n = [...v]; [n[i - 1], n[i]] = [n[i], n[i - 1]]; return n; });
  const remove = (i: number) => update((v) => v.filter((_, j) => j !== i));
  const onDrop = (e: DragEvent) => { e.preventDefault(); setOver(false); upload(Array.from(e.dataTransfer.files)); };

  return (
    <fieldset className="space-y-3">
      <legend className="mb-1 text-xs font-medium text-muted">Photos and videos</legend>
      {value.length > 0 && (
        <ul className="grid grid-cols-3 gap-2 sm:grid-cols-4" aria-label="Photos and videos, in the order customers see them">
          {value.map((m, i) => (
            <li key={m.url} className="group relative aspect-[4/3] overflow-hidden rounded-lg border border-line bg-raised">
              {m.type === "video" ? <video src={m.url} preload="metadata" muted className="h-full w-full object-cover" aria-label={`Video ${i + 1}`} />
                : <img src={m.url} alt={`Photo ${i + 1}`} loading="lazy" className="h-full w-full object-cover" />}
              {i === 0 && <span className="absolute left-1 top-1 rounded bg-ink/80 px-1.5 py-0.5 text-[10px] font-medium">Cover</span>}
              {m.type === "video" && <span className="absolute bottom-1 left-1 rounded bg-ink/80 px-1.5 py-0.5 text-[10px]">Video</span>}
              <span className="absolute right-1 top-1 flex gap-1">
                {i > 0 && <button type="button" onClick={() => move(i)} aria-label={`Move ${m.type === "video" ? "video" : "photo"} ${i + 1} earlier`} title="Move earlier"
                  className="grid h-6 w-6 cursor-pointer place-items-center rounded bg-ink/80 text-xs hover:text-amber">←</button>}
                <button type="button" onClick={() => remove(i)} aria-label={`Remove ${m.type === "video" ? "video" : "photo"} ${i + 1}`} title="Remove"
                  className="grid h-6 w-6 cursor-pointer place-items-center rounded bg-ink/80 text-xs hover:text-bad">✕</button>
              </span>
            </li>
          ))}
        </ul>
      )}
      <label onDragOver={(e) => { e.preventDefault(); setOver(true); }} onDragLeave={() => setOver(false)} onDrop={onDrop}
        className={cx("flex cursor-pointer flex-col items-center justify-center gap-1 rounded-xl border border-dashed px-4 py-5 text-center text-sm transition focus-within:outline focus-within:outline-2 focus-within:outline-amber",
          over ? "border-amber bg-amber/5" : "border-line hover:border-amber/60", (progress || room <= 0) && "cursor-not-allowed opacity-70")}>
        <Icon name="upload" size={18} className="text-amber" />
        <span className="font-medium">{progress ? `Uploading ${Math.min(progress.done + 1, progress.total)} of ${progress.total}…` : room <= 0 ? `Full (${MAX_MEDIA} max)` : "Upload photos or videos"}</span>
        <span className="text-xs text-muted">JPG, PNG, WebP or MP4 · drop them here or tap to choose · photos are resized and their location data removed</span>
        <input type="file" multiple accept="image/jpeg,image/png,image/webp,video/mp4" className="sr-only" disabled={!!progress || room <= 0}
          onChange={(e) => { const fs = Array.from(e.target.files ?? []); e.target.value = ""; upload(fs); }} />
      </label>
      <div className="flex gap-2">
        <Input value={link} onChange={(e) => setLink(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); addLink(); } }}
          inputMode="url" placeholder="Or paste a link to a photo already online (https://…)" aria-label="Photo or video link" />
        <Button type="button" onClick={addLink} disabled={!link.trim()}>Add</Button>
      </div>
      <p className="text-xs text-muted">The first one is the cover. The assistant sends them in this order when a customer asks to see the {noun}.</p>
    </fieldset>
  );
}

// ── import a spreadsheet ─────────────────────────────────────────────
/** Title deeds, survey plans, IDs: private storage, never sent to customers or given to the assistant. Each opening is in the activity log. */
function TeamDocuments({ listingId }: { listingId: string }) {
  const { can } = useMe();
  const qc = useQueryClient();
  const toast = useToast();
  const docs = useQuery({ queryKey: ["portal", "listing-docs", listingId], queryFn: () => portal.listingDocuments(listingId), retry: false });
  const refresh = () => qc.invalidateQueries({ queryKey: ["portal", "listing-docs", listingId] });
  const upload = useMutation({ mutationFn: (f: File) => portal.uploadListingDocument(listingId, f), onSuccess: () => { toast("ok", "Document added"); refresh(); }, onError: (e) => toast("bad", errMsg(e)) });
  // The tab is opened during the click itself (a tab opened after waiting for the server is blocked as a pop-up), then pointed at the
  // short-lived link once it arrives. opener is cut so the document's page can't reach back into the portal.
  const open = useMutation({ mutationFn: ({ id }: { id: string; tab: Window | null }) => portal.listingDocumentLink(listingId, id),
    onSuccess: (r, v) => { if (v.tab) v.tab.location.href = r.url; else window.location.assign(r.url); },
    onError: (e, v) => { v.tab?.close(); toast("bad", errMsg(e)); },
  });
  const openDoc = (id: string) => { const tab = window.open("", "_blank"); if (tab) tab.opener = null; open.mutate({ id, tab }); };
  const remove = useMutation({ mutationFn: (id: string) => portal.deleteListingDocument(listingId, id), onSuccess: () => { toast("ok", "Document removed"); refresh(); }, onError: (e) => toast("bad", errMsg(e)) });
  return (
    <section aria-labelledby={`docs-${listingId}`} className="rounded-xl border border-line p-4 text-sm">
      <div className="mb-2 flex items-center justify-between gap-2">
        <div><h3 id={`docs-${listingId}`} className="text-xs font-medium uppercase tracking-wider text-muted">Team documents</h3><p className="text-xs text-muted">Title documents, survey plans, IDs. Private: never sent to customers or seen by the assistant.</p></div>
        {can("listings.write") && (
          <label className="inline-flex cursor-pointer items-center rounded-lg border border-line px-3 py-1.5 text-xs font-medium hover:border-amber/60 focus-within:outline focus-within:outline-2 focus-within:outline-amber">
            {upload.isPending ? "Uploading…" : "Add document"}
            <input type="file" accept="application/pdf,image/jpeg,image/png,image/webp" className="sr-only" disabled={upload.isPending}
              onChange={(e) => { const f = e.target.files?.[0]; if (f) upload.mutate(f); e.target.value = ""; }} />
          </label>
        )}
      </div>
      {docs.isLoading ? <Loading /> : docs.error ? <p className="text-xs text-muted">{errMsg(docs.error)}</p> : (docs.data ?? []).length === 0 ? <p className="text-xs text-muted">None yet.</p> : (
        <ul className="divide-y divide-line/70">
          {docs.data!.map((d) => (
            <li key={d.id} className="flex flex-wrap items-center justify-between gap-2 py-2">
              <span className="min-w-0"><span className="block truncate font-medium">{d.name}</span><span className="text-xs text-muted">{Math.max(1, Math.round(d.bytes / 1024))} KB{d.uploaded_by_name ? ` · added by ${d.uploaded_by_name}` : ""}</span></span>
              <span className="flex gap-2">
                <Button size="sm" busy={open.isPending && open.variables?.id === d.id} onClick={() => openDoc(d.id)}>Open</Button>
                {can("listings.write") && <Button size="sm" variant="danger" busy={remove.isPending && remove.variables === d.id} onClick={() => { if (window.confirm(`Remove ${d.name}? The file is deleted.`)) remove.mutate(d.id); }}>Remove</Button>}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

type Sheet = { name: string; rows: string[][]; truncated?: boolean };
/** The first row that looks like headings: at least two filled cells, within the first ten rows (a title banner above is skipped). */
const guessHeaderRow = (rows: string[][]) => Math.max(0, rows.slice(0, 10).findIndex((r) => r.filter((c) => c.trim()).length >= 2));

/** Import from Excel (.xlsx) or CSV: pick the sheet and the row with the headings, check what each column is used as (guessed from its
 *  heading, changeable), see how many are ready, import. Rows whose ref already exists update that listing; nothing is deleted. */
function ImportModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { me } = useMe();
  const b = me.branding;
  const n = nouns(b);
  const qc = useQueryClient();
  const toast = useToast();
  const [file, setFile] = useState<{ name: string; sheets: Sheet[] } | null>(null);
  const [text, setText] = useState("");
  const [draft, setDraft] = useState("");
  const [sheetIdx, setSheetIdx] = useState(0);
  const [headerRow, setHeaderRow] = useState(0);
  const [mapping, setMapping] = useState<(ColumnTarget | null)[]>([]);
  const [result, setResult] = useState<{ created: number; updated: number; errors: string[] } | null>(null);
  const opts = useMemo(() => ({ categories: b.categories, attributes: b.attributes, currency: b.currency }), [b]);
  const pasted = useMemo(() => (text.trim() ? { name: "Pasted text", sheets: [{ name: "", rows: parseCsv(text) }] } : null), [text]);   // stable between renders
  const source: { name: string; sheets: Sheet[] } | null = file ?? pasted;
  const sheet = source?.sheets[Math.min(sheetIdx, (source?.sheets.length ?? 1) - 1)];
  const rows = useMemo(() => (sheet ? sheet.rows.slice(headerRow) : []), [sheet, headerRow]);
  const header = rows[0] ?? [];
  // a new sheet or heading row: guess every column again from its heading
  useEffect(() => { setMapping(detectColumns(header, b.attributes)); }, [sheet, headerRow]);
  const parsed: ListingImport | null = useMemo(() => (rows.length ? rowsToListings(rows, opts, mapping.length === header.length ? mapping : undefined) : null), [rows, opts, mapping]);
  const hasTitle = mapping.includes("title");

  const readXlsx = useMutation({
    mutationFn: (f: File) => portal.readWorkbook(f),
    onSuccess: (r, f) => { setFile({ name: f.name, sheets: r.sheets }); setSheetIdx(0); setHeaderRow(guessHeaderRow(r.sheets[0].rows)); },
    onError: (e) => toast("bad", errMsg(e)),
  });
  const choose = (f: File | undefined) => {
    if (!f) return;
    if (/\.xlsx$/i.test(f.name)) readXlsx.mutate(f);
    else if (/\.xls$/i.test(f.name)) toast("bad", "That's an old Excel file (.xls). In Excel choose Save As → Excel Workbook (.xlsx) or CSV, then import that.");
    else f.text().then((t) => { const r = parseCsv(t); setFile({ name: f.name, sheets: [{ name: "", rows: r }] }); setSheetIdx(0); setHeaderRow(guessHeaderRow(r)); });
  };
  const setTarget = (i: number, t: ColumnTarget | null) => setMapping((m) => m.map((x, j) => (j === i ? t : t && x === t ? null : x)));   // one column per field
  const run = useMutation({
    mutationFn: () => portal.bulkListings(parsed!.items),
    onSuccess: (r) => { setResult(r); toast("ok", `${r.created} added, ${r.updated} updated`); qc.invalidateQueries({ queryKey: ["portal", "listings"] }); qc.invalidateQueries({ queryKey: ["portal", "overview"] }); },
    onError: (e) => toast("bad", errMsg(e)),
  });
  const reset = () => { setText(""); setDraft(""); setFile(null); setResult(null); setMapping([]); setHeaderRow(0); setSheetIdx(0); onClose(); };
  const template = `data:text/csv;charset=utf-8,${encodeURIComponent(LISTING_CSV_TEMPLATE)}`;
  const sample = (i: number) => rows.slice(1).map((r) => r[i] ?? "").find((v) => v.trim()) ?? "";
  const targets: [ColumnTarget, string][] = [...(Object.entries(FIELD_LABEL) as [ColumnTarget, string][]), ...b.attributes.map((a) => [`attr:${a.name}` as ColumnTarget, `${a.label}${a.public ? "" : " (staff only)"}`] as [ColumnTarget, string])];

  return (
    <Modal open={open} onClose={reset} title={`Import ${n.many.toLowerCase()}`} wide>
      {result ? (
        <div className="space-y-3 text-sm">
          <p><strong>{result.created}</strong> added and <strong>{result.updated}</strong> updated.</p>
          {result.errors.length > 0 && <div className="rounded-lg border border-bad/30 bg-bad/10 p-3 text-bad"><div className="mb-1 font-medium">Some rows were skipped:</div><ul className="list-inside list-disc">{result.errors.map((e) => <li key={e}>{e}</li>)}</ul></div>}
          <div className="flex justify-end"><Button variant="primary" onClick={reset}>Done</Button></div>
        </div>
      ) : !source ? (
        <div className="space-y-4 text-sm">
          <p className="text-muted">Choose your Excel workbook (.xlsx) or a CSV file. You'll check which column is which before anything is saved. Rows whose <em>ref</em> already exists are updated (only the columns you include); the rest are added. Nothing is deleted. <a href={template} download="hooze-listings-template.csv" className="text-amber hover:underline">Download a template</a>.</p>
          <label className="flex cursor-pointer flex-col items-center justify-center gap-1 rounded-xl border border-dashed border-line px-4 py-6 text-center hover:border-amber/60 focus-within:outline focus-within:outline-2 focus-within:outline-amber">
            <Icon name="upload" size={18} className="text-amber" />
            <span className="font-medium">{readXlsx.isPending ? "Reading the workbook…" : "Choose an Excel or CSV file"}</span>
            <span className="text-xs text-muted">.xlsx or .csv · up to 2,000 rows at a time</span>
            <input type="file" accept=".xlsx,.csv,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" aria-label="Excel or CSV file" className="sr-only" disabled={readXlsx.isPending}
              onChange={(e) => { const f = e.target.files?.[0]; e.target.value = ""; choose(f); }} />
          </label>
          <details className="text-xs text-muted"><summary className="cursor-pointer">Or paste CSV text</summary>
            <Textarea value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="ref,title,category,price,location,…" className="mt-2 min-h-[120px] font-mono text-xs" aria-label="CSV text" />
            <div className="mt-2 flex justify-end"><Button size="sm" disabled={!draft.trim()} onClick={() => { const r = parseCsv(draft); setText(draft); setSheetIdx(0); setHeaderRow(guessHeaderRow(r)); }}>Use this text</Button></div>
          </details>
        </div>
      ) : (
        <div className="space-y-4 text-sm">
          <div className="flex flex-wrap items-end gap-3">
            <div className="min-w-0 flex-1"><div className="text-xs text-muted">File</div><div className="truncate font-medium">{source.name}</div></div>
            {source.sheets.length > 1 && (
              <Field label="Sheet"><Select value={sheetIdx} onChange={(e) => { const i = Number(e.target.value); setSheetIdx(i); setHeaderRow(guessHeaderRow(source.sheets[i].rows)); }}>
                {source.sheets.map((s, i) => <option key={i} value={i}>{s.name} ({s.rows.length} rows)</option>)}</Select></Field>
            )}
            <Field label="Headings are in row"><Select value={headerRow} onChange={(e) => setHeaderRow(Number(e.target.value))}>
              {(sheet?.rows ?? []).slice(0, 10).map((r, i) => <option key={i} value={i}>{i + 1}: {r.filter(Boolean).slice(0, 3).join(", ").slice(0, 40) || "(empty)"}</option>)}</Select></Field>
            <Button variant="ghost" onClick={() => { setFile(null); setText(""); }}>Choose another file</Button>
          </div>
          {sheet?.truncated && <p role="note" className="text-xs text-amber">This sheet has more than 2,000 rows; only the first 2,000 are imported. Split the rest into another file.</p>}
          <div className="max-h-[22rem] overflow-y-auto rounded-xl border border-line">
            <table className="w-full text-left text-xs">
              <thead className="sticky top-0 bg-raised text-muted"><tr><th className="px-3 py-2 font-medium">Column in your file</th><th className="px-3 py-2 font-medium">Example</th><th className="px-3 py-2 font-medium">Use as</th></tr></thead>
              <tbody className="divide-y divide-line/70">
                {header.map((h, i) => (
                  <tr key={i} className={mapping[i] ? "" : "text-muted"}>
                    <td className="px-3 py-1.5 font-medium">{h || <span className="italic">column {i + 1}</span>}</td>
                    <td className="max-w-[12rem] truncate px-3 py-1.5" title={sample(i)}>{sample(i) || "—"}</td>
                    <td className="px-3 py-1.5">
                      <Select value={mapping[i] ?? ""} onChange={(e) => setTarget(i, (e.target.value || null) as ColumnTarget | null)} aria-label={`Use the column ${h || i + 1} as`} className="py-1 text-xs">
                        <option value="">Don't import</option>
                        {targets.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
                      </Select>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {!hasTitle ? <div role="alert" className="rounded-lg border border-amber/40 bg-amber/5 p-3 text-xs">Choose which column is the <strong>Title</strong>: every {n.one} needs one.</div>
            : parsed && <div className="rounded-lg border border-line p-3 text-xs"><strong className="text-text">{parsed.items.length}</strong> {parsed.items.length === 1 ? n.one : n.many.toLowerCase()} ready{parsed.skipped ? `, ${parsed.skipped} row(s) without a title skipped` : ""}. Only the columns set above are imported; everything else in the file is left out.</div>}
          <div className="flex justify-end gap-2"><Button variant="ghost" onClick={reset}>Cancel</Button><Button variant="primary" disabled={!hasTitle || !parsed?.items.length} busy={run.isPending} onClick={() => run.mutate()}>Import {parsed?.items.length || ""}</Button></div>
        </div>
      )}
    </Modal>
  );
}
