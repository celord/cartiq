# ADR-0006: Phase 5 MLOps / LLMOps

Status: accepted (2026-12-14). From the Phase 5 grill.

## Context

`docs/roadmap.md` Phase 5 lists Airflow, prompt versioning, a Chat evaluation set, matcher accuracy tracking and an optional self-hosted Qwen 27B. The dev machine has an RTX 3060 with 12 GB VRAM and 30 GB RAM. The project reproduces the "Mother of AI" stack as a learning goal.

## Decision

1. **Prompt versioning.** The system prompt and the fixed `/ofertas` and `/lista` prompts move out of `bot.py` into versioned files in the repo. Every chat turn records the prompt version and the model id, so evaluation runs can be compared.
2. **Chat evaluation set.** Spanish questions with the expected tool and arguments, seeded from the Qwen spike (#9) and from anonymized real conversations (no personal data). Grading is deterministic: right tool, right arguments. No LLM judge in v1. It runs as a CLI command against the real model, outside pytest.
3. **Matcher accuracy.** `/revisar` corrections (pin a product, ignore a line) are ground truth. Accuracy is the share of automatic matches not overridden, broken down by method (code, embedding, fallback) and Store. `/estado` shows it only below a threshold, like the coverage warning (ADR-0005 amendment).
4. **Airflow replaces APScheduler.** Chosen for the learning goal despite its weight for one user. The worker jobs (ingestion, price refresh, CABYS) become DAGs that call the same Python functions.
5. **Self-hosted model.** Qwen 27B does not fit in 12 GB VRAM even at 4-bit. Instead, spike a ~8B Qwen at 4-bit (vLLM or Ollama) as a local fallback, and adopt it only if it passes the evaluation set. OpenRouter stays the default.
6. **Order.** Prompt versioning → evaluation set → matcher accuracy → Airflow → local Qwen spike. Phase 6 gets its own grill after Phase 5.

## Consequences

- Prompt or model changes become measurable instead of anecdotal.
- Airflow adds services (webserver, scheduler, metadata DB, ~2 GB RAM) to run locally.
- A local model is only adopted with evidence; if it fails the eval, the spike ends there.
