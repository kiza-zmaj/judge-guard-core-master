"""Hook routing for SessionStart, PreInvocation, and PreToolUse (Question Gate + Reality Check)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Literal

from lib.config import JudgeConfig
from lib.guardian_bridge import merge_inject_steps, validate as validate_guardian
from lib.llm_judge import HybridLLMJudge, bound_prompt_text, build_judge_payload
from lib.state import NvmeStore, prompt_hash as _prompt_hash, redact_secrets, resolve_cwd, resolve_workspace_cwd
from lib.supervisor import (
    check_workflow_lock,
    clear_lock_fields,
    format_halt_alert,
    should_unlock_on_prompt,
    supervise_judge_call,
)

UI_META_TOOLS = {"update_focus", "update_steps"}
CLARIFY_TOOLS = {"ask_question", "user_input"}
READ_ONLY_TOOLS = {
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "list_dir",
    "grep_search",
    "find_by_name",
    "find_files",
    "list_resources",
    "read_resource",
    "list_plugin_accounts",
    "search_web",
    "search_marketplace",
    "read_board",
}
TRIVIAL_WORDS = {
    "da",
    "ne",
    "ok",
    "oki",
    "yes",
    "no",
    "nastavi",
    "continue",
    "odobravam",
    "prihvatam",
    "slazem se",
    "pristup a",
    "pristup b",
    "pristup c",
    "approved",
    "proceed",
    "go",
    "go ahead",
    "vazi",
    "dobro",
    "moze",
    "kreni",
    "pozdrav",
    "cao",
    "hi",
    "hello",
}
_SHELL_META_MUTATION_RE = re.compile(
    r"(?:\bsed\s+-i\b|\b(?:tee|rm|mv|cp|mkdir|rmdir|touch|chmod|chown|dd|mkfs|apt|apt-get|pip\s+install|npm\s+install|agy\s+plugin\s+install)\b|\bgit\s+(?:add|commit|push|checkout|reset|rebase|merge|cherry-pick|clean|stash\s+(?:drop|pop|clear))\b|\b(?:python\d*|node)\s+-(?:c|e)\b)",
    re.IGNORECASE,
)
_SAFE_READ_CMD_RE = re.compile(
    r"^\s*(?:sudo\s+)?(?:git\s+(?:-C\s+(?:'[^']*'|\"[^\"]*\"|\S+)\s+)?(?:status|log|diff|branch|show|rev-parse|ls-files|remote\s+(?:-v|get-url))\b|docker\s+(?:ps|inspect|logs|images|info|version)\b|ls\b|cat\b|head\b|tail\b|wc\b|sort\b|uniq\b|cut\b|tr\b|echo\b|printf\b|stat\b|readlink\b|realpath\b|pwd\b|which\b|command\s+-v\b|env\b|printenv\b|ps\b|df\b|du\b|lsblk\b|ss\b|rg\b|grep\b|egrep\b|fgrep\b|jq\b|uname\b|whoami\b|id\b|date\b|true\b|find\b(?![^\n]*(?:-delete|-exec|-execdir|-ok|-fprint))|pytest\b|(?:[^\s'\"]*/)?\.venv/bin/pytest\b|python3?\s+-m\s+(?:unittest|py_compile)\b|ruff\s+(?:check(?![^\n]*--fix\b)|format\s+--check\b)|flake8\b|mypy\b|node\s+--(?:check|test)\b|systemctl\s+(?:--user\s+)?status\b|journalctl\b|ollama\s+(?:ps|list|show)\b|free\b|lscpu\b|lspci\b|ip\s+(?:addr|route)\b|agy\s+plugin\s+(?:list|validate)\b)",
    re.IGNORECASE,
)


def _split_shell_segments(cmd: str) -> list[str] | None:
    """Split a compound shell command on unquoted &&, ||, ;, |, and newlines; return None on unsafe syntax."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    idx = 0
    length = len(cmd)

    while idx < length:
        ch = cmd[idx]
        if escaped:
            buf.append(ch)
            escaped = False
            idx += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            buf.append(ch)
            idx += 1
            continue
        if ch == "\\":
            escaped = True
            buf.append(ch)
            idx += 1
            continue
        if in_double:
            if ch == "`" or (ch == "$" and idx + 1 < length and cmd[idx + 1] == "("):
                return None
            if ch == '"':
                in_double = False
            buf.append(ch)
            idx += 1
            continue

        if ch == "'":
            in_single = True
            buf.append(ch)
            idx += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            idx += 1
            continue
        if ch == "`" or (ch == "$" and idx + 1 < length and cmd[idx + 1] == "("):
            return None
        if ch in ("<", ">"):
            tail = cmd[idx:]
            if tail.startswith(">/dev/null") and buf and buf[-1] == "2":
                buf.pop()
                idx += len(">/dev/null")
                continue
            if tail.startswith(">&1") and buf and buf[-1] == "2":
                buf.pop()
                idx += len(">&1")
                continue
            return None
        if cmd[idx : idx + 2] in ("&&", "||"):
            segments.append("".join(buf).strip())
            buf.clear()
            idx += 2
            continue
        if ch in (";", "|", "\n"):
            segments.append("".join(buf).strip())
            buf.clear()
            idx += 1
            continue
        buf.append(ch)
        idx += 1

    if in_single or in_double or escaped:
        return None
    segments.append("".join(buf).strip())
    return [seg for seg in segments if seg]


