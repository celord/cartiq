# Research #5 — How does Walmart CR's VTEX search map an Invoice Line to a Catalog Product?

Part of #1. Probed 2026-11-29 against the public, unauthenticated storefront with read-only requests, using one reference product (Leche Dos Pinos Delactomy 946 ml). Everything below is an observed behaviour of the live API, not documented contract. Source for each claim is the response of the request shown; the VTEX docs describe the REST endpoints but not the Walmart-specific `vtex.search-graphql` behaviour.

## Short answer

- **Yes, a Catalog Product can be found by EAN, SKU id, product id or RefId — but only via the free-text slot.** In GraphQL, `products(query: <code>, map: "ft")` matches EAN, RefId, SKU id (`itemId`) and productId. There is no exact-match filter in GraphQL: `map` values like `ean` / `alternateIds_Ean` / `skuId` are **not** applied as filters (a bogus value falls back to fuzzy text results), and `selectedFacets` keys (`ean`, `alternateIds_Ean`, `alternateIds_RefId`, `skuId`, `productId`) all returned 0 results.
- **Exact lookups exist in the public REST catalog API** (`/api/catalog_system/pub/...`): `fq=alternateIds_Ean:`, `fq=alternateIds_RefId:`, `fq=skuId:`, `fq=productId:`, plus `sku/stockkeepingunitbyean/{ean}` and `sku/stockkeepingunitbyalternateId/{refId}`. These are the right tools for the Matcher.
- **CABYS is not exposed anywhere** in the catalog (no field in GraphQL, REST product, or specification names). It cannot be used to match against Walmart; use it only as a category signal on our side.
- Fuzzy text search by description works as a last-resort fallback but returns ranked candidates, not a single match.

## Identifying fields (Catalog Product)

| Field | Where | Example | Notes |
|---|---|---|---|
| `productId` | GraphQL `products[].productId`, REST `productId` | `4011895` | Product level (a product has ≥1 SKU) |
| `items[].itemId` | GraphQL; REST `items[].itemId` | `4315` | SKU id. REST `stockkeepingunitbyid/4315` returned 404, so use `fq=skuId:4315` instead |
| `items[].ean` | GraphQL/REST | `7441001698644` | Barcode as stored; **leading zeros are significant** (see below) |
| `items[].referenceId[]{Key,Value}` | GraphQL/REST | `RefId = 000000000070568255-UN` | Walmart internal item code: 18 digits, zero-padded, `-UN` suffix |
| `productReference` / `productReferenceCode` | GraphQL (`productReference`), REST | same as RefId | Product-level copy of the RefId |
| `linkText` | GraphQL/REST | `leche-dos-pinos-…-946-ml` | URL slug |
| `brand`, `categoryId`, `categories`, specs (`Tamaño…`, `Medida de peso`) | both | | Useful for text-fallback disambiguation |

