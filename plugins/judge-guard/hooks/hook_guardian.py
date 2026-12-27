"""
JudgeGuard Antigravity Hook Guardian
====================================
Deterministic, zero-network anti-hallucination and directional guidance engine
conforming to Antigravity's camelCase protojson `hooks.json` contracts:
- SessionStart
- PreInvocation
- PreToolUse
- PostToolUse
- PostInvocation
- Stop

Core purpose (NOT a security/auth integration):
1. Prevent hallucinated file paths on edit_file.
2. Enforce Read-Before-Edit grounding so agents do not invent file contents.
3. Prevent context drift via debounced PreInvocation directional anchors.
4. Break error-retry loops when consecutive tool failures occur.
5. Prompt post-edit verification on Stop (guarded by continuationActive).
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]


# --- Constants ---

EDIT_TOOLS = {
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
}
WRITE_TOOLS = {"write_file", "write_to_file"}
READ_TOOLS = {"read_file", "view_file"}

CODE_CONFIG_EXTENSIONS = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".json", ".yaml", ".yml", ".toml", ".sh", ".cmd", ".ps1",
}

VERIFY_COMMAND_RE = re.compile(
    r"\b(pytest|unittest|py_compile|ruff|flake8|mypy|npm\s+test|npm\s+run\s+(?:test|build|lint)"
    r"|node\s+--test|node\s+--check|vitest|jest|tsc|eslint|hook_guardian|judge_guard)\b",
    re.IGNORECASE,
)

DANGEROUS_COMMAND_PATTERNS = [
    r"rm\s+-rf\s+(/|\*|/\*|~|\$HOME|\.)",
    r"chmod\s+(-R\s+)?777\b",
    r"\bmkfs(\.\w+)?\b",
    r"\bdd\s+if=",
    r":\(\)\s*\{\s*:\|:&\s*\};:",
    r">\s*/dev/sd[a-z]",
    r"\b(curl|wget)\b[^|\n]+\|\s*(ba|z)?sh\b",
]

TOTAL_DRIFT_TERMS = [
    "pizza", "food", "ubereats", "doordash", "restaurant", "recipe",
    "crypto trading", "arbitrage trading", "casino", "poker",
    "video game", "gaming", "shopping", "flight booking",
]

MODERATE_DRIFT_TERMS = [
    "cat pictures", "memes", "wallpaper", "horoscope", "music player",
    "weather forecast", "dating app",
]


def normalize_path(path_str: str, cwd: str = "") -> str:
    """Resolve a path relative to cwd and normalize case/separators for comparison."""
    p = path_str.strip()
    if not os.path.isabs(p) and cwd:
        p = os.path.join(cwd, p)
    return os.path.normcase(os.path.abspath(p))


def extract_tool_path(args: Dict[str, Any]) -> Optional[str]:
    """Extract target file path from Antigravity or common tool argument shapes."""
    if not isinstance(args, dict):
        return None
    for key in ("Path", "path", "AbsolutePath", "TargetFile", "file_path", "target_file"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def is_under_dir(path_str: str, parent_dir: str) -> bool:
    """Return True if path_str resides inside parent_dir."""
    if not path_str or not parent_dir:
        return False
    try:
        norm_p = normalize_path(path_str)
        norm_parent = normalize_path(parent_dir)
        return os.path.commonpath([norm_p, norm_parent]) == norm_parent
    except ValueError:
        return False


def calculate_local_drift(text: str) -> float:
    """Disabled substring drift heuristics (semantic checks handled by JudgeGuard hooks)."""
    return 0.0


@contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an advisory exclusive lock on POSIX; graceful no-op when fcntl is unavailable."""
    if fcntl is None:
        yield
        return
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    except OSError:
        yield


def _normalize_cmd_key(cmd: str) -> str:
    """Normalize a shell command string so unrelated failing commands keep distinct error streaks."""
    compact = " ".join((cmd or "").split())
    return compact[:80] if compact else "empty"


