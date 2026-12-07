"""Hook routing for SessionStart, PreInvocation, and PreToolUse (Question Gate + Reality Check)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Literal

from lib.config import JudgeConfig
from lib.llm_judge import HybridLLMJudge, build_judge_payload
from lib.state import NvmeStore, resolve_cwd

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
    r"(?:>>?|\$\(|`|\|\s*(?:tee|sh|bash|zsh|python\d*|node)\b|sed\s+-i|\b(?:tee|rm|mv|cp|mkdir|rmdir|touch|chmod|chown|dd|mkfs|apt|pip\s+install|npm\s+install|agy\s+plugin\s+install)\b|\bgit\s+(?:add|commit|push|checkout|reset|rebase|merge|cherry-pick)\b|\bpython\d*\s+-c\b)",
    re.IGNORECASE,
)
_SAFE_READ_CMD_RE = re.compile(
    r"^\s*(?:sudo\s+)?(?:git\s+(?:status|log|diff|branch|show|rev-parse)\b|ls\b|cat\b|head\b|tail\b|pwd\b|which\b|env\b|ps\b|df\b|lsblk\b|ss\b|rg\b|grep\b|find\b(?![^\n]*(?:-delete|-exec))|pytest\b|\.venv/bin/pytest\b|systemctl\s+(?:--user\s+)?status\b|journalctl\b|ollama\s+(?:ps|list|show)\b|free\b|lscpu\b|lspci\b|agy\s+plugin\s+(?:list|validate)\b)",
    re.IGNORECASE,
)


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
        if cmd and _SAFE_READ_CMD_RE.search(cmd) and not _SHELL_META_MUTATION_RE.search(cmd):
            if not any(sep in cmd for sep in (";", "&&", "||", "\n")):
                return "read_only"
        return "mutating"
    return "mutating"


_CONTINUATION_RE = re.compile(
    r"(?:nemoj\s+da\s+zaustavlja\w*|zavrs\w*|izvrs\w*|uradi\s+(?:sve\s+)?do\s+kraja|end\s+to\s+end|keep\s+going|finish\s+it|don'?t\s+stop)",
    re.IGNORECASE,
)


def is_continuation_directive(prompt: str | None) -> bool:
    """Return True for mid-task continuation directives (including multi-word Serbian phrases)."""
    raw = (prompt or "").strip()
    if not raw or len(raw) > 90:
        return False
    return bool(_CONTINUATION_RE.search(raw))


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
                    return cleaned[:400]
    except OSError:
        return ""
    return ""


def resolve_effective_prompt(payload: dict[str, Any], session: dict[str, Any], store: NvmeStore | None = None) -> str:
    """Return non-empty prompt for JudgeGuard evaluation across root turns and subagents."""
    raw = str(payload.get("lastUserInput") or "").strip()
    active = str(session.get("active_topic_prompt") or "").strip()
    if raw and not (active and (is_trivial_prompt(raw) or is_continuation_directive(raw))):
        return raw[:400]
    if active:
        return active[:400]
    fallback = extract_prompt_fallback(payload.get("transcriptPath"))
    if fallback:
        session["active_topic_prompt"] = fallback
        if store is not None:
            store.save_session(str(payload.get("conversationId") or "default"), session)
        return fallback
    return raw[:400]


def _prompt_hash(prompt: str | None) -> str:
    return hashlib.sha256((prompt or "").strip().encode("utf-8")).hexdigest()[:16]


def _sync_turn_state(store: NvmeStore, conv_id: str, prompt: str) -> dict[str, Any]:
    """Update per-conversation session state cleanly across turn boundaries."""
    session = store.load_session(conv_id)
    new_hash = _prompt_hash(prompt)
    old_hash = session.get("last_prompt_hash") or ""
    if new_hash == old_hash:
        return session

    was_awaiting = bool(session.get("awaiting_answer"))
    has_active_topic = bool(str(session.get("active_topic_prompt") or "").strip())
    session["last_prompt_hash"] = new_hash
    session["continuation_count"] = 0
    session["touched_files"] = []
    session["turn_tool_calls"] = 0
    session["worklog_started_prompt_hash"] = ""

    if was_awaiting:
        session["awaiting_answer"] = False
        session["clarified"] = True
        session["injected_for_prompt_hash"] = new_hash
    elif is_trivial_prompt(prompt) or (has_active_topic and is_continuation_directive(prompt)):
        session["injected_for_prompt_hash"] = new_hash
    elif not old_hash and session.get("clarified"):
        session["active_topic_prompt"] = (prompt or "")[:400]
        session["injected_for_prompt_hash"] = new_hash
    else:
        session["clarified"] = False
        session["awaiting_answer"] = False
        session["active_topic_prompt"] = (prompt or "")[:400]
        session["injected_for_prompt_hash"] = ""

    store.save_session(conv_id, session)
    return session


def _extract_target_path(args: dict[str, Any], cwd: Path) -> str | None:
    for key in ("Path", "TargetFile", "AbsolutePath", "file_path", "path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            p = Path(val).expanduser()
            return str(p if p.is_absolute() else (cwd / p))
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


def extract_grounding(cwd: Path, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Collect real filesystem and git grounding facts for JudgeGuard without null noise."""
    grounding: dict[str, Any] = {"cwd": str(cwd)}
    branch = _git_branch(cwd)
    if branch is not None:
        grounding["git_branch"] = branch
    target = _extract_target_path(args, cwd)
    if target is not None:
        t_path = Path(target)
        grounding["target_path"] = target
        grounding["target_exists"] = t_path.exists()
        grounding["parent_exists"] = t_path.parent.exists()
    return grounding


