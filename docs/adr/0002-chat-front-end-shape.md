# 2. Chat front-ends: a shared core with thin per-platform adapters

Date: 2026-12-07
Status: Accepted (build deferred)
Decided in: [#41](https://github.com/celord/cartiq/issues/41) (child of map [#35](https://github.com/celord/cartiq/issues/35))

## Context

Phase 3 lists Discord and Slack front-ends as thin MCP clients. Today the only front-end is the
Telegram bot (`src/cartiq/bot.py`). It is a single `Bot` class mixing platform-neutral parts (the
LLM tool loop, retry and model fallback, `ChatMemory`, `/estado`, confirmation tokens in
`pending_write`) with Telegram I/O (long polling, `callback_query`, `telegram_html`/`split_html`).
The MCP server scopes all data to one owner per deployment (one bearer token = one owner).
[#38](https://github.com/celord/cartiq/issues/38) put workflow logic in per-workflow MCP tools,
so the client-side loop stays generic.

## Decision

- **Building is deferred.** Telegram remains the only front-end until a second platform is
  actually wanted; a `needs-triage` ticket tracks the build.
- **Shared core plus thin adapters.** When the first non-Telegram front-end is built, a
  platform-neutral core is extracted from `bot.py`: the LLM tool loop, retry/fallback, memory,
  status, and creating and consuming confirmation tokens. This is a refactor that keeps the
  Telegram tests green. Each platform is an adapter that owns only transport I/O, formatting and
  button routing. Rejected: a server-side chat service or MCP `ask` tool (a new service and API
  surface, with LLM keys and memory behind MCP), and copying `bot.py` per platform.
- **Auth:** a per-platform allowlist of user ids, all mapped to the single configured `owner`;
  direct messages only. Slack pins the workspace id and uses Socket Mode.
- **Write confirmation:** native buttons (Discord components, Slack Block Kit) carrying the same
  single-use `pending_write` token, showing the write tool's `preview` text (#43). Adapters
  acknowledge interactions within the platform's 3-second limit. ADR-0001's confirm-first rules
  are unchanged.
- **Formatting:** the core returns the LLM's Markdown-ish text (bullets, no tables). Each adapter
  converts it to its dialect and splits it (Discord Markdown, 2000 chars; Slack mrkdwn blocks).
  The system prompt is the same for every platform.
- **Memory keys:** with the first adapter, a migration changes `chat_turn.chat_id` and
  `pending_write.chat_id` to platform-namespaced text (`telegram:42`, `slack:D0123`), rewriting
  existing rows to `telegram:<id>`. Slack ids are not integers.
- **Commands and deployment:** `/nuevo`, `/estado` and `/revisar` become native slash commands;
  help is shown on the first DM. Each platform is its own Compose service and profile
  (`discord`, `slack`) on the same image, with outbound-only connections (Discord gateway, Slack
  Socket Mode), so no public endpoint is needed before Phase 6. Its README section and config
  ship in the same commit (standard #6).

## Consequences

- Phase 3's Discord/Slack item counts as specified; building is not a Phase 3 exit requirement.
- Until the core is extracted, new Telegram features (e.g. #43's preview confirms, `/revisar`)
  keep landing in `bot.py`. Keep the neutral parts free of Telegram types so the later
  extraction stays mechanical.
- Supporting more than one owner would need a user-to-owner mapping and an MCP token per owner;
  out of scope while v1 is single-user.