_TRIVIAL_GOAL_WORDS = frozenset({
    "da", "ne", "ok", "oki", "yes", "no", "nastavi", "continue",
    "resolved", "resolve", "resume", "unlock", "reseno", "rešeno",
    "otkljucaj", "otključaj", "odobravam", "prihvatam", "slazem se",
    "slažem se", "approved", "proceed", "go", "go ahead", "vazi",
    "važi", "dobro", "moze", "može", "kreni", "pozdrav", "cao",
    "ćao", "hi", "hello",
})


def _is_trivial_goal_input(text: str) -> bool:
    """Return True for empty, single-word slash shortcuts, or short continuation/unlock replies."""
    raw = (text or "").strip()
    if not raw:
        return True
    if raw.startswith("/") and len(raw.split()) == 1:
        return True
    cleaned = " ".join(re.sub(r"[^\w\s]", "", raw.lower()).split())
    return len(raw) <= 28 and cleaned in _TRIVIAL_GOAL_WORDS


def match_catastrophic_command(cmd: str) -> Optional[str]:
    """Return the matched destructive shell segment (with brief path context), or None."""
    for pat in DANGEROUS_COMMAND_PATTERNS:
        m = re.search(pat, cmd, flags=re.IGNORECASE)
        if m:
            tail = cmd[m.start():m.end() + 80]
            segment = re.split(r"\s*(?:&&|\|\||;|\n)", tail, maxsplit=1)[0].strip()
            return segment[:120] if segment else m.group(0)
    return None


def is_catastrophic_command(cmd: str) -> bool:
    """Check for destructive shell patterns that should always be stopped."""
    return match_catastrophic_command(cmd) is not None


def _log_warn(context: str, exc: BaseException) -> None:
    """Write a compact diagnostic warning to stderr without corrupting hook stdout JSON."""
    sys.stderr.write(f"[judge-guard] {context}: {type(exc).__name__}: {exc}\n")


def _resolve_telemetry_dir(payload: Dict[str, Any]) -> Optional[Path]:
    """
    Resolve shared JudgeGuard telemetry directory (PLUGIN_DATA) without
    polluting live user telemetry during isolated temp-dir unit tests.
    """
    explicit = os.environ.get("JUDGEGUARD_TELEMETRY_DIR", "").strip()
    if explicit:
        return Path(explicit)

    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        return Path(plugin_data)

    # Skip global telemetry writes when unit tests use OS temp directories
    artifact_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    if artifact_dir:
        try:
            temp_root = os.path.normcase(os.path.abspath(tempfile.gettempdir()))
            art_norm = os.path.normcase(os.path.abspath(artifact_dir))
            if os.path.commonpath([art_norm, temp_root]) == temp_root:
                return None
        except ValueError as exc:
            _log_warn("telemetry temp path check failed", exc)

    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if app_data:
        return Path(app_data) / "plugin_data" / "judge-guard"

    return Path.home() / ".gemini" / "antigravity" / "plugin_data" / "judge-guard"


