# PaiCLI Python Parity

This file tracks the Python port against the existing Java and TypeScript implementations.

## RepoRelay extension

RepoRelay v0.7.0 adds [optional question segmentation and per-part evidence checks](多问检索与证据缺口.md).
`split --openai` sends only the question as user data. `discover --multi` works locally,
sharing snapshots across queries. `ask --multi` checks per-part citations and withholds
records and session updates for missing or shared-only support. This structural
check cannot establish semantic correctness. Existing unnumbered requests still use one reference list.

RepoRelay v0.6.0 adds [local handoff discovery](关联交接检索.md). `discover`
ranks facts from eligible groups, rechecks the original revisions and returns
only versioned matches. `handoff NAME --revision R` refuses a changed binding.
Neither command sends a model request or changes the upstream chat flow.

RepoRelay v0.5.0 adds [pinned handoff questions](交接问答.md). By default,
`reporelay ask` only previews locally. Explicit `--openai` enables a separate
Responses tool loop, with optional reference-only session state and a final
source check. It does not enable shell access or modify upstream chat memory.
`clear-session` advances the session revision to fence delayed writes.

RepoRelay v0.4.0 exposes [one pinned, read-only handoff over MCP stdio](只读交接与MCP.md).
The operator selects the scope and handoff revision at startup. The single tool takes no arguments.
It rechecks sources at read time, rejects stale bindings, and never runs the stored commands.
The upstream general-purpose MCP server remains separate.

RepoRelay v0.3.0 adds [explicit temporary overrides and read-only explanations](时效与历史解释.md).
`remember --temporary` binds a valid base revision. After expiry, `restore` requires an explicit
decision and revalidates the original evidence and absolute deadline inside a new write transaction.
A restored version requires fresh handoff confirmation. No history is pushed into current prompts.

RepoRelay v0.2.0 adds [version-bound handoffs](交接与来源版本.md) to its separate CLI.
`compose`, `handoff`, and `retire` operate on explicit source revisions in one scope.
Search remains independent. This feature does not execute commands or change the upstream agent.

## Implemented

- CLI:
  - `paicli`
  - `paicli -p`
  - `--provider`
  - `--model`
  - `--plain`
  - `--mode react|plan|team`
  - `--worker-mode react|plan`
  - `--json` usage/cost output
  - `--cwd`
  - `paicli doctor`
  - `paicli serve --http --port <port>`
- REPL:
  - `/help`
  - `/clear`
  - `/context`
  - `/memory`
  - `/save`
  - `/config`
  - `/tools`
  - `/hitl`
  - `/policy`
  - `/audit`
  - `/index`
  - `/search`
  - `/plan`
  - `/team`
  - `/model` Default/Custom Tab selector with live client switching
  - persisted BYOK DeepSeek/GLM/OpenAI-compatible custom models
  - `/usage`
  - `/task`
  - `/snapshot`
  - `/restore`
  - `/skill`
  - `/mcp`
  - `/exit`
- Agent:
  - OpenAI-compatible streaming LLM client
  - DeepSeek default
  - ReAct loop with text/thinking/tool-call/tool-result/done events
  - Plan-and-Execute agent with Planner-generated DAG, dependency ordering, and parallel executable batches
  - Multi-Agent orchestrator with Planner, Worker, Reviewer, dependency scheduling, parallel workers, review approval parsing, bounded retry, and per-worker `react|plan` mode
  - isolated Skill context per SubAgent and per parallel Plan task
  - SDK entrypoint with ReAct, Plan-and-Execute, and Multi-Agent methods
  - pre/post side-history snapshots around Agent runs
- Configuration:
  - defaults
  - user config
  - project config
  - project `.env`
  - CLI overrides
  - process env
  - provider-specific keys such as `DEEPSEEK_API_KEY`, `GLM_API_KEY`, `STEP_API_KEY`, `KIMI_API_KEY`