def tail_transcript(transcript_path: str | None, max_chars: int = 2000) -> str:
    """Read tail snippets from Antigravity conversation transcript JSONL safely."""
    if not transcript_path:
        return ""
    path = Path(transcript_path).expanduser()
    if not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > max_chars * 4:
                fh.seek(-max_chars * 4, os.SEEK_END)
            raw = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return ""

    snippets: list[str] = []
    for line in raw.splitlines()[-25:]:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            content = obj.get("content") or obj.get("text") or obj.get("thinking")
            if isinstance(content, str) and content.strip():
                snippets.append(content.strip()[:500])
        except json.JSONDecodeError:
            snippets.append(line[:300])
    joined = "\n".join(snippets) if snippets else raw
    return joined[-max_chars:]


def _summarize_action(tool_name: str, args: dict[str, Any]) -> str:
    if tool_name == "run_command":
        return str(args.get("CommandLine") or args.get("command") or "")[:240]
    for key in ("Path", "TargetFile", "AbsolutePath", "file_path", "DirectoryPath", "Query"):
        if args.get(key):
            base = f"{key}={str(args[key])[:140]}"
            hunk_src = args.get("Target") or args.get("TargetContent") or args.get("Replacement") or args.get("Content")
            if isinstance(hunk_src, str) and hunk_src.strip():
                snippet = " ".join(hunk_src.split())[:48]
                return f"{base} [{snippet}]"
            start = args.get("StartLine") or args.get("start_line")
            end = args.get("EndLine") or args.get("end_line")
            if start is not None or end is not None:
                return f"{base} [L{'' if start is None else start}-{'' if end is None else end}]"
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
    """Initialize NVMe runtime, warm local Ollama, replay deferred sync, and inject status."""
    store.init_storage()
    warmed = judge.warm_ollama(timeout=8.0)
    replayed = 0
    try:
        from lib.github_sync import replay_pending_sync

        replayed = replay_pending_sync(cfg, store)
    except ImportError:
        pass

    msg = (
        f"<JUDGEGUARD_NVME>NVMe={cfg.nvme_dir} | Judge={cfg.ollama_model}+{cfg.cloud_model} "
        f"(warm={int(warmed)}, synced={replayed}) | Policy: Nema zabrana (full sudo), "
        f"priority=REALNOST i SMISAO. Clarify ambiguous tasks first.</JUDGEGUARD_NVME>"
    )
    return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}


def handle_pre_invocation(
    payload: dict[str, Any],
    cfg: JudgeConfig,
    store: NvmeStore,
) -> dict[str, Any]:
    """Inject a compact Pre-Task Gate prompt once per new unclarified user task."""
    conv_id = str(payload.get("conversationId") or "default")
    prompt = str(payload.get("lastUserInput") or "")
    session = _sync_turn_state(store, conv_id, prompt)

    if payload.get("parentConversationId") or is_trivial_prompt(prompt) or session.get("clarified"):
        return {}
    if session.get("active_topic_prompt") and is_continuation_directive(prompt):
        return {}

    new_hash = _prompt_hash(prompt)
    if session.get("injected_for_prompt_hash") == new_hash:
        return {}

    session["injected_for_prompt_hash"] = new_hash
    store.save_session(conv_id, session)
    msg = (
        "<PRE_TASK_GATE>New task detected: clarify ambiguous requirements with the user "
        "(`ask_question` or direct concise question) BEFORE making edits or mutating commands.</PRE_TASK_GATE>"
    )
    return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}


def handle_pre_tool_use(
    payload: dict[str, Any],
    cfg: JudgeConfig,
    store: NvmeStore,
    judge: HybridLLMJudge,
) -> dict[str, Any]:
    """Enforce Pre-Task Question Gate and Reality/Sense/Workflow JudgeGuard check."""
    conv_id = str(payload.get("conversationId") or "default")
    prompt = str(payload.get("lastUserInput") or "")
    cwd = resolve_cwd(payload)
    session = _sync_turn_state(store, conv_id, prompt)

    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    kind = classify_tool(tool_name, args)

    if kind == "ui_meta":
        return {"decision": "allow"}

    if kind == "clarify":
        session["clarified"] = True
        session["awaiting_answer"] = True
        store.save_session(conv_id, session)
        return {"decision": "allow"}

    is_subagent = bool(payload.get("parentConversationId"))
    if (
        kind == "mutating"
        and not is_subagent
        and not session.get("clarified")
        and not is_trivial_prompt(prompt)
        and not is_continuation_directive(prompt)
    ):
        reason = "[JudgeGuard] Clarify ambiguous task scope with `ask_question` before mutating actions."
        store.record_verdict(conv_id, tool_name, "DENY", reason, "gate")
        return {"decision": "deny", "reason": reason}

    effective_prompt = resolve_effective_prompt(payload, session, store)
    grounding = extract_grounding(cwd, tool_name, args)
    grounding["clarified"] = bool(session.get("clarified") or is_subagent)
    action_summary = _summarize_action(tool_name, args)
    raw_trace = store.recent_workflow_trace(conv_id, limit=8)
    trace, repeats_failed = _step_trace_for_action(raw_trace, action_summary)
    if repeats_failed:
        grounding["repeats_failed_step"] = True
    action = {"tool": tool_name, "summary": action_summary}
    verdict = judge.evaluate_step(build_judge_payload(effective_prompt, trace, grounding, action))

    store.record_verdict(
        conv_id,
        tool_name,
        "ALLOW" if verdict.get("ok") else "DENY",
        str(verdict.get("why", "")),
        str(verdict.get("backend", "")),
    )
    if verdict.get("ok"):
        return {"decision": "allow"}

    why = str(verdict.get("why") or "Action failed Reality/Sense workflow check.")
    return {"decision": "deny", "reason": f"[JudgeGuard] {why}"}
