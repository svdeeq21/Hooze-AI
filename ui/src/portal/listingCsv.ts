// A spreadsheet (saved as CSV) -> listings for POST /v1/portal/listings/bulk. Columns are matched by name in any order.
// Rows with a `ref` that already exists UPDATE that listing (only the columns present); others are created. Nothing is deleted.
import { parseAmount, parseCsv } from "../lib/csvImport";
import type { Attribute, ListingInput, ListingStatus } from "./api";

const COLS: Record<string, string[]> = {
  ref: ["ref", "reference", "code", "listing id", "property id", "id"],
  title: ["title", "name", "property", "listing"],
  description: ["description", "desc", "about", "summary", "details"],
  category: ["category", "purpose", "for", "listing type", "rent/sale"],
  item_type: ["type", "property type", "item type", "kind"],
  status: ["status", "availability"],
  price: ["price", "amount", "rent", "cost", "price (ngn)", "price ngn"],
  price_period: ["period", "price period", "per", "billing", "payment period"],
  location: ["location", "area", "neighbourhood", "neighborhood", "address"],
  city: ["city", "state", "town"],
  features: ["features", "amenities", "facilities"],
  media: ["photos", "images", "pictures", "media", "videos", "photo", "image"],
  url: ["link", "url", "website", "tour", "virtual tour"],
  internal_notes: ["internal notes", "internal", "private notes", "notes"],
};
const STATUS: Record<string, ListingStatus> = {
  available: "available", "for sale": "available", "to let": "available", vacant: "available", reserved: "reserved", "under offer": "reserved",
  sold: "sold", rented: "rented", let: "rented", taken: "unavailable", unavailable: "unavailable", "off market": "unavailable", archived: "archived",
};
const PERIOD: Record<string, ListingInput["price_period"]> = {
  year: "year", yearly: "year", annual: "year", annually: "year", "per year": "year", "per annum": "year", pa: "year", "p.a": "year", "p.a.": "year",
  month: "month", monthly: "month", "per month": "month", week: "week", weekly: "week", night: "night", nightly: "night", "per night": "night",
  total: "total", outright: "total", once: "total",
};
const norm = (s: string) => s.trim().toLowerCase().replace(/[_-]+/g, " ").replace(/\s+/g, " ");

export interface ListingImport { items: ListingInput[]; skipped: number; used: string[]; ignored: string[] }

export function rowsToListings(rows: string[][], opts: { categories: string[]; attributes: Attribute[]; currency: string }): ListingImport {
  if (rows.length < 2) return { items: [], skipped: 0, used: [], ignored: [] };
  const header = rows[0].map(norm);
  const col: Record<string, number> = {};
  for (const [field, names] of Object.entries(COLS)) {
    const i = header.findIndex((h) => names.includes(h));
    if (i >= 0 && !Object.values(col).includes(i)) col[field] = i;
  }
  const attrCol: Record<string, number> = {};
  for (const a of opts.attributes) {
    const i = header.findIndex((h, j) => !Object.values(col).includes(j) && (h === norm(a.name) || h === norm(a.label)));
    if (i >= 0) attrCol[a.name] = i;
  }
  const usedIdx = new Set([...Object.values(col), ...Object.values(attrCol)]);
  const items: ListingInput[] = [];
  let skipped = 0;
  for (const r of rows.slice(1)) {
    const cell = (f: string) => (col[f] !== undefined ? (r[col[f]] ?? "").trim() : "");
    const title = cell("title");
    if (!title) { skipped++; continue; }
    const it: ListingInput = { title, currency: opts.currency };
    if (cell("ref")) it.ref = cell("ref");
    if (col.description !== undefined) it.description = cell("description");
    const cat = norm(cell("category"));
    const catKey = cat.replace(/\s/g, "");                                          // "short let" -> "shortlet"
    if (cat) it.category = opts.categories.find((c) => catKey === c || catKey.includes(c)) ?? cat;      // the agency's own categories first; else as typed
    if (cell("item_type")) it.item_type = norm(cell("item_type"));
    const st = STATUS[norm(cell("status"))];
    if (st) it.status = st;
    if (col.price !== undefined) { const amt = parseAmount(cell("price")); it.price_minor = amt == null ? null : amt * 100; }
    const per = PERIOD[norm(cell("price_period")).replace(/^\//, "")];
    if (per) it.price_period = per;
    if (col.location !== undefined) it.location = cell("location") || null;
    if (col.city !== undefined) it.city = cell("city") || null;
    if (col.features !== undefined) it.features = cell("features").split(/[;|,]/).map((x) => norm(x)).filter(Boolean);
    if (col.media !== undefined) it.media = cell("media").split(/[\s;|,]+/).filter((u) => /^https?:\/\//.test(u)).map((url) => ({ type: /\.(mp4|mov|webm)(\?|$)/i.test(url) ? "video" : "image", url }));
    if (col.url !== undefined) it.url = cell("url") || null;
    if (col.internal_notes !== undefined) it.internal_notes = cell("internal_notes") || null;
    const attrs: Record<string, string | number | boolean | null> = {};
    for (const a of opts.attributes) {
      if (attrCol[a.name] === undefined) continue;
      const v = (r[attrCol[a.name]] ?? "").trim();
      if (!v) continue;
      attrs[a.name] = a.type === "number" && /^-?\d+(\.\d+)?$/.test(v.replace(/,/g, "")) ? Number(v.replace(/,/g, "")) : a.type === "bool" ? /^(y|yes|true|1)$/i.test(v) : v;
    }
    if (Object.keys(attrs).length) it.attributes = attrs;
    items.push(it);
  }
  return { items, skipped, used: header.filter((_, i) => usedIdx.has(i)), ignored: header.filter((h, i) => h && !usedIdx.has(i)) };
}

export const parseListingCsv = (text: string, opts: Parameters<typeof rowsToListings>[1]) => rowsToListings(parseCsv(text), opts);

export const LISTING_CSV_TEMPLATE = "ref,title,category,type,status,price,period,location,city,bedrooms,bathrooms,parking,features,photos,link,internal notes\n"
  + "LK-301,\"3-Bed Flat, Admiralty Road\",rent,flat,available,4500000,year,Lekki Phase 1,Lagos,3,3,2 cars,pool;gym,https://example.com/photo1.jpg,,Landlord: Mr X\n";
