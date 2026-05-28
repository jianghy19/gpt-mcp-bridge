# GPT MCP Bridge 中文配置说明

GPT MCP Bridge 是一个本地只读审查桥接插件：它把本地项目整理成一个
run-scoped review packet，通过 ChatGPT 的自定义 MCP 应用读取；ChatGPT
完成审查后，只能把最终结果写回该 run 目录的 `response.md`，不会修改项目文件。

## 一、公开仓库不包含什么

本仓库只包含插件源码、skill、测试和说明文件，不包含以下本地内容：

- `~/.codex/gpt-mcp-bridge/runs/` 下的审查包、回答、日志；
- `run_registry.json`、`bridge_token.json`；
- 你的真实 tunnel URL；
- cookies、localStorage、浏览器 profile、密码、API key、OAuth token；
- 任何项目私有数据或本地 MCP 运行状态。

## 二、准备条件

你需要：

- macOS 或 Linux；
- Python 3.10+；
- Node.js 18+；
- 已登录的 ChatGPT，并且账号界面支持自定义 MCP 应用；
- 一个 HTTPS tunnel 工具，例如 `localtunnel`、`cloudflared`，或 OpenAI Secure Tunnel 权限；
- 可选：如果要用 `--auto-submit` 自动打开 ChatGPT 页面，需要 Codex Chrome 插件。

## 三、下载并安装本地命令

```bash
git clone https://github.com/jianghy19/gpt-mcp-bridge.git
cd gpt-mcp-bridge

python3 -m py_compile scripts/gpt_mcp_bridge.py
node --check scripts/gpt_mcp_chrome_runner.mjs

python3 scripts/gpt_mcp_bridge.py --repair-install
gpt-mcp-bridge --doctor
```

`--repair-install` 会把命令和 skill 同步到本机 Codex/Agents 插件目录，并创建
`gpt-mcp-bridge` 命令入口。

## 四、启动本地 MCP 服务

启动全局并发服务：

```bash
gpt-mcp-bridge --serve-global --port 8765
```

终端会打印类似：

```text
mode: global_concurrent
mcp_local_url: http://127.0.0.1:8765/sse/<bridge_token>
chatgpt_auth: unauthenticated
```

保留这个终端窗口，不要关闭。`<bridge_token>` 是本机生成的随机路径片段，不要提交到 GitHub。

## 五、暴露 HTTPS URL

ChatGPT 不能直接访问你的 `127.0.0.1`，需要 HTTPS tunnel。任选一种：

```bash
npx --yes localtunnel --port 8765
```

或：

```bash
cloudflared tunnel --url http://127.0.0.1:8765
```

把 tunnel 给出的公网 HTTPS 域名和本地服务打印的 `/sse/<bridge_token>` 拼起来：

```text
https://你的公网域名/sse/<bridge_token>
```

示例只写占位符，不要把自己的真实 URL 发布到仓库：

```text
https://example-tunnel.example/sse/REPLACE_WITH_YOUR_LOCAL_BRIDGE_TOKEN
```

## 六、在 ChatGPT 里配置 GPT 应用

在 ChatGPT 网页端进入：

```text
Settings / 设置 -> Apps / 应用 -> Advanced / 高级设置 -> Create app / 新应用
```

建议填写：

| 项目 | 填写 |
|---|---|
| 名称 | `GPT Review Bridge` |
| 描述 | `Read-only local review packet bridge` |
| 连接 | 选择 `服务器 URL` |
| MCP 服务器 URL | `https://你的公网域名/sse/<bridge_token>` |
| 身份验证 | `未授权` / `Unauthenticated` |
| 风险确认 | 勾选“我了解并希望继续” |

创建后，进入这个应用详情页点一次“刷新”，让 ChatGPT 重新读取工具 schema。

如果你有 OpenAI Secure Tunnel 权限，也可以选择 ChatGPT 的“通道”模式；没有权限时用“服务器 URL”即可。

## 七、创建一个审查 run

在任意项目目录下执行：

```bash
gpt-mcp-bridge --topic demo_review --project-root /absolute/path/to/project "请只读审查这个项目的结构和主要风险。"
```

