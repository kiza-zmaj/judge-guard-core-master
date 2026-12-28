"""NVMe-backed SQLite WAL storage and atomic session/workflow state."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from typing import Any, Iterator


def resolve_workspace_cwd(payload: dict[str, Any]) -> Path | None:
    """Resolve explicit workspace root from hook stdin payload, or None if no workspace is active."""
    raw_cwd = payload.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        return Path(raw_cwd).expanduser()
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list) and ws_paths and isinstance(ws_paths[0], str) and ws_paths[0].strip():
        return Path(ws_paths[0]).expanduser()
    return None


def resolve_cwd(payload: dict[str, Any]) -> Path:
    """Resolve agent workspace root from hook stdin payload (falls back to Path.cwd())."""
    return resolve_workspace_cwd(payload) or Path.cwd()


def _safe_conv_id(conversation_id: str | None) -> str:
    """Sanitize conversationId for safe NVMe session filenames."""
    return re.sub(r"[^a-zA-Z0-9._-]", "_", conversation_id or "default")


def prompt_hash(prompt: str | None) -> str:
    """Return a short deterministic SHA-256 digest for a user prompt."""
    return hashlib.sha256((prompt or "").strip().encode("utf-8")).hexdigest()[:16]


_SECRET_REDACTION_RE = re.compile(
    r"(?:AIza[0-9A-Za-z_\-]{20,}|AQ\.[0-9A-Za-z_\-]{20,}|sk-[0-9A-Za-z_\-]{16,}|gh[pousr]_[0-9A-Za-z]{20,}|xox[baprs]-[0-9A-Za-z\-]{10,}|Bearer\s+[0-9A-Za-z_\-\.=]{16,})",
)


def redact_secrets(text: str | None) -> str:
    """Mask common API keys and bearer tokens before persisting traces or invoking judges."""
    if not text:
        return ""
    return _SECRET_REDACTION_RE.sub("[REDACTED]", text)


def _bound_middle(text: str, max_chars: int) -> str:
    compact = " ".join((text or "").split())
    if max_chars <= 0:
        return ""
    if len(compact) <= max_chars:
        return compact
    if max_chars < 20:
        return compact[:max_chars]
    sep = " ... "
    avail = max_chars - len(sep)
    head_len = max(1, (avail * 3) // 5)
    tail_len = max(1, avail - head_len)
    return f"{compact[:head_len].rstrip()}{sep}{compact[-tail_len:].lstrip()}"


class NvmeStore:
    """Thread/process-safe NVMe state, SQLite WAL, workflow trace, and sync queue store."""

    def __init__(self, nvme_dir: Path, telemetry_dir: Path | None = None) -> None:
        self.nvme_dir = Path(nvme_dir)
        self.sessions_dir = self.nvme_dir / "sessions"
        self.db_path = self.nvme_dir / "judgeguard_hooks.db"
        self.sync_queue_path = self.nvme_dir / "pending_github_sync.jsonl"
        self.telemetry_dir = Path(telemetry_dir) if telemetry_dir is not None else None

    @contextmanager
    def _file_lock(self, lock_path: Path) -> Iterator[None]:
        """Acquire an exclusive advisory lock for atomic multi-process updates."""
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _connect(self) -> sqlite3.Connection:
        """Open SQLite connection configured with WAL and busy timeout."""
        self.nvme_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def init_storage(self) -> None:
        """Initialize NVMe directories and SQLite WAL schema idempotently."""
        self.nvme_dir.mkdir(parents=True, exist_ok=True)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS verdicts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    why TEXT DEFAULT '',
                    backend TEXT DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    step_idx INTEGER DEFAULT 0,
                    tool_name TEXT NOT NULL,
                    target TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    prompt_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    commit_sha TEXT,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_conv ON audit_log(conversation_id, id);
                CREATE INDEX IF NOT EXISTS idx_turns_conv ON turns(conversation_id, id);
                """
            )

    def _default_session(self, conversation_id: str) -> dict[str, Any]:
        return {
            "conversation_id": conversation_id,
            "clarified": False,
            "awaiting_answer": False,
            "active_topic_prompt": "",
            "last_prompt_hash": "",
            "injected_for_prompt_hash": "",
            "continuation_count": 0,
            "guardian_continue_pending": False,
            "stop_phase": "",
            "codex_stop_denies": 0,
            "touched_files": [],
            "turn_tool_calls": 0,
            "worklog_started_prompt_hash": "",
            "gemini_retry_count": 0,
            "workflow_locked": False,
            "halt_reason": "",
            "halt_prompt_hash": "",
            "halt_alert_dispatched": False,
        }

    def load_session(self, conversation_id: str) -> dict[str, Any]:
        """Load per-conversation state atomically, merging missing defaults."""
        safe_id = _safe_conv_id(conversation_id)
        session_path = self.sessions_dir / f"{safe_id}.json"
        lock_path = self.sessions_dir / f"{safe_id}.lock"
        base = self._default_session(conversation_id)
        with self._file_lock(lock_path):
            if not session_path.is_file():
                return base
            try:
                loaded = json.loads(session_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return base
        if isinstance(loaded, dict):
            base.update(loaded)
        if not isinstance(base.get("touched_files"), list):
            base["touched_files"] = []
        return base

    def save_session(self, conversation_id: str, data: dict[str, Any]) -> None:
        """Persist session JSON atomically using lock + temp file + os.replace."""
        safe_id = _safe_conv_id(conversation_id)
        session_path = self.sessions_dir / f"{safe_id}.json"
        lock_path = self.sessions_dir / f"{safe_id}.lock"
        payload = self._default_session(conversation_id)
        payload.update(data)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        with self._file_lock(lock_path):
            fd, tmp_name = tempfile.mkstemp(prefix=f".{safe_id}.", suffix=".tmp", dir=str(self.sessions_dir))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
                    json.dump(payload, tmp_f, ensure_ascii=False, separators=(",", ":"))
                    tmp_f.flush()
                    os.fsync(tmp_f.fileno())
                os.replace(tmp_name, session_path)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise

    def append_event(self, conversation_id: str, entry: dict[str, Any]) -> None:
        """Append a compact workflow event to NVMe JSONL trace and SQLite audit_log."""
        safe_id = _safe_conv_id(conversation_id)
        events_path = self.sessions_dir / f"{safe_id}.events.jsonl"
        lock_path = self.sessions_dir / f"{safe_id}.events.lock"
        now = time.time()
        record = {
            "ts": round(now, 3),
            "idx": int(entry.get("idx", 0) or 0),
            "tool": str(entry.get("tool", "unknown")),
            "target": redact_secrets(str(entry.get("target", "")))[:160],
            "status": str(entry.get("status", "ok")),
        }
        full_target = entry.get("full_target")
        if isinstance(full_target, str) and full_target.strip():
            record["full_target"] = _bound_middle(redact_secrets(full_target), 1200)
        result_text = entry.get("result")
        if isinstance(result_text, str) and result_text.strip():
            record["result"] = _bound_middle(redact_secrets(result_text), 500)
        with self._file_lock(lock_path):
            self.sessions_dir.mkdir(parents=True, exist_ok=True)
            with open(events_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        self.init_storage()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO audit_log (conversation_id, step_idx, tool_name, target, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (conversation_id, record["idx"], record["tool"], record["target"], record["status"], now),
            )

    def recent_workflow_trace(
        self,
        conversation_id: str,
        limit: int = 8,
        *,
        include_details: bool = False,
        max_total_chars: int = 10000,
    ) -> list[str]:
        """Return compact formatted summary lines of recent workflow steps (optionally with full targets & outputs)."""
        safe_id = _safe_conv_id(conversation_id)
        events_path = self.sessions_dir / f"{safe_id}.events.jsonl"
        lock_path = self.sessions_dir / f"{safe_id}.events.lock"
        with self._file_lock(lock_path):
            if not events_path.is_file():
                return []
            lines = events_path.read_text(encoding="utf-8", errors="ignore").splitlines()

        tail = lines[-max(1, limit) :]
        trace: list[str] = []
        start_num = max(1, len(lines) - len(tail) + 1)
        for offset, line in enumerate(tail):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            step_num = obj.get("idx") or (start_num + offset)
            tool = obj.get("tool", "unknown")
            target = obj.get("full_target") if (include_details and obj.get("full_target")) else obj.get("target", "")
            status = obj.get("status", "ok")
            line_text = f"{step_num}: {tool}({target}) -> {status}"
            if include_details and obj.get("result"):
                line_text += f" | out={obj['result']}"
            trace.append(line_text)

        if include_details and max_total_chars > 0:
            total = sum(len(item) for item in trace)
            while len(trace) > 1 and total > max_total_chars:
                dropped = trace.pop(0)
                total -= len(dropped)
        return trace

    def _mirror_verdict_telemetry(
        self,
        conversation_id: str,
        tool_name: str,
        verdict: str,
        why: str,
        backend: str,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Mirror high-signal non-guardian judge verdicts into judge-guard live_events.jsonl.

        SQLite `verdicts` remains the durable source of truth; live_events.jsonl is an operational
        ring buffer. HookGuardian already emits rich events directly, so backend=="hook_guardian"
        is skipped here to prevent duplicate entries. Unmeasured stats/context fields are None
        instead of misleading 0/empty placeholders.
        """
        if self.telemetry_dir is None or backend == "hook_guardian":
            return
        if verdict not in {"DENY", "PRIMARY_FAIL", "HALT", "TURN_ERROR"}:
            return
        ctx = context if isinstance(context, dict) else {}
        now = time.time()
        ts_iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int((now % 1) * 1_000_000):06d}Z"
        hook_event = "Stop" if tool_name == "Stop" else "PreToolUse"
        if verdict == "HALT":
            hook_event = "Supervisor"
        clean_why = " ".join((why or "").split())[:280]
        goal_val = str(ctx.get("goal") or "").strip() or None
        model_val = str(ctx.get("modelName") or "").strip() or None
        cwd_val = str(ctx.get("cwd") or "").strip() or None
        record = {
            "ts": ts_iso,
            "epochMs": int(now * 1000),
            "conversationId": conversation_id,
            "hookEvent": hook_event,
            "outcome": verdict,
            "summary": f"{backend or 'judge'}: {verdict} ({tool_name})",
            "toolName": tool_name,
            "target": backend,
            "reason": clean_why,
            "guidance": "",
            "driftScore": None,
            "goal": goal_val,
            "modelName": model_val,
            "cwd": cwd_val,
            "stats": None,
            "source": "sqlite_verdict",
        }
        try:
            lock_path = self.telemetry_dir / ".live_events.lock"
            events_path = self.telemetry_dir / "live_events.jsonl"
            with self._file_lock(lock_path):
                self.telemetry_dir.mkdir(parents=True, exist_ok=True)
                with open(events_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                if events_path.stat().st_size > 160 * 1024:
                    lines = events_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                    if len(lines) > 300:
                        tmp_ev = events_path.with_suffix(".tmp")
                        tmp_ev.write_text("\n".join(lines[-250:]) + "\n", encoding="utf-8")
                        os.replace(tmp_ev, events_path)
        except OSError:
            pass

    def record_verdict(
        self,
        conversation_id: str,
        tool_name: str,
        verdict: str,
        why: str,
        backend: str,
        *,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Persist a JudgeGuard LLM verdict to NVMe SQLite and optionally mirror alerts."""
        self.init_storage()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO verdicts (conversation_id, tool_name, verdict, why, backend, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (conversation_id, tool_name, verdict, why[:240], backend, time.time()),
            )
        self._mirror_verdict_telemetry(conversation_id, tool_name, verdict, why, backend, context=context)

    def record_turn(self, conversation_id: str, prompt_hash: str, status: str, commit_sha: str | None) -> None:
        """Record completed/stopped turn metadata in NVMe SQLite."""
        self.init_storage()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO turns (conversation_id, prompt_hash, status, commit_sha, created_at) VALUES (?, ?, ?, ?, ?)",
                (conversation_id, prompt_hash, status, commit_sha, time.time()),
            )

    def queue_github_sync(self, item: dict[str, Any]) -> None:
        """Append a deferred GitHub sync item atomically onto NVMe."""
        lock_path = self.nvme_dir / "pending_github_sync.lock"
        with self._file_lock(lock_path):
            self.nvme_dir.mkdir(parents=True, exist_ok=True)
            with open(self.sync_queue_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")

    def drain_github_sync(self) -> list[dict[str, Any]]:
        """Atomically consume all pending GitHub sync entries."""
        lock_path = self.nvme_dir / "pending_github_sync.lock"
        items: list[dict[str, Any]] = []
        with self._file_lock(lock_path):
            if not self.sync_queue_path.is_file():
                return []
            raw = self.sync_queue_path.read_text(encoding="utf-8", errors="ignore")
            for line in raw.splitlines():
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        items.append(obj)
                except json.JSONDecodeError:
                    continue
            fd, tmp_name = tempfile.mkstemp(prefix=".pending_sync.", suffix=".tmp", dir=str(self.nvme_dir))
            try:
                with os.fdopen(fd, "w", encoding="utf-8"):
                    pass
                os.replace(tmp_name, self.sync_queue_path)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise
        return items
