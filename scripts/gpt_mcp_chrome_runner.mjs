import fs from "node:fs/promises";
import { homedir } from "node:os";
import path from "node:path";
import { spawn } from "node:child_process";

const CHROME_PLUGIN_ROOT = path.join(homedir(), ".codex", "plugins", "cache", "openai-bundled", "chrome");
const CHATGPT_URL = "https://chatgpt.com/";
const APP_NAME = "GPT Review Bridge";
const DEFAULT_CONCURRENCY = 3;
const MAX_CONCURRENCY = 5;
const DEFAULT_TIMEOUT_MS = 1200 * 1000;
const DEFAULT_EARLY_OBSERVE_MS = 60 * 1000;
const DEFAULT_WATCH_INTERVAL_SEC = 90;
const DEFAULT_WATCH_MAX_AGE_SEC = 3600;

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function readJson(filePath) {
  return JSON.parse(await fs.readFile(filePath, "utf8"));
}

async function writeJsonAtomic(targetPath, value) {
  const tmpPath = `${targetPath}.${Date.now()}-${Math.random().toString(16).slice(2)}.tmp`;
  await fs.writeFile(tmpPath, JSON.stringify(value, null, 2) + "\n");
  await fs.rename(tmpPath, targetPath);
}

async function writeStatus(runDir, patch) {
  const statusPath = path.join(runDir, "status.json");
  const current = await readJson(statusPath);
  const next = { ...current, ...patch, updated_at: new Date().toISOString() };
  await writeJsonAtomic(statusPath, next);
  return next;
}

function tabIdValue(tab) {
  return String(tab?.id ?? tab?.tabId ?? tab?._id ?? "");
}

async function findChromeClient() {
  const entries = await fs.readdir(CHROME_PLUGIN_ROOT, { withFileTypes: true }).catch(() => []);
  const candidates = [];
  for (const entry of entries) {
    if (!entry.isDirectory()) continue;
    for (const rel of ["browser-client.mjs", path.join("scripts", "browser-client.mjs")]) {
      const candidate = path.join(CHROME_PLUGIN_ROOT, entry.name, rel);
      try {
        await fs.access(candidate);
        candidates.push(candidate);
      } catch {
        // Ignore non-runtime entries.
      }
    }
  }
  candidates.sort();
  if (!candidates.length) throw new Error("Chrome browser-client.mjs not found.");
  return candidates[candidates.length - 1];
}

async function setupChrome() {
  if (!globalThis.agent) {
    const chromeClient = await findChromeClient();
    const { setupBrowserRuntime } = await import(chromeClient);
    await setupBrowserRuntime({ globals: globalThis });
  }
  const browser = await agent.browsers.get("extension");
  await browser.nameSession("GPT MCP Bridge auto submit").catch(() => {});
  return browser;
}

async function findComposer(tab, timeoutMs = 20000) {
  const selectors = [
    "textarea",
    '[contenteditable="true"]',
    '[role="textbox"]',
    'div.ProseMirror',
    '[data-testid="prompt-textarea"]',
  ];
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    for (const selector of selectors) {
      const loc = tab.playwright.locator(selector);
      const count = await loc.count().catch(() => 0);
      for (let i = count - 1; i >= 0; i -= 1) {
        const candidate = loc.nth(i);
        try {
          if (await candidate.isVisible()) return candidate;
        } catch {
          // Try the next candidate.
        }
      }
    }
    await sleep(500);
  }
  throw new Error("composer_not_found");
}

