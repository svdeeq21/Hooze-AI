<!-- Generated from hooze/portal/feed.py (guide_markdown) with the real-estate preset. Each agency downloads its OWN copy from the
     portal (Properties -> Website), with its own categories, types and details and the real API address. Never put a key in this file. -->

# Sending the agency's listings to Hooze

Hooze AI answers this agency's customers on WhatsApp using its live property list. This guide is for the developer of the agency's website: send each listing to Hooze from your server, and the assistant and the agency's team see it straight away.

## 1. Your key

The agency gives you a key that starts with `hzl_`. Keep it on your server (an environment variable), never in a web page or app: anyone with it can change this agency's listings. Send it on every request:

```
Authorization: Bearer hzl_...
Content-Type: application/json
```

Check it works: `GET https://YOUR-HOOZE-API/v1/ingest/ping` answers `{"ok": true}` with the agency's name.

## 2. Send listings

`POST https://YOUR-HOOZE-API/v1/ingest/listings` with up to 200 listings per request. Send a listing when it is created or changes, or send all of them on a schedule (for example every night). Listings are matched by your `ref`: a new ref creates a listing, a known one updates it. A field you leave out keeps its value; send `null` to clear it.

```json
{
  "listings": [
    {
      "ref": "WEB-10293",
      "updated_at": "2026-12-06T10:15:00Z",
      "title": "4 Bedroom Semi-Detached Duplex with BQ",
      "description": "Newly built, fitted kitchen, 24-hour power.",
      "category": "rent",
      "type": "flat",
      "status": "available",
      "price": 185000000,
      "currency": "NGN",
      "price_period": "total",
      "location": "Lekki Phase 1",
      "city": "Lagos",
      "bedrooms": 4,
      "bathrooms": 3,
      "features": ["swimming pool", "bq"],
      "images": ["https://your-site.example/img/10293-1.jpg", "https://your-site.example/img/10293-2.jpg"],
      "url": "https://your-site.example/listings/10293"
    }
  ]
}
```

Add `?dry_run=true` to check a request without saving anything.

## 3. The fields

| Field | Required | What to send |
|---|---|---|
| `ref` | always | Your own unique id for the listing. It must never change. |
| `updated_at` | recommended | When the listing last changed on your site (ISO 8601 or unix seconds). Hooze ignores a copy older than the one it has. |
| `title` | new listings | Up to 300 characters. |
| `description` | | Plain text or HTML (tags are removed). |
| `category` | new listings | `rent`, `sale`, `shortlet`. |
| `type` | | `flat`, `duplex`, `terrace`, `detached`, `semi-detached`, `bungalow`, `penthouse`, `studio`, `mini-flat`, `land`, `office`, `shop`. Two words are fine: `semi-detached duplex`. |
| `status` | | `available` (default), `unavailable`, `reserved`, `sold`, `rented` or `archived`. |
| `price` | | In the main unit (naira, not kobo): `185000000`. `null` means price on request. |
| `currency` | | 3 letters, default `NGN`. |
| `price_period` | | `total` (a sale), `year`, `month`, `week` or `night`. |
| `location` | | The area or neighbourhood, e.g. `Lekki Phase 1`. |
| `city` | | e.g. `Lagos`. |
| `bedrooms` | | Bedrooms: a number. |
| `bathrooms` | | Bathrooms: a number. |
| `size_sqm` | | Size (sqm): a number. |
| `parking` | | Parking: text. |
| `payment_plan` | | Payment plan: text. |
| `furnishing` | | Furnishing: one of `furnished`, `semi-furnished`, `unfurnished`. |
| `title_document` | | Title: text. |
| `service_charge` | | Service charge: text. |
| `commission` | | Commission: text. Team only: never shown to customers. |
| `landlord_contact` | | Landlord contact: text. Team only: never shown to customers. |
| `features` | | A list, e.g. `["swimming pool", "bq"]`. |
| `images` | | Up to 20 `https://` links, first photo first. Hooze downloads and keeps its own copy, so the links must be public. |
| `videos` | | `https://` links to MP4 files under 16 MB. |
| `url` | | The listing's page on your site. |
| `internal_notes` | | For the agency's team only. Never shown to customers or the assistant. |

