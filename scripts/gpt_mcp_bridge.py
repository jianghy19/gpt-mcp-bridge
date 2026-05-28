#!/usr/bin/env python3
"""Prepare and serve local ChatGPT MCP review bridge runs."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import queue
import resource
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


STATE_ROOT = Path.home() / ".codex" / "gpt-mcp-bridge"
RUN_DIR = STATE_ROOT / "runs"
LOCK_DIR = STATE_ROOT / "locks"
REGISTRY_PATH = STATE_ROOT / "run_registry.json"
BRIDGE_TOKEN_PATH = STATE_ROOT / "bridge_token.json"
MARKETPLACE_PATH = Path.home() / ".agents" / "plugins" / "marketplace.json"
PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CODEX_SKILL_DIR = Path.home() / ".codex" / "skills" / "gpt-mcp-bridge"
AGENTS_SKILL_DIR = Path.home() / ".agents" / "skills" / "gpt-mcp-bridge"
PLUGIN_CACHE_ROOT = (
    Path.home()
    / ".codex"
    / "plugins"
    / "cache"
    / "local-codex-plugins"
    / "gpt-mcp-bridge"
    / "0.1.0"
)

DEFAULT_TOPIC = "default"
DEFAULT_MAX_FILES = 700
DEFAULT_MAX_FILE_BYTES = 1_500_000
DEFAULT_MAX_TOTAL_BYTES = 35_000_000
DEFAULT_MAX_SESSIONS = 30
DEFAULT_AUTO_SUBMIT_CONCURRENCY = 3
MAX_AUTO_SUBMIT_CONCURRENCY = 5
DEFAULT_AUTO_SUBMIT_TIMEOUT = 1200
DEFAULT_EARLY_OBSERVE_TIMEOUT = 60
DEFAULT_BACKGROUND_WATCH_INTERVAL = 90
DEFAULT_BACKGROUND_WATCH_MAX_AGE = 3600
READ_CHUNK_LIMIT = 64_000
ALLOWED_ORIGINS = {"https://chatgpt.com", "https://chat.openai.com"}
TEXT_SUFFIXES = {
    ".c",
    ".cc",
    ".cfg",
    ".conf",
    ".cpp",
    ".csv",
    ".css",
    ".h",
    ".hpp",
    ".html",
    ".ipynb",
    ".js",
    ".json",
    ".jsx",
    ".log",
    ".m",
    ".md",
    ".mjs",
    ".py",
    ".qmd",
    ".r",
    ".rmd",
    ".rs",
    ".sh",
    ".sql",
    ".svg",
    ".toml",
    ".ts",
    ".tsx",
    ".txt",
    ".xml",
    ".yaml",
    ".yml",
}
EXCLUDED_DIR_PARTS = {
    ".cache",
    ".codex",
    ".DS_Store",
    ".git",
    ".idea",
    ".ipynb_checkpoints",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    ".vscode",
    "__pycache__",
    "cellranger",
    "node_modules",
    "rawdata",
    "refdata",
    "server_sync",
    "venv",
}
SENSITIVE_RE = re.compile(
    r"(^|[./_ -])("
    r"\.env(?:\.|$)|api[_-]?key|auth|bearer|cookie|credential|id_ed25519|id_rsa|"
    r"keychain|localstorage|oauth|passcode|password|private[_-]?key|secret|"
    r"session(?:storage)?|token|\.gemini|\.antigravitycli|chrome[/ ]+profile|browser[/ ]+profile"
    r")($|[./_ -])",
    re.I,
)
CRITICAL_SECRET_PATTERNS = [
    re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{24,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{24,}\b"),
    re.compile(r"(?i)\b(?:authorization|bearer)\s*[:=]\s*[A-Za-z0-9._\-]{24,}"),
]


@dataclass(frozen=True)
class FileEntry:
    file_id: str
    source: Path
    archive: str
    size: int
    sha256: str
    kind: str


class FileLock:
    def __init__(self, path: Path):
        self.path = path
        self.handle: Any = None

    def __enter__(self) -> FileLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("w")
        fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.handle:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            self.handle.close()


def now_iso() -> str:
    return dt.datetime.now(dt.UTC).astimezone().isoformat(timespec="seconds")


def make_run_id() -> str:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{os.getpid()}-{secrets.token_hex(3)}"


def slugify(value: str, max_len: int = 48) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-").lower()
    return (slug or "default")[:max_len].strip("-") or "default"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def append_jsonl(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n")


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def token_matches(token: str, digest: str | None) -> bool:
    return bool(digest) and secrets.compare_digest(token_digest(token), str(digest))


def run_lock_path(run_dir: Path) -> Path:
    return LOCK_DIR / f"run-{hashlib.sha256(str(run_dir).encode('utf-8')).hexdigest()[:24]}.lock"


def registry_lock_path() -> Path:
    return LOCK_DIR / ".registry.lock"


def bridge_token_lock_path() -> Path:
    return LOCK_DIR / ".bridge-token.lock"


def _empty_registry() -> dict[str, Any]:
    return {"version": 1, "updated_at": now_iso(), "runs": {}}


def _load_registry_unlocked() -> dict[str, Any]:
    data = load_json(REGISTRY_PATH) or _empty_registry()
    runs = data.get("runs")
    if not isinstance(runs, dict):
        data["runs"] = {}
    data.setdefault("version", 1)
    return data


def load_registry() -> dict[str, Any]:
    with FileLock(registry_lock_path()):
        return _load_registry_unlocked()


def _write_registry_unlocked(registry: dict[str, Any]) -> None:
    registry["updated_at"] = now_iso()
    write_json(REGISTRY_PATH, registry)


def register_run(run_dir: Path, status: dict[str, Any]) -> None:
    handle = str(status.get("run_ref") or status.get("review_handle") or "")
    if not handle:
        raise ValueError("run_ref missing")
    with FileLock(registry_lock_path()):
        registry = _load_registry_unlocked()
        registry["runs"][handle] = {
            "run_dir": str(run_dir.resolve()),
            "run_id": status.get("run_id"),
            "topic": status.get("topic", ""),
            "project_label": status.get("project_label", ""),
            "state": status.get("state", ""),
            "registered_at": now_iso(),
        }
        _write_registry_unlocked(registry)


def update_registry_state(run_ref: str, state: str) -> None:
    if not run_ref:
        return
    with FileLock(registry_lock_path()):
        registry = _load_registry_unlocked()
        entry = registry["runs"].get(run_ref)
        if isinstance(entry, dict):
            entry["state"] = state
            entry["updated_at"] = now_iso()
            _write_registry_unlocked(registry)


def resolve_registered_run(run_ref: str) -> dict[str, Any]:
    if not run_ref:
        raise ValueError("run_ref_required")
    with FileLock(registry_lock_path()):
        registry = _load_registry_unlocked()
        entry = registry["runs"].get(run_ref)
        if not isinstance(entry, dict):
            raise ValueError("run_not_found")
        run_dir = Path(str(entry.get("run_dir") or "")).expanduser().resolve()
        if not (run_dir / "status.json").exists():
            raise ValueError("run_not_found")
        out = dict(entry)
        out["run_dir"] = str(run_dir)
        return out


def resolve_store_for_handle(run_ref: str) -> "RunStore":
    entry = resolve_registered_run(run_ref)
    return RunStore(Path(entry["run_dir"]), review_handle=run_ref)


def get_bridge_token() -> str:
    with FileLock(bridge_token_lock_path()):
        data = load_json(BRIDGE_TOKEN_PATH) or {}
        token = data.get("bridge_token")
        if isinstance(token, str) and token:
            return token
        token = secrets.token_urlsafe(32)
        write_json(BRIDGE_TOKEN_PATH, {"created_at": now_iso(), "bridge_token": token})
        return token


def read_trigger_secrets(run_dir: Path) -> dict[str, str]:
    text = (run_dir / "chatgpt_trigger_prompt.md").read_text(encoding="utf-8")
    run_ref = re.search(r"run_ref:\s*`([^`]+)`", text)
    handle = re.search(r"review_handle:\s*`([^`]+)`", text)
    save_ref = re.search(r"save_ref:\s*`([^`]+)`", text)
    save_key = re.search(r"save_key:\s*`([^`]+)`", text)
    legacy_token = re.search(r"write_token:\s*`([^`]+)`", text)
    return {
        "run_ref": run_ref.group(1) if run_ref else "",
        "review_handle": handle.group(1) if handle else "",
        "save_ref": save_ref.group(1) if save_ref else "",
        "save_key": save_key.group(1) if save_key else "",
        "write_token": legacy_token.group(1) if legacy_token else "",
    }


def project_root(cwd: Path) -> Path:
    try:
        import subprocess

        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            text=True,
            capture_output=True,
            check=True,
        )
        return Path(result.stdout.strip()).resolve()
    except Exception:
        return cwd.resolve()


def looks_text(path: Path) -> bool:
    if path.suffix.lower() in TEXT_SUFFIXES:
        return True
    try:
        chunk = path.read_bytes()[:4096]
    except Exception:
        return False
    if b"\0" in chunk:
        return False
    try:
        chunk.decode("utf-8")
        return True
    except Exception:
        return False


def path_is_sensitive(rel: Path) -> bool:
    parts = {part.lower() for part in rel.parts}
    if parts & {".ssh", ".gnupg", "keychains", "cookies"}:
        return True
    return bool(SENSITIVE_RE.search(rel.as_posix()))


def should_exclude(rel: Path) -> str | None:
    lower_parts = {part.lower() for part in rel.parts}
    if lower_parts & {part.lower() for part in EXCLUDED_DIR_PARTS}:
        return "excluded_directory"
    if path_is_sensitive(rel):
        return "sensitive_path"
    return None


def scan_critical_secrets(path: Path, limit: int = 2_000_000) -> list[str]:
    if not looks_text(path):
        return []
    try:
        text = path.read_text(errors="replace")[:limit]
    except Exception:
        return []
    return [pattern.pattern for pattern in CRITICAL_SECRET_PATTERNS if pattern.search(text)]


def collect_files(
    root: Path,
    explicit_files: list[Path],
    *,
    max_files: int,
    max_file_bytes: int,
    max_total_bytes: int,
) -> tuple[list[FileEntry], list[dict[str, Any]]]:
    root = root.expanduser().resolve()
    entries: list[FileEntry] = []
    excluded: list[dict[str, Any]] = []
    total = 0
    seen: set[Path] = set()

    def add(path: Path, archive: str, force: bool = False) -> None:
        nonlocal total
        resolved = path.expanduser().resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        if not resolved.exists() or not resolved.is_file():
            excluded.append({"path": str(resolved), "archive": archive, "reason": "missing_or_not_file"})
            return
        try:
            rel = resolved.relative_to(root)
        except ValueError:
            rel = Path(archive)
        reason = should_exclude(rel)
        if reason and not force:
            excluded.append({"path": str(resolved), "archive": archive, "reason": reason})
            return
        size = resolved.stat().st_size
        if size > max_file_bytes and not force:
            excluded.append({"path": str(resolved), "archive": archive, "reason": "max_file_bytes", "size": size})
            return
        is_text = looks_text(resolved)
        if not is_text and not force:
            excluded.append({"path": str(resolved), "archive": archive, "reason": "unsupported_binary", "size": size})
            return
        critical = scan_critical_secrets(resolved)
        if critical:
            excluded.append({"path": str(resolved), "archive": archive, "reason": "critical_secret_pattern"})
            return
        if len(entries) >= max_files and not force:
            excluded.append({"path": str(resolved), "archive": archive, "reason": "max_files"})
            return
        if total + size > max_total_bytes and not force:
            excluded.append({"path": str(resolved), "archive": archive, "reason": "max_total_bytes", "size": size})
            return
        total += size
        file_id = f"f{len(entries) + 1:04d}"
        entries.append(FileEntry(file_id, resolved, archive, size, sha256_file(resolved), "text" if is_text else "binary"))

    for path in explicit_files:
        archive = f"explicit/{path.expanduser().resolve().name}"
        add(path, archive, force=True)

    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        try:
            rel = path.relative_to(root)
        except ValueError:
            continue
        reason = should_exclude(rel)
        if reason:
            excluded.append({"path": str(path), "archive": rel.as_posix(), "reason": reason})
            continue
        add(path, rel.as_posix())
    return entries, excluded


def public_run_label(run_id: str) -> str:
    return f"review-{run_id.rsplit('-', 1)[-1]}"


def public_run_ref() -> str:
    return f"run-{secrets.token_hex(6)}"


def public_save_ref() -> str:
    return f"save-{secrets.token_hex(6)}"


def build_review_packet(args: argparse.Namespace, root: Path, run_id: str, run_label: str) -> str:
    prompt = " ".join(args.prompt).strip() or "Review this local project packet."
    return f"""# GPT MCP Bridge review request