命令会生成一个 run 目录，例如：

```text
~/.codex/gpt-mcp-bridge/runs/20260528-xxxxxx-demo-review
```

重要文件：

| 文件 | 作用 |
|---|---|
| `review_packet.md` | 给 ChatGPT 读取的审查请求 |
| `bundle_manifest.json` | 可读文件清单 |
| `chatgpt_trigger_prompt.md` | 发给 ChatGPT 的触发 prompt |
| `mcp_audit.jsonl` | MCP 工具调用记录 |
| `response.md` | ChatGPT 最终保存的审查结果 |

## 八、手动提交到 ChatGPT

查看 trigger prompt：

```bash
gpt-mcp-bridge --show-prompt last
```

把输出粘贴到一个已启用 `GPT Review Bridge` 应用的新 ChatGPT 对话中。ChatGPT 应按顺序调用：

```text
get_run_context -> get_review_packet -> 可选读取文件 -> save_review_response
```

完成后，本地会出现：

```text
~/.codex/gpt-mcp-bridge/runs/<run-id>/response.md
```

查看最终结果：

```bash
gpt-mcp-bridge --finalize last
```

## 九、自动提交模式

如果已安装并启用 Codex Chrome 插件，可以让本工具自动打开 ChatGPT 新对话并提交：

```bash
gpt-mcp-bridge --auto-submit last
```

默认行为：

- 新开一个 ChatGPT 对话；
- 自动选择 `GPT Review Bridge` 连接器，找不到时 fallback 到 `/g` 选择；
- 提交 run prompt；
- 只等待 60 秒观察是否有 MCP 调用；
- 启动后台 watcher；
- 命令返回，不长时间阻塞。

后台 watcher 每 90 秒检查一次 `response.md`，最长 1 小时。需要同步阻塞等待时才使用：

```bash
gpt-mcp-bridge --auto-submit-wait-final --auto-submit last
```

## 十、并发多个项目

可以为多个项目分别创建 run，然后一起自动提交：

```bash
gpt-mcp-bridge --auto-submit RUN_A --auto-submit RUN_B --auto-submit RUN_C
```

默认最多并发 3 个 ChatGPT 对话。每个 run 都有自己的 `run_ref` 和 `save_ref`，写回时不会串到其他 run。

## 十一、常见问题

### 1. ChatGPT 说找不到 `begin_review`

这是兼容问题，不是核心失败。新版 trigger prompt 会写明：如果没有
`begin_review`，跳过并继续 `get_run_context` / `get_review_packet`。

如果 ChatGPT 因旧 prompt 停在 `begin_review`，重新生成 run 或重新复制最新版
`chatgpt_trigger_prompt.md`。

### 2. ChatGPT 提示 `run_not_found`

通常是以下原因：

- 粘贴了旧 run 的 prompt；
- 本地 `gpt-mcp-bridge --serve-global` 没启动；
- tunnel 指向的不是当前本地服务；
- ChatGPT 应用 URL 中的 `/sse/<bridge_token>` 不是当前本机生成的 token。

### 3. `response.md` 没出现

检查：

```bash
gpt-mcp-bridge --show last
tail -n 20 ~/.codex/gpt-mcp-bridge/runs/<run-id>/mcp_audit.jsonl
tail -n 20 ~/.codex/gpt-mcp-bridge/runs/<run-id>/background_watch.log
```

如果 `mcp_audit.jsonl` 没有任何工具调用，说明 ChatGPT 没有真正调用连接器。

### 4. 可以公开自己的 run 目录吗？

不建议。run 目录可能包含项目文件摘要、审查请求、回答和本地路径。公开仓库只应包含插件源码，不应包含 `~/.codex/gpt-mcp-bridge/`。

## 十二、安全边界

- 本工具只暴露 allowlisted 文本文件，不暴露整个 home 目录。
- 默认排除常见凭据、浏览器 profile、密钥、缓存和大文件。
- `save_review_response` 只能写 run 目录里的 `response.md`。
- 不要把真实 tunnel URL、`bridge_token.json`、`run_registry.json`、run 目录或项目私有数据提交到 GitHub。
