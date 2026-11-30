# How can PriceSmart CR's catalog be queried? (ticket #4)

Researched 2026-11-29/30 against the live public site `https://www.pricesmart.com/es-CR`.
All HTTP was read-only, anonymous (no login, no cookies sent), a handful of requests.

## Short answer

pricesmart.com is a **Nuxt 2 / Vue Storefront (Alokai) storefront on commercetools**, with **Bloomreach** for CMS (brXM) and for **search (Bloomreach Discovery)**. The browser talks only to the site's own middleware at `/api/<integration>/<method>` (POST, JSON body = array of method args). The usable endpoint for Catalog Products is:

`POST https://www.pricesmart.com/api/br_discovery/getProductsByKeyword`

It is anonymous, needs no cookie, and returns `pid` (item number), `title` and `price_CR` for a keyword **or** an item number. It is undocumented and its request shape is copied from the site's own JS, so it can change without notice.

## Evidence for the platform (each from the site's own served files)

- Homepage HTML: `window.__NUXT__`, `/_nuxt/*.js` bundles (Nuxt 2); `middlewareUrl:"/api/"` in the Nuxt runtime config.
- Bundle `54e12a4.modern.js`: the Vue Storefront client posts to `/<integration>/<method>` under `middlewareUrl`.
- Bundle `bdf5147.modern.js` (`useProduct`): methods `commercetoolsKeywordSearch`, `commercetoolsCategorySearch`, `getProductsWhere` (commercetools), and constants `SEARCH_ENGINE_COMMERCETOOLS="commercetools"`, `SEARCH_ENGINE_DISCOVERY="discovery"`, `BR_DISCOVERY_*`. A global config key picks the search-engine priority (Discovery first, commercetools as fallback).
- Images/CMS served from `pricesmart.bloomreach.io/delivery/...`; image CDN `d31f1ehqijlcua.cloudfront.net`; Cloudflare in front (`server: cloudflare`, `__cf_bm` cookie).
- Integrations observed in browser network traffic: `ct/getCategory`, `ct/isGuest`, `br_discovery/getProductsByKeyword`, `br_discovery/getProductsSuggestionByKeyword`.

## Endpoints

### Search + item-number lookup (works, verified)

`POST /api/br_discovery/getProductsByKeyword`, `Content-Type: application/json`, body is a **one-element array** containing a Bloomreach Discovery search request. Response is the Bloomreach Discovery search response (`response.numFound`, `response.docs[]`, `facet_counts`, `category_map`, ...).

Required fields (verified by removal; `view_id` is optional):

| field | value |
|---|---|
| `q` | keyword, **or an item number** (`"389596"` returned exactly that product), or `"*"` with `fq` |
| `rows`, `start` | paging |
| `account_id` | `"7024"` (public, in the browser request) |
| `auth_key` | `"ev7libhybjg5h1d1"` (public Discovery client key sent by every browser; a wrong key gives HTTP 400) |
| `domain_key` | `"pricesmart_bloomreach_io_es"` (the `_es` domain = Spanish catalog; English catalog domain not checked) |
| `search_type` | `"keyword"` (site also uses `category`, `bestseller`) |
| `request_id`, `url`, `ref_url` | tracking fields; any string/number accepted |
| `fl` | comma list of fields to return |
| `view_id` | `"CR"` (the site sends it; omitting it returned the same result) |

Useful `fl` fields: `pid, title, brand, slug, skuid, master_sku, currency, fractionDigits, price_CR, availability_CR, inventory_CR, sold_by_weight_CR, weight_CR, price_per_uom_CR, uom_description_CR, saving_amount_CR, original_price_without_saving_CR, promoid_CR`. Filtering by item number also works via `"fq":["pid:\"389596\""]` with `q:"*"`.

### Product detail
No separate detail endpoint was needed: item-number lookup through the same endpoint returns the full doc. The site's commercetools path (`POST /api/ct/...`, e.g. `getProductsWhere` with `filters: key:"<pid>"`) exists but returned HTTP 500 for my empty/guessed arguments and I did not pursue it (argument shape unknown; Discovery is the primary engine). Product page URL pattern: `/es-cr/producto/<slug>` is not verified; `slug` is returned in each doc.

## Field mapping to Catalog Product

- name: `title`
- item number: `pid` (equals `master_sku` and `variants[0].skuid` in every doc seen, e.g. `389596`). Whether this equals the item code printed on the Factura Electrónica XML was **not verified** (no invoice sample in this ticket).
- price: `price_CR` as an **integer in minor units**: `999500` with `fractionDigits: 2` is **₡9,995.00** (consistent with the site's price filters, e.g. "Menos de ₡12 999,00"; I did not see the rendered card price because it displays after a club is chosen). `currency: "CRC"`. The plain `price` field was `0` for every doc, ignore it.

## Auth, cookies, region/club, rate limits

- **Auth:** none for catalog reads. The `auth_key` is a public client key embedded in every browser request, not a secret login. No account or membership needed.
- **Cookies:** none required. A curl with no cookies and no User-Agent returned 200. Cloudflare sets `__cf_bm` (bot-management) but nothing was needed to replay it. Cloudflare could still challenge aggressive or datacenter traffic.
- **Region:** carried by the request, not a cookie: `domain_key` (language) and `view_id: "CR"`; price fields are suffixed `_CR`. Other countries use other suffixes (`es-GT`, `es-PA`, etc. exist as sibling sites).
- **Club selection:** the site stores the chosen club in cookies `vsf-selected-club` and `vsf-provider-club-id`, and bundle code builds `<country>_<clubId>` keys (e.g. `CR_<id>`) for per-club values. Club-level price/inventory field names were **not** verified; `price_CR` is the country-level price and `inventory_CR` the country-level stock flag. Whether prices differ per club remains open.
- **Rate limits:** no `RateLimit`/`Retry-After` headers seen; 6 back-to-back requests all returned 200. No limit was probed beyond that (deliberately light). `robots.txt` has `Disallow: /` as the default for unlisted crawlers and disallows `/*?fq=`; `/api/` is not listed explicitly. Treat this as a terms-of-use/fragility risk for a personal tool: cache results, throttle, identify clearly, and expect breakage.

## Minimal working request

```sh
curl -sS -X POST https://www.pricesmart.com/api/br_discovery/getProductsByKeyword \
  -H 'content-type: application/json' \
  --data '[{"q":"arroz","rows":3,"start":0,
    "account_id":"7024","auth_key":"ev7libhybjg5h1d1",
    "domain_key":"pricesmart_bloomreach_io_es","search_type":"keyword",
    "request_id":1,"url":"https://www.pricesmart.com/es-cr/busqueda",
    "ref_url":"https://www.pricesmart.com/es-CR","view_id":"CR",
    "fl":"pid,title,price_CR,currency,fractionDigits"}]'
```

Observed response (trimmed): `response.numFound = 11`, first doc
`{"pid":"389596","title":"Member's Selection Arroz Jazmín Tailandés de Grano Largo 9.07 kg / 20 lb ","price_CR":999500,"currency":"CRC","fractionDigits":2}`. Item-number lookup: same call with `"q":"389596"` returns 1 doc.

## Open questions / risks

1. Do invoice item codes equal `pid`? Needs a real Factura Electrónica sample.
2. Per-club price/stock field names and whether CR prices vary by club.
3. `auth_key`/field names are scraped from the front end and may rotate; re-derive from the `br_discovery/getProductsByKeyword` browser request if it starts returning 400.
4. Terms of use / bot policy: not reviewed beyond `robots.txt`.
5. English-catalog `domain_key` and the commercetools `/api/ct/*` argument shapes are unverified.
