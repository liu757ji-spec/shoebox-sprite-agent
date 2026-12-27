# 🧦 Shoebox — the receipt agent that lives in your Sprite

A personal agent for Fly.io Hack-mas 2026. It watches a Box folder full of
receipt and invoice exports (Etsy, Shopify, card statements — the digital
shoebox every solo seller actually has), reconciles them, and writes the
report back to Box: totals by category and vendor, duplicates caught across
exports, outliers flagged, unreadable rows counted instead of silently
dropped.

**Why a Sprite?** The agent needs to read financial files, so the worst place
for a Box token is on the machine doing the reading. Shoebox holds **zero raw
keys**: it discovers the Box connector through the Sprites gateway
(`GET /v1/gateway/list`, no `Authorization` header — the gateway identifies
the calling Sprite) and every Box call goes through
`<gateway_base_url>/2.0/...`. The Sprite sleeps between syncs and wakes on
HTTP, so keeping it around costs roughly nothing.

## Run it

```bash
python3 app.py            # http://localhost:8080
python3 -m unittest -v    # 3 tests, stdlib only, no dependencies
```

- `GET /` — the reconciliation report (Box data when the connector is
  attached, bundled sample exports otherwise, so the demo never dead-ends)
- `GET /connected` — connector proof: gateway found, Box attached,
  `raw_keys_on_machine: 0`
- `POST /sync` — rebuild the report and upload it back to Box as
  `shoebox-report-<date>.html`

## On a Sprite

1. Create a Sprite on the Fly.io Free plan and copy this folder in.
2. In the Fly dashboard, add the **Box** connector and grant this Sprite
   access (read + upload). Optionally set `SHOEBOX_BOX_FOLDER` to the folder
   id holding your exports; default is the Box root.
3. Register the service so the Sprite wakes on HTTP:
   `sprite-env services create --http-port 8080` (or your Sprite's equivalent),
   then run `python3 app.py`.
4. Open `/connected` to verify the connector, `/` for the report,
   `POST /sync` to file it back into Box.

## How reconciliation works

- Flexible headers: `amount/total/price`, `date/transaction_date`,
  `vendor/merchant/store`, `category/type` — exports from different platforms
  merge without a mapping step.
- Every receipt gets a fingerprint (`date|vendor|amount`); the same charge
  appearing in both a marketplace export and a card statement is counted
  once and reported as an excluded duplicate.
- Amounts are `Decimal`, never floats. Outliers (≥8× the median receipt)
  and unparseable rows are surfaced, not hidden.

Built during Hack-mas (Dec 26, 2026 – Jan 1, 2027) with AI assistance, as the
rules allow. MIT licensed.