Seller/price: `items[].sellers[].commertialOffer { Price ListPrice AvailableQuantity }` (spelling `commertialOffer` is VTEX's).

## What matches what (GraphQL `products`, `map:"ft"`)

| Query string | Result |
|---|---|
| exact EAN `7441001698644` | the product ✔ |
| RefId `000000000070568255-UN` (any case) | the product ✔ |
| RefId without `-UN` (`000000000070568255`) | the product ✔ |
| RefId stripped of zeros (`70568255`) | no result ✘ |
| `itemId` `4315` / `productId` `4011895` | the product ✔ (same slot, so ids can collide with other numeric text — verify) |
| EAN with wrong last digit | `[]` |
| EAN **prefix** (`744100169864`, 11 digits, 8 digits) | **still matches** (and 8 digits matches 5 products) — prefix matching, so never trust a hit without comparing `items[].ean` to the invoice EAN exactly |
| EAN suffix `1698644` | matched an unrelated product |
| 13-digit EAN with a leading 0 (`0037000775836`) | matches; **stripped 12-digit form (`037000775836`) and 11-digit form do not** |
| CABYS `2202900000000` | `[]` |
| description `LECHE DP DELACTOMY 946ML` | 5 ranked candidates, correct product first |

Leading-zero rule: Walmart stores UPC-A as 13 digits with a leading zero (`0037000775836`). Invoice barcodes may be 8/12/13/14 digits, so the Matcher should left-pad the invoice EAN to 13 digits (and try 14) before querying, then verify exact equality on `items[].ean`.

## Minimal working requests

GraphQL endpoint: `POST https://www.walmart.co.cr/_v/public/graphql/v1`, `Content-Type: application/json`. Introspection is blocked (`GraphQL validation failed`), so the query shape below (from `~/gql.py`) must be followed. Header `Origin`/`Referer`/`User-Agent` as browser worked; not verified whether they are required. Note `@context(provider: "vtex.search-graphql")` is mandatory.

```sh
# by EAN / RefId / SKU / productId  (free-text slot)
curl -s -X POST https://www.walmart.co.cr/_v/public/graphql/v1 \
  -H 'content-type: application/json' -H 'user-agent: Mozilla/5.0' \
  -H 'origin: https://www.walmart.co.cr' -H 'referer: https://www.walmart.co.cr/' \
  -d '{"query":"query($q:String){ products(query:$q,map:\"ft\",from:0,to:4) @context(provider:\"vtex.search-graphql\"){ productId productName productReference brand categories items{ itemId ean referenceId{Key Value} sellers{sellerId commertialOffer{Price ListPrice AvailableQuantity}} } } }","variables":{"q":"7441001698644"}}'
```

Description fallback: same request with `"q":"leche dos pinos deslactosada 946"` — returns up to `to-from+1` ranked candidates.

REST exact lookups (all `GET`, no auth, JSON):

```sh
B=https://www.walmart.co.cr/api/catalog_system/pub
curl -s "$B/products/search?fq=alternateIds_Ean:7441001698644"                  # product(s) by EAN
curl -s "$B/products/search?fq=alternateIds_RefId:000000000070568255-UN"        # by RefId
curl -s "$B/products/search?fq=skuId:4315"                                      # by SKU id
curl -s "$B/products/search?fq=productId:4011895"                               # by product id
curl -s "$B/sku/stockkeepingunitbyean/7441001698644"                            # SKU object (Id, ProductId, …)
curl -s "$B/sku/stockkeepingunitbyalternateId/000000000070568255-UN"            # SKU by RefId
curl -s "$B/sku/stockkeepingunitidbyrefid/000000000070568255-UN"                # → "4315"
```

Not working: REST `?ft=<ean>` → `[]`; `stockkeepingunitbyid/4315` → 404; `stockkeepingunitidbyean` → 404; `/api/catalog/pvt/...` → 401 (private). The Intelligent Search REST endpoint also works unauthenticated: `GET /_v/api/intelligent-search/product_search?query=7441001698644&count=1`.

## Pagination

- GraphQL `products` / `productSearch`: `from`/`to` are inclusive offsets. Window of **100 items works, 101 errors**. Total `recordsFiltered` is returned by `productSearch` (e.g. 37,692 for "leche", 0 results for an unknown EAN).
- Reachable depth is capped by a page index: with window 10, `from=490..499` works, `from=500` errors (`Request failed with status code 400`, extension code `INTERNAL_SERVER_ERROR`); with window 100, `4800–4899` and `4900–4999` work, `4999–5098` errors. Practical ceiling ≈ **5,000 results per query**, so full-catalog crawling needs many narrower queries (by category/brand), not deep paging. Matching by code needs only 1–5 results.
- REST `products/search`: `_to` − `_from` ≤ 50 (`_to` > 50 → 400 "Parameter _to can't be greater than 50"); HTTP 206 with `resources: 0-49/539` header gives the total; offsets ≥ 2500 return empty (VTEX documents the 2,500 cap).

## Rate limits

No limit hit: 40 sequential GraphQL requests (≈0.63 s each, ≈25 s total) all returned 200; no `RateLimit-*`/`Retry-After` headers appear in responses. Responses carry `cache-control: no-cache`, served via CDN (Akamai/CloudFront headers present), `x-vtex-etag-control: max-age=120`. Unknown whether bursts are throttled or WAF-blocked; I did not stress it. Recommendation: serial requests, ≤ 1–2/s, cache Catalog Products by `itemId`, and back off on 429/403.

## Implications for the Walmart Product Matcher

1. **Invoice-line codes**: Costa Rican invoice lines carry a CABYS code (13 digits, tax category — not a product identifier) and a commercial code (`Codigo`, with `Tipo` e.g. `04` internal/`01` vendor — to be confirmed on a real Walmart XML). The Walmart commercial code is plausibly the Walmart RefId (18-digit zero-padded) — **needs checking against a real invoice**; if it is the RefId, `fq=alternateIds_RefId` gives an exact, deterministic match. The RefId in a XML may omit `-UN` and/or leading zeros: the free-text slot tolerates a missing `-UN`, but not stripped zeros, so pad to 18 digits.
2. **Match order**: (a) RefId from the commercial code → exact REST lookup; (b) EAN if the line carries one (normalise to 13 digits, exact REST `alternateIds_Ean`); (c) text search on description with `from=0,to=4`, scored against name/brand/size → Product Match with low confidence for review.
3. **Never trust a GraphQL free-text hit blindly**: prefix matching on numeric strings means the result's `items[].ean` / RefId must be compared exactly.
4. **CABYS** cannot be matched to the catalog; keep it on the Invoice Line only (a category prior at best).
5. Open questions for later tickets: what codes real Walmart XMLs carry; whether PriceSmart CR has a similar API; Store-specific allowlist (`_allowlist` property lists store ids — product availability varies by store).
