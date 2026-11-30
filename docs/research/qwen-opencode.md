# Can Qwen via OpenCode serve as an OpenAI-compatible tool-calling LLM? (ticket #3)

Researched 2026-11-29. Read-only requests to public endpoints only; nothing was authenticated and no completion was run.

## Answer

**Yes for availability, endpoint and pricing. Tool-calling reliability and Spanish quality are not verified by any primary source.**

- Qwen **3.8** exists and is listed on OpenCode Zen (pay-as-you-go): `qwen3.8-max` and `qwen3.8-flash`. Zen also lists Qwen3.6 Plus and Qwen3.5 Plus. OpenCode Go also lists `qwen3.7-plus` and `qwen4-max`.
- **`qwen3.8-max` is the only Qwen whose native API on Zen is OpenAI Chat Completions** (`https://opencode.ai/inference/openai/v1/chat/completions`).
- The other Qwens (`qwen3.8-flash`, `qwen3.6-plus`, `qwen3.5-plus`) are natively Anthropic-Messages. OpenCode says every text model also works through the other APIs, which Console translates. That is a docs claim; translation fidelity for tool calls was not tested.
- Zen models endpoint flags `tools.supported: true` for all four chat Qwens, with `tool_choice` of `auto`, `none`, `tool` (no `required`).
- No Qwen is free on Zen. The free chat models are other families (e.g. `big-pickle`, `deepseek-v4.1-flash-free`, `mimo-v2.6-flash-free`).

## Zen price list (USD per 1M tokens)

From the live catalog `https://opencode.ai/zen/v1/models` (matches the pricing table on the docs page):

| Model | Input | Output | Cache read | Context | Max output |
|---|---|---|---|---|---|
| qwen3.8-max | 2.00 | 6.00 | 0.25 | 262,144 | 131,072 |
| qwen3.8-flash | 0.15 | 0.47 | 0.016 | 1,000,000 | 131,072 |
| qwen3.6-plus | 0.50 | 3.00 | 0.05 | 262,144 | 65,536 |
| qwen3.5-plus | 0.20 | 1.20 | 0.02 | 262,144 | 65,536 |

- Billing is per request from prepaid credits; no rate-limit figures are published for Zen on the pages read.
- Privacy: Zen docs say models are served with zero-retention and no training on data, with listed exceptions. In the Go table, Qwen3.8 Max/Flash and Qwen3.7 Plus show "0 days" retention. Exceptions are other models (e.g. free/NVIDIA trial, Meta, "Not ZDR" contributor models).
- **OpenCode Go** (subscription, `https://opencode.ai/zen/go/v1/models`): Go $10/mo, Go Plus $40/mo, Go Teams $20/member/mo. Limits are per 5-hour window per model, with estimated requests listed on the Go docs page. The per-model Qwen numbers did not extract from the page text; read them there before choosing a plan. Go's catalog shows Qwen prices identical to Zen for `qwen3.8-max` and `qwen3.8-flash`, plus `qwen3.7-plus` ($0.40/$1.60) and `qwen4-max` ($1.50/$4.50).

## OpenAI-compatible access

- Base URL for OpenAI-style models: `https://opencode.ai/inference/openai/v1`. `POST /zen/v1/chat/completions` unauthenticated returns HTTP 400 (reachable; needs an API key from the Console). Free-tier chat models require the OpenCode client; paid models and Go work from other clients (Zen docs).
- OpenCode's own provider docs: custom providers use the `@opencode/ai/providers/openai-compatible` package with a `baseURL`. So any OpenAI client works via the Zen base URL plus a Console API key.

## Alternatives that avoid OpenCode as middleman

- **Alibaba Cloud Model Studio** documents an OpenAI-compatible Chat Completions API with the standard `tools`/`tool_calls`/`tool_call_id` function-calling flow, and lists Qwen3.8 series (`qwen3.8-max`, `qwen3.8-flash`, `qwen3.8-27b`) and Qwen4-Max.
- **Open weights:** `Qwen/Qwen3.8-27B` (Apache-2.0) on Hugging Face; the card says it works with vLLM, SGLang and Transformers, and links a vLLM recipe. That allows a local-first, self-hosted OpenAI-compatible server, matching the map's local-first stance.

## What is not established (unverified)

1. **Tool-calling reliability in a multi-turn MCP loop.** Sources only state capability flags and a vendor benchmark (ClawEval-MM agentic score on the Qwen3.8-27B card); no first-party reliability data for the Zen-hosted models. Needs a spike: run the cartiq MCP tool schema against `qwen3.8-max` (native chat-completions) and `qwen3.8-flash` (translated) and compare.
2. **Spanish quality.** No primary source found with Spanish-specific evaluation; the Qwen3.8-27B card was searched for language claims and none matched. Needs a small Costa Rican Spanish grocery-query eval in the same spike.
3. Exact Go per-5-hour request limits for Qwen.

## Closest alternatives if the spike fails

Zen also lists `deepseek-v4.1-flash` (free variant available), `kimi-k3`, `glm-5.3`, `minimax-m3`, Gemini 3.x and GPT models, many with native chat-completions; any can sit behind the same OpenAI-compatible client, so the LLM stays a config swap (model id + base URL).

## Recommendation

Use an OpenAI-compatible client with configurable `base_url`/`model`. Default candidate: `qwen3.8-max` on Zen (native chat-completions, $2/$6) or `qwen3.8-flash` ($0.15/$0.47) for cost; gate the choice on a small tool-calling + Spanish spike.

## Sources

- https://opencode.ai/docs/console/models/ (Zen docs: endpoints, pricing, privacy)
- https://opencode.ai/zen/v1/models (live Zen model catalog)
- https://opencode.ai/zen/go/v1/models (live Go catalog)
- https://opencode.ai/docs/go/ (Go plans, limits, retention)
- https://opencode.ai/docs/providers/ (custom OpenAI-compatible provider)
- https://www.alibabacloud.com/help/en/model-studio/qwen-api-via-openai-chat-completions (Alibaba OpenAI-compatible API)
- https://huggingface.co/Qwen/Qwen3.8-27B (open-weights model card)