def classify_tool(tool_name: str, args: dict[str, Any] | None = None) -> Literal["ui_meta", "clarify", "read_only", "mutating"]:
    """Classify an Antigravity tool call into routing categories."""
    name = (tool_name or "").strip().lower()
    if name in UI_META_TOOLS:
        return "ui_meta"
    if name in CLARIFY_TOOLS:
        return "clarify"
    if name in READ_ONLY_TOOLS:
        return "read_only"
    if name == "run_command":
        cmd = str((args or {}).get("CommandLine") or (args or {}).get("command") or "").strip()
        if not cmd:
            return "mutating"
        segments = _split_shell_segments(cmd)
        if not segments:
            return "mutating"
        for seg in segments:
            if not _SAFE_READ_CMD_RE.search(seg) or _SHELL_META_MUTATION_RE.search(seg):
                return "mutating"
        return "read_only"
    return "mutating"


_CONTINUATION_RE = re.compile(
    r"(?:nemoj\s+da\s+zaustavlja\w*|zavrs\w*|izvrs\w*|uradi\s+(?:sve\s+)?do\s+kraja|end\s+to\s+end|keep\s+going|finish\s+it|don'?t\s+stop)",
    re.IGNORECASE,
)
_HOOK_CONTINUATION_PREFIXES = (
    "stop hook blocked termination:",
    "[judgeguard stop]",
    "[judgeguard verification reminder]",
)


def is_hook_continuation(prompt: str | None) -> bool:
    """Return True when input is a synthetic continuation emitted after a Stop hook block."""
    raw = (prompt or "").strip().lower()
    return any(raw.startswith(prefix) for prefix in _HOOK_CONTINUATION_PREFIXES)


def is_continuation_directive(prompt: str | None) -> bool:
    """Return True for mid-task continuation directives (including multi-word Serbian phrases)."""
    raw = (prompt or "").strip()
    if not raw or len(raw) > 90:
        return False
    return bool(_CONTINUATION_RE.search(raw))


def is_substantive_slash_task(prompt: str | None) -> bool:
    """Return True for slash-prefixed prompts carrying a multi-word or long task description."""
    raw = (prompt or "").strip()
    if not raw.startswith("/"):
        return False
    parts = raw.split()
    return len(parts) >= 3 or (len(parts) >= 2 and len(raw) > 40)