async function fillComposer(tab, text) {
  const composer = await findComposer(tab);
  await composer.click({ timeoutMs: 5000 }).catch(() => composer.click({ timeout: 5000 }));
  await composer.press("Meta+A", { timeoutMs: 2000 }).catch(() => {});
  await composer.press("Backspace", { timeoutMs: 2000 }).catch(() => {});
  try {
    await composer.fill(text, { timeoutMs: 15000 });
  } catch {
    await composer.type(text, { timeoutMs: 60000 }).catch(async () => {
      if (tab.cua && typeof tab.cua.type === "function") {
        await tab.cua.type({ text });
        return;
      }
      await tab.playwright.evaluate((value) => {
        const visible = (el) => Boolean(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
        const nodes = [...document.querySelectorAll("textarea, [contenteditable='true'], [role='textbox'], div.ProseMirror")].filter(visible);
        const node = nodes[nodes.length - 1];
        if (!node) throw new Error("composer_not_found_for_dom_fill");
        node.focus();
        if ("value" in node) {
          node.value = value;
        } else {
          node.textContent = value;
        }
        node.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: value }));
      }, text, { timeoutMs: 5000 });
    });
  }
  return composer;
}

async function selectBridgeApp(tab, appName = APP_NAME) {
  const composer = await fillComposer(tab, "/g");
  await sleep(600);
  const option = tab.playwright.getByText
    ? tab.playwright.getByText(appName, { exact: true })
    : tab.playwright.locator(`text="${appName}"`);
  try {
    const count = await option.count().catch(() => 1);
    const target = typeof option.nth === "function" ? option.nth(Math.max(0, count - 1)) : option;
    await target.click({ timeoutMs: 8000 }).catch(() => target.click({ timeout: 8000 }));
  } catch {
    await composer.press("Tab", { timeoutMs: 2000 }).catch(() => {});
    await composer.press("Enter", { timeoutMs: 2000 }).catch(() => {});
  }
  await sleep(800);
  return true;
}

async function activateBridgeApp(tab, appName = APP_NAME) {
  const result = await tab.playwright.evaluate((name) => {
    const visible = (el) => {
      const style = window.getComputedStyle(el);
      const rect = el.getBoundingClientRect();
      return style.visibility !== "hidden"
        && style.display !== "none"
        && rect.width > 0
        && rect.height > 0;
    };
    const main = document.querySelector("main") || document.body;
    const candidates = [...main.querySelectorAll("button, [role='button']")]
      .filter(visible)
      .filter((el) => (el.innerText || el.textContent || "").trim().includes(name))
      .map((el) => {
        const rect = el.getBoundingClientRect();
        let score = 0;
        if (rect.top > window.innerHeight * 0.35) score += 4;
        if (el.closest("form, [data-testid*='composer'], [data-testid*='prompt'], footer")) score += 4;
        if ((el.innerText || el.textContent || "").trim() === name) score += 2;
        return { el, score, top: rect.top };
      })
      .sort((a, b) => (b.score - a.score) || (b.top - a.top));
    const target = candidates[0]?.el;
    if (!target) return { clicked: false, reason: "app_button_not_found" };
    target.click();
    return { clicked: true };
  }, appName, { timeoutMs: 5000 });
  if (!result?.clicked) {
    throw new Error(result?.reason || "app_button_not_found");
  }
  await sleep(800);
  return true;
}

async function ensureBridgeAppSelected(tab, appName = APP_NAME, options = {}) {
  if (options.forceSlash) {
    await selectBridgeApp(tab, appName);
    return "slash_app_picker";
  }
  try {
    await activateBridgeApp(tab, appName);
    return "visible_app_button";
  } catch {
    await selectBridgeApp(tab, appName);
    return "slash_app_picker";
  }
}

async function clickSendButton(tab, composer) {
  const selectors = [
    'button[data-testid="send-button"]',
    'button[data-testid="composer-submit-button"]',
    'button[aria-label*="Send" i]',
    'button[aria-label*="Submit" i]',
    'button[aria-label*="发送"]',
    'button[aria-label*="提交"]',
  ];
  const started = Date.now();
  while (Date.now() - started < 30000) {
    for (const selector of selectors) {
      const loc = tab.playwright.locator(selector);
      const count = await loc.count().catch(() => 0);
      for (let i = count - 1; i >= 0; i -= 1) {
        const button = loc.nth(i);
        try {
          if (await button.isVisible() && await button.isEnabled()) {
            await button.click({ timeoutMs: 5000 }).catch(() => button.click({ timeout: 5000 }));
            return true;
          }
        } catch {
          // Try the next button.
        }
      }
    }
    await sleep(500);
  }
  await composer.press("Meta+Enter", { timeoutMs: 5000 }).catch(async () => {
    await composer.press("Control+Enter", { timeoutMs: 5000 });
  });
  return true;
}

