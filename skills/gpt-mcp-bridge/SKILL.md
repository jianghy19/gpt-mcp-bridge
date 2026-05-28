---
name: gpt-mcp-bridge
description: Use when the user asks to connect ChatGPT custom MCP to local Codex review files, create a GPT MCP bridge, start a local MCP/SSE review server, or get a ChatGPT MCP URL for local review packets.
---

# GPT MCP Bridge

Use `gpt-mcp-bridge` to expose local review packets to ChatGPT through one
custom MCP connector. This is separate from the older Chrome-backed
`gpt-pro-web-review` plugin.

## Safety Rules

- Do not inspect cookies, localStorage, browser profile stores, OAuth tokens,
  passwords, API keys, or credential files.
- The global server exposes only registered run directories, never the whole
  home directory or a browser profile.
- The public MCP URL must include the generated random `/sse/<bridge_token>`
  path.
- Each run has a `run_ref` for reads and a `save_ref` for
  `save_review_response`.
- ChatGPT project access is read-only. The only allowed write is
  `save_review_response`, which writes `response.md` inside the run directory.
- Use ChatGPT connector authentication `未授权` / unauthenticated only with the
  tokenized URL and a temporary tunnel controlled by the user.
- v1 can either manually paste the generated trigger prompt or use
  `--auto-submit` to open a new ChatGPT page and submit the prompt. Default
  `--auto-submit` waits only for an early MCP tool signal, starts a detached
  background watcher, then returns. The watcher checks for `response.md` every
  90 seconds for up to 1 hour. Use `--auto-submit-wait-final` only when a
  blocking wait is explicitly needed.
- The default auto-submit path opens a new ChatGPT page, tries the visible
  `GPT Review Bridge` connector button, falls back to `/g` only if needed, and
  submits the run prompt. `--auto-submit-select-app` forces the `/g` picker. It
  does not extract the final answer from the webpage.
- After the `run_ref` / `save_ref` schema change, tell the user to refresh the ChatGPT MCP
  app schema once before live testing.

## Quick Use

```bash
gpt-mcp-bridge --doctor
gpt-mcp-bridge --serve-global --port 8765
gpt-mcp-bridge --topic mcp_review --project-root /absolute/project "Review this packet"
gpt-mcp-bridge --show-prompt last
gpt-mcp-bridge --auto-submit last
gpt-mcp-bridge --finalize last
```

For ChatGPT custom MCP:

1. Start the global local server with `--serve-global`.
2. Start an HTTPS tunnel to `http://127.0.0.1:8765`.
   Use whichever tunnel passes both SSE and POST checks; in some networks
   `localtunnel` streams SSE more reliably than quick `cloudflared`.
3. Paste `https://PUBLIC-TUNNEL/sse/<bridge_token>` into ChatGPT's MCP server
   URL field once.
4. For each review run, paste that run's `chatgpt_trigger_prompt.md` into a
   ChatGPT conversation, or use `--auto-submit` after Chrome is logged in.
5. ChatGPT should call `begin_review`, `get_run_context`, `get_review_packet`,
   optional file tools, and then `save_review_response`.

## Run Artifacts

Saved state:

```text
~/.codex/gpt-mcp-bridge/runs/
~/.codex/gpt-mcp-bridge/run_registry.json
~/.codex/gpt-mcp-bridge/bridge_token.json
```

Important files inside a run:

- `review_packet.md`
- `chatgpt_trigger_prompt.md`
- `bundle_manifest.json`
- `bundle_file_tree.txt`
- `status.json`
- `response.md` after ChatGPT saves a review
- `mcp_audit.jsonl` for tool-call audit records
- `background_watch.log` for detached watcher progress

## Commands

```bash
gpt-mcp-bridge "审查这个项目"
gpt-mcp-bridge --project-root /absolute/project --topic fig_review "审查 Fig. plan"
gpt-mcp-bridge --serve-global --port 8765
gpt-mcp-bridge --show-prompt last
gpt-mcp-bridge --copy-prompt last
gpt-mcp-bridge --auto-submit last
gpt-mcp-bridge --auto-submit-wait-final --auto-submit last
gpt-mcp-bridge --auto-submit-select-app --auto-submit last
gpt-mcp-bridge --auto-submit RUN_A --auto-submit RUN_B --auto-submit RUN_C
gpt-mcp-bridge --watch-run RUN_A --interval 90 --max-age 3600
gpt-mcp-bridge --wait-response last --timeout 1200
gpt-mcp-bridge --finalize last
gpt-mcp-bridge --list
gpt-mcp-bridge --clean --days 7
gpt-mcp-bridge --doctor
```