def is_trivial_prompt(prompt: str | None) -> bool:
    """Return True for empty, slash-command, or short confirmation/continuation inputs."""
    raw = (prompt or "").strip()
    if not raw or raw.startswith("/"):
        return True
    cleaned = re.sub(r"[^\w\s]", "", raw.lower()).strip()
    if len(raw) <= 28 and cleaned in TRIVIAL_WORDS:
        return True
    return False


def extract_prompt_fallback(transcript_path: str | None) -> str:
    """Recover initial task prompt from transcript JSONL when lastUserInput is empty (e.g., subagents)."""
    if not transcript_path:
        return ""
    path = Path(transcript_path).expanduser()
    if not path.is_file():
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for idx, line in enumerate(fh):
                if idx >= 40:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("source") == "SYSTEM_SDK":
                    continue
                content = str(obj.get("content") or obj.get("text") or "").strip()
                if not content:
                    continue
                if "<SYSTEM_MESSAGE>" in content and "content=" in content:
                    content = content.split("content=", 1)[1]
                cleaned = re.sub(r"</?(?:SYSTEM_MESSAGE|USER_REQUEST|ADDITIONAL_METADATA)>", " ", content)
                cleaned = " ".join(cleaned.split())
                if cleaned:
                    return bound_prompt_text(cleaned)
    except OSError:
        return ""
    return ""


def resolve_effective_prompt(payload: dict[str, Any], session: dict[str, Any], store: NvmeStore | None = None) -> str:
    """Return non-empty prompt for JudgeGuard evaluation across root turns and subagents."""
    raw = str(payload.get("lastUserInput") or "").strip()
    active = str(session.get("active_topic_prompt") or "").strip()
    if raw and (
        is_substantive_slash_task(raw)
        or not (active and (is_trivial_prompt(raw) or is_continuation_directive(raw) or is_hook_continuation(raw)))
    ):
        return bound_prompt_text(raw)
    if active:
        return bound_prompt_text(active)
    fallback = extract_prompt_fallback(payload.get("transcriptPath"))
    if fallback:
        session["active_topic_prompt"] = fallback
        if store is not None:
            store.save_session(str(payload.get("conversationId") or "default"), session)
        return fallback
    return bound_prompt_text(raw)


def _sync_turn_state(store: NvmeStore, conv_id: str, prompt: str) -> dict[str, Any]:
    """Update per-conversation session state cleanly across turn boundaries."""
    session = store.load_session(conv_id)
    old_hash = session.get("last_prompt_hash") or ""
    if not (prompt or "").strip() and old_hash:
        return session
    new_hash = _prompt_hash(prompt)
    if new_hash == old_hash:
        return session

    was_awaiting = bool(session.get("awaiting_answer"))
    has_active_topic = bool(str(session.get("active_topic_prompt") or "").strip())
    if session.get("workflow_locked"):
        if not should_unlock_on_prompt(session, prompt, was_awaiting=was_awaiting, new_hash=new_hash):
            session["last_prompt_hash"] = new_hash
            session["clarified"] = False
            session["awaiting_answer"] = False
            session["touched_files"] = []
            session["turn_tool_calls"] = 0
            store.save_session(conv_id, session)
            return session
        clear_lock_fields(session)

    session["last_prompt_hash"] = new_hash
    session["continuation_count"] = 0
    session["guardian_continue_pending"] = False
    session["stop_phase"] = ""
    session["codex_stop_denies"] = 0
    session["touched_files"] = []
    session["turn_tool_calls"] = 0
    session["worklog_started_prompt_hash"] = ""

    if was_awaiting:
        session["awaiting_answer"] = False
        session["clarified"] = True
        session["injected_for_prompt_hash"] = new_hash
        if (
            is_hook_continuation(str(session.get("active_topic_prompt") or ""))
            and (is_substantive_slash_task(prompt) or (not is_trivial_prompt(prompt) and not is_hook_continuation(prompt)))
        ):
            session["active_topic_prompt"] = bound_prompt_text(prompt)
    elif is_substantive_slash_task(prompt):
        session["active_topic_prompt"] = bound_prompt_text(prompt)
        session["injected_for_prompt_hash"] = new_hash
    elif is_trivial_prompt(prompt) or (
        has_active_topic and (is_continuation_directive(prompt) or is_hook_continuation(prompt))
    ):
        session["injected_for_prompt_hash"] = new_hash
    elif not old_hash and session.get("clarified"):
        session["active_topic_prompt"] = bound_prompt_text(prompt)
        session["injected_for_prompt_hash"] = new_hash
    else:
        session["clarified"] = False
        session["awaiting_answer"] = False
        session["active_topic_prompt"] = bound_prompt_text(prompt)
        session["injected_for_prompt_hash"] = ""

    store.save_session(conv_id, session)
    return session


