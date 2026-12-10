# 3. Notas de Crédito reduce spending through line-level credit allocation

Date: 2026-12-10
Status: Accepted
Decided in: [#46](https://github.com/celord/cartiq/issues/46) (child of map [#35](https://github.com/celord/cartiq/issues/35)); research in [#37](https://github.com/celord/cartiq/issues/37) (`docs/research/nota-de-credito.md`)

## Context

The parser drops every `NotaCreditoElectronica` (`IGNORED_DOCUMENTS`), so refunds and returns
still count as spending. A Nota de Crédito reuses the Factura's line and summary elements.
Its amounts are positive, and its required `InformacionReferencia` (1..10) carries the
referenced invoice's Clave (or consecutivo) in `Numero`. One credit note can reference several
invoices, and one invoice can receive several partial credit notes. `Codigo`/`Razon` are
unreliable, and the enums are open. Real PriceSmart credit-note lines carry the same CABYS and
item-number-prefixed `Detalle` as the invoice lines they credit. ADR-0001 notes that Ignored
lines and credit notes are two answers to "net spend per line". Re-ingestion deletes and
reinserts Invoice Lines.

## Decision

### Allocation

- **Line level with an invoice-level fallback.** Each credit-note line is matched to a line on
  the referenced invoice by CABYS plus the commercial code or the description's item number.
  When several invoice lines tie, credits fill them in line order up to each line's
  `line_total`. A remainder becomes an **Unallocated credit** on the invoice, so totals are
  never overstated.
- **Linking uses `Numero` alone**: match `invoice.clave`, then the consecutivo, whatever
  `TipoDoc`/`TipoDocIR` says. `Codigo`/`Razon` are display-only, and unknown codes never fail.

### Storage

- A credit note is an `invoice` row with `document_type = 'NotaCreditoElectronica'` and its own
  `invoice_line` rows, reusing the parser (both v4.3 `TipoDoc`/`FechaEmision` and v4.4
  `TipoDocIR`/`FechaEmisionIR`), ingestion, owner scoping and `get_invoice`.
- `credit_reference(credit_clave, invoice_clave)` and
  `line_credit(credit_clave, credit_line, invoice_clave, invoice_line, amount)` are keyed by
  Clave, so they survive re-ingesting either document. Allocations are recomputed whenever a
  credit note or a referenced invoice is ingested.
- One shared SQL predicate excludes credit-note rows from every read that sums Invoice Lines,
  the same way `NOT_IGNORED` handles Ignored lines.

### Edge cases

- **Unlinked** credit notes (referenced invoice not ingested yet, or no match) are stored,
  retried on every ingest, listed in `/estado`, and do not count until linked.
- **Caps:** credits never exceed a line's `line_total`, or the invoice total across all credit
  notes. The excess is held and listed in `/estado`.
- **Currency mismatch** with the referenced invoice: no allocation; the credit note is held
  unlinked, with the reason.

### Effect on reads

- `spending_summary` nets credits. Unallocated credits come off the invoice's Store and month,
  and show as "Crédito sin asignar" when grouping by category or product.
- `compare_prices` / `price_history` use the unit price paid, so they are unchanged, except
  that fully credited lines drop out.
- Search results mark credited lines with ↩️ and add `amount_credited` (a decimal string).
- `get_invoice` lists the credits that apply (Clave, amount, reason) and a net total beside the
  original.
- `run_sql`: the reader role does not see credit-note rows in `invoice`/`invoice_line` but can
  read `line_credit`, so raw SQL sums are gross unless they subtract credits (documented in the
  README).

### Interactions

- A credit on an **Ignored** line is stored but subtracts nothing while the line is ignored.
  Unignoring it restores the credit automatically, so nothing is subtracted twice.
- Credits apply to **Pinned** lines like any other. Credit-note lines are never product-matched:
  the code matcher, the LLM fallback and `find_cleanup_candidates` exclude them.

### Tests

Anonymised real-shaped v4.3 and v4.4 credit-note fixtures (no signature, personal data
replaced, `InformacionReferencia` pointing at the fixture invoices) replace the synthetic one.
The tests cover partial credits, duplicate lines filled in order, unallocated remainders,
linking on a later ingest, re-ingest survival, credits on ignored lines, caps and owner
scoping.

## Consequences

- Credit-note lines enter `invoice_line`, so every read and matcher that sums or matches lines
  must apply the credit-note exclusion predicate, and new reads must remember it.
- A wrong line match only moves credit between lines of one invoice. The invoice net total
  stays correct because of the remainder rule.
- The glossary gains **Nota de Crédito**, **Credit allocation** and **Unallocated credit**.
