import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import urllib.request
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "gpt_mcp_bridge.py"
SPEC = importlib.util.spec_from_file_location("gpt_mcp_bridge", SCRIPT)
bridge = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = bridge
SPEC.loader.exec_module(bridge)


class GptMcpBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.project = self.base / "project"
        self.project.mkdir()
        (self.project / "README.md").write_text("# Demo\nSafe content\n", encoding="utf-8")
        (self.project / "notes.txt").write_text("Important local note\n", encoding="utf-8")
        (self.project / ".env").write_text("DEMO_PLACEHOLDER=example-sensitive-value\n", encoding="utf-8")
        self.old_cwd = Path.cwd()
        os.chdir(self.project)
        self.patches = [
            mock.patch.object(bridge, "STATE_ROOT", self.base / "state"),
            mock.patch.object(bridge, "RUN_DIR", self.base / "state" / "runs"),
            mock.patch.object(bridge, "LOCK_DIR", self.base / "state" / "locks"),
            mock.patch.object(bridge, "REGISTRY_PATH", self.base / "state" / "run_registry.json"),
            mock.patch.object(bridge, "BRIDGE_TOKEN_PATH", self.base / "state" / "bridge_token.json"),
            mock.patch.object(bridge, "MARKETPLACE_PATH", self.base / "marketplace.json"),
            mock.patch.object(bridge, "CODEX_SKILL_DIR", self.base / "codex_skill"),
            mock.patch.object(bridge, "AGENTS_SKILL_DIR", self.base / "agents_skill"),
            mock.patch.object(bridge, "PLUGIN_CACHE_ROOT", self.base / "cache" / "gpt-mcp-bridge" / "0.1.0"),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        os.chdir(self.old_cwd)
        self.tmp.cleanup()

    def parse(self, *argv):
        return bridge.build_parser().parse_args(list(argv))

    def prepare(self):
        args = self.parse("--topic", "unit", "--project-root", str(self.project), "Review")
        with contextlib.redirect_stdout(io.StringIO()):
            return bridge.prepare_run(args)

    def status(self, run_dir):
        return json.loads((run_dir / "status.json").read_text(encoding="utf-8"))

    def prompt_text(self, run_dir):
        return (run_dir / "chatgpt_trigger_prompt.md").read_text(encoding="utf-8")

    def test_prepare_run_writes_allowlist_without_sensitive_source_in_list_tool(self):
        run_dir = self.prepare()
        manifest = json.loads((run_dir / "bundle_manifest.json").read_text(encoding="utf-8"))
        archives = {row["archive"] for row in manifest["files"]}
        self.assertIn("README.md", archives)
        self.assertIn("notes.txt", archives)
        self.assertNotIn(".env", archives)
        store = bridge.RunStore(run_dir)
        public_rows = store.public_file_rows()
        self.assertTrue(public_rows)
        self.assertNotIn("source", public_rows[0])

    def test_review_packet_instructs_optional_response_save(self):
        run_dir = self.prepare()
        packet = (run_dir / "review_packet.md").read_text(encoding="utf-8")
        self.assertIn("save_review_response", packet)
        self.assertIn("GPT MCP Bridge review", packet)
        self.assertNotIn(str(self.project), packet)
        self.assertNotIn("Project label", packet)

    def test_read_file_chunk_uses_allowlisted_hash(self):
        run_dir = self.prepare()
        store = bridge.RunStore(run_dir)
        result = store.call_tool("read_file_chunk", {"file_id": "f0001", "offset": 0, "limit": 200})
        text = result["content"][0]["text"]
        self.assertIn("content", text)
        self.assertIn("Demo", text)
        (self.project / "README.md").write_text("changed\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            store.call_tool("read_file_chunk", {"file_id": "f0001"})

    def test_save_review_response_only_writes_run_artifact(self):
        run_dir = self.prepare()
        store = bridge.RunStore(run_dir)
        status = self.status(run_dir)
        save_ref = bridge.read_trigger_secrets(run_dir)["save_ref"]
        result = store.call_tool(
            "save_review_response",
            {
                "run_ref": status["run_ref"],
                "save_ref": save_ref,
                "response_markdown": "GPT MCP Bridge review\nDone",
            },
        )
        self.assertFalse(result["isError"])
        self.assertEqual((run_dir / "response.md").read_text(encoding="utf-8"), "GPT MCP Bridge review\nDone\n")
        status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["state"], "completed_mcp_saved")

    def test_prepare_registers_run_and_generates_trigger_prompt(self):
        run_dir = self.prepare()
        status = self.status(run_dir)
        registry = bridge.load_registry()
        self.assertIn(status["run_ref"], registry["runs"])
        self.assertEqual(Path(registry["runs"][status["run_ref"]]["run_dir"]).resolve(), run_dir.resolve())
        self.assertIn("save_ref_digest", status)
        self.assertNotIn("save_ref", status)
        self.assertNotIn("save_key_digest", status)
        self.assertNotIn("save_key", status)
        self.assertNotIn("write_token_digest", status)
        self.assertNotIn("write_token", status)
        prompt = self.prompt_text(run_dir)
        self.assertIn(status["run_ref"], prompt)
        self.assertIn("save_ref", prompt)
        self.assertNotIn("review_handle", prompt)
        self.assertNotIn("save_key", prompt)
        self.assertNotIn("write_token", prompt)
        self.assertIn("如果工具列表里有 `begin_review`", prompt)
        self.assertIn("如果没有这个工具，跳过本步继续", prompt)
        self.assertIn("save_review_response", prompt)
        self.assertNotIn(str(self.project), prompt)
        self.assertNotIn(self.project.name, prompt)

    def test_global_resolver_routes_two_runs_by_review_handle(self):
        run_a = self.prepare()
        other = self.base / "other"
        other.mkdir()
        (other / "README.md").write_text("# Other\nDifferent content\n", encoding="utf-8")
        args = self.parse("--topic", "other", "--project-root", str(other), "Review other")
        with contextlib.redirect_stdout(io.StringIO()):
            run_b = bridge.prepare_run(args)
        status_a = self.status(run_a)
        status_b = self.status(run_b)
        store_a = bridge.resolve_store_for_handle(status_a["run_ref"])
        store_b = bridge.resolve_store_for_handle(status_b["run_ref"])
        text_a = store_a.call_tool("get_review_packet", {"run_ref": status_a["run_ref"]})["content"][0]["text"]
        text_b = store_b.call_tool("get_review_packet", {"run_ref": status_b["run_ref"]})["content"][0]["text"]
        self.assertIn("Topic: unit", text_a)
        self.assertIn("Topic: other", text_b)
        self.assertNotEqual(store_a.run_dir, store_b.run_dir)

    def test_save_key_is_required_single_use_and_run_scoped_with_legacy_alias(self):
        run_dir = self.prepare()
        status = self.status(run_dir)
        run_ref = status["run_ref"]
        save_ref = bridge.read_trigger_secrets(run_dir)["save_ref"]
        store = bridge.resolve_store_for_handle(run_ref)
        with self.assertRaisesRegex(ValueError, "save_ref_mismatch"):
            store.call_tool(
                "save_review_response",
                {"run_ref": run_ref, "save_ref": "wrong", "response_markdown": "Bad"},
            )
        store.call_tool(
            "save_review_response",
            {"run_ref": run_ref, "save_ref": save_ref, "response_markdown": "GPT MCP Bridge review\nDone"},
        )
        again = store.call_tool(
            "save_review_response",
            {"review_handle": run_ref, "write_token": save_ref, "response_markdown": "GPT MCP Bridge review\nDone"},
        )
        self.assertIn("already_saved", again["content"][0]["text"])
        with self.assertRaisesRegex(ValueError, "response_already_saved"):
            store.call_tool(
                "save_review_response",
                {"review_handle": run_ref, "save_key": save_ref, "response_markdown": "Different"},
            )

    def test_global_streamable_post_routes_by_handle(self):
        run_dir = self.prepare()
        status = self.status(run_dir)
        token = "unit-token"
        state = bridge.McpState(None, token, global_mode=True)
        server = bridge.ThreadingHTTPServer(("127.0.0.1", 0), bridge.McpHandler)
        server.mcp_state = state
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            payload = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "get_run_context",
                    "arguments": {"run_ref": status["run_ref"]},
                },
            }
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/sse/{token}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            response = json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))
            text = response["result"]["content"][0]["text"]
            self.assertIn(status["run_id"], text)
            self.assertNotIn(str(self.project), text)
        finally:
            server.shutdown()
            server.server_close()

    def test_tool_definitions_include_core_tools(self):
        names = {tool["name"] for tool in bridge.tool_definitions()}
        self.assertIn("get_review_packet", names)
        self.assertIn("list_files", names)
        self.assertIn("read_file_chunk", names)
        self.assertIn("save_review_response", names)
        self.assertIn("begin_review", names)
        begin_tool = next(tool for tool in bridge.tool_definitions() if tool["name"] == "begin_review")
        self.assertIn("run_ref", begin_tool["inputSchema"]["required"])
        get_context = next(tool for tool in bridge.tool_definitions() if tool["name"] == "get_run_context")
        self.assertIn("run_ref", get_context["inputSchema"]["required"])
        save_tool = next(tool for tool in bridge.tool_definitions() if tool["name"] == "save_review_response")
        self.assertIn("save_ref", save_tool["inputSchema"]["required"])
        self.assertNotIn("save_key", save_tool["inputSchema"]["required"])
        self.assertNotIn("write_token", save_tool["inputSchema"]["required"])

    def test_auto_submit_invokes_chrome_runner_with_bounded_concurrency(self):
        run_dir = self.prepare()
        completed = mock.Mock(returncode=0)
        with mock.patch.object(bridge.subprocess, "run", return_value=completed) as run_mock:
            self.assertEqual(bridge.auto_submit([str(run_dir)], concurrency=99, timeout=7), 0)
        cmd = run_mock.call_args.args[0]
        self.assertEqual(cmd[0], "node")
        self.assertTrue(cmd[1].endswith("gpt_mcp_chrome_runner.mjs"))
        self.assertIn("--concurrency", cmd)
        self.assertEqual(cmd[cmd.index("--concurrency") + 1], str(bridge.MAX_AUTO_SUBMIT_CONCURRENCY))
        self.assertEqual(cmd[cmd.index("--timeout") + 1], "7")
        self.assertIn("--early-timeout", cmd)
        self.assertIn("--watch-interval", cmd)
        self.assertIn("--watch-max-age", cmd)
        self.assertNotIn("--wait-final", cmd)
        self.assertNotIn("--select-app", cmd)
        self.assertEqual(Path(cmd[-1]).resolve(), run_dir.resolve())

        with mock.patch.object(bridge.subprocess, "run", return_value=completed) as run_mock:
            self.assertEqual(
                bridge.auto_submit([str(run_dir)], concurrency=1, timeout=7, select_app=True, wait_final=True),
                0,
            )
        cmd = run_mock.call_args.args[0]
        self.assertIn("--select-app", cmd)
        self.assertIn("--wait-final", cmd)

    def test_begin_review_records_early_tool_signal(self):
        run_dir = self.prepare()
        status = self.status(run_dir)
        store = bridge.resolve_store_for_handle(status["run_ref"])
        result = store.call_tool("begin_review", {"run_ref": status["run_ref"]})
        self.assertFalse(result["isError"])
        status = self.status(run_dir)
        self.assertEqual(status["state"], "tool_call_observed")
        self.assertTrue(status["begin_review_seen"])
        self.assertIn("first_tool_seen_at", status)

    def test_watch_run_once_records_completed_observed_missing_and_timeout(self):
        run_dir = self.prepare()
        state = bridge.watch_run_once(run_dir)
        self.assertEqual(state, "tool_call_not_observed")
        self.assertEqual(self.status(run_dir)["state"], "tool_call_not_observed")

        audit = run_dir / "mcp_audit.jsonl"
        audit.write_text('{"event": "tool", "tool": "get_run_context"}\n', encoding="utf-8")
        state = bridge.watch_run_once(run_dir)
        self.assertEqual(state, "in_progress_observed")
        self.assertEqual(self.status(run_dir)["state"], "in_progress_observed")

        (run_dir / "response.md").write_text("GPT MCP Bridge review\nDone\n", encoding="utf-8")
        state = bridge.watch_run_once(run_dir)
        self.assertEqual(state, "completed_mcp_saved")
        self.assertEqual(self.status(run_dir)["state"], "completed_mcp_saved")

        run_timeout = self.prepare()
        state = bridge.watch_run_once(run_timeout, started_at=time.time() - 4000, max_age=3600)
        self.assertEqual(state, "background_watch_timeout")
        self.assertEqual(self.status(run_timeout)["state"], "background_watch_timeout")

    def test_streamable_http_post_to_sse_endpoint_initializes(self):
        run_dir = self.prepare()
        token = "unit-token"
        state = bridge.McpState(bridge.RunStore(run_dir), token)
        server = bridge.ThreadingHTTPServer(("127.0.0.1", 0), bridge.McpHandler)
        server.mcp_state = state
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            }
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/sse/{token}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            response = json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))
            self.assertEqual(response["id"], 1)
            self.assertEqual(response["result"]["serverInfo"]["name"], "gpt-mcp-bridge")
            self.assertEqual(response["result"]["protocolVersion"], "2025-11-25")
        finally:
            server.shutdown()
            server.server_close()

    def test_optional_discovery_methods_return_empty_lists(self):
        run_dir = self.prepare()
        store = bridge.RunStore(run_dir)
        state = bridge.McpState(store, "unit-token")
        handler = object.__new__(bridge.McpHandler)
        server = mock.Mock()
        server.mcp_state = state
        handler.server = server
        self.assertEqual(handler._dispatch("resources/list", {}), {"resources": []})
        self.assertEqual(handler._dispatch("resources/templates/list", {}), {"resourceTemplates": []})
        self.assertEqual(handler._dispatch("prompts/list", {}), {"prompts": []})

    def test_doctor_mentions_tokenized_url_and_cloudflared(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bridge.doctor()
        text = out.getvalue()
        self.assertIn("mcp_url_shape: https://PUBLIC-TUNNEL/sse/<random-token>", text)
        self.assertIn("cloudflared:", text)
        self.assertIn("global_concurrent_mode:", text)
        self.assertIn("registry:", text)
        self.assertIn("save_ref_schema:", text)
        self.assertIn("auto_submit:", text)
        self.assertIn("manual_refresh_required:", text)

    def test_clean_prunes_registry_for_removed_runs(self):
        run_dir = self.prepare()
        status = self.status(run_dir)
        self.assertIn(status["run_ref"], bridge.load_registry()["runs"])
        old = time.time() - 40 * 24 * 60 * 60
        os.utime(run_dir, (old, old))
        bridge.clean_runs(30)
        self.assertNotIn(status["run_ref"], bridge.load_registry()["runs"])

    def test_repair_install_writes_marketplace_and_skill_copies(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(bridge.repair_install(), 0)
        marketplace = json.loads(bridge.MARKETPLACE_PATH.read_text(encoding="utf-8"))
        self.assertTrue(any(item["name"] == "gpt-mcp-bridge" for item in marketplace["plugins"]))
        self.assertTrue((bridge.CODEX_SKILL_DIR / "SKILL.md").exists())
        self.assertTrue((bridge.AGENTS_SKILL_DIR / "SKILL.md").exists())


if __name__ == "__main__":
    unittest.main()
