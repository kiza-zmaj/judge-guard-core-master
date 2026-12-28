"""Stop-hook turn coherence verification, turn-scoped Git commit, and offline-safe GitHub sync."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any

from lib.config import JudgeConfig, load_config
from lib.gate import _git_branch, _prompt_hash, extract_transcript_evidence, resolve_effective_prompt, tail_transcript
from lib.guardian_bridge import validate as validate_guardian
from lib.llm_judge import HybridLLMJudge, bound_prompt_text, build_judge_payload
from lib.logger import append_worklog_entry
from lib.state import NvmeStore, resolve_workspace_cwd
from lib.supervisor import (
    check_workflow_lock,
    format_halt_alert,
    handle_turn_error_watchdog,
    lock_workflow,
    supervise_judge_call,
)


def build_commit_message(user_prompt: str, files: list[str]) -> str:
    """Create a deterministic zero-LLM-token commit message from the turn prompt and files."""
    summary = " ".join((user_prompt or "").split())[:68] or "checkpoint turn changes"
    count = len(files)
    suffix = f"[{count} file{'s' if count != 1 else ''}]"
    return f"checkpoint(judgeguard): {summary} {suffix}"


def _run_git(cwd: Path, *args: str, timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _repo_toplevel(cwd: Path) -> Path | None:
    if not cwd.is_dir():
        return None
    res = _run_git(cwd, "rev-parse", "--show-toplevel", timeout=2.0)
    if res.returncode != 0 or not res.stdout.strip():
        return None
    return Path(res.stdout.strip()).resolve()


def _submodule_paths(repo_root: Path) -> set[str]:
    res = _run_git(repo_root, "ls-files", "--stage", timeout=2.0)
    if res.returncode != 0:
        return set()
    subs: set[str] = set()
    for line in res.stdout.splitlines():
        if line.startswith("160000 "):
            parts = line.split("\t", 1)
            if len(parts) == 2:
                subs.add(parts[1].strip())
    return subs


def _dirty_porcelain_paths(repo_root: Path) -> set[str]:
    res = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain", "-z", "--untracked-files=all"],
        capture_output=True,
        timeout=3.0,
        check=False,
    )
    if res.returncode != 0:
        return set()
    tokens = res.stdout.split(b"\0")
    dirty: set[str] = set()
    idx = 0
    while idx < len(tokens):
        item = tokens[idx]
        idx += 1
        if len(item) < 4:
            continue
        status_xy = item[:2].decode("ascii", errors="ignore")
        rel_path = item[3:].decode("utf-8", errors="ignore").rstrip("/")
        if rel_path:
            dirty.add(rel_path)
        if status_xy[0] in ("R", "C") and idx < len(tokens):
            orig = tokens[idx].decode("utf-8", errors="ignore").rstrip("/")
            if orig:
                dirty.add(orig)
            idx += 1
    return dirty


def _normalize_to_repo(cwd: Path, repo_root: Path, paths: list[str]) -> list[str]:
    base = cwd.resolve()
    normalized: list[str] = []
    for raw in paths:
        p = Path(raw).expanduser()
        abs_p = (base / p).resolve() if not p.is_absolute() else p.resolve()
        try:
            rel = abs_p.relative_to(repo_root).as_posix()
        except ValueError:
            continue
        if rel not in normalized:
            normalized.append(rel)
    return normalized


def _has_origin_remote(repo_root: Path) -> bool:
    return _run_git(repo_root, "remote", "get-url", "origin", timeout=2.0).returncode == 0


def _push_branch(repo_root: Path, branch: str) -> bool:
    if not _has_origin_remote(repo_root):
        return False
    res = _run_git(repo_root, "push", "-u", "origin", branch, timeout=15.0)
    return res.returncode == 0


def _post_gh_issue_comment(repo_root: Path, issue_num: int, sha: str, msg: str) -> bool:
    if not shutil.which("gh"):
        return False
    body = f"[JudgeGuard] Verified commit `{sha[:7]}`: {msg}"
    try:
        res = subprocess.run(
            ["gh", "issue", "comment", str(issue_num), "--body", body],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=8.0,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def sync_turn_to_git(
    cwd: Path,
    session: dict[str, Any],
    cfg: JudgeConfig,
    store: NvmeStore,
    include_worklog: bool = False,
) -> dict[str, Any]:
    """Stage strictly turn-touched files, commit deterministically, and push or queue to NVMe."""
    if cfg.auto_commit == "off":
        return {"status": "skipped_optin", "sha": None}

    opted_in = cfg.auto_commit == "all" or (cwd / ".judgeguard.json").is_file() or (cwd / "WORK_LOG.md").is_file()
    if not opted_in:
        return {"status": "skipped_optin", "sha": None}

    repo_root = _repo_toplevel(cwd)
    if repo_root is None:
        return {"status": "not_git", "sha": None}

    raw_candidates = list(session.get("touched_files") or [])
    if include_worklog and (cwd / "WORK_LOG.md").is_file():
        raw_candidates.append(str(cwd / "WORK_LOG.md"))
    candidates = _normalize_to_repo(cwd, repo_root, raw_candidates)
    if not candidates:
        return {"status": "skipped_clean", "sha": None}

    dirty = _dirty_porcelain_paths(repo_root)
    submodules = _submodule_paths(repo_root)
    stage_files = [
        p
        for p in candidates
        if p in dirty and p not in submodules and not (repo_root / p).is_dir() and (repo_root / p).exists()
    ]
    if not stage_files:
        return {"status": "skipped_clean", "sha": None}

    add_res = _run_git(repo_root, "add", "--", *stage_files, timeout=5.0)
    if add_res.returncode != 0:
        return {"status": "skipped_clean", "sha": None}

    if _run_git(repo_root, "diff", "--cached", "--quiet", "--", *stage_files, timeout=3.0).returncode == 0:
        return {"status": "skipped_clean", "sha": None}

    prompt_text = str(session.get("active_topic_prompt") or "")
    commit_msg = build_commit_message(prompt_text, stage_files)
    commit_res = _run_git(repo_root, "commit", "-m", commit_msg, "--", *stage_files, timeout=10.0)
    if commit_res.returncode != 0:
        return {"status": "skipped_clean", "sha": None}

    sha = _run_git(repo_root, "rev-parse", "HEAD", timeout=2.0).stdout.strip() or None
    branch = _git_branch(repo_root)
    can_push = bool(branch and (branch not in {"master", "main"} or cfg.allow_push_default_branch))

    pushed = False
    if can_push and branch:
        pushed = _push_branch(repo_root, branch)

    if pushed and cfg.github_issue and sha:
        _post_gh_issue_comment(repo_root, cfg.github_issue, sha, commit_msg)

    if pushed:
        return {"status": "committed_pushed", "sha": sha}

    store.queue_github_sync(
        {
            "repo": str(repo_root),
            "branch": branch or "",
            "sha": sha or "",
            "summary": commit_msg,
            "github_issue": cfg.github_issue,
            "ts": round(time.time(), 3),
        }
    )
    return {"status": "committed_queued", "sha": sha}


def maybe_commit_per_tool(
    cwd: Path,
    session: dict[str, Any],
    cfg: JudgeConfig,
    store: NvmeStore,
) -> dict[str, Any] | None:
    """Optionally create per-tool commits when JG_COMMIT_MODE=per_tool is enabled."""
    if cfg.commit_mode != "per_tool":
        return None
    res = sync_turn_to_git(cwd, session, cfg, store, include_worklog=False)
    if res.get("status") in {"committed_pushed", "committed_queued"}:
        session["touched_files"] = []
        if session.get("conversation_id"):
            store.save_session(str(session["conversation_id"]), session)
    return res


def replay_pending_sync(cfg: JudgeConfig, store: NvmeStore) -> int:
    """Attempt to push queued offline/deferred commits when online and permitted by branch config."""
    items = store.drain_github_sync()
    if not items:
        return 0

    synced = 0
    remaining: list[dict[str, Any]] = []
    for item in items:
        repo_raw = item.get("repo")
        branch = str(item.get("branch") or "")
        if not repo_raw or not branch:
            continue
        repo_path = Path(str(repo_raw))
        if not repo_path.is_dir():
            continue

        repo_cfg = load_config(cwd=repo_path, env={**os.environ, "JG_NVME_DIR": str(cfg.nvme_dir)})
        allowed = branch not in {"master", "main"} or cfg.allow_push_default_branch or repo_cfg.allow_push_default_branch
        if allowed and _push_branch(repo_path, branch):
            issue_num = item.get("github_issue") or repo_cfg.github_issue
            if issue_num and item.get("sha"):
                _post_gh_issue_comment(repo_path, int(issue_num), str(item["sha"]), str(item.get("summary", "")))
            synced += 1
        else:
            remaining.append(item)

    for pending in remaining:
        store.queue_github_sync(pending)
    return synced


def handle_stop(
    payload: dict[str, Any],
    cfg: JudgeConfig,
    store: NvmeStore,
    judge: HybridLLMJudge,
) -> dict[str, Any]:
    """Audit final turn coherence BEFORE updating WORK_LOG, committing turn files, and syncing."""
    conv_id = str(payload.get("conversationId") or "default")
    prompt = str(payload.get("lastUserInput") or "")
    cwd = resolve_workspace_cwd(payload)
    session = store.load_session(conv_id)
    if prompt and not session.get("active_topic_prompt"):
        session["active_topic_prompt"] = bound_prompt_text(prompt)
    p_hash = _prompt_hash(prompt)
    if not session.get("last_prompt_hash"):
        session["last_prompt_hash"] = p_hash

    term_reason = str(payload.get("terminationReason") or "NO_TOOL_CALL")
    worklog_path = (cwd / "WORK_LOG.md") if cwd is not None else None
    wl_enabled = bool(
        cwd is not None
        and worklog_path is not None
        and (worklog_path.is_file() or (cwd / ".judgeguard.json").is_file() or cfg.auto_commit == "all")
    )

    if term_reason != "NO_TOOL_CALL":
        if term_reason == "ERROR":
            status, watch_res = handle_turn_error_watchdog(payload, store, judge, prompt)
            if status == "retry":
                if wl_enabled and worklog_path is not None:
                    append_worklog_entry(worklog_path, f"🟡 Retrying ({term_reason}): {str(payload.get('error') or '')[:100]}")
                return watch_res
            if status == "halted":
                if wl_enabled and worklog_path is not None:
                    append_worklog_entry(worklog_path, f"🛑 HALTED ({term_reason}): {str(payload.get('error') or '')[:100]}")
                store.record_turn(conv_id, p_hash, "HALTED", None)
                return watch_res
        if term_reason == "ERROR" and wl_enabled and worklog_path is not None:
            append_worklog_entry(worklog_path, f"🛑 Stopped ({term_reason}): {str(payload.get('error') or '')[:100]}")
        store.record_turn(conv_id, p_hash, term_reason, None)
        return {}

    if payload.get("fullyIdle") is False:
        store.record_turn(conv_id, p_hash, "AWAIT_IDLE", None)
        return {}

    stop_phase = str(session.get("stop_phase") or "")
    guardian_pending = bool(session.get("guardian_continue_pending")) or stop_phase == "guardian_pending"
    is_post_guardian_stop = (
        guardian_pending
        and int(session.get("continuation_count") or 0) == 0
        and not session.get("workflow_locked")
    )
    is_correction_verify = (
        stop_phase == "correction_required"
        and not session.get("workflow_locked")
    )
    if not is_post_guardian_stop and not is_correction_verify and (
        bool(payload.get("continuationActive")) or int(session.get("continuation_count") or 0) >= 1
    ):
        changed = False
        if int(session.get("continuation_count") or 0) != 0:
            session["continuation_count"] = 0
            changed = True
        if session.get("guardian_continue_pending"):
            session["guardian_continue_pending"] = False
            changed = True
        if session.get("stop_phase") and not session.get("workflow_locked"):
            session["stop_phase"] = ""
            changed = True
        if int(session.get("gemini_retry_count") or 0) > 0 and not session.get("workflow_locked"):
            session["gemini_retry_count"] = 0
            changed = True
        if changed:
            store.save_session(conv_id, session)
        store.record_turn(conv_id, p_hash, "STOP_AFTER_CONTINUE", None)
        return {}

    if session.get("guardian_continue_pending") or stop_phase == "guardian_pending":
        session["guardian_continue_pending"] = False
        if session.get("stop_phase") == "guardian_pending":
            session["stop_phase"] = ""
        store.save_session(conv_id, session)

    lock_info = check_workflow_lock(store, payload)
    if lock_info is not None:
        if not session.get("halt_alert_dispatched"):
            session["halt_alert_dispatched"] = True
            session["continuation_count"] = int(session.get("continuation_count") or 0) + 1
            store.save_session(conv_id, session)
            return {"decision": "continue", "reason": format_halt_alert(lock_info["halt_reason"])}
        return {}

    guardian_res = validate_guardian("Stop", payload, cfg)
    if guardian_res.get("decision") == "continue":
        session["guardian_continue_pending"] = True
        session["stop_phase"] = "guardian_pending"
        store.save_session(conv_id, session)
        why = str(guardian_res.get("reason") or "[JudgeGuard Verification Reminder] Run verification checks before stopping.")
        store.record_verdict(conv_id, "Stop", "STOP_CONTINUE", why, "hook_guardian")
        return {"decision": "continue", "reason": why}

    effective_prompt = resolve_effective_prompt(payload, session, store)
    telemetry_ctx = {
        "goal": bound_prompt_text(effective_prompt, max_chars=160),
        "modelName": str(payload.get("modelName") or "").strip(),
        "cwd": str(cwd) if cwd is not None else "",
    }
    trace = store.recent_workflow_trace(conv_id, limit=40, include_details=True, max_total_chars=10000)
    tx_evidence = extract_transcript_evidence(
        payload.get("transcriptPath"),
        max_steps=40,
        max_output_chars=600,
        max_qa=6,
        max_total_chars=12000,
        max_final_chars=6000,
    )
    final_output = tx_evidence["final_output"] or tail_transcript(payload.get("transcriptPath"), max_chars=6000)
    if cwd is None:
        stop_grounding: dict[str, Any] = {"cwd": "", "workspace_active": False}
    else:
        stop_grounding = {"cwd": str(cwd), "git_branch": _git_branch(cwd)}
        if cwd.is_dir():
            head_res = _run_git(cwd, "log", "-1", "--oneline", timeout=2.0)
            if head_res.returncode == 0 and head_res.stdout.strip():
                stop_grounding["git_head"] = head_res.stdout.strip()[:120]
    stop_action: dict[str, Any] = {"tool": "stop", "final_output": final_output}
    if tx_evidence["steps"]:
        stop_action["transcript_evidence"] = tx_evidence["steps"]
    if tx_evidence["qa_pairs"]:
        stop_action["user_clarifications"] = tx_evidence["qa_pairs"]
    verdict, halted = supervise_judge_call(
        judge,
        method_name="evaluate_stop",
        context_payload=build_judge_payload(
            effective_prompt,
            trace,
            stop_grounding,
            stop_action,
            max_trace=40,
            max_prompt_chars=1200,
        ),
        store=store,
        conv_id=conv_id,
        prompt=effective_prompt,
        telemetry_context=telemetry_ctx,
    )
    store.record_verdict(
        conv_id,
        "Stop",
        "ALLOW" if verdict.get("ok") else "DENY",
        str(verdict.get("why", "")),
        str(verdict.get("backend", "")),
        context=telemetry_ctx,
    )

    if halted:
        locked_sess = store.load_session(conv_id)
        locked_sess["stop_phase"] = "halted"
        locked_sess["guardian_continue_pending"] = False
        locked_sess["halt_alert_dispatched"] = True
        locked_sess["continuation_count"] = int(locked_sess.get("continuation_count") or 0) + 1
        store.save_session(conv_id, locked_sess)
        if wl_enabled and worklog_path is not None:
            append_worklog_entry(worklog_path, f"🛑 HALTED (Stop): {str(verdict.get('why') or '')[:100]}")
        store.record_turn(conv_id, p_hash, "HALTED", None)
        return {"decision": "continue", "reason": format_halt_alert(str(verdict.get("why") or ""))}

    if not verdict.get("ok"):
        fresh_session = store.load_session(conv_id)
        why = str(verdict.get("why") or "Turn incomplete or unverified.")
        prev_denies = int(fresh_session.get("codex_stop_denies") or 0)
        if prev_denies >= 1:
            halt_msg = f"Stop verification failed after correction ({why})"
            locked = lock_workflow(store, conv_id, halt_msg, prompt=effective_prompt, context=telemetry_ctx)
            locked["stop_phase"] = "halted"
            locked["codex_stop_denies"] = prev_denies + 1
            locked["guardian_continue_pending"] = False
            locked["halt_alert_dispatched"] = True
            locked["continuation_count"] = int(locked.get("continuation_count") or 0) + 1
            store.save_session(conv_id, locked)
            if wl_enabled and worklog_path is not None:
                append_worklog_entry(worklog_path, f"🛑 HALTED (Stop): {halt_msg[:100]}")
            store.record_turn(conv_id, p_hash, "HALTED", None)
            return {"decision": "continue", "reason": format_halt_alert(halt_msg)}

        fresh_session["stop_phase"] = "correction_required"
        fresh_session["codex_stop_denies"] = 1
        fresh_session["guardian_continue_pending"] = False
        fresh_session["continuation_count"] = 1
        store.save_session(conv_id, fresh_session)
        store.record_turn(conv_id, p_hash, "CORRECTION_REQUIRED", None)
        return {"decision": "continue", "reason": f"[JudgeGuard Stop] {why}"}

    fresh_session = store.load_session(conv_id)
    if (
        fresh_session.get("stop_phase")
        or fresh_session.get("codex_stop_denies")
        or fresh_session.get("guardian_continue_pending")
        or fresh_session.get("continuation_count")
    ):
        fresh_session["stop_phase"] = ""
        fresh_session["codex_stop_denies"] = 0
        fresh_session["guardian_continue_pending"] = False
        fresh_session["continuation_count"] = 0
        store.save_session(conv_id, fresh_session)

    wrote_worklog = False
    if wl_enabled and worklog_path is not None:
        summary = " ".join((prompt or "").split())[:90] or "Agent Turn"
        append_worklog_entry(worklog_path, f"✅ Completed {summary}")
        wrote_worklog = True

    if cwd is None:
        sync_res = {"status": "no_workspace", "sha": None}
    else:
        sync_res = sync_turn_to_git(cwd, fresh_session, cfg, store, include_worklog=wrote_worklog)
    if sync_res.get("status") in {"committed_pushed", "committed_queued"}:
        fresh_session["touched_files"] = []
        store.save_session(conv_id, fresh_session)
    store.record_turn(conv_id, p_hash, str(sync_res.get("status", "ok")), sync_res.get("sha"))
    return {}