def _extract_target_path(args: dict[str, Any], cwd: Path | None) -> str | None:
    for key in ("Path", "TargetFile", "AbsolutePath", "file_path", "path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            p = Path(val).expanduser()
            if p.is_absolute():
                return str(p)
            return str(cwd / p) if cwd is not None else None
    return None


def _git_branch(cwd: Path) -> str | None:
    if not cwd.is_dir():
        return None
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), "symbolic-ref", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        branch = res.stdout.strip()
        return branch if res.returncode == 0 and branch else None
    except (OSError, subprocess.SubprocessError):
        return None


def extract_grounding(cwd: Path | None, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Collect real filesystem and git grounding facts for JudgeGuard without null noise."""
    if cwd is None:
        grounding: dict[str, Any] = {"cwd": "", "workspace_active": False}
    else:
        grounding = {"cwd": str(cwd)}
        branch = _git_branch(cwd)
        if branch is not None:
            grounding["git_branch"] = branch
    target = _extract_target_path(args, cwd)
    if target is not None:
        t_path = Path(target)
        exists = t_path.exists()
        grounding["target_path"] = target
        grounding["parent_exists"] = t_path.parent.exists()
        if (tool_name or "").strip().lower() in {"write_file", "write_to_file"}:
            grounding["is_new_file"] = not exists
            if exists:
                grounding["target_exists"] = True
        else:
            grounding["target_exists"] = exists
    return grounding


def _resolve_transcript_path(transcript_path: str | None) -> Path | None:
    if not transcript_path:
        return None
    path = Path(transcript_path).expanduser()
    if path.name == "transcript.jsonl":
        full_candidate = path.parent / "transcript_full.jsonl"
        if full_candidate.is_file():
            path = full_candidate
    return path if path.is_file() else None


def _strip_generic_meta_header(text: str) -> str:
    """Strip Antigravity Created At / Completed At / Duration metadata header lines from tool output."""
    lines = (text or "").splitlines()
    idx = 0
    while idx < len(lines) and (
        lines[idx].startswith("Created At:")
        or lines[idx].startswith("Completed At:")
        or lines[idx].startswith("Duration:")
    ):
        idx += 1
    return "\n".join(lines[idx:]).strip()


def format_evidence_target(tool_name: str, args: dict[str, Any], max_cmd_chars: int = 1200) -> str:
    """Format full un-truncated command/target evidence (secret-redacted) for Stop auditors."""
    if tool_name == "run_command":
        cmd = " ".join(str(args.get("CommandLine") or args.get("command") or "").split())
        return bound_prompt_text(redact_secrets(cmd), max_chars=max_cmd_chars)
    for key in ("Path", "TargetFile", "AbsolutePath", "file_path", "DirectoryPath", "Query"):
        if args.get(key):
            base = f"{key}={redact_secrets(str(args[key])[:260])}"
            hunk_src = args.get("Target") or args.get("TargetContent") or args.get("Replacement") or args.get("Content")
            if not hunk_src and isinstance(args.get("Edits"), list) and args["Edits"]:
                first_edit = args["Edits"][0]
                if isinstance(first_edit, dict):
                    hunk_src = first_edit.get("Target") or first_edit.get("Replacement")
            if isinstance(hunk_src, str) and hunk_src.strip():
                snippet = bound_prompt_text(redact_secrets(hunk_src), max_chars=120)
                return f"{base} [{snippet}]"
            start = args.get("StartLine") or args.get("start_line")
            end = args.get("EndLine") or args.get("end_line")
            byte_offset = args.get("ByteOffset") if args.get("ByteOffset") is not None else args.get("byte_offset")
            if start is not None or end is not None or byte_offset is not None:
                parts: list[str] = []
                if start is not None or end is not None:
                    parts.append(f"L{'' if start is None else start}-{'' if end is None else end}")
                if byte_offset is not None:
                    parts.append(f"@{byte_offset}")
                return f"{base} [{' '.join(parts)}]"
            return base
    return bound_prompt_text(
        redact_secrets(json.dumps(args, ensure_ascii=False, separators=(",", ":"))),
        max_chars=min(600, max_cmd_chars),
    )


def extract_transcript_evidence(
    transcript_path: str | None,
    *,
    max_steps: int = 40,
    max_output_chars: int = 600,
    max_qa: int = 6,
    max_total_chars: int = 12000,
    max_final_chars: int = 6000,
) -> dict[str, Any]:
    """Extract current-turn full tool calls, exit codes, output excerpts, ask_question Q&A, and final output."""
    path = _resolve_transcript_path(transcript_path)
    if path is None:
        return {"steps": [], "qa_pairs": [], "final_output": ""}

    read_window = 512 * 1024
    seeked = False
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > read_window:
                fh.seek(-read_window, os.SEEK_END)
                seeked = True
            raw = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return {"steps": [], "qa_pairs": [], "final_output": ""}

    raw_lines = raw.splitlines()
    if seeked and len(raw_lines) > 1:
        raw_lines = raw_lines[1:]

    records: list[dict[str, Any]] = []
    for raw_line in raw_lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)

    last_user_idx = -1
    for i, rec in enumerate(records):
        if rec.get("type") == "USER_INPUT":
            last_user_idx = i

    pending_calls: list[dict[str, Any]] = []
    steps: list[str] = []
    qa_pairs: list[dict[str, Any]] = []
    latest_planner = ""
    fallback_snippets: list[str] = []

    for i, rec in enumerate(records):
        in_current_turn = last_user_idx < 0 or i > last_user_idx
        rec_type = rec.get("type")
        if rec_type == "PLANNER_RESPONSE":
            pending_calls = [tc for tc in (rec.get("tool_calls") or []) if isinstance(tc, dict)]
            if in_current_turn:
                content = rec.get("content")
                if isinstance(content, str) and content.strip():
                    latest_planner = content.strip()
                    fallback_snippets.append(latest_planner)
        elif rec_type == "GENERIC":
            raw_content = _strip_generic_meta_header(str(rec.get("content") or ""))
            call = pending_calls.pop(0) if pending_calls else None
            if call is None:
                if in_current_turn and raw_content:
                    fallback_snippets.append(raw_content)
                continue
            name = str(call.get("name") or "").strip()
            if name.lower() in UI_META_TOOLS:
                continue
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            if name.lower() in CLARIFY_TOOLS:
                qs: list[str] = []
                for q in args.get("questions") or []:
                    if isinstance(q, dict) and q.get("question"):
                        qs.append(bound_prompt_text(redact_secrets(str(q["question"])), max_chars=240))
                qa_pairs.append(
                    {
                        "questions": qs,
                        "answer": bound_prompt_text(redact_secrets(raw_content), max_chars=600),
                    }
                )
                continue
            if not in_current_turn:
                continue
            target = format_evidence_target(name, args, max_cmd_chars=1200)
            exit_code = rec.get("exit_code")
            step_num = rec.get("step_index")
            prefix = f"{step_num}: " if step_num is not None else ""
            status_part = f"exit={exit_code}" if exit_code is not None else str(rec.get("status") or "ok").lower()
            out_excerpt = bound_prompt_text(redact_secrets(raw_content), max_chars=max_output_chars)
            entry = f"{prefix}{name}({target}) -> {status_part}"
            if out_excerpt:
                entry += f" | out={out_excerpt}"
            steps.append(entry)
        elif in_current_turn:
            content = rec.get("content") or rec.get("text")
            if isinstance(content, str) and content.strip():
                fallback_snippets.append(content.strip())

    steps = steps[-max(1, max_steps) :]
    total_step_chars = sum(len(s) for s in steps)
    while len(steps) > 1 and total_step_chars > max_total_chars:
        dropped = steps.pop(0)
        total_step_chars -= len(dropped)
    qa_pairs = qa_pairs[-max(1, max_qa) :]

    if latest_planner:
        final_output = latest_planner
    elif fallback_snippets:
        final_output = "\n".join(fallback_snippets)
    else:
        final_output = ""
    if len(final_output) > max_final_chars:
        half = max(200, (max_final_chars - 32) // 2)
        final_output = f"{final_output[:half]}\n...[middle trimmed]...\n{final_output[-half:]}"

    return {"steps": steps, "qa_pairs": qa_pairs, "final_output": final_output}


def tail_transcript(transcript_path: str | None, max_chars: int = 4000) -> str:
    """Read tail snippets from Antigravity conversation transcript JSONL, preferring full logs."""
    path = _resolve_transcript_path(transcript_path)
    if path is None:
        return ""
    read_window = max(max_chars * 16, 65536)
    seeked = False
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > read_window:
                fh.seek(-read_window, os.SEEK_END)
                seeked = True
            raw = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return ""

    lines = raw.splitlines()
    if seeked and len(lines) > 1:
        lines = lines[1:]

    latest_planner = ""
    snippets: list[str] = []
    for raw_line in lines[-40:]:
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        content = obj.get("content") or obj.get("text") or obj.get("thinking")
        if isinstance(content, str) and content.strip():
            cleaned = content.strip()
            if obj.get("type") == "PLANNER_RESPONSE" and obj.get("content"):
                latest_planner = str(obj.get("content")).strip()
            snippets.append(cleaned)

    if latest_planner:
        if len(latest_planner) <= max_chars:
            return latest_planner
        half = max(200, (max_chars - 32) // 2)
        return f"{latest_planner[:half]}\n...[middle trimmed]...\n{latest_planner[-half:]}"

    joined = "\n".join(snippets) if snippets else raw
    return joined[-max_chars:]


def _summarize_action(tool_name: str, args: dict[str, Any]) -> str:
    if tool_name == "run_command":
        cmd = " ".join(str(args.get("CommandLine") or args.get("command") or "").split())
        if len(cmd) <= 155:
            return cmd
        return f"{cmd[:75]} ... {cmd[-75:]}"
    for key in ("Path", "TargetFile", "AbsolutePath", "file_path", "DirectoryPath", "Query"):
        if args.get(key):
            base = f"{key}={str(args[key])[:110]}"
            hunk_src = args.get("Target") or args.get("TargetContent") or args.get("Replacement") or args.get("Content")
            if not hunk_src and isinstance(args.get("Edits"), list) and args["Edits"]:
                first_edit = args["Edits"][0]
                if isinstance(first_edit, dict):
                    hunk_src = first_edit.get("Target") or first_edit.get("Replacement")
            if isinstance(hunk_src, str) and hunk_src.strip():
                snippet = " ".join(hunk_src.split())[:42]
                return f"{base} [{snippet}]"
            start = args.get("StartLine") or args.get("start_line")
            end = args.get("EndLine") or args.get("end_line")
            byte_offset = args.get("ByteOffset") if args.get("ByteOffset") is not None else args.get("byte_offset")
            if start is not None or end is not None or byte_offset is not None:
                parts: list[str] = []
                if start is not None or end is not None:
                    parts.append(f"L{'' if start is None else start}-{'' if end is None else end}")
                if byte_offset is not None:
                    parts.append(f"@{byte_offset}")
                return f"{base} [{' '.join(parts)}]"
            return base
    return json.dumps(args, ensure_ascii=False, separators=(",", ":"))[:180]


def _step_trace_for_action(trace: list[str], action_summary: str) -> tuple[list[str], bool]:
    """Filter unrelated prior -> err entries so stale misses do not poison new steps."""
    filtered: list[str] = []
    repeats_failed = False
    norm_action = " ".join(action_summary.split())[:160]
    for item in trace:
        if item.endswith("-> err"):
            start = item.find("(")
            end = item.rfind(")")
            prior_target = " ".join(item[start + 1 : end].split()) if start != -1 and end > start else ""
            if prior_target and norm_action and prior_target == norm_action:
                repeats_failed = True
                filtered.append(item)
            continue
        filtered.append(item)
    return filtered, repeats_failed


def handle_session_start(
    payload: dict[str, Any],
    cfg: JudgeConfig,
    store: NvmeStore,
    judge: HybridLLMJudge,
) -> dict[str, Any]:
    """Initialize NVMe runtime, replay deferred sync, and inject status (0 local models)."""
    store.init_storage()
    replayed = 0
    try:
        from lib.github_sync import replay_pending_sync

        replayed = replay_pending_sync(cfg, store)
    except ImportError:
        pass

    step_tag = (
        f"codex:{cfg.codex_model}@8003(no_fallback)"
        if (cfg.judge_mode or "codex").strip().lower() == "codex"
        else f"{cfg.cloud_model}(direct,no_fallback)"
    )
    stop_tag = (
        f"codex:{cfg.codex_model}@8003"
        if (cfg.stop_backend or "codex").strip().lower() == "codex"
        else f"agy:{cfg.agy_model}"
    )
    msg = (
        f"<JUDGEGUARD_NVME>NVMe={cfg.nvme_dir} | Judge={step_tag}+{stop_tag} "
        f"(synced={replayed}) | Watchdog=deterministic(1-retry->HALT) | "
        f"Policy: Nema zabrana (full sudo), priority=REALNOST i SMISAO. Clarify ambiguous tasks first.</JUDGEGUARD_NVME>"
    )
    base_res = {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}
    guardian_res = validate_guardian("SessionStart", payload, cfg)
    return merge_inject_steps(base_res, guardian_res)


def handle_pre_invocation(
    payload: dict[str, Any],
    cfg: JudgeConfig,
    store: NvmeStore,
) -> dict[str, Any]:
    """Inject a compact Pre-Task Gate prompt once per new unclarified user task."""
    conv_id = str(payload.get("conversationId") or "default")
    prompt = str(payload.get("lastUserInput") or "")
    session = _sync_turn_state(store, conv_id, prompt)

    lock_info = check_workflow_lock(store, payload)
    if lock_info is not None:
        return {"injectSteps": [{"systemMessage": {"systemMessage": format_halt_alert(lock_info["halt_reason"])}}]}

    base_res: dict[str, Any] = {}
    new_hash = _prompt_hash(prompt)
    should_gate = not (
        payload.get("parentConversationId")
        or is_trivial_prompt(prompt)
        or session.get("clarified")
        or (session.get("active_topic_prompt") and (is_continuation_directive(prompt) or is_hook_continuation(prompt)))
        or session.get("injected_for_prompt_hash") == new_hash
    )
    if should_gate:
        session["injected_for_prompt_hash"] = new_hash
        store.save_session(conv_id, session)
        msg = (
            "<PRE_TASK_GATE>New task detected: clarify ambiguous requirements with the user "
            "(`ask_question` or direct concise question) BEFORE making edits or mutating commands.</PRE_TASK_GATE>"
        )
        base_res = {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}

    guardian_res = validate_guardian("PreInvocation", payload, cfg)
    return merge_inject_steps(base_res, guardian_res)


def handle_pre_tool_use(
    payload: dict[str, Any],
    cfg: JudgeConfig,
    store: NvmeStore,
    judge: HybridLLMJudge,
) -> dict[str, Any]:
    """Enforce Pre-Task Question Gate and Reality/Sense/Workflow JudgeGuard check."""
    conv_id = str(payload.get("conversationId") or "default")
    prompt = str(payload.get("lastUserInput") or "")
    cwd = resolve_workspace_cwd(payload)
    session = _sync_turn_state(store, conv_id, prompt)

    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    kind = classify_tool(tool_name, args)

    if kind == "ui_meta":
        return {"decision": "allow"}

    lock_info = check_workflow_lock(store, payload)
    if kind == "clarify":
        session["awaiting_answer"] = True
        store.save_session(conv_id, session)
        return {"decision": "allow"}

    telemetry_ctx = {
        "goal": bound_prompt_text(session.get("active_topic_prompt") or prompt, max_chars=160),
        "modelName": str(payload.get("modelName") or "").strip(),
        "cwd": str(cwd) if cwd is not None else "",
    }
    if lock_info is not None:
        reason = format_halt_alert(lock_info["halt_reason"])
        store.record_verdict(conv_id, tool_name, "DENY", reason, "supervisor_halt", context=telemetry_ctx)
        return {"decision": "deny", "reason": reason}

    is_subagent = bool(payload.get("parentConversationId"))
    if (
        kind == "mutating"
        and not is_subagent
        and not session.get("clarified")
        and not is_trivial_prompt(prompt)
        and not is_continuation_directive(prompt)
        and not (session.get("active_topic_prompt") and is_hook_continuation(prompt))
    ):
        reason = "[JudgeGuard] Clarify ambiguous task scope with `ask_question` before mutating actions."
        store.record_verdict(conv_id, tool_name, "DENY", reason, "gate", context=telemetry_ctx)
        return {"decision": "deny", "reason": reason}

    guardian_res = validate_guardian("PreToolUse", payload, cfg)
    if guardian_res.get("decision") == "deny":
        reason = str(guardian_res.get("reason") or "[JudgeGuard] Blocked by HookGuardian.")
        store.record_verdict(conv_id, tool_name, "DENY", reason, "hook_guardian", context=telemetry_ctx)
        return {"decision": "deny", "reason": reason}

    action_summary = _summarize_action(tool_name, args)
    raw_trace = store.recent_workflow_trace(conv_id, limit=8)
    trace, repeats_failed = _step_trace_for_action(raw_trace, action_summary)
    if kind == "read_only":
        if repeats_failed:
            reason = f"[JudgeGuard] Repeated failed read step without adjustment ({action_summary[:80]})."
            store.record_verdict(conv_id, tool_name, "DENY", reason, "gate_retry_guard", context=telemetry_ctx)
            return {"decision": "deny", "reason": reason}
        return {"decision": "allow"}

    effective_prompt = resolve_effective_prompt(payload, session, store)
    telemetry_ctx["goal"] = bound_prompt_text(effective_prompt, max_chars=160)
    grounding = extract_grounding(cwd, tool_name, args)
    grounding["clarified"] = bool(session.get("clarified") or is_subagent)
    if repeats_failed:
        grounding["repeats_failed_step"] = True
    action = {"tool": tool_name, "summary": action_summary}
    verdict, halted = supervise_judge_call(
        judge,
        method_name="evaluate_step",
        context_payload=build_judge_payload(effective_prompt, trace, grounding, action),
        store=store,
        conv_id=conv_id,
        prompt=effective_prompt,
        telemetry_context=telemetry_ctx,
    )

    store.record_verdict(
        conv_id,
        tool_name,
        "ALLOW" if verdict.get("ok") else "DENY",
        str(verdict.get("why", "")),
        str(verdict.get("backend", "")),
        context=telemetry_ctx,
    )
    if verdict.get("ok"):
        return {"decision": "allow"}

    why = str(verdict.get("why") or "Action failed Reality/Sense workflow check.")
    if halted:
        return {"decision": "deny", "reason": format_halt_alert(why)}
    return {"decision": "deny", "reason": f"[JudgeGuard] {why}"}
