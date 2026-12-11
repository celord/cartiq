# cartiq roadmap

Phase 1 is fully specified on the wayfinder map [cartiq v1 phased spec](https://github.com/celord/cartiq/issues/1). Later phases follow the order of the [Mother of AI project](https://jamwithai.substack.com/p/the-mother-of-ai-project) and are sketched here. Each one gets its own wayfinder map when it starts.

## Phase 1: Ingestion, matching, Chat (specified)

Gmail labels → Hacienda XML Invoices → Postgres → code-based Product Matcher (Walmart VTEX, PriceSmart Bloomreach) → read-only MCP server → Telegram bot on Qwen via OpenRouter. Includes the CABYS Category loader with version checking.

## Phase 2: Search and RAG

- Semantic product search with embeddings in **pgvector**, so a single database is kept and OpenSearch isn't needed. Candidate embedding model: `qwen3-embedding-8b`.
- Text/LLM **fallback matcher** for Invoice Lines whose code doesn't resolve.
- **Cross-store product grouping**: the same product from different Stores counted as one.

## Phase 3: Agents and write tools (map: [#35](https://github.com/celord/cartiq/issues/35))

- Write tools in the Chat: fix a Product Match, ignore an Invoice Line.
- Credit notes (*Nota de Crédito*) reduce spending totals.
- Multi-step agent workflows, e.g. compare prices across Stores.
- **Discord and Slack** front-ends as thin MCP clients.

## Phase 4: Recommendations

- **Catalog price history**: a scheduled price refresh for products the user buys.
- Shopping-list suggestions based on how often things are bought, price-drop alerts on Telegram, "cheaper at the other Store" hints.

## Phase 5: MLOps / LLMOps

- **Airflow** replaces the in-process scheduler.
- Prompt versioning; a Chat evaluation set (regression suite grown from the Qwen spike); matcher accuracy tracking.
- Optional **self-hosted Qwen 27B** (vLLM).

## Phase 6: Deployment, monitoring, observability

- **Langfuse** tracing. It may be pulled into earlier phases when debugging needs it.
- Metrics and alerts: ingestion failures, CABYS source broken, Store site breakage.
- Backups; deployment beyond the dev machine (VPS or home server) with secrets management.