- Tools:
  - `read_file`
  - `write_file`
  - `list_dir`
  - `glob` / `glob_files`
  - `grep` / `grep_code`
  - `bash` / `execute_command`
  - `web_search`
  - `web_fetch`
  - `save_memory`
  - `search_memory`
  - `load_skill`
  - `save_skill` with mandatory HITL approval
  - `search_code`
  - `revert_turn`
- Safety:
  - PathGuard
  - CommandGuard
  - HITL approval
  - JSONL AuditLog
- Memory:
  - static project memory files `AGENTS.md`, `PAI.md`, `.paicli/PAI.md`, local variants
  - governed SQLite dynamic memory with metadata, normalized deduplication, TTL, quota, access tracking, and relevance recall
  - automatic request-specific Top-K recall plus model-initiated `search_memory`
  - bounded short-term history and deterministic context compression
  - cache-friendly static Prompt plus per-request dynamic Prompt
- Skills:
  - built-in/user/project skill layers
  - user/project `.paicli/skills/*/SKILL.md`
  - `~/.paicli/skills.json` disabled-state store
  - `load_skill` with one-shot SkillContextBuffer injection
  - current-query next-turn Skill injection (no one-request delay)
  - name/description/tag Top-K matcher with Chinese n-gram support
  - safe project/user create/update and model-proposed `save_skill`
  - `/skill list/show/on/off/reload`
- RAG:
  - SQLite local code index
  - `/index`
  - `/search`
  - `search_code`
- MCP:
  - official MCP Python SDK client
  - stdio MCP server connection
  - Streamable HTTP MCP server connection
  - dynamic `mcp__server__tool` registration
  - virtual resource tools
  - virtual prompt tools
  - `paicli mcp init-chrome`
  - `paicli mcp list`
  - PaiCLI MCP server over stdio/http for built-in tools
- Chrome DevTools MCP:
  - project/user config writer for `npx chrome-devtools-mcp@latest`
  - `--browser-url`
  - `--headless`
  - `--slim`
  - usage-statistics opt-out flag by default
- Runtime:
  - API key requirement
  - `POST /v1/threads`
  - `POST /v1/threads/{id}/turns`
  - `GET /v1/threads/{id}/events`
  - `POST /v1/tasks`
  - `GET /v1/tasks`
  - `GET /v1/tasks/{id}`
  - `POST /v1/tasks/{id}/cancel`
  - SQLite durable task queue
  - task modes `react|plan|team`
  - atomic claim, project scope, lease/heartbeat recovery, and cancellation-safe completion
  - standalone `paicli worker`
  - persisted Runtime thread history
- Snapshot:
  - `pre-turn` / `post-turn`
  - `/snapshot`
  - `/restore`
  - `revert_turn`
- Image input:
  - `@image:path`
  - `@image:file:///path`
  - `@image:https://...`
  - local image resize/compress
  - transparent PNG white background handling
  - provider/model capability fallback
- Diagnostics:
  - Python syntax diagnostics after `write_file`
- Usage and cost:
  - OpenAI-compatible streaming usage-only chunks
  - input/output/cache-hit/cache-miss/reasoning token aggregation
  - dated DeepSeek V4 Flash/Pro price profiles with config overrides
  - ReAct/Plan/Team SDK and CLI aggregation

## Live Dependencies

These features need external credentials or platform state for live verification:

- Real LLM calls need API keys.
- Chrome DevTools MCP needs Node.js LTS, npm/npx, and Chrome.
- Runtime API turn execution needs a working LLM key.
- WeChat iLink needs private iLink credentials and scan-login state.

## Known Remaining Java-Only Area

The Java implementation has a WeChat iLink channel. Python does not ship that private channel yet because it requires iLink account credentials and protocol details that should not be faked. All public/open protocol surfaces from the TypeScript baseline and the main Java Agent CLI surfaces have corresponding Python implementations.

## Verification

```bash
uv run --extra dev ruff check .
uv run --extra dev ruff format --check .
uv run --extra dev python -m pytest
uv build
uv run paicli --help
uv run paicli doctor --cwd .
uv run paicli mcp serve --transport http --port 3999
```
