# GPT MCP Bridge

Standalone local plugin for connecting ChatGPT custom MCP connectors to local
Codex review packets. It is separate from the older Chrome-backed
`gpt-pro-web-review` plugin.

中文安装和 ChatGPT 应用配置说明见 [README.zh-CN.md](README.zh-CN.md).

The v1 workflow is global and concurrent: configure one ChatGPT MCP app once,
then create multiple run-scoped prompts. Each run has its own `run_ref`
for reads and `save_ref` for saving the final answer.

## Safety Model

- The global MCP URL uses a stable random `/sse/<bridge_token>` path.
- Each run is routed by a per-run `run_ref`.
- `save_review_response` also requires the run's `save_ref`.
- Project files are read-only and selected by an allowlist manifest.
- The only write tool saves `response.md` inside the run directory.
- Common credentials, browser profiles, token files, and large data directories
  are excluded.
- The server does not read cookies, localStorage, browser profile stores, OAuth
  tokens, passwords, or API keys.
- The server binds to `127.0.0.1` by default; expose it only through a trusted
  HTTPS tunnel.

## Typical Use

Start the global local server:

```bash
gpt-mcp-bridge --serve-global --port 8765
```

Expose `http://127.0.0.1:8765` through a temporary HTTPS tunnel such as
`cloudflared tunnel --url http://127.0.0.1:8765` or
`npx --yes localtunnel --port 8765`. In ChatGPT, configure one custom MCP app
with:

```text
https://PUBLIC-TUNNEL/sse/<bridge_token>
```

Prepare a run:

```bash
gpt-mcp-bridge --topic mcp_smoke --project-root /absolute/project "Review this project packet"
```

Paste the generated trigger prompt into a ChatGPT conversation, or let Chrome
automation open a new ChatGPT conversation and submit the prompt. By default
`--auto-submit` first tries the visible `GPT Review Bridge` connector button,
falls back to the `/g` picker only if needed, waits only for an early MCP tool
signal, starts a background watcher, then returns. The watcher checks for
`response.md` every 90 seconds for up to 1 hour:

```bash
gpt-mcp-bridge --show-prompt last
gpt-mcp-bridge --auto-submit last
gpt-mcp-bridge --finalize last
```

To force the `/g` picker path for compatibility:

```bash
gpt-mcp-bridge --auto-submit-select-app --auto-submit last
```

Wait for ChatGPT to save the answer:

```bash
gpt-mcp-bridge --wait-response last --timeout 1200
gpt-mcp-bridge --finalize last
```

Multiple projects can run concurrently by preparing multiple runs and passing
multiple `--auto-submit` selectors. The automation opens one new ChatGPT page
per run, keeps pages open, and only monitors local MCP calls and the writeback
artifact. Use `--auto-submit-wait-final` only when you explicitly want the
command to block until the final answer is saved.

After upgrading from the older `save_key` schema, refresh the ChatGPT MCP app
once so ChatGPT sees the new `run_ref` / `save_ref` arguments.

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