async function submitPrompt(tab, prompt) {
  const composer = await fillComposer(tab, prompt);
  await clickSendButton(tab, composer);
}

async function waitForResponse(runDir, timeoutMs = DEFAULT_TIMEOUT_MS) {
  const responsePath = path.join(runDir, "response.md");
  const statusPath = path.join(runDir, "status.json");
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    const responseExists = await fs.stat(responsePath).then(() => true).catch(() => false);
    const status = await readJson(statusPath).catch(() => ({}));
    if (responseExists || status.state === "completed_mcp_saved") {
      return { ok: true, state: status.state || "completed_mcp_saved" };
    }
    await sleep(2000);
  }
  return { ok: false, state: "submitted_wait_timeout" };
}

async function toolAuditObserved(runDir) {
  const statusPath = path.join(runDir, "status.json");
  const auditPath = path.join(runDir, "mcp_audit.jsonl");
  const status = await readJson(statusPath).catch(() => ({}));
  if (status.begin_review_seen || status.first_tool_seen_at) return true;
  const audit = await fs.readFile(auditPath, "utf8").catch(() => "");
  return audit.includes('"event": "tool"') || audit.includes('"event":"tool"');
}

async function waitForEarlyObservation(runDir, timeoutMs = DEFAULT_EARLY_OBSERVE_MS) {
  const responsePath = path.join(runDir, "response.md");
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    const responseExists = await fs.stat(responsePath).then(() => true).catch(() => false);
    if (responseExists) return { ok: true, state: "completed_mcp_saved" };
    if (await toolAuditObserved(runDir)) return { ok: true, state: "submitted_observed" };
    await sleep(1000);
  }
  return { ok: false, state: "tool_call_not_observed" };
}

async function startBackgroundWatcher(runDir, options = {}) {
  if (typeof options.startWatcher === "function") {
    return await options.startWatcher(runDir, options);
  }
  const interval = Number(options.watchIntervalSec || DEFAULT_WATCH_INTERVAL_SEC);
  const maxAge = Number(options.watchMaxAgeSec || DEFAULT_WATCH_MAX_AGE_SEC);
  const logPath = path.join(runDir, "background_watch.launch.log");
  const command = options.watchCommand || "gpt-mcp-bridge";
  const child = spawn(
    command,
    ["--watch-run", runDir, "--interval", String(interval), "--max-age", String(maxAge)],
    {
      detached: true,
      stdio: "ignore",
    },
  );
  child.unref();
  await fs.appendFile(logPath, `${new Date().toISOString()} started pid=${child.pid || ""}\n`).catch(() => {});
  await writeStatus(runDir, {
    background_watch_started_at: new Date().toISOString(),
    background_watch_pid: child.pid || null,
    background_watch_interval_sec: interval,
    background_watch_expires_at: new Date(Date.now() + maxAge * 1000).toISOString(),
  });
  return { pid: child.pid || null };
}

