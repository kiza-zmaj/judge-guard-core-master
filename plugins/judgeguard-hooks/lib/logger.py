"""PostToolUse NVMe trace recorder and newline-safe workspace WORK_LOG.md logger."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
from typing import Any

from lib.config import JudgeConfig
from lib.gate import CLARIFY_TOOLS, _prompt_hash, _summarize_action, _sync_turn_state, classify_tool, format_evidence_target
from lib.guardian_bridge import validate as validate_guardian
from lib.state import NvmeStore, resolve_workspace_cwd
from lib.supervisor import clear_lock_fields

FILE_MUTATING_TOOLS = {
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
}


def extract_touched_files(tool_name: str, args: dict[str, Any], cwd: Path | None) -> list[str]:
    """Extract normalized workspace-relative file paths for file-editing tool calls."""
    if (tool_name or "").strip().lower() not in FILE_MUTATING_TOOLS:
        return []

    raw_paths: list[str] = []
    for key in ("Path", "TargetFile", "AbsolutePath", "file_path", "path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            raw_paths.append(val.strip())
            break

    base = cwd.resolve() if cwd is not None else None
    result: list[str] = []
    for raw in raw_paths:
        candidate = Path(raw).expanduser()
        if candidate.is_absolute():
            abs_path = candidate.resolve()
        elif base is not None:
            abs_path = (base / candidate).resolve()
        else:
            continue
        if base is not None:
            try:
                rel = abs_path.relative_to(base).as_posix()
            except ValueError:
                rel = abs_path.as_posix()
        else:
            rel = abs_path.as_posix()
        if rel not in result:
            result.append(rel)
    return result


def append_worklog_entry(worklog_path: Path, line: str) -> None:
    """Append a single line to WORK_LOG.md atomically, ensuring leading newline if missing."""
    worklog_path.parent.mkdir(parents=True, exist_ok=True)
    clean_line = line.replace("\r", " ").strip("\n")
    with open(worklog_path, "a+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            prefix = b""
            if size > 0:
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    prefix = b"\n"
            fh.seek(0, os.SEEK_END)
            fh.write(prefix + clean_line.encode("utf-8") + b"\n")
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _prompt_summary(prompt: str) -> str:
    compact = " ".join((prompt or "").split())
    return compact[:90] if compact else "Agent Turn"


def _is_worklog_enabled(cwd: Path, cfg: JudgeConfig) -> bool:
    return (cwd / "WORK_LOG.md").is_file() or (cwd / ".judgeguard.json").is_file() or cfg.auto_commit == "all"


def _extract_tool_result(payload: dict[str, Any], err: Any) -> str:
    if err:
        return str(err).strip()
    for key in ("output", "result", "toolResult", "response"):
        val = payload.get(key)
        if val is None or val == "":
            continue
        if isinstance(val, str):
            return val.strip()
        if isinstance(val, (dict, list)):
            try:
                return json.dumps(val, ensure_ascii=False, separators=(",", ":"))
            except TypeError:
                return str(val).strip()
        return str(val).strip()
    return ""


def handle_post_tool_use(payload: dict[str, Any], cfg: JudgeConfig, store: NvmeStore) -> dict[str, Any]:
    """Buffer PostToolUse telemetry onto NVMe and update workspace WORK_LOG.md with zero LLM/network calls."""
    conv_id = str(payload.get("conversationId") or "default")
    prompt = str(payload.get("lastUserInput") or "")
    cwd = resolve_workspace_cwd(payload)
    session = _sync_turn_state(store, conv_id, prompt)

    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    step_idx = int(payload.get("stepIdx") or 0)
    err = payload.get("error")
    status = "err" if err else "ok"

    session["turn_tool_calls"] = int(session.get("turn_tool_calls") or 0) + 1
    if tool_name.strip().lower() in CLARIFY_TOOLS and not err:
        if session.get("workflow_locked"):
            clear_lock_fields(session)
        session["awaiting_answer"] = False
        session["clarified"] = True
        session["injected_for_prompt_hash"] = _prompt_hash(prompt)

    touched = extract_touched_files(tool_name, args, cwd)
    existing_touched = list(session.get("touched_files") or [])
    for path_str in touched:
        if path_str not in existing_touched:
            existing_touched.append(path_str)
    session["touched_files"] = existing_touched

    kind = classify_tool(tool_name, args)
    if kind != "ui_meta":
        store.append_event(
            conv_id,
            {
                "idx": step_idx,
                "tool": tool_name,
                "target": _summarize_action(tool_name, args),
                "full_target": format_evidence_target(tool_name, args, max_cmd_chars=1200),
                "result": _extract_tool_result(payload, err),
                "status": status,
            },
        )

    if cwd is not None and _is_worklog_enabled(cwd, cfg):
        worklog_path = cwd / "WORK_LOG.md"
        p_hash = _prompt_hash(prompt)
        if kind == "mutating" and session.get("worklog_started_prompt_hash") != p_hash:
            append_worklog_entry(worklog_path, f"🟡 Starting {_prompt_summary(prompt)}")
            session["worklog_started_prompt_hash"] = p_hash
        if err:
            append_worklog_entry(worklog_path, f"🛑 Tool Error ({tool_name}): {str(err).strip()[:120]}")

    store.save_session(conv_id, session)
    validate_guardian("PostToolUse", payload, cfg)

    if cwd is not None and cfg.commit_mode == "per_tool" and status == "ok" and touched:
        try:
            from lib.github_sync import maybe_commit_per_tool

            maybe_commit_per_tool(cwd, session, cfg, store)
        except ImportError:
            pass

    return {}
