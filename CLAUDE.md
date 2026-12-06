## Agent environment

Refer to `~/.claude/memories/` for agent behavior and preferences. Key rules:
- Orca workers: prefer `github-copilot/gpt-6.1-terra` model (Qwen workers end turns early)
- Every worker brief says "send worker_done before ending your turn"
- Write scripts with file tool, not shell heredocs (heredocs hang)
- Orca's "Cannot find module" error: restart Orca

## Coding standards for reviewers

Refer to `docs/agents/coding-standards.md` for system invariants:
- Every query scoped by owner
- Money is numeric, returned as decimal strings
- One `COSTA_RICA` timezone constant
- MCP is read-only
- No caller data formatted into SQL
- README updated with behavior changes

## Agent skills

### Issue tracker

Issues are tracked in GitHub Issues on `celord/cartiq` via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default canonical labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: root `GLOSSARY.md` + `docs/adr/`. See `docs/agents/domain.md`.