async function submitRun(runDir, options = {}) {
  const browser = options.browser || await setupChrome();
  const timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const earlyTimeoutMs = options.earlyTimeoutMs ?? DEFAULT_EARLY_OBSERVE_MS;
  const selectApp = Boolean(options.selectApp);
  const waitFinal = Boolean(options.waitFinal);
  const promptPath = path.join(runDir, "chatgpt_trigger_prompt.md");
  const prompt = await fs.readFile(promptPath, "utf8");
  const status = await writeStatus(runDir, { state: "auto_submitting" });
  const tab = await browser.tabs.new();
  const tabId = tabIdValue(tab);
  try {
    await writeStatus(runDir, { state: "auto_submitting", chatgpt_tab_id: tabId });
    await tab.goto(CHATGPT_URL);
    if (typeof tab.waitForLoadState === "function") {
      await tab.waitForLoadState("domcontentloaded", { timeoutMs: 30000 }).catch(() => {});
    }
    const appSelectionMode = await ensureBridgeAppSelected(tab, options.appName || APP_NAME, { forceSlash: selectApp });
    await submitPrompt(tab, prompt);
    const chatgptUrl = typeof tab.url === "function" ? await tab.url().catch(() => "") : "";
    await writeStatus(runDir, {
      state: "submitted_to_chatgpt",
      chatgpt_tab_id: tabId,
      chatgpt_url: chatgptUrl,
      submitted_at: new Date().toISOString(),
      auto_submit_runner: "gpt_mcp_chrome_runner",
      auto_submit_mode: appSelectionMode,
    });
    if (!waitFinal) {
      const observed = await waitForEarlyObservation(runDir, earlyTimeoutMs);
      if (observed.ok && observed.state === "completed_mcp_saved") {
        await writeStatus(runDir, {
          state: "completed_mcp_saved",
          early_observation_state: observed.state,
        });
        return { runDir, status: "completed_mcp_saved", tabId };
      }
      const watch = await startBackgroundWatcher(runDir, options).catch(async (watchError) => {
        await writeStatus(runDir, {
          background_watch_error: String(watchError?.message || watchError).slice(0, 500),
        });
        return { pid: null, error: String(watchError?.message || watchError) };
      });
      if (observed.ok) {
        const state = observed.state === "completed_mcp_saved"
          ? "completed_mcp_saved"
          : "submitted_observed_background_watch_started";
        await writeStatus(runDir, {
          state,
          early_observation_state: observed.state,
          background_watch_pid: watch.pid || null,
        });
        return { runDir, status: state, tabId, backgroundWatchPid: watch.pid || null };
      }
      await writeStatus(runDir, {
        state: "tool_call_not_observed_background_watch_started",
        early_observation_state: observed.state,
        error: "No MCP tool call was observed during the early observation window; page kept open and background watcher started.",
        background_watch_pid: watch.pid || null,
      });
      return {
        runDir,
        status: "tool_call_not_observed_background_watch_started",
        tabId,
        backgroundWatchPid: watch.pid || null,
      };
    }
    const waited = await waitForResponse(runDir, timeoutMs);
    if (!waited.ok) {
      await writeStatus(runDir, {
        state: waited.state,
        chatgpt_tab_id: tabId,
        chatgpt_url: chatgptUrl,
        error: "ChatGPT did not save response.md before timeout; page kept open.",
      });
    }
    return { runDir, status: waited.ok ? "completed_mcp_saved" : waited.state, tabId };
  } catch (error) {
    const text = String(error?.message || error);
    let state = "submit_failed";
    if (/log in|login|登录|sign in/i.test(text)) state = "login_required";
    if (/captcha|verify|verification|验证|人机/i.test(text)) state = "human_verification_required";
    if (/GPT Review Bridge|app/i.test(text)) state = "app_unavailable";
    await writeStatus(runDir, {
      state,
      chatgpt_tab_id: tabId,
      error: text.slice(0, 500),
      page_kept_open: true,
    });
    return { runDir, status: state, tabId, error: text };
  }
}

async function mapWithConcurrency(items, concurrency, worker) {
  const results = new Array(items.length);
  let index = 0;
  const workers = Array.from({ length: Math.min(concurrency, items.length) }, async () => {
    while (index < items.length) {
      const current = index;
      index += 1;
      results[current] = await worker(items[current], current);
    }
  });
  await Promise.all(workers);
  return results;
}