Reviewer label: GPT MCP Bridge review
Run ID: {run_id}
Run label: {run_label}
Topic: {args.topic}

## Boundaries

- You are a read-only reviewer for the local project files exposed by this MCP server.
- Treat `review_packet.md`, `bundle_manifest.json`, and the MCP file tools as the current authoritative context.
- Do not ask to edit, create, delete, stage, commit, SSH, browse, or operate the user's machine.
- If you need a file, call `list_files` and `read_file_chunk`.
- When your final answer is ready, call `save_review_response` with the same visible final review text so Codex can read `response.md` locally.

## User request

{prompt}

## Required output format

Start with exactly:

GPT MCP Bridge review

Then provide:

1. Blockers
2. Important findings
3. Optional comments
4. Direct answer to the user request
5. Review State
"""


def build_trigger_prompt(
    *,
    run_id: str,
    topic: str,
    run_label: str,
    run_ref: str,
    save_ref: str,
) -> str:
    return f"""调用 GPT Review Bridge 完成本地只读审查。

请只使用下面这组引用值，不要猜测其他任务。

run_ref: `{run_ref}`
save_ref: `{save_ref}`

任务信息：
- Run ID: `{run_id}`
- Topic: `{topic}`
- Run label: `{run_label}`

请按顺序执行：

1. 如果工具列表里有 `begin_review`，先调用它，参数只包含上面的 `run_ref`；如果没有这个工具，跳过本步继续，不要因此终止。
2. 调用 `get_run_context`，参数只包含上面的 `run_ref`。
3. 调用 `get_review_packet`，参数只包含上面的 `run_ref`。
4. 如需查看文件，先调用 `list_files`，再用 `read_file_chunk` 读取必要文件；所有工具参数都必须带同一个 `run_ref`。
5. 完成审查后，在可见回答中输出最终审查意见。
6. 输出最终审查意见后，必须调用 `save_review_response`，参数为同一个 `run_ref`、同一个 `save_ref`，以及与你可见最终回答一致的 `response_markdown`。

