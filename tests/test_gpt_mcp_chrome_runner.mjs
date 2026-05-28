import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";

const runner = await import(`../scripts/gpt_mcp_chrome_runner.mjs?test=${Date.now()}`);

async function makeRun(root, name, response = true) {
  const runDir = path.join(root, name);
  await fs.mkdir(runDir, { recursive: true });
  await fs.writeFile(path.join(runDir, "chatgpt_trigger_prompt.md"), `prompt for ${name}\n`);
  await fs.writeFile(path.join(runDir, "status.json"), JSON.stringify({
    run_id: name,
    state: "prepared",
    review_handle: `${name}-handle`,
  }, null, 2) + "\n");
  if (response) {
    await fs.writeFile(path.join(runDir, "response.md"), `response for ${name}\n`);
  }
  return runDir;
}

class FakeElement {
  constructor(tab, kind) {
    this.tab = tab;
    this.kind = kind;
  }
  async isVisible() {
    return true;
  }
  async isEnabled() {
    return true;
  }
  async click() {
    this.tab.actions.push(`click:${this.kind}`);
  }
  async fill(text) {
    this.tab.actions.push(`fill:${text}`);
  }
  async press(key) {
    this.tab.actions.push(`press:${key}`);
  }
  async type(text) {
    this.tab.actions.push(`type:${text}`);
  }
}

class FakeLocator {
  constructor(tab, selector, count = 1) {
    this.tab = tab;
    this.selector = selector;
    this._count = count;
  }
  async count() {
    return this._count;
  }
  nth() {
    return new FakeElement(this.tab, this.selector.includes("send") || this.selector.includes("Send") ? "send" : this.selector);
  }
}

class FakeTab {
  constructor(id, options = {}) {
    this.id = id;
    this.closed = false;
    this.actions = [];
    this.appButtonAvailable = options.appButtonAvailable !== false;
    this.playwright = {
      locator: (selector) => {
        const isComposer = selector === "textarea";
        const isSend = selector.includes("send-button") || selector.includes("Send");
        return new FakeLocator(this, selector, isComposer || isSend ? 1 : 0);
      },
      getByText: (text) => new FakeLocator(this, `text:${text}`, 1),
      evaluate: async (_fn, arg) => {
        if (arg === runner.APP_NAME && this.appButtonAvailable) {
          this.actions.push(`click:visible-app:${arg}`);
          return { clicked: true };
        }
        return { clicked: false, reason: "app_button_not_found" };
      },
      keyboard: {
        insertText: async (text) => this.actions.push(`insertText:${text}`),
      },
    };
    this.cua = {
      type: async ({ text }) => this.actions.push(`cuaType:${text}`),
    };
    this.clipboard = {
      readText: async () => {
        throw new Error("clipboard read must not be used");
      },
      writeText: async () => {
        throw new Error("clipboard write must not be used");
      },
    };
  }
  async goto(url) {
    this.actions.push(`goto:${url}`);
  }
  async url() {
    return "https://chatgpt.com/";
  }
  async close() {
    this.closed = true;
  }
}

class FakeBrowser {
  constructor(options = {}) {
    this.options = options;
    this.tabsCreated = [];
    this.tabs = {
      new: async () => {
        const tab = new FakeTab(String(this.tabsCreated.length + 1), this.options);
        this.tabsCreated.push(tab);
        return tab;
      },
    };
  }
}

const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "gpt-mcp-chrome-runner-"));

{
  const runDir = await makeRun(tmp, "success-a", true);
  const browser = new FakeBrowser();
  const result = await runner.submitRun(runDir, { browser, timeoutMs: 10 });
  assert.equal(result.status, "completed_mcp_saved");
  assert.equal(browser.tabsCreated.length, 1);
  assert.equal(browser.tabsCreated[0].closed, false);
  assert.ok(!browser.tabsCreated[0].actions.includes("fill:/g"));
  assert.ok(browser.tabsCreated[0].actions.includes("click:visible-app:GPT Review Bridge"));
  assert.ok(browser.tabsCreated[0].actions.includes("fill:prompt for success-a\n"));
  assert.ok(browser.tabsCreated[0].actions.includes("click:send"));
  const status = JSON.parse(await fs.readFile(path.join(runDir, "status.json"), "utf8"));
  assert.equal(status.state, "completed_mcp_saved");
  assert.equal(status.chatgpt_tab_id, "1");
  assert.equal(status.auto_submit_mode, "visible_app_button");
}