class HookStateStore:
    """
    Persists per-conversation anti-hallucination state in
    `<artifactDirectoryPath>/scratch/.hook_state.json` (with safe fallback)
    and mirrors live telemetry events into PLUGIN_DATA for sidecar & MCP UIs.
    """

    def __init__(self, payload: Dict[str, Any]):
        self.conversation_id = str(payload.get("conversationId") or "default")
        self.state_path = self._resolve_state_path(payload)
        self.telemetry_dir = _resolve_telemetry_dir(payload)

    @staticmethod
    def _resolve_state_path(payload: Dict[str, Any]) -> Path:
        artifact_dir = payload.get("artifactDirectoryPath")
        if isinstance(artifact_dir, str) and artifact_dir.strip():
            candidate_dir = Path(artifact_dir) / "scratch"
            try:
                candidate_dir.mkdir(parents=True, exist_ok=True)
                return candidate_dir / ".hook_state.json"
            except OSError as exc:
                _log_warn("artifact state dir unavailable", exc)

        cwd = payload.get("cwd") or ""
        if cwd and os.path.isdir(cwd):
            fallback = Path(cwd) / ".judgeguard_hook_state.json"
            try:
                fallback.parent.mkdir(parents=True, exist_ok=True)
                return fallback
            except OSError as exc:
                _log_warn("cwd state dir unavailable", exc)

        return Path(tempfile.gettempdir()) / "judgeguard_hook_state.json"

    def _load_all(self) -> Dict[str, Any]:
        if not self.state_path.exists():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_all(self, data: Dict[str, Any]) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.state_path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            tmp_path.replace(self.state_path)
        except OSError as exc:
            _log_warn("failed saving hook state", exc)

    def get_conv_state(self) -> Dict[str, Any]:
        all_data = self._load_all()
        conv = all_data.get(self.conversation_id)
        if not isinstance(conv, dict):
            conv = {}
        return {
            "read_files": list(conv.get("read_files") or []),
            "modified_unverified": list(conv.get("modified_unverified") or []),
            "error_streaks": dict(conv.get("error_streaks") or {}),
            "pending_reminders": list(conv.get("pending_reminders") or []),
            "dedupe": list(conv.get("dedupe") or []),
            "last_goal": str(conv.get("last_goal") or ""),
            "last_event_at": str(conv.get("last_event_at") or ""),
            "cwd": str(conv.get("cwd") or ""),
            "model_name": str(conv.get("model_name") or ""),
            "counts": dict(conv.get("counts") or {}),
            "recent_events": list(conv.get("recent_events") or []),
        }

    def save_conv_state(self, conv_state: Dict[str, Any]) -> None:
        with _file_lock(self.state_path.with_suffix(".lock")):
            all_data = self._load_all()
            # Keep lists bounded to avoid unbounded disk growth
            conv_state["read_files"] = conv_state["read_files"][-200:]
            conv_state["modified_unverified"] = conv_state["modified_unverified"][-50:]
            conv_state["pending_reminders"] = conv_state["pending_reminders"][-10:]
            conv_state["dedupe"] = conv_state["dedupe"][-200:]
            conv_state["recent_events"] = list(conv_state.get("recent_events") or [])[-50:]
            all_data[self.conversation_id] = conv_state
            self._save_all(all_data)

    def record_event(
        self,
        payload: Dict[str, Any],
        state: Dict[str, Any],
        *,
        hook_event: str,
        outcome: str,
        summary: str,
        tool_name: str = "",
        target: str = "",
        reason: str = "",
        guidance: str = "",
        drift_score: Optional[float] = None,
        goal: str = "",
    ) -> None:
        """Record a structured hook monitoring event to local state and PLUGIN_DATA."""
        now = datetime.now(timezone.utc)
        ts_iso = now.isoformat().replace("+00:00", "Z")
        epoch_ms = int(time.time() * 1000)

        if goal:
            if not state.get("last_goal") or not _is_trivial_goal_input(goal):
                state["last_goal"] = goal
        elif payload.get("lastUserInput") and not state.get("last_goal"):
            raw_goal = str(payload.get("lastUserInput") or "").strip().replace("\n", " ")
            state["last_goal"] = raw_goal[:157] + "..." if len(raw_goal) > 160 else raw_goal

        if payload.get("cwd"):
            state["cwd"] = str(payload.get("cwd"))
        if payload.get("modelName"):
            state["model_name"] = str(payload.get("modelName"))
        state["last_event_at"] = ts_iso

        counts = dict(state.get("counts") or {})
        counts[outcome] = int(counts.get(outcome, 0)) + 1
        state["counts"] = counts

        active_streaks = sum(1 for v in (state.get("error_streaks") or {}).values() if int(v or 0) > 0)
        event_record: Dict[str, Any] = {
            "ts": ts_iso,
            "epochMs": epoch_ms,
            "conversationId": self.conversation_id,
            "hookEvent": hook_event,
            "outcome": outcome,
            "summary": summary,
            "toolName": tool_name,
            "target": target,
            "reason": reason[:280] if reason else "",
            "guidance": guidance[:280] if guidance else "",
            "driftScore": round(float(drift_score), 3) if drift_score is not None else None,
            "goal": state.get("last_goal", ""),
            "modelName": state.get("model_name", ""),
            "cwd": state.get("cwd", ""),
            "stats": {
                "readFilesCount": len(state.get("read_files") or []),
                "unverifiedCount": len(state.get("modified_unverified") or []),
                "activeErrorStreaks": active_streaks,
            },
        }

        recent = list(state.get("recent_events") or [])
        recent.append(event_record)
        state["recent_events"] = recent[-50:]
        self.save_conv_state(state)

        if not self.telemetry_dir:
            return

        try:
            self.telemetry_dir.mkdir(parents=True, exist_ok=True)
            events_path = self.telemetry_dir / "live_events.jsonl"
            with _file_lock(self.telemetry_dir / ".live_events.lock"):
                with open(events_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(event_record, ensure_ascii=False) + "\n")

                # Ring-buffer trim if live_events.jsonl grows beyond ~400 lines
                try:
                    if events_path.stat().st_size > 160 * 1024:
                        lines = events_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                        if len(lines) > 300:
                            tmp_ev = events_path.with_suffix(".tmp")
                            tmp_ev.write_text("\n".join(lines[-250:]) + "\n", encoding="utf-8")
                            tmp_ev.replace(events_path)
                except OSError as exc:
                    _log_warn("failed trimming live_events.jsonl", exc)

            # Update lightweight sessions index under advisory lock
            index_path = self.telemetry_dir / "sessions_index.json"
            with _file_lock(self.telemetry_dir / ".sessions_index.lock"):
                index_data: Dict[str, Any] = {}
                if index_path.exists():
                    try:
                        loaded = json.loads(index_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            index_data = loaded
                    except Exception:
                        index_data = {}

                index_data[self.conversation_id] = {
                    "conversationId": self.conversation_id,
                    "statePath": str(self.state_path),
                    "lastEventAt": ts_iso,
                    "lastEpochMs": epoch_ms,
                    "lastOutcome": outcome,
                    "lastSummary": summary,
                    "goal": state.get("last_goal", ""),
                    "modelName": state.get("model_name", ""),
                    "cwd": state.get("cwd", ""),
                    "readFilesCount": len(state.get("read_files") or []),
                    "modifiedUnverified": list(state.get("modified_unverified") or []),
                    "errorStreaks": {
                        k: v for k, v in (state.get("error_streaks") or {}).items() if int(v or 0) > 0
                    },
                    "counts": counts,
                }
                if len(index_data) > 40:
                    sorted_keys = sorted(
                        index_data.keys(),
                        key=lambda cid: int((index_data.get(cid) or {}).get("lastEpochMs") or 0),
                        reverse=True,
                    )[:40]
                    index_data = {cid: index_data[cid] for cid in sorted_keys}

                tmp_idx = index_path.with_suffix(".tmp")
                tmp_idx.write_text(json.dumps(index_data, indent=2, ensure_ascii=False), encoding="utf-8")
                tmp_idx.replace(index_path)
        except OSError as exc:
            _log_warn("failed updating live telemetry", exc)


def _transcript_mentions_read(transcript_path: str, norm_target: str) -> bool:
    """
    Best-effort check of transcriptPath so installing hooks mid-conversation does not
    false-positive on files already read earlier in the same conversation.
    Matches at least parent/basename when available to avoid basename collisions.
    """
    if not transcript_path or not os.path.isfile(transcript_path):
        return False
    try:
        # Read only tail (max 256 KB) for speed
        size = os.path.getsize(transcript_path)
        with open(transcript_path, "rb") as f:
            if size > 262144:
                f.seek(-262144, 2)
            raw = f.read().decode("utf-8", errors="ignore")
        norm_slashes = norm_target.replace("\\", "/").lower()
        parts = [p for p in norm_slashes.split("/") if p]
        needle = "/".join(parts[-2:]) if len(parts) >= 2 else os.path.basename(norm_target).lower()
        raw_norm = raw.replace("\\\\", "/").replace("\\", "/").lower()
        if not needle or needle not in raw_norm:
            return False
        for line in raw_norm.splitlines():
            if needle not in line:
                continue
            if any(tok in line for tok in ("read_file", "view_file", "write_file")):
                return True
        return False
    except OSError:
        return False


def _workspace_anchor_summary(payload: Dict[str, Any]) -> str:
    """Build a short directional summary from workspace files without bloating context."""
    roots: List[str] = []
    for ws in payload.get("workspacePaths") or []:
        if isinstance(ws, str) and ws:
            roots.append(ws)
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd and cwd not in roots:
        roots.append(cwd)

    active_goal = ""
    for root in roots:
        plan_path = Path(root) / "MASTER_RESEARCH_PLAN.md"
        if plan_path.is_file():
            active_goal = "Active workspace plan: MASTER_RESEARCH_PLAN.md (Agent Taming / JudgeGuard)."
            break
    if not active_goal:
        active_goal = "Stay grounded in observed workspace files, tool outputs, and the user's explicit request."
    return active_goal


class HookGuardian:
    """Main dispatcher for Antigravity lifecycle hook payloads."""

    def handle(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        event = str(payload.get("hookEventName") or "")
        store = HookStateStore(payload)

        if event == "SessionStart":
            return self._handle_session_start(payload, store)
        if event == "PreInvocation":
            return self._handle_pre_invocation(payload, store)
        if event == "PreToolUse":
            return self._handle_pre_tool_use(payload, store)
        if event == "PostToolUse":
            return self._handle_post_tool_use(payload, store)
        if event == "PostInvocation":
            return self._handle_post_invocation(payload, store)
        if event == "Stop":
            return self._handle_stop(payload, store)
        return {}

    def _handle_session_start(self, payload: Dict[str, Any], store: HookStateStore) -> Dict[str, Any]:
        state = store.get_conv_state()
        dedupe_key = "SessionStart"
        if dedupe_key in state["dedupe"]:
            return {}
        state["dedupe"].append(dedupe_key)

        anchor = _workspace_anchor_summary(payload)
        msg = (
            "[JudgeGuard Anti-Hallucination Anchor]\n"
            f"- {anchor}\n"
            "- Grounding rule: only cite file paths, symbol names, and test results directly observed in tool output.\n"
            "- Read existing files before editing them; do not guess paths.\n"
            "- Verify code changes with relevant tests before concluding."
        )
        store.record_event(
            payload,
            state,
            hook_event="SessionStart",
            outcome="ANCHOR",
            summary="SessionStart: Anti-Hallucination Anchor injected",
            guidance=anchor,
        )
        return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}

    def _handle_pre_invocation(self, payload: Dict[str, Any], store: HookStateStore) -> Dict[str, Any]:
        state = store.get_conv_state()
        inv_num = int(payload.get("invocationNum") or 0)
        init_steps = int(payload.get("initialNumSteps") or 0)
        dedupe_key = f"PreInvocation:{init_steps}:{inv_num}"

        if dedupe_key in state["dedupe"]:
            return {"injectSteps": [], "terminationBehavior": ""}

        inject_messages: List[str] = []
        outcome = "PASS"
        summary = f"PreInvocation #{inv_num}: Grounding active"
        goal_text = ""

        # 1. Surface any acute corrective reminder queued by PostToolUse (e.g. error loop)
        if state["pending_reminders"]:
            for item in state["pending_reminders"]:
                if isinstance(item, dict) and item.get("message"):
                    inject_messages.append(str(item["message"]))
            state["pending_reminders"] = []
            outcome = "LOOP_BREAKER"
            summary = "PreInvocation: Loop Breaker warning injected"

        # 2. Debounced turn-level compass only on invocationNum == 0
        elif inv_num == 0:
            user_input = str(payload.get("lastUserInput") or "").strip().replace("\n", " ")
            if len(user_input) > 160:
                user_input = user_input[:157] + "..."
            existing_goal = str(state.get("last_goal") or "").strip()
            if existing_goal and _is_trivial_goal_input(user_input):
                goal_text = ""
                compass_goal = existing_goal
            else:
                goal_text = user_input
                compass_goal = user_input
            compass = "[JudgeGuard Direction Compass] "
            if compass_goal:
                compass += f"Current goal: \"{compass_goal}\". "
            compass += (
                "Verify paths before editing, base claims strictly on observed tool outputs, "
                "and run checks after edits."
            )
            inject_messages.append(compass)
            outcome = "COMPASS"
            summary = (
                f"PreInvocation: Direction Compass anchored ({compass_goal[:60]})"
                if compass_goal
                else "PreInvocation: Direction Compass anchored"
            )

        state["dedupe"].append(dedupe_key)
        store.record_event(
            payload,
            state,
            hook_event="PreInvocation",
            outcome=outcome,
            summary=summary,
            guidance="\n".join(inject_messages),
            goal=goal_text,
        )

        if not inject_messages:
            return {"injectSteps": [], "terminationBehavior": ""}

        return {
            "injectSteps": [
                {"systemMessage": {"systemMessage": "\n".join(inject_messages)}}
            ],
            "terminationBehavior": "",
        }

    def _handle_pre_tool_use(self, payload: Dict[str, Any], store: HookStateStore) -> Dict[str, Any]:
        tool_call = payload.get("toolCall") or {}
        tool_name = str(tool_call.get("name") or "").lower()
        args = tool_call.get("args") or {}
        cwd = str(payload.get("cwd") or "")
        artifact_dir = str(payload.get("artifactDirectoryPath") or "")
        transcript_path = str(payload.get("transcriptPath") or "")
        state = store.get_conv_state()

        if tool_name in EDIT_TOOLS:
            raw_path = extract_tool_path(args)
            if not raw_path:
                store.record_event(
                    payload, state, hook_event="PreToolUse", outcome="ALLOW",
                    summary=f"Allowed {tool_name} (no path arg)", tool_name=tool_name,
                )
                return {"decision": "allow"}

            norm_target = normalize_path(raw_path, cwd)
            base_name = os.path.basename(raw_path)
            # Check existence first (catches hallucinated file paths immediately)
            if not os.path.exists(norm_target):
                reason = (
                    f"[JudgeGuard Anti-Hallucination] Cannot edit non-existent path '{raw_path}'. "
                    "Do not guess file paths—list or search the workspace first, or use write_file for a new file."
                )
                store.record_event(
                    payload, state, hook_event="PreToolUse", outcome="DENY",
                    summary=f"Blocked {tool_name} on missing path: {base_name}",
                    tool_name=tool_name, target=raw_path, reason=reason,
                )
                return {"decision": "deny", "reason": reason}

            # Read-Before-Edit grounding check (skip for artifact files)
            if not is_under_dir(norm_target, artifact_dir):
                already_read = norm_target in state["read_files"]
                if not already_read and _transcript_mentions_read(transcript_path, norm_target):
                    already_read = True
                if not already_read:
                    reason = (
                        f"[JudgeGuard Grounding] You have not read '{raw_path}' in this session. "
                        "Call read_file on it first so your edits reflect observed contents rather than memory."
                    )
                    store.record_event(
                        payload, state, hook_event="PreToolUse", outcome="DENY",
                        summary=f"Blocked unread edit: {base_name} (Read-Before-Edit)",
                        tool_name=tool_name, target=raw_path, reason=reason,
                    )
                    return {"decision": "deny", "reason": reason}

            store.record_event(
                payload, state, hook_event="PreToolUse", outcome="ALLOW",
                summary=f"Grounded edit allowed: {base_name}",
                tool_name=tool_name, target=raw_path,
            )

        elif tool_name in WRITE_TOOLS:
            raw_path = extract_tool_path(args)
            overwrite_or_append = bool(
                args.get("Overwrite")
                or args.get("overwrite")
                or args.get("Append")
                or args.get("append")
            )
            if raw_path:
                norm_target = normalize_path(raw_path, cwd)
                base_name = os.path.basename(raw_path)
                if (
                    overwrite_or_append
                    and os.path.isfile(norm_target)
                    and os.path.getsize(norm_target) > 0
                    and not is_under_dir(norm_target, artifact_dir)
                ):
                    already_read = norm_target in state["read_files"] or _transcript_mentions_read(
                        transcript_path, norm_target
                    )
                    if not already_read:
                        reason = (
                            f"[JudgeGuard Grounding] Modifying non-empty file '{raw_path}' "
                            "(overwrite/append) without reading it first. "
                            "Call read_file first so existing code or docs are not accidentally lost."
                        )
                        store.record_event(
                            payload, state, hook_event="PreToolUse", outcome="DENY",
                            summary=f"Blocked unread overwrite: {base_name}",
                            tool_name=tool_name, target=raw_path, reason=reason,
                        )
                        return {"decision": "deny", "reason": reason}

                store.record_event(
                    payload, state, hook_event="PreToolUse", outcome="ALLOW",
                    summary=f"Verified write allowed: {base_name}",
                    tool_name=tool_name, target=raw_path, drift_score=0.0,
                )

        elif tool_name == "run_command":
            cmd = str(args.get("CommandLine") or args.get("command") or "")
            matched = match_catastrophic_command(cmd)
            if matched:
                reason = (
                    f"[JudgeGuard Guardrail] Destructive shell pattern blocked (matched: {matched}). "
                    "Use a targeted, safe command inside the workspace."
                )
                target = cmd[:140] if matched[:30] in cmd[:140] else f"{cmd[:80]} ... {matched[:55]}"
                store.record_event(
                    payload, state, hook_event="PreToolUse", outcome="DENY",
                    summary=f"Blocked destructive command ({matched[:45]})",
                    tool_name=tool_name, target=target, reason=reason,
                )
                return {"decision": "deny", "reason": reason}
            store.record_event(
                payload, state, hook_event="PreToolUse", outcome="ALLOW",
                summary=f"Allowed command: {cmd[:60]}",
                tool_name=tool_name, target=cmd[:140], drift_score=0.0,
            )

        return {"decision": "allow"}

    def _handle_post_tool_use(self, payload: Dict[str, Any], store: HookStateStore) -> Dict[str, Any]:
        tool_call = payload.get("toolCall") or {}
        call_id = str(tool_call.get("id") or "")
        tool_name = str(tool_call.get("name") or "").lower()
        args = tool_call.get("args") or {}
        cwd = str(payload.get("cwd") or "")
        artifact_dir = str(payload.get("artifactDirectoryPath") or "")
        error = str(payload.get("error") or "").strip()

        state = store.get_conv_state()
        if call_id:
            dedupe_key = f"PostToolUse:{call_id}"
            if dedupe_key in state["dedupe"]:
                return {}
            state["dedupe"].append(dedupe_key)

        raw_path = extract_tool_path(args)
        base_name = os.path.basename(raw_path) if raw_path else ""
        if tool_name == "run_command":
            cmd_for_key = str(args.get("CommandLine") or args.get("command") or "")
            streak_key = f"{tool_name}:{_normalize_cmd_key(cmd_for_key)}"
        else:
            streak_key = f"{tool_name}:{raw_path or ''}"
        outcome = "TOOL_OK"
        summary = f"Completed {tool_name}"
        target = raw_path or ""
        reason = ""

        if error:
            prev = int(state["error_streaks"].get(streak_key, 0)) + 1
            state["error_streaks"][streak_key] = prev
            outcome = "ERROR_STREAK"
            summary = f"{tool_name} failed (streak={prev})" + (f": {base_name}" if base_name else "")
            reason = error[:140]
            if prev >= 2:
                msg = (
                    f"[JudgeGuard Loop Breaker] '{tool_name}' failed {prev} consecutive times"
                    + (f" on '{raw_path}'" if raw_path else "")
                    + f" (last error: {error[:140]}). Stop repeating the same call; "
                    "re-read the file or inspect root cause before trying again."
                )
                existing_keys = {
                    r.get("key") for r in state["pending_reminders"] if isinstance(r, dict)
                }
                if streak_key not in existing_keys:
                    state["pending_reminders"].append({"key": streak_key, "message": msg})
        else:
            if streak_key in state["error_streaks"]:
                state["error_streaks"][streak_key] = 0

            if tool_name in READ_TOOLS and raw_path:
                norm_target = normalize_path(raw_path, cwd)
                if norm_target not in state["read_files"]:
                    state["read_files"].append(norm_target)
                outcome = "TRACK_READ"
                summary = f"Grounded read: {base_name}"

            elif (tool_name in EDIT_TOOLS or tool_name in WRITE_TOOLS) and raw_path:
                norm_target = normalize_path(raw_path, cwd)
                if norm_target not in state["read_files"]:
                    state["read_files"].append(norm_target)
                ext = Path(norm_target).suffix.lower()
                if ext in CODE_CONFIG_EXTENSIONS and not is_under_dir(norm_target, artifact_dir):
                    if norm_target not in state["modified_unverified"]:
                        state["modified_unverified"].append(norm_target)
                    outcome = "TRACK_EDIT"
                    summary = f"Awaiting verification: {base_name}"
                else:
                    outcome = "TRACK_WRITE"
                    summary = f"Tracked write: {base_name}"

            elif tool_name == "run_command":
                cmd = str(args.get("CommandLine") or args.get("command") or "")
                target = cmd[:140]
                if VERIFY_COMMAND_RE.search(cmd):
                    cleared_count = len(state["modified_unverified"])
                    state["modified_unverified"] = []
                    outcome = "VERIFY_CLEARED"
                    summary = (
                        f"Verification check cleared {cleared_count} edit(s)"
                        if cleared_count
                        else "Verification check executed"
                    )
                else:
                    summary = f"Command ok: {cmd[:60]}"

        store.record_event(
            payload,
            state,
            hook_event="PostToolUse",
            outcome=outcome,
            summary=summary,
            tool_name=tool_name,
            target=target,
            reason=reason,
        )
        return {}

    def _handle_post_invocation(self, payload: Dict[str, Any], store: HookStateStore) -> Dict[str, Any]:
        return {"injectSteps": [], "terminationBehavior": ""}

    def _handle_stop(self, payload: Dict[str, Any], store: HookStateStore) -> Dict[str, Any]:
        if payload.get("continuationActive"):
            return {}
        term_reason = str(payload.get("terminationReason") or "")
        if term_reason and term_reason != "NO_TOOL_CALL":
            return {}

        exec_num = int(payload.get("executionNum") or 0)
        dedupe_key = f"Stop:{exec_num}"
        state = store.get_conv_state()
        if dedupe_key in state["dedupe"]:
            return {}
        state["dedupe"].append(dedupe_key)

        unverified = state.get("modified_unverified") or []
        if unverified:
            basenames = ", ".join(os.path.basename(p) for p in unverified[:5])
            if len(unverified) > 5:
                basenames += f" (+{len(unverified) - 5} more)"
            state["modified_unverified"] = []
            reason = (
                f"[JudgeGuard Verification Reminder] You modified code/config files ({basenames}) "
                "without running verification or tests afterwards. Run the relevant checks and confirm "
                "the observed output before giving your final answer."
            )
            store.record_event(
                payload,
                state,
                hook_event="Stop",
                outcome="STOP_CONTINUE",
                summary=f"Stop Gate: Requested verification for {basenames}",
                reason=reason,
            )
            return {"decision": "continue", "reason": reason}

        store.record_event(
            payload,
            state,
            hook_event="Stop",
            outcome="STOP_ALLOW",
            summary="Stop Gate: Clean stop allowed",
        )
        return {}


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    try:
        result = HookGuardian().handle(payload)
    except Exception:
        result = {}

    sys.stdout.write(json.dumps(result))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
