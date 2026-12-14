# ADR-0005: Semantic guesses for cross-Store gaps

Status: accepted (2026-12-13). Decides #44 option B. Option C is deferred to #53.

## Context

A Canonical Product links one Catalog Product per Store. `grouping.py` makes a link only when both products have the same full CABYS code, their brand and size agree, their embeddings are similar enough, and each is the other's best match. Links are never changed afterwards.

This means some products have no counterpart at the other Store. For those, `compare_prices` reports `cross_store: false` and says nothing more. We did not measure how many products this affects.

## Decision

1. **Where guesses appear.** For each group with `cross_store: false`, `compare_prices` adds `similar_elsewhere`.
   - Guesses never feed `cheaper_at`, `price_drops` (`/ofertas`) or `shopping_suggestions` (`/lista`). Those use confirmed Canonical Products only.
2. **How guesses are chosen.** For each other Store, reuse `fallback.nearest_candidates` on the group's Catalog Product embedding.
   - Keep at most `GUESS_LIMIT = 3` candidates per Store.
   - Keep only candidates with similarity of at least `GUESS_MIN_SIMILARITY = 0.70`. That is stricter than the fallback's 0.55, because the user sees these guesses.
   - Do not require a matching CABYS code. A CABYS mismatch is the main reason these gaps exist.
3. **What each guess shows.** The Catalog Product name, the Store, and the similarity as a decimal string. It also shows the current price and price per kg, L or unit, but only when that price is fresh (checked within 3 days and the product available). Every guess is marked `"guess": true`.
   - The bot presents a guess as "posiblemente equivalente", never as the same product.
4. **When guesses are computed.** At query time, from the stored embeddings and the vector index. Nothing new is stored, and there is no migration.
5. **Confirming a guess.** Not possible: guesses are read-only. Turning a guess into a real Canonical Product link is option C. It needs its own ADR-0001 decision and an audit log that can record shared-catalog edits, and #53 tracks it.

## Consequences

- Gaps get a clearly labelled suggestion instead of a dead end. Recommendations stay as trustworthy as before.
- Embedding similarity can still suggest the wrong product. The guess flag and the wording are what keep the user from being misled.
- If #53 finds that gaps still hurt, option C comes next.

## Amendment (2026-12-14, from the #53 grill)

We are not deciding option C until there is evidence.

- **The trigger.** `/estado` shows cross-Store coverage only when it is below the named constant `COVERAGE_TARGET = 60%`. The line reads "Cobertura entre tiendas baja: N% (x de y) → revisar #53".
  - Coverage is the share of Catalog Products bought in the last 12 months whose Canonical Product has a member at another Store.
  - At or above the target, nothing is shown, like every other `/estado` section. There is no push notification.
- **No quality tracking.** We don't track how good the guesses are; the user judges them when circling back.
- **The check.** On 2027-01-31, look at coverage and at how good the guesses have been. If coverage is below 60% or the guesses often miss, grill option C. Otherwise close #53.