{
  const runDir = await makeRun(tmp, "slash-a", true);
  const browser = new FakeBrowser();
  const result = await runner.submitRun(runDir, { browser, timeoutMs: 10, selectApp: true });
  assert.equal(result.status, "completed_mcp_saved");
  assert.ok(browser.tabsCreated[0].actions.includes("fill:/g"));
  assert.ok(browser.tabsCreated[0].actions.includes("click:text:GPT Review Bridge"));
  assert.ok(browser.tabsCreated[0].actions.includes("fill:prompt for slash-a\n"));
  const status = JSON.parse(await fs.readFile(path.join(runDir, "status.json"), "utf8"));
  assert.equal(status.auto_submit_mode, "slash_app_picker");
}

{
  const runDir = await makeRun(tmp, "fallback-slash-a", true);
  const browser = new FakeBrowser({ appButtonAvailable: false });
  const result = await runner.submitRun(runDir, { browser, timeoutMs: 10 });
  assert.equal(result.status, "completed_mcp_saved");
  assert.ok(browser.tabsCreated[0].actions.includes("fill:/g"));
  assert.ok(browser.tabsCreated[0].actions.includes("click:text:GPT Review Bridge"));
  const status = JSON.parse(await fs.readFile(path.join(runDir, "status.json"), "utf8"));
  assert.equal(status.auto_submit_mode, "slash_app_picker");
}

{
  const runA = await makeRun(tmp, "batch-a", true);
  const runB = await makeRun(tmp, "batch-b", true);
  const browser = new FakeBrowser();
  const results = await runner.submitRuns([runA, runB], { browser, concurrency: 3, timeoutMs: 10 });
  assert.equal(results.length, 2);
  assert.equal(browser.tabsCreated.length, 2);
  assert.equal(browser.tabsCreated[0].closed, false);
  assert.equal(browser.tabsCreated[1].closed, false);
}

{
  const runDir = await makeRun(tmp, "timeout-a", false);
  const browser = new FakeBrowser();
  const result = await runner.submitRun(runDir, {
    browser,
    earlyTimeoutMs: 1,
    startWatcher: async () => ({ pid: 12345 }),
  });
  assert.equal(result.status, "tool_call_not_observed_background_watch_started");
  const status = JSON.parse(await fs.readFile(path.join(runDir, "status.json"), "utf8"));
  assert.equal(status.state, "tool_call_not_observed_background_watch_started");
  assert.match(status.error, /No MCP tool call/);
  assert.equal(status.background_watch_pid, 12345);
  assert.equal(browser.tabsCreated[0].closed, false);
}

{
  const runDir = await makeRun(tmp, "observed-a", false);
  await fs.writeFile(path.join(runDir, "mcp_audit.jsonl"), '{"event": "tool", "tool": "begin_review"}\\n');
  const browser = new FakeBrowser();
  const result = await runner.submitRun(runDir, {
    browser,
    earlyTimeoutMs: 10,
    startWatcher: async () => ({ pid: 23456 }),
  });
  assert.equal(result.status, "submitted_observed_background_watch_started");
  const status = JSON.parse(await fs.readFile(path.join(runDir, "status.json"), "utf8"));
  assert.equal(status.state, "submitted_observed_background_watch_started");
  assert.equal(status.background_watch_pid, 23456);
}

{
  const runDir = await makeRun(tmp, "wait-final-timeout-a", false);
  const browser = new FakeBrowser();
  const result = await runner.submitRun(runDir, { browser, timeoutMs: 1, waitFinal: true });
  assert.equal(result.status, "submitted_wait_timeout");
  const status = JSON.parse(await fs.readFile(path.join(runDir, "status.json"), "utf8"));
  assert.equal(status.state, "submitted_wait_timeout");
  assert.match(status.error, /response\.md/);
  assert.equal(browser.tabsCreated[0].closed, false);
}

{
  const args = runner.parseArgs([
    "--concurrency", "9",
    "--timeout", "7",
    "--early-timeout", "3",
    "--watch-interval", "11",
    "--watch-max-age", "22",
    "--wait-final",
    "--select-app",
    "/tmp/a",
    "/tmp/b",
  ]);
  assert.equal(args.concurrency, 9);
  assert.equal(args.timeoutMs, 7000);
  assert.equal(args.earlyTimeoutMs, 3000);
  assert.equal(args.watchIntervalSec, 11);
  assert.equal(args.watchMaxAgeSec, 22);
  assert.equal(args.waitFinal, true);
  assert.equal(args.selectApp, true);
  assert.deepEqual(args.runDirs, ["/tmp/a", "/tmp/b"]);
  assert.equal(runner.DEFAULT_CONCURRENCY, 3);
  assert.equal(runner.MAX_CONCURRENCY, 5);
}

await fs.rm(tmp, { recursive: true, force: true });