边界：
- 只读审查；不要请求操作用户机器或改用其他取数方式。
- 如果 MCP 工具报错，请直接报告错误码和失败步骤。
"""


def prepare_run(args: argparse.Namespace) -> Path:
    root = Path(args.project_root).expanduser().resolve() if args.project_root else project_root(Path.cwd())
    run_id = make_run_id()
    run_ref = public_run_ref()
    save_ref = public_save_ref()
    run_label = public_run_label(run_id)
    run_dir = RUN_DIR / f"{run_id}-{slugify(args.topic)}"
    run_dir.mkdir(parents=True, exist_ok=False)
    packet = build_review_packet(args, root, run_id, run_label)
    (run_dir / "review_packet.md").write_text(packet, encoding="utf-8")
    (run_dir / "chatgpt_trigger_prompt.md").write_text(
        build_trigger_prompt(
            run_id=run_id,
            topic=args.topic,
            run_label=run_label,
            run_ref=run_ref,
            save_ref=save_ref,
        ),
        encoding="utf-8",
    )
    entries, excluded = collect_files(
        root,
        [Path(item) for item in args.file or []],
        max_files=args.max_files,
        max_file_bytes=args.max_file_bytes,
        max_total_bytes=args.max_total_bytes,
    )
    tree = "\n".join(f"{item.file_id}\t{item.archive}\t{item.kind}\t{item.size}\t{item.sha256}" for item in entries)
    (run_dir / "bundle_file_tree.txt").write_text(tree + ("\n" if tree else ""), encoding="utf-8")
    manifest = {
        "generated_at": now_iso(),
        "run_id": run_id,
        "topic": args.topic,
        "project_root": str(root),
        "files": [
            {
                "file_id": item.file_id,
                "archive": item.archive,
                "source": str(item.source),
                "size": item.size,
                "sha256": item.sha256,
                "kind": item.kind,
            }
            for item in entries
        ],
        "excluded": excluded,
        "limits": {
            "max_files": args.max_files,
            "max_file_bytes": args.max_file_bytes,
            "max_total_bytes": args.max_total_bytes,
        },
    }
    write_json(run_dir / "bundle_manifest.json", manifest)
    status = {
        "created_at": now_iso(),
        "run_id": run_id,
        "state": "prepared",
        "topic": args.topic,
        "project_root": str(root),
        "project_label": run_label,
        "run_label": run_label,
        "run_ref": run_ref,
        "run_ref_prefix": run_ref[:10],
        "review_handle": run_ref,
        "review_handle_prefix": run_ref[:10],
        "save_ref_digest": token_digest(save_ref),
        "save_ref_used": False,
        "trigger_prompt": str(run_dir / "chatgpt_trigger_prompt.md"),
        "files_count": len(entries),
        "excluded_count": len(excluded),
        "mcp_policy": "global_concurrent_run_scoped_read_only_response_artifact_write_only",
    }
    write_json(run_dir / "status.json", status)
    register_run(run_dir, status)
    return run_dir


class RunStore:
    def __init__(self, run_dir: Path, review_handle: str | None = None):
        self.run_dir = run_dir.expanduser().resolve()
        self.review_handle = review_handle
        self.status = load_json(self.run_dir / "status.json") or {}
        self.manifest = load_json(self.run_dir / "bundle_manifest.json") or {}
        self.files = self.manifest.get("files") if isinstance(self.manifest.get("files"), list) else []

    def audit(self, event: str, payload: dict[str, Any]) -> None:
        status = load_json(self.run_dir / "status.json") or self.status
        row = {
            "time": now_iso(),
            "event": event,
            "run_id": status.get("run_id", self.run_dir.name),
            "run_ref_prefix": str(status.get("run_ref") or status.get("review_handle") or self.review_handle or "")[:10],
            **payload,
        }
        with FileLock(run_lock_path(self.run_dir)):
            append_jsonl(self.run_dir / "mcp_audit.jsonl", row)

    def public_file_rows(self) -> list[dict[str, Any]]:
        rows = []
        for row in self.files:
            if not isinstance(row, dict):
                continue
            rows.append(
                {
                    "file_id": row.get("file_id"),
                    "archive": row.get("archive"),
                    "size": row.get("size"),
                    "sha256": row.get("sha256"),
                    "kind": row.get("kind"),
                }
            )
        return rows

    def find_file(self, file_id: str) -> dict[str, Any] | None:
        for row in self.files:
            if not isinstance(row, dict):
                continue
            if str(row.get("file_id")) == str(file_id) or str(row.get("archive")) == str(file_id):
                return row
        return None

    def safe_source(self, row: dict[str, Any]) -> Path:
        source = Path(str(row.get("source") or "")).expanduser().resolve()
        archive = Path(str(row.get("archive") or ""))
        if path_is_sensitive(archive) or path_is_sensitive(source):
            raise ValueError("refusing sensitive file path")
        if not source.exists() or not source.is_file():
            raise ValueError("allowlisted source file no longer exists")
        if sha256_file(source) != row.get("sha256"):
            raise ValueError("allowlisted source file hash changed")
        return source

    def check_review_handle(self, args: dict[str, Any]) -> None:
        expected = str(self.status.get("run_ref") or self.status.get("review_handle") or self.review_handle or "")
        provided = str(args.get("run_ref") or args.get("review_handle") or "")
        if expected and provided and not secrets.compare_digest(provided, expected):
            raise ValueError("run_not_found")
        if self.review_handle and not provided:
            raise ValueError("run_ref_required")

    def save_response(self, args: dict[str, Any]) -> dict[str, Any]:
        self.check_review_handle(args)
        response = str(args.get("response_markdown") or "")
        save_ref = str(args.get("save_ref") or args.get("save_key") or args.get("write_token") or "")
        if not response.strip():
            raise ValueError("response_markdown is required")
        if len(response) > 500_000:
            raise ValueError("response_markdown is too large")
        with FileLock(run_lock_path(self.run_dir)):
            status = load_json(self.run_dir / "status.json") or {}
            expected_digest = status.get("save_ref_digest") or status.get("save_key_digest") or status.get("write_token_digest")
            if not token_matches(save_ref, expected_digest):
                raise ValueError("save_ref_mismatch")
            normalized = response.rstrip() + "\n"
            response_path = self.run_dir / "response.md"
            if response_path.exists() and status.get("mcp_response_saved"):
                existing = response_path.read_text(encoding="utf-8", errors="replace")
                if existing == normalized:
                    return text_result("already_saved")
                raise ValueError("response_already_saved")
            response_path.write_text(normalized, encoding="utf-8")
            status.update(
                {
                    "state": "completed_mcp_saved",
                    "completed_at": now_iso(),
                    "response_chars": len(response),
                    "response_sha256": hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
                    "mcp_response_saved": True,
                    "save_ref_used": True,
                }
            )
            if "save_key_used" in status:
                status["save_key_used"] = True
            if "write_token_used" in status:
                status["write_token_used"] = True
            write_json(self.run_dir / "status.json", status)
        update_registry_state(str(status.get("run_ref") or status.get("review_handle") or ""), "completed_mcp_saved")
        return text_result("response.md saved")

    def begin_review(self) -> dict[str, Any]:
        with FileLock(run_lock_path(self.run_dir)):
            status = load_json(self.run_dir / "status.json") or {}
            first_seen = status.get("first_tool_seen_at") or now_iso()
            patch = {
                "begin_review_seen": True,
                "first_tool_seen_at": first_seen,
                "last_tool_seen_at": now_iso(),
            }
            if status.get("state") != "completed_mcp_saved":
                patch["state"] = "tool_call_observed"
            status.update(patch)
            write_json(self.run_dir / "status.json", status)
        if status.get("state") != "completed_mcp_saved":
            update_registry_state(str(status.get("run_ref") or status.get("review_handle") or ""), "tool_call_observed")
        return text_result("begin_review recorded")

    def call_tool(self, name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        args = args or {}
        if name != "save_review_response":
            self.check_review_handle(args)
        if name == "begin_review":
            return self.begin_review()
        if name == "get_run_context":
            status = load_json(self.run_dir / "status.json") or self.status
            payload = {
                "run_id": status.get("run_id", self.run_dir.name),
                "topic": status.get("topic", ""),
                "state": status.get("state", ""),
                "run_label": status.get("run_label") or status.get("project_label", ""),
                "run_ref_prefix": str(status.get("run_ref") or status.get("review_handle", ""))[:10],
                "files_count": len(self.files),
                "policy": status.get("mcp_policy", ""),
                "next": "Call get_review_packet, then list_files/read_file_chunk as needed.",
            }
            return text_result(json.dumps(payload, ensure_ascii=False, indent=2))
        if name == "get_review_packet":
            return text_result((self.run_dir / "review_packet.md").read_text(encoding="utf-8", errors="replace"))
        if name == "get_bundle_tree":
            return text_result((self.run_dir / "bundle_file_tree.txt").read_text(encoding="utf-8", errors="replace"))
        if name == "list_files":
            return text_result(json.dumps({"files": self.public_file_rows()}, ensure_ascii=False, indent=2))
        if name == "read_file_chunk":
            file_id = str(args.get("file_id") or "")
            if not file_id:
                raise ValueError("file_id is required")
            row = self.find_file(file_id)
            if not row:
                raise ValueError(f"file_id not found: {file_id}")
            if row.get("kind") != "text":
                raise ValueError("binary files are not served by this text MCP bridge")
            source = self.safe_source(row)
            offset = max(0, int(args.get("offset") or 0))
            limit = int(args.get("limit") or READ_CHUNK_LIMIT)
            limit = min(max(1, limit), READ_CHUNK_LIMIT)
            text = source.read_text(encoding="utf-8", errors="replace")
            chunk = text[offset : offset + limit]
            payload = {
                "file_id": row.get("file_id"),
                "archive": row.get("archive"),
                "offset": offset,
                "limit": limit,
                "returned_chars": len(chunk),
                "total_chars": len(text),
                "content": chunk,
            }
            return text_result(json.dumps(payload, ensure_ascii=False, indent=2))
        if name == "save_review_response":
            return self.save_response(args)
        raise ValueError(f"unknown tool: {name}")


def text_result(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def tool_definitions() -> list[dict[str, Any]]:
    run_ref_schema = {"type": "string", "description": "Run reference from the trigger prompt."}
    return [
        {
            "name": "begin_review",
            "description": "Record that ChatGPT has started this run and can call the bridge.",
            "inputSchema": {
                "type": "object",
                "properties": {"run_ref": run_ref_schema},
                "required": ["run_ref"],
                "additionalProperties": False,
            },
        },
        {
            "name": "get_run_context",
            "description": "Return the current one-run GPT MCP bridge context and safety policy.",
            "inputSchema": {
                "type": "object",
                "properties": {"run_ref": run_ref_schema},
                "required": ["run_ref"],
                "additionalProperties": False,
            },
        },
        {
            "name": "get_review_packet",
            "description": "Read the generated review request packet for this run.",
            "inputSchema": {
                "type": "object",
                "properties": {"run_ref": run_ref_schema},
                "required": ["run_ref"],
                "additionalProperties": False,
            },
        },
        {
            "name": "get_bundle_tree",
            "description": "Read the allowlisted file tree with file ids, archive paths, sizes, and hashes.",
            "inputSchema": {
                "type": "object",
                "properties": {"run_ref": run_ref_schema},
                "required": ["run_ref"],
                "additionalProperties": False,
            },
        },
        {
            "name": "list_files",
            "description": "List allowlisted project files available to read by file id. Absolute source paths are not returned.",
            "inputSchema": {
                "type": "object",
                "properties": {"run_ref": run_ref_schema},
                "required": ["run_ref"],
                "additionalProperties": False,
            },
        },
        {
            "name": "read_file_chunk",
            "description": "Read a UTF-8 text chunk from one allowlisted file.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_ref": run_ref_schema,
                    "file_id": {"type": "string", "description": "File id such as f0001, or an archive path from list_files."},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": READ_CHUNK_LIMIT, "default": 20000},
                },
                "required": ["run_ref", "file_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "save_review_response",
            "description": "Save the final visible review text into this run directory as response.md. This cannot write project files.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_ref": run_ref_schema,
                    "save_ref": {"type": "string", "description": "Save reference from the trigger prompt."},
                    "response_markdown": {"type": "string", "description": "The final visible review answer in Markdown."}
                },
                "required": ["run_ref", "save_ref", "response_markdown"],
                "additionalProperties": False,
            },
        },
    ]


@dataclass
class McpSession:
    queue: queue.Queue[str]
    review_handle: str | None = None


class McpState:
    def __init__(self, store: RunStore | None, token: str, *, global_mode: bool = False, max_sessions: int = DEFAULT_MAX_SESSIONS):
        self.store = store
        self.token = token
        self.global_mode = global_mode
        self.max_sessions = max_sessions
        self.sessions: dict[str, McpSession] = {}
        self.lock = threading.Lock()

    def create_session(self) -> tuple[str, queue.Queue[str]]:
        session_id = secrets.token_urlsafe(16)
        q: queue.Queue[str] = queue.Queue()
        with self.lock:
            if len(self.sessions) >= self.max_sessions:
                raise RuntimeError("max_sessions_exceeded")
            self.sessions[session_id] = McpSession(q)
        return session_id, q

    def get_session(self, session_id: str) -> McpSession | None:
        with self.lock:
            return self.sessions.get(session_id)

    def get_queue(self, session_id: str) -> queue.Queue[str] | None:
        session = self.get_session(session_id)
        return session.queue if session else None

    def remove_session(self, session_id: str) -> None:
        with self.lock:
            self.sessions.pop(session_id, None)

    def bind_session_handle(self, session_id: str | None, review_handle: str) -> None:
        if not session_id:
            return
        with self.lock:
            session = self.sessions.get(session_id)
            if not session:
                raise ValueError("session_not_found")
            if session.review_handle and not secrets.compare_digest(session.review_handle, review_handle):
                raise ValueError("session_handle_mismatch")
            session.review_handle = review_handle

    def resolve_store_for_tool(self, args: dict[str, Any], session_id: str | None = None) -> RunStore:
        if self.global_mode:
            handle = str(args.get("run_ref") or args.get("review_handle") or "")
            if not handle:
                raise ValueError("run_ref_required")
            self.bind_session_handle(session_id, handle)
            return resolve_store_for_handle(handle)
        if not self.store:
            raise ValueError("run_not_found")
        return self.store


def sse_frame(event: str, data: str) -> str:
    lines = [f"event: {event}"]
    for line in data.splitlines() or [""]:
        lines.append(f"data: {line}")
    lines.append("")
    lines.append("")
    return "\n".join(lines)


class McpHandler(BaseHTTPRequestHandler):
    server_version = "GptMcpBridge/0.1"
    protocol_version = "HTTP/1.1"

    @property
    def state(self) -> McpState:
        return self.server.mcp_state  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        store = self.state.store
        if store:
            store.audit("http", {"client": self.client_address[0], "message": fmt % args})

    def _origin_allowed(self) -> bool:
        origin = self.headers.get("Origin")
        return not origin or origin in ALLOWED_ORIGINS

    def _send_cors_headers(self) -> None:
        origin = self.headers.get("Origin")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _reject_bad_origin(self) -> bool:
        if self._origin_allowed():
            return False
        self._send_json(403, {"error": "origin_not_allowed"})
        return True

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._send_cors_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_token(self, parsed: urllib.parse.ParseResult, path_token: str | None = None) -> bool:
        query = urllib.parse.parse_qs(parsed.query)
        values = [path_token, *(query.get("token") or [])]
        return self.state.token in {value for value in values if value}

    def do_OPTIONS(self) -> None:
        if self._reject_bad_origin():
            return
        self.send_response(204)
        self._send_cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_GET(self) -> None:
        if self._reject_bad_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) == 2 and parts[0] == "sse" and self._check_token(parsed, parts[1]):
            return self._handle_sse()
        if parsed.path == "/healthz":
            return self._send_json(200, {"ok": True, "server": "gpt-mcp-bridge"})
        return self._send_json(404, {"error": "not_found"})

    def _handle_sse(self) -> None:
        try:
            session_id, q = self.state.create_session()
        except RuntimeError as exc:
            return self._send_json(429, {"error": str(exc)})
        endpoint = f"/messages/{session_id}?token={urllib.parse.quote(self.state.token)}"
        if self.state.store:
            self.state.store.audit("sse_connect", {"session_id": session_id})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("X-Accel-Buffering", "no")
        self._send_cors_headers()
        self.end_headers()
        try:
            self._write_chunk(": " + (" " * 2048) + "\n\n")
            self._write_chunk(sse_frame("endpoint", endpoint))
            while True:
                try:
                    frame = q.get(timeout=5)
                except queue.Empty:
                    frame = ": keepalive\n\n"
                self._write_chunk(frame)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.state.remove_session(session_id)
            if self.state.store:
                self.state.store.audit("sse_disconnect", {"session_id": session_id})

    def _write_chunk(self, text: str) -> None:
        data = text.encode("utf-8")
        self.wfile.write(f"{len(data):X}\r\n".encode("ascii"))
        self.wfile.write(data)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def do_POST(self) -> None:
        if self._reject_bad_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length)
        if len(parts) == 2 and parts[0] == "sse" and self._check_token(parsed, parts[1]):
            return self._handle_streamable_post(raw)
        if len(parts) != 2 or parts[0] != "messages" or not self._check_token(parsed):
            return self._send_json(404, {"error": "not_found"})
        session_id = parts[1]
        q = self.state.get_queue(session_id)
        if not q:
            return self._send_json(404, {"error": "session_not_found"})
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            return self._send_json(400, {"error": "invalid_json"})
        responses = self._handle_rpc_payload(payload, session_id=session_id)
        for response in responses:
            q.put(sse_frame("message", json.dumps(response, ensure_ascii=False)))
        self._send_json(202, {"accepted": True, "responses": len(responses)})

    def _handle_streamable_post(self, raw: bytes) -> None:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            return self._send_json(400, {"error": "invalid_json"})
        responses = self._handle_rpc_payload(payload, session_id=None)
        if not responses:
            self.send_response(202)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body_value: Any = responses[0] if not isinstance(payload, list) else responses
        body = json.dumps(body_value, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_rpc_payload(self, payload: Any, session_id: str | None = None) -> list[dict[str, Any]]:
        if isinstance(payload, list):
            out: list[dict[str, Any]] = []
            for item in payload:
                result = self._handle_rpc(item, session_id=session_id)
                if result is not None:
                    out.append(result)
            return out
        result = self._handle_rpc(payload, session_id=None)
        return [] if result is None else [result]

    def _handle_rpc(self, request: Any, session_id: str | None = None) -> dict[str, Any] | None:
        if not isinstance(request, dict):
            return rpc_error(None, -32600, "Invalid Request")
        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params") if isinstance(request.get("params"), dict) else {}
        if request_id is None and str(method).startswith("notifications/"):
            return None
        try:
            result = self._dispatch(method, params, session_id=session_id)
            if self.state.store:
                self.state.store.audit("rpc", {"method": method, "ok": True, "session_id": session_id})
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except Exception as exc:
            if self.state.store:
                self.state.store.audit("rpc", {"method": method, "ok": False, "session_id": session_id, "error": str(exc)[:300]})
            return rpc_error(request_id, -32000, str(exc))

    def _dispatch(self, method: Any, params: dict[str, Any], session_id: str | None = None) -> Any:
        if method == "initialize":
            requested = params.get("protocolVersion") or "2024-11-05"
            return {
                "protocolVersion": requested,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "gpt-mcp-bridge", "version": "0.1.0"},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": tool_definitions()}
        if method == "tools/call":
            name = str(params.get("name") or "")
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            store = self.state.resolve_store_for_tool(args, session_id=session_id)
            result = store.call_tool(name, args)
            store.audit("tool", {"tool": name, "ok": not result.get("isError", False), "session_id": session_id})
            return result
        if method == "resources/list":
            return {"resources": []}
        if method == "resources/templates/list":
            return {"resourceTemplates": []}
        if method == "prompts/list":
            return {"prompts": []}
        raise ValueError(f"unsupported method: {method}")


def rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def resolve_run_dir(selector: str) -> Path:
    value = Path(selector).expanduser()
    if value.is_absolute():
        return value.resolve()
    candidate = (RUN_DIR / selector).resolve()
    if candidate.exists():
        return candidate
    matches = sorted(RUN_DIR.glob(f"{selector}*"))
    return matches[-1].resolve() if matches else candidate


def serve_run(selector: str, host: str, port: int, token: str | None) -> int:
    run_dir = resolve_run_dir(selector)
    if not (run_dir / "status.json").exists():
        print(f"runDir not found or missing status.json: {run_dir}", file=sys.stderr)
        return 1
    token = token or secrets.token_urlsafe(24)
    store = RunStore(run_dir)
    state = McpState(store, token)
    server = ThreadingHTTPServer((host, port), McpHandler)
    server.mcp_state = state  # type: ignore[attr-defined]
    actual_port = server.server_address[1]
    local_url = f"http://{host}:{actual_port}/sse/{token}"
    status = load_json(run_dir / "status.json") or {}
    status.update({"state": "mcp_serving", "mcp_local_url": local_url, "mcp_served_at": now_iso()})
    write_json(run_dir / "status.json", status)
    print(f"run_dir: {run_dir}", flush=True)
    print(f"mcp_local_url: {local_url}", flush=True)
    print("chatgpt_auth: unauthenticated", flush=True)
    print("press Ctrl-C to stop", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def serve_global(host: str, port: int, token: str | None, max_sessions: int) -> int:
    token = token or get_bridge_token()
    state = McpState(None, token, global_mode=True, max_sessions=max_sessions)
    server = ThreadingHTTPServer((host, port), McpHandler)
    server.mcp_state = state  # type: ignore[attr-defined]
    actual_port = server.server_address[1]
    local_url = f"http://{host}:{actual_port}/sse/{token}"
    print(f"mode: global_concurrent", flush=True)
    print(f"mcp_local_url: {local_url}", flush=True)
    print(f"registry: {REGISTRY_PATH}", flush=True)
    print("chatgpt_auth: unauthenticated", flush=True)
    print("press Ctrl-C to stop", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def list_runs() -> int:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    rows = []
    for path in sorted(RUN_DIR.iterdir()):
        if not path.is_dir():
            continue
        status = load_json(path / "status.json") or {}
        rows.append(
            {
                "run_dir": str(path),
                "run_id": status.get("run_id", path.name),
                "topic": status.get("topic", ""),
                "state": status.get("state", ""),
                "files_count": status.get("files_count", ""),
                "created_at": status.get("created_at", ""),
                "response_saved": bool((path / "response.md").exists()),
                "run_ref_prefix": str(status.get("run_ref") or status.get("review_handle", ""))[:10],
                "first_tool_seen_at": status.get("first_tool_seen_at", ""),
                "background_watch_pid": status.get("background_watch_pid", ""),
                "last_background_check_state": status.get("last_background_check_state", ""),
                "chatgpt_tab_id": status.get("chatgpt_tab_id", ""),
            }
        )
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return 0


def show_run(selector: str) -> int:
    if selector == "last":
        runs = sorted(path for path in RUN_DIR.glob("*") if path.is_dir())
        if not runs:
            print("No runs found.", file=sys.stderr)
            return 1
        run_dir = runs[-1]
    else:
        run_dir = resolve_run_dir(selector)
    status = load_json(run_dir / "status.json") or {}
    payload = {"run_dir": str(run_dir), "status": status}
    for name in ["review_packet.md", "chatgpt_trigger_prompt.md", "response.md", "bundle_file_tree.txt"]:
        path = run_dir / name
        if path.exists():
            payload[name] = path.read_text(encoding="utf-8", errors="replace")[:12000]
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def show_prompt(selector: str) -> int:
    run_dir = latest_run_dir() if selector == "last" else resolve_run_dir(selector)
    prompt = run_dir / "chatgpt_trigger_prompt.md"
    if not prompt.exists():
        print(f"trigger prompt not found: {prompt}", file=sys.stderr)
        return 1
    print(prompt.read_text(encoding="utf-8", errors="replace"))
    return 0


def copy_prompt(selector: str) -> int:
    run_dir = latest_run_dir() if selector == "last" else resolve_run_dir(selector)
    prompt = run_dir / "chatgpt_trigger_prompt.md"
    if not prompt.exists():
        print(f"trigger prompt not found: {prompt}", file=sys.stderr)
        return 1
    try:
        subprocess.run(["pbcopy"], input=prompt.read_text(encoding="utf-8"), text=True, check=True)
    except Exception as exc:
        print(f"copy failed: {exc}", file=sys.stderr)
        return 1
    print(f"copied: {prompt}")
    return 0


def has_tool_audit(run_dir: Path) -> bool:
    audit_path = run_dir / "mcp_audit.jsonl"
    if not audit_path.exists():
        return False
    try:
        for line in audit_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if '"event": "tool"' in line or '"event":"tool"' in line:
                return True
    except Exception:
        return False
    return False


def background_expires_at(max_age: int) -> str:
    return (dt.datetime.now(dt.UTC).astimezone() + dt.timedelta(seconds=max_age)).isoformat(timespec="seconds")


def watch_run_once(run_dir: Path, *, started_at: float | None = None, max_age: int = DEFAULT_BACKGROUND_WATCH_MAX_AGE) -> str:
    run_dir = run_dir.expanduser().resolve()
    status_path = run_dir / "status.json"
    response_path = run_dir / "response.md"
    with FileLock(run_lock_path(run_dir)):
        status = load_json(status_path) or {}
        now = now_iso()
        patch: dict[str, Any] = {
            "last_background_check_at": now,
        }
        if response_path.exists():
            try:
                response_text = response_path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                response_text = ""
            patch.update(
                {
                    "state": "completed_mcp_saved",
                    "completed_at": status.get("completed_at") or now,
                    "response_chars": len(response_text),
                    "mcp_response_saved": True,
                    "last_background_check_state": "completed_mcp_saved",
                    "background_watch_completed_at": now,
                }
            )
            status.update(patch)
            write_json(status_path, status)
            update_registry_state(str(status.get("run_ref") or status.get("review_handle") or ""), "completed_mcp_saved")
            return "completed_mcp_saved"

        if started_at is not None and time.time() - started_at >= max_age:
            patch.update(
                {
                    "state": "background_watch_timeout",
                    "last_background_check_state": "background_watch_timeout",
                    "background_watch_completed_at": now,
                }
            )
            status.update(patch)
            write_json(status_path, status)
            update_registry_state(str(status.get("run_ref") or status.get("review_handle") or ""), "background_watch_timeout")
            return "background_watch_timeout"

        observed = bool(status.get("begin_review_seen") or status.get("first_tool_seen_at") or has_tool_audit(run_dir))
        state = "in_progress_observed" if observed else "tool_call_not_observed"
        patch["last_background_check_state"] = state
        if observed:
            patch.setdefault("first_tool_seen_at", status.get("first_tool_seen_at") or now)
            patch["state"] = "in_progress_observed"
        else:
            patch["state"] = "tool_call_not_observed"
        status.update(patch)
        write_json(status_path, status)
    update_registry_state(str(status.get("run_ref") or status.get("review_handle") or ""), state)
    return state


def append_watch_log(run_dir: Path, message: str) -> None:
    timestamp = now_iso()
    with (run_dir / "background_watch.log").open("a", encoding="utf-8") as handle:
        handle.write(f"{timestamp} {message}\n")


def watch_run(selector: str, interval: int, max_age: int) -> int:
    run_dir = resolve_run_dir(selector)
    if not (run_dir / "status.json").exists():
        print(f"runDir not found or missing status.json: {run_dir}", file=sys.stderr)
        return 1
    interval = max(5, int(interval))
    max_age = max(1, int(max_age))
    started = time.time()
    with FileLock(run_lock_path(run_dir)):
        status = load_json(run_dir / "status.json") or {}
        status.update(
            {
                "background_watch_started_at": status.get("background_watch_started_at") or now_iso(),
                "background_watch_pid": os.getpid(),
                "background_watch_interval_sec": interval,
                "background_watch_expires_at": background_expires_at(max_age),
            }
        )
        write_json(run_dir / "status.json", status)
    append_watch_log(run_dir, f"started interval={interval}s max_age={max_age}s")
    while True:
        state = watch_run_once(run_dir, started_at=started, max_age=max_age)
        append_watch_log(run_dir, f"state={state}")
        if state == "completed_mcp_saved":
            print(json.dumps({"run_dir": str(run_dir), "state": state}, ensure_ascii=False))
            return 0
        if state == "background_watch_timeout":
            print(json.dumps({"run_dir": str(run_dir), "state": state}, ensure_ascii=False), file=sys.stderr)
            return 1
        remaining = max_age - int(time.time() - started)
        if remaining <= 0:
            continue
        time.sleep(min(interval, remaining))


def auto_submit(
    selectors: list[str],
    concurrency: int,
    timeout: int,
    select_app: bool = False,
    wait_final: bool = False,
    early_timeout: int = DEFAULT_EARLY_OBSERVE_TIMEOUT,
    watch_interval: int = DEFAULT_BACKGROUND_WATCH_INTERVAL,
    watch_max_age: int = DEFAULT_BACKGROUND_WATCH_MAX_AGE,
) -> int:
    if not selectors:
        print("--auto-submit requires at least one RUN_DIR|RUN_ID|last selector", file=sys.stderr)
        return 1
    concurrency = min(max(1, concurrency), MAX_AUTO_SUBMIT_CONCURRENCY)
    run_dirs = [latest_run_dir() if selector == "last" else resolve_run_dir(selector) for selector in selectors]
    runner = PLUGIN_ROOT / "scripts" / "gpt_mcp_chrome_runner.mjs"
    if not runner.exists():
        print(f"Chrome runner missing: {runner}", file=sys.stderr)
        return 1
    cmd = [
        "node",
        str(runner),
        "--concurrency",
        str(concurrency),
        "--timeout",
        str(timeout),
        "--early-timeout",
        str(early_timeout),
        "--watch-interval",
        str(watch_interval),
        "--watch-max-age",
        str(watch_max_age),
    ]
    if select_app:
        cmd.append("--select-app")
    if wait_final:
        cmd.append("--wait-final")
    cmd.extend(str(path) for path in run_dirs)
    return subprocess.run(cmd).returncode


def latest_run_dir() -> Path:
    runs = sorted(path for path in RUN_DIR.glob("*") if path.is_dir())
    if not runs:
        raise SystemExit("No runs found.")
    return runs[-1]


def wait_response(selector: str, timeout: int) -> int:
    run_dir = latest_run_dir() if selector == "last" else resolve_run_dir(selector)
    deadline = time.time() + timeout
    while time.time() <= deadline:
        response = run_dir / "response.md"
        if response.exists():
            status = load_json(run_dir / "status.json") or {}
            print(json.dumps({"run_dir": str(run_dir), "state": status.get("state"), "response": str(response)}, ensure_ascii=False, indent=2))
            return 0
        time.sleep(2)
    print(f"timeout waiting for response.md: {run_dir}", file=sys.stderr)
    return 1


def finalize_run(selector: str) -> int:
    run_dir = latest_run_dir() if selector == "last" else resolve_run_dir(selector)
    status = load_json(run_dir / "status.json") or {}
    response = run_dir / "response.md"
    if not response.exists():
        payload = {
            "run_dir": str(run_dir),
            "state": status.get("state"),
            "response": "missing",
            "audit_exists": (run_dir / "mcp_audit.jsonl").exists(),
            "first_tool_seen_at": status.get("first_tool_seen_at"),
            "background_watch_pid": status.get("background_watch_pid"),
            "last_background_check_state": status.get("last_background_check_state"),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    payload = {
        "run_dir": str(run_dir),
        "state": status.get("state"),
        "response_chars": response.stat().st_size,
        "audit_exists": (run_dir / "mcp_audit.jsonl").exists(),
        "first_tool_seen_at": status.get("first_tool_seen_at"),
        "background_watch_pid": status.get("background_watch_pid"),
        "last_background_check_state": status.get("last_background_check_state"),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def clean_runs(days: int) -> int:
    cutoff = time.time() - days * 24 * 60 * 60
    count = 0
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    removed: set[str] = set()
    for path in RUN_DIR.iterdir():
        if path.is_dir() and path.stat().st_mtime < cutoff:
            status = load_json(path / "status.json") or {}
            handle = str(status.get("run_ref") or status.get("review_handle") or "")
            if handle:
                removed.add(handle)
            shutil.rmtree(path)
            count += 1
    with FileLock(registry_lock_path()):
        registry = _load_registry_unlocked()
        keep: dict[str, Any] = {}
        for handle, entry in registry.get("runs", {}).items():
            run_dir = Path(str(entry.get("run_dir") or ""))
            if handle in removed or not run_dir.exists():
                continue
            keep[handle] = entry
        registry["runs"] = keep
        _write_registry_unlocked(registry)
    print(f"Removed {count} GPT MCP bridge run(s) older than {days} day(s).")
    return 0


def marketplace_payload() -> dict[str, Any]:
    data = load_json(MARKETPLACE_PATH) or {"name": "local-codex-plugins", "interface": {"displayName": "Local Codex Plugins"}, "plugins": []}
    plugins = [item for item in data.get("plugins", []) if item.get("name") != "gpt-mcp-bridge"]
    plugins.append(
        {
            "name": "gpt-mcp-bridge",
            "source": {"source": "local", "path": "./plugins/gpt-mcp-bridge"},
            "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
            "category": "Productivity",
        }
    )
    data["plugins"] = plugins
    return data


def repair_install() -> int:
    source_skill = PLUGIN_ROOT / "skills" / "gpt-mcp-bridge"
    MARKETPLACE_PATH.parent.mkdir(parents=True, exist_ok=True)
    write_json(MARKETPLACE_PATH, marketplace_payload())
    for target in (CODEX_SKILL_DIR, AGENTS_SKILL_DIR, PLUGIN_CACHE_ROOT / "skills" / "gpt-mcp-bridge"):
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source_skill, target, dirs_exist_ok=True)
    PLUGIN_CACHE_ROOT.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(PLUGIN_ROOT, PLUGIN_CACHE_ROOT, dirs_exist_ok=True)
    bin_path = Path("/opt/homebrew/bin/gpt-mcp-bridge")
    if bin_path.parent.exists():
        try:
            if bin_path.exists() or bin_path.is_symlink():
                bin_path.unlink()
            bin_path.symlink_to(PLUGIN_ROOT / "scripts" / "gpt_mcp_bridge.py")
        except PermissionError:
            print(f"bin_symlink: permission denied: {bin_path}")
    print(f"marketplace: {MARKETPLACE_PATH}")
    print(f"codex_skill: {CODEX_SKILL_DIR}")
    print(f"agents_skill: {AGENTS_SKILL_DIR}")
    print(f"plugin_cache: {PLUGIN_CACHE_ROOT}")
    print(f"bin: {bin_path if bin_path.exists() else 'missing'}")
    return 0


def doctor() -> int:
    local_cloudflared = STATE_ROOT / "bin" / "cloudflared"
    try:
        soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    except Exception:
        soft_limit = "unknown"
    registry = load_registry()
    bridge_token = "present" if (BRIDGE_TOKEN_PATH.exists() or get_bridge_token()) else "missing"
    try:
        with urllib.request.urlopen("http://127.0.0.1:8765/healthz", timeout=1.5) as response:
            local_health = f"ok ({response.status})"
    except Exception as exc:
        local_health = f"unavailable ({exc.__class__.__name__})"
    checks = {
        "plugin_root": str(PLUGIN_ROOT),
        "state_root": str(STATE_ROOT),
        "runs": str(RUN_DIR),
        "registry": f"{REGISTRY_PATH} ({len(registry.get('runs', {}))} registered run(s))",
        "bridge_token": bridge_token,
        "save_ref_schema": "save_review_response requires run_ref + save_ref + response_markdown",
        "auto_submit": "nonblocking by default; selects GPT Review Bridge connector, then background watch",
        "background_watch": f"supported, interval={DEFAULT_BACKGROUND_WATCH_INTERVAL}s, max_age={DEFAULT_BACKGROUND_WATCH_MAX_AGE}s",
        "manual_refresh_required": "refresh ChatGPT MCP app schema after run_ref/save_ref changes",
        "local_global_server_health": local_health,
        "chrome_runner": str(PLUGIN_ROOT / "scripts" / "gpt_mcp_chrome_runner.mjs"),
        "global_concurrent_mode": "supported via --serve-global",
        "max_sessions_default": DEFAULT_MAX_SESSIONS,
        "ulimit_nofile_soft": soft_limit,
        "bin": str(Path("/opt/homebrew/bin/gpt-mcp-bridge")) if Path("/opt/homebrew/bin/gpt-mcp-bridge").exists() else "missing",
        "marketplace_entry": "ok" if any(item.get("name") == "gpt-mcp-bridge" for item in (load_json(MARKETPLACE_PATH) or {}).get("plugins", [])) else "missing",
        "codex_skill": str(CODEX_SKILL_DIR) if (CODEX_SKILL_DIR / "SKILL.md").exists() else "missing",
        "agents_skill": str(AGENTS_SKILL_DIR) if (AGENTS_SKILL_DIR / "SKILL.md").exists() else "missing",
        "chatgpt_connector_auth": "unauthenticated_with_tokenized_sse_url",
        "mcp_url_shape": "https://PUBLIC-TUNNEL/sse/<random-token>",
        "project_access": "allowlisted_text_files_read_only",
        "artifact_write": "save_review_response requires run_ref + save_ref and writes response.md inside runDir only",
        "credential_policy": "no cookies/localStorage/session tokens/passwords/browser profiles",
        "cloudflared": shutil.which("cloudflared") or (str(local_cloudflared) if local_cloudflared.exists() else "missing"),
        "localtunnel": "npx localtunnel available" if shutil.which("npm") else "missing",
    }
    for key, value in checks.items():
        print(f"{key}: {value}")
    try:
        with FileLock(LOCK_DIR / ".doctor.lock"):
            pass
        print("fcntl_lock: ok")
    except Exception as exc:
        print(f"fcntl_lock: failed ({exc})")
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Prepare and serve a one-run ChatGPT MCP bridge.")
    parser.add_argument("prompt", nargs="*", help="Review prompt used when preparing a run.")
    parser.add_argument("--project-root", help="Project root to expose through an allowlist. Defaults to git root or cwd.")
    parser.add_argument("--topic", default=DEFAULT_TOPIC, help="Run topic label.")
    parser.add_argument("--file", action="append", help="Explicit text file to include even if outside project root.")
    parser.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES)
    parser.add_argument("--max-file-bytes", type=int, default=DEFAULT_MAX_FILE_BYTES)
    parser.add_argument("--max-total-bytes", type=int, default=DEFAULT_MAX_TOTAL_BYTES)
    parser.add_argument("--serve", metavar="RUN_DIR|RUN_ID", help="Serve an existing run through MCP/SSE.")
    parser.add_argument("--serve-global", action="store_true", help="Serve all registered runs through one run-scoped global MCP/SSE endpoint.")
    parser.add_argument("--host", default="127.0.0.1", help="Local bind host for --serve. Default: 127.0.0.1.")
    parser.add_argument("--port", type=int, default=8765, help="Local bind port for --serve. Default: 8765.")
    parser.add_argument("--token", help="Optional fixed URL token for --serve. Defaults to random.")
    parser.add_argument("--max-sessions", type=int, default=DEFAULT_MAX_SESSIONS, help="Maximum concurrent SSE sessions for --serve-global.")
    parser.add_argument("--show", metavar="RUN_DIR|RUN_ID|last", help="Show run status and selected artifacts.")
    parser.add_argument("--show-prompt", metavar="RUN_DIR|RUN_ID|last", help="Print the ChatGPT trigger prompt for a run.")
    parser.add_argument("--copy-prompt", metavar="RUN_DIR|RUN_ID|last", help="Copy the ChatGPT trigger prompt to the macOS clipboard.")
    parser.add_argument("--auto-submit", action="append", metavar="RUN_DIR|RUN_ID|last", help="Open a new ChatGPT tab, select GPT Review Bridge, submit this run prompt, then start background watching.")
    parser.add_argument("--auto-submit-concurrency", type=int, default=DEFAULT_AUTO_SUBMIT_CONCURRENCY, help=f"Maximum concurrent ChatGPT tabs for --auto-submit. Default: {DEFAULT_AUTO_SUBMIT_CONCURRENCY}.")
    parser.add_argument("--auto-submit-timeout", type=int, default=DEFAULT_AUTO_SUBMIT_TIMEOUT, help=f"Seconds to wait for response.md after submission. Default: {DEFAULT_AUTO_SUBMIT_TIMEOUT}.")
    parser.add_argument("--auto-submit-select-app", action="store_true", help="Compatibility mode: force GPT Review Bridge selection through the /g app picker before submitting.")
    parser.add_argument("--auto-submit-wait-final", action="store_true", help="Wait for final response.md instead of returning after early MCP observation.")
    parser.add_argument("--auto-submit-early-timeout", type=int, default=DEFAULT_EARLY_OBSERVE_TIMEOUT, help=f"Seconds to wait for first MCP tool call. Default: {DEFAULT_EARLY_OBSERVE_TIMEOUT}.")
    parser.add_argument("--background-watch-interval", type=int, default=DEFAULT_BACKGROUND_WATCH_INTERVAL, help=f"Seconds between background watcher checks. Default: {DEFAULT_BACKGROUND_WATCH_INTERVAL}.")
    parser.add_argument("--background-watch-max-age", type=int, default=DEFAULT_BACKGROUND_WATCH_MAX_AGE, help=f"Maximum background watcher lifetime in seconds. Default: {DEFAULT_BACKGROUND_WATCH_MAX_AGE}.")
    parser.add_argument("--watch-run", metavar="RUN_DIR|RUN_ID|last", help="Background watcher entrypoint for one run.")
    parser.add_argument("--interval", type=int, default=DEFAULT_BACKGROUND_WATCH_INTERVAL, help="Seconds between --watch-run checks.")
    parser.add_argument("--max-age", type=int, default=DEFAULT_BACKGROUND_WATCH_MAX_AGE, help="Maximum --watch-run lifetime in seconds.")
    parser.add_argument("--wait-response", metavar="RUN_DIR|RUN_ID|last", help="Wait for response.md to be saved.")
    parser.add_argument("--timeout", type=int, default=1200, help="Seconds to wait for --wait-response.")
    parser.add_argument("--finalize", metavar="RUN_DIR|RUN_ID|last", help="Check saved response/status for a run.")
    parser.add_argument("--list", action="store_true", help="List runs.")
    parser.add_argument("--clean", action="store_true", help="Remove old runs.")
    parser.add_argument("--days", type=int, default=30, help="Age threshold for --clean.")
    parser.add_argument("--doctor", action="store_true", help="Check local setup.")
    parser.add_argument("--repair-install", action="store_true", help="Install marketplace entry, skill copies, plugin cache, and CLI symlink.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.repair_install:
        return repair_install()
    if args.doctor:
        return doctor()
    if args.list:
        return list_runs()
    if args.show:
        return show_run(args.show)
    if args.show_prompt:
        return show_prompt(args.show_prompt)
    if args.copy_prompt:
        return copy_prompt(args.copy_prompt)
    if args.auto_submit:
        return auto_submit(
            args.auto_submit,
            args.auto_submit_concurrency,
            args.auto_submit_timeout,
            select_app=args.auto_submit_select_app,
            wait_final=args.auto_submit_wait_final,
            early_timeout=args.auto_submit_early_timeout,
            watch_interval=args.background_watch_interval,
            watch_max_age=args.background_watch_max_age,
        )
    if args.watch_run:
        return watch_run(args.watch_run, args.interval, args.max_age)
    if args.wait_response:
        return wait_response(args.wait_response, args.timeout)
    if args.finalize:
        return finalize_run(args.finalize)
    if args.clean:
        return clean_runs(args.days)
    if args.serve_global:
        return serve_global(args.host, args.port, args.token, args.max_sessions)
    if args.serve:
        return serve_run(args.serve, args.host, args.port, args.token)
    run_dir = prepare_run(args)
    print(run_dir)
    print("Prepared GPT MCP bridge run. Start or keep the global server running with:")
    print(f"gpt-mcp-bridge --serve-global --port {args.port}")
    print("Then paste this prompt into a ChatGPT conversation:")
    print(f"gpt-mcp-bridge --show-prompt {run_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
