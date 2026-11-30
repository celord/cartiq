# Where and in what form can the CABYS catalog be loaded?

Research for issue #10 (map #1). Checked 2026-11-29 with read-only requests to public endpoints; no logins.

## Short answer

Load the **CABYS Category** reference table from the **BCCR-published Excel file** (full catalog, 20,506 codes, ~2.8 MB). Use **Hacienda's public API** only for ad-hoc lookups (`GET https://api.hacienda.go.cr/fe/cabys?codigo=<13 digits>`), not for bulk loading: it is rate-limited and has no list-all endpoint.

## Sources

| Source | Owner | Form |
|---|---|---|
| Catalog file: `https://www.bccr.fi.cr/content/dam/bccr/bccr-espanol/noticias/2025/2025-04-01-catalogo-de-bienes-servicios-1.xlsx` | BCCR (with Hacienda) | `.xlsx`, 2,835,662 bytes, `Last-Modified: 2026-06-06` |
| Announcement CP-BCCR-015-2025 (links the file): `https://www.bccr.fi.cr/cr/es/noticias/listado-de-noticias/2025/actualizacion-del-catalogo-de-bienes-y-servicios-cabys-2025.html` | BCCR + Hacienda | HTML news page |
| API docs: `https://api.hacienda.go.cr/docs/` | Hacienda | HTML; endpoint `https://api.hacienda.go.cr/fe/cabys` |

- The BCCR developed CABYS with Hacienda; BCCR publishes the catalog, Hacienda serves it through its API (announcement, above).
- The old landing page (`bccr.fi.cr/indicadores-economicos/catálogo-de-bienes-y-servicios`) now returns 404: BCCR relaunched its site in Aug 2026 and moved URLs. The announcement page is the stable pointer to the file; its file path embeds `2025-04-01` but the **file content changed in place after that date** (see "Change frequency").
- No CSV/JSON bulk download was found. The file is an Excel workbook with presentation sheets (see below).

## Current version

- "Cabys 2025", published 2025-04-01 (announcement). Transition with the 2023 version ended 2025-06-01; since then only 2025 codes are accepted by Hacienda (announcement).
- A correspondence table 2023→2025 is published alongside: `.../2025/2025-04-01-equivalencias-entre-clasificaciones-1.xlsx`.
- I found no newer named version (e.g. "2026") on BCCR pages or in web search. But the workbook's metadata says modified 2026-05-28 and its change log has entries up to 2026-06-01, so the file is revised under the same "2025" name.

## File layout (verified by parsing the downloaded xlsx)

Sheets: `Catálogo` (the data), `Modificación Cabys` and `Cambios` (change logs), `Útiles escolares` (128 codes, school supplies list), plus a stray `FuzzyLookup_AddIn_Undo_Sheet` (junk). Row 1 of `Catálogo` is empty; row 2 is the header; data starts row 3.

`Catálogo` has 21 columns: `Categoría 1..9` each followed by `Descripción (categoría N)` (18 columns), then `Impuesto`, `Nota explicativa 1. Incluye`, `Nota explicativa 2. Excluye`.

- **20,506 data rows, 20,506 unique 13-digit codes.**
- Every row is flattened: all nine ancestors' codes and Spanish descriptions are repeated on every row.

## Hierarchy encoding

The 13-digit code is a **prefix hierarchy**; each level's code is a prefix of the next. Level code lengths, identical for all 20,506 rows:

| Level | Code length | Example (café tostado molido, `2391102010200`) |
|---|---|---|
| 1 | 1 | `2` Productos alimenticios, bebidas y tabaco; textiles, prendas de vestir y productos de cuero |
| 2 | 2 | `23` Productos de molinería, almidones y productos derivados del almidón; productos alimenticios, n.c.p. |
| 3 | 3 | `239` Productos alimenticios, n.c.p. |
| 4 | 4 | `2391` Café y té |
| 5 | 5 | `23911` Café descafeinado o tostado |
| 6 | 7 | `2391102` Café tostado |
| 7 | 9 | `239110201` Café tostado, sin descafeinar |
| 8 | 11 | `23911020102` Café tostado, sin descafeinar, molido |
| 9 | 13 | `2391102010200` Café tostado, sin descafeinar, molido (the leaf = the Invoice Line's CABYS code) |

Prefix consistency (level 9 starts with level 8's code, which starts with level 7's) held for all rows. Levels are not uniformly 1 digit apart (5→7→9→11→13), so derive ancestors by the table above, not by `code[:n]` for n=1..8.

Note: the task brief speaks of "categories 1–8"; the file has **9** levels, where level 9 is the 13-digit leaf itself. The API's `categorias` array has **8** entries (levels 1–8, top-down) plus `codigo`/`descripcion` for the leaf.

## Tax rate field

- File: `Impuesto` column, **inconsistently typed**: `0.13` (9,259), `0.02` (4,878), `0.04` (4,618), `Exento` (885), `0.01` (810), `13%` (32), `1%` (21), `na` (3: codes `9020000000000`, `9030000000000`, `9090000000000`). Normalize on load (`13%`→0.13, `Exento`→0 flagged exempt, `na`→NULL). Rates are 0.01/0.02/0.04/0.13 fractions, i.e. Costa Rica IVA tiers.
- API: `impuesto` is an integer percent (`1`, `13`). Verified below.
- This is the rate Hacienda attaches to the code; the Invoice XML's own tax lines remain the source of truth for what was charged.

## API (verified)

Per the docs: `GET /fe/cabys?codigo=<13 digits>` or `?q=<text, min 3 chars>` with optional `top=<n>`. Errors: 400 bad/missing param, 404, 429 rate limit. Limits: burst 20 req/s over 5 s (max 100), sustained 10 req/s over 120 s (max 1200); breach blocks the IP for 10 min. Recommends local caching.

Observed:

- `?codigo=2391102010200` → JSON array with one object `{categorias: [8 strings], codigo, descripcion: "Café tostado, sin descafeinar, molido", impuesto: 1}`.
- `?codigo=3466100019900` → `{... "Insecticidas, fungicidas, herbicidas y desinfectantes" ..., descripcion: "Insecticida en pastilla o vela, que actúa por combustión, n.c.p.", impuesto: 13}`.
- Both match the xlsx rows exactly (tax 0.01 and 0.13).
- `?codigo=2391102010` (a prefix) returns all matching leaf codes (array); an unknown 13-digit code returns `[]` (HTTP 200, not 404).
- `?q=leche` → object `{total: 88, cantidad: 88, cabys: [{codigo, descripcion, categorias, impuesto, uri, estado}]}`; `top=3` limits `cantidad` to 3 but `total` stays 88. `q` is a full-text search, so no way to enumerate everything except by many queries (not recommended).
- Response is JSON, no auth, `access-control-allow-origin: *`. The `categorias` array carries Spanish text only; level *codes* are not returned (derive from `codigo` prefixes using the table above).
- The API's `estado` field was empty in all samples; I did not determine what values it takes (likely marks eliminated codes). It does not appear to be a documented field.

## Descriptions

Spanish only, one description per level (and the leaf), plus optional free-text notes `Nota explicativa 1. Incluye` (803 rows) and `2. Excluye` (48 rows).

## Change frequency

- First published 2020; versions 2020/2023/2025 (announcement: "se publicó por primera vez en el año 2020"; 2023 and 2025 named in the transition notice).
- Change-log sheets record per-code changes: `Cambios` (1,708 entries) and `Modificación Cabys` (2,076 entries); in `Modificación Cabys` the change types are `Porcentaje de IVA` (876), `Código` (834), `Descripción` (366). Entries include creation and elimination dates; 301 entries carry an elimination date. Latest creation/effective date in the log: 2026-06-01.
- So expect roughly one named version every 1–2 years **plus silent in-place corrections** to the same file. Codes are eliminated rather than reused, so an Invoice Line may carry a code absent from the current file (older invoices, 2023 codes).

## Size

- xlsx: 2.8 MB (≈19 MB of sheet XML, 3.4 MB shared strings), 20,506 codes. After normalizing to one row per code with only own-level data (and hierarchy in a separate small table of ~ distinct ancestor codes), it is tiny; trivially loadable in one transaction.
- API single-code response: ~570 bytes.

## Licence / usage terms

- **No licence statement was found** for the catalog file or in the announcement (checked the announcement page and BCCR's "Política de uso de datos", which covers personal data and cookies, not reuse of published data).
- The API documentation states usage/rate limits only (above), not reuse terms. Both are public government data published for use by electronic-invoice issuers; Hacienda even mandates the code on invoices. For a personal single-user project, local use is clearly within the intent; redistribution rights are unspecified. Contacts named by the sources: `atencionalciudadano@bccr.fi.cr` (BCCR, catalog usage) and `facturati@hacienda.go.cr` (API).

## Implications for the data model (#6)

- Load key: 13-digit leaf `codigo` (text, not integer: leading zeros occur, e.g. `0111100000100`).
- Store per code: code, Spanish description, tax rate (normalized), level codes/descriptions (or a self-referencing parent table keyed by prefix lengths 1,2,3,4,5,7,9,11), optional notes, `loaded_version` / `loaded_at`.
- Refresh: re-download the xlsx and upsert; never delete codes referenced by Invoice Lines (mark retired). Re-check roughly quarterly or when an Invoice Line's code is missing.
- Fallback for a code missing from the table: call the API for that one code, then cache.

## Open questions

- Meaning of the API's `estado` field.
- Whether the xlsx URL stays stable after a future version (file name encodes a date, and BCCR moved URLs in Aug 2026).
- Explicit reuse licence (none published that I found).