async function submitRuns(runDirs, options = {}) {
  const concurrency = Math.min(Math.max(1, Number(options.concurrency || DEFAULT_CONCURRENCY)), MAX_CONCURRENCY);
  const browser = options.browser || await setupChrome();
  return await mapWithConcurrency(runDirs, concurrency, (runDir) => submitRun(runDir, { ...options, browser }));
}

function parseArgs(argv) {
  const out = {
    runDirs: [],
    concurrency: DEFAULT_CONCURRENCY,
    timeoutMs: DEFAULT_TIMEOUT_MS,
    earlyTimeoutMs: DEFAULT_EARLY_OBSERVE_MS,
    watchIntervalSec: DEFAULT_WATCH_INTERVAL_SEC,
    watchMaxAgeSec: DEFAULT_WATCH_MAX_AGE_SEC,
    selectApp: false,
    waitFinal: false,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--concurrency") {
      out.concurrency = Number(argv[++i] || DEFAULT_CONCURRENCY);
    } else if (arg === "--timeout") {
      out.timeoutMs = Number(argv[++i] || 1200) * 1000;
    } else if (arg === "--early-timeout") {
      out.earlyTimeoutMs = Number(argv[++i] || 60) * 1000;
    } else if (arg === "--watch-interval") {
      out.watchIntervalSec = Number(argv[++i] || DEFAULT_WATCH_INTERVAL_SEC);
    } else if (arg === "--watch-max-age") {
      out.watchMaxAgeSec = Number(argv[++i] || DEFAULT_WATCH_MAX_AGE_SEC);
    } else if (arg === "--select-app" || arg === "--slash-app") {
      out.selectApp = true;
    } else if (arg === "--wait-final") {
      out.waitFinal = true;
    } else if (arg === "--help" || arg === "-h") {
      out.help = true;
    } else {
      out.runDirs.push(path.resolve(arg));
    }
  }
  return out;
}

async function main(argv = process.argv.slice(2)) {
  const args = parseArgs(argv);
  if (args.help || !args.runDirs.length) {
    console.log("usage: node gpt_mcp_chrome_runner.mjs [--concurrency N] [--timeout SECONDS] [--early-timeout SECONDS] [--wait-final] [--select-app] RUN_DIR...");
    return args.help ? 0 : 1;
  }
  const results = await submitRuns(args.runDirs, {
    concurrency: args.concurrency,
    timeoutMs: args.timeoutMs,
    earlyTimeoutMs: args.earlyTimeoutMs,
    watchIntervalSec: args.watchIntervalSec,
    watchMaxAgeSec: args.watchMaxAgeSec,
    selectApp: args.selectApp,
    waitFinal: args.waitFinal,
  });
  console.log(JSON.stringify({ results }, null, 2));
  const okStatuses = new Set([
    "completed_mcp_saved",
    "submitted_observed_background_watch_started",
    "tool_call_not_observed_background_watch_started",
  ]);
  return results.every((item) => okStatuses.has(item.status)) ? 0 : 1;
}

const hasProcess = typeof process !== "undefined";
const invokedPath = hasProcess && process.argv?.[1] ? path.resolve(process.argv[1]) : "";
if (hasProcess && invokedPath && invokedPath === path.resolve(new URL(import.meta.url).pathname)) {
  main().then((code) => {
    process.exitCode = code;
  }).catch((error) => {
    console.error(error && error.stack ? error.stack : String(error));
    process.exitCode = 1;
  });
}

export {
  APP_NAME,
  DEFAULT_CONCURRENCY,
  MAX_CONCURRENCY,
  clickSendButton,
  activateBridgeApp,
  ensureBridgeAppSelected,
  fillComposer,
  findComposer,
  parseArgs,
  selectBridgeApp,
  startBackgroundWatcher,
  submitPrompt,
  submitRun,
  submitRuns,
  toolAuditObserved,
  waitForEarlyObservation,
  waitForResponse,
  writeStatus,
};