Details like bedrooms can go at the top level (as above) or inside `"attributes": {...}`.

## 4. Remove listings

- One listing: `DELETE https://YOUR-HOOZE-API/v1/ingest/listings/{ref}`, or send it with `"status": "archived"`.
- Everything that left your site: after sending all your listings, `POST https://YOUR-HOOZE-API/v1/ingest/listings/complete` with `{"refs": [every ref still on your site]}`. Listings that came from your site and aren't in the list are archived. Try it with `?dry_run=true` first. A list that would archive more than half of them (and more than 20) is refused with 409 unless you add `?force=true`: it usually means only one page of refs was sent. An empty list is always refused.

Nothing is ever deleted. An archived listing is hidden from customers; send it again to bring it back (after a `DELETE`, its `updated_at` must be later than the time of the `DELETE`, or leave `updated_at` out).

If the agency's team changes a listing's status in Hooze (for example marks it sold), Hooze keeps the team's status until the status on your website changes. The answer then carries a warning for that listing, so you can see why.

Photos are copied in the background after Hooze answers. A photo that can't be downloaded (not public, not https, not a photo, over 16 MB) is listed in the agency's delivery history. Fix it and send it under a new link (for example add `?v=2`).

## 5. Answers and errors

The answer lists every listing as `created`, `updated`, `unchanged`, `skipped` (older than Hooze's copy) or `failed` with the reason, plus warnings (for example an unknown field name). One bad listing does not stop the others.

| HTTP | Meaning |
|---|---|
| 200 | Done. Check each listing's `result`. |
| 400 | The body isn't valid JSON or has no `listings` list. |
| 401 | Missing, wrong or revoked key. |
| 403 | The agency's Hooze account is suspended. |
| 409 | An `Idempotency-Key` reused for a different request, a `complete` list that would archive most listings (see above), or the agency's assistant isn't set up for listings yet. |
| 413 | Too big: at most 200 listings or 5 MB per request. |
| 422 | Every listing in the request failed. |
| 429 | More than 60 requests a minute. Wait for the seconds in `Retry-After`. |
| 503 | Hooze is being updated. Try again in a few minutes. |

To retry safely after a network error, send an `Idempotency-Key` header (any unique string, e.g. a UUID) and reuse it for the retry: Hooze answers a repeat with the first result instead of doing the work twice.

The machine-readable schema is at `https://YOUR-HOOZE-API/v1/ingest/schema`.

## Examples

curl:

```bash
curl -X POST https://YOUR-HOOZE-API/v1/ingest/listings \
  -H "Authorization: Bearer $HOOZE_KEY" -H "Content-Type: application/json" \
  -d '{"listings": [{"ref": "WEB-1", "title": "2 Bedroom Flat", "category": "rent", "price": 3500000}]}'
```

PHP:

```php
$ch = curl_init('https://YOUR-HOOZE-API/v1/ingest/listings');
curl_setopt_array($ch, [CURLOPT_POST => true, CURLOPT_RETURNTRANSFER => true,
  CURLOPT_HTTPHEADER => ['Authorization: Bearer ' . getenv('HOOZE_KEY'), 'Content-Type: application/json'],
  CURLOPT_POSTFIELDS => json_encode(['listings' => $listings])]);
$result = json_decode(curl_exec($ch), true);
```

Node.js:

```js
const r = await fetch('https://YOUR-HOOZE-API/v1/ingest/listings', {
  method: 'POST',
  headers: { Authorization: `Bearer ${process.env.HOOZE_KEY}`, 'Content-Type': 'application/json' },
  body: JSON.stringify({ listings }),
});
const result = await r.json();
```
