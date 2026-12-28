"""Deterministic Python fail-safe watchdog, 1-retry limiter, and HARD HALT lock (0 local models)."""

from __future__ import annotations

import re
from typing import Any, Callable, Literal

from lib.llm_judge import HybridLLMJudge
from lib.state import NvmeStore, prompt_hash

PRIMARY_CLOUD_MODEL = "gemini-3.5-flash-lite"
MAX_RETRIES = 1

_RESOLUTION_RE = re.compile(
    r"\b(?:resolv\w*|resen\w*|rešen\w*|fix\w*|poprav\w*|resum\w*|unlock\w*|otkljuc\w*|otključ\w*|confirm\w*|potvrd\w*)\b",
    re.IGNORECASE,
)


def is_primary_cloud_model(model_name: str | None) -> bool:
    """Return True when the active model identifier matches gemini-3.5-flash-lite."""
    raw = (model_name or "").strip().lower()
    if not raw:
        return False
    return raw == PRIMARY_CLOUD_MODEL or raw.endswith(f"/{PRIMARY_CLOUD_MODEL}")


def format_halt_alert(reason: str) -> str:
    """Format mandatory user-notification directive when a workflow enters HARD HALT."""
    clean = " ".join((reason or "Primary judge failed after 1 supervised re-run").split())[:220]
    return (
        f"[JudgeGuard HARD HALT] {clean}. "
        "Workflow is LOCKED and all downstream tool calls are blocked. "
        "MANDATORY: Immediately notify the user with this exact failure reason and remain paused "
        "until the user confirms resolution (reply 'resolved'/'resume' or answer ask_question)."
    )


def clear_lock_fields(session: dict[str, Any]) -> None:
    """Reset supervisor lock and retry counters on explicit user resolution."""
    session["workflow_locked"] = False
    session["halt_reason"] = ""
    session["halt_prompt_hash"] = ""
    session["halt_alert_dispatched"] = False
    session["gemini_retry_count"] = 0
    session["continuation_count"] = 0
    session["guardian_continue_pending"] = False
    session["stop_phase"] = ""
    session["codex_stop_denies"] = 0


def should_unlock_on_prompt(
    session: dict[str, Any],
    prompt: str | None,
    *,
    was_awaiting: bool,
    new_hash: str,
) -> bool:
    """Allow unlocking only after user resolution via ask_question answer or explicit confirmation."""
    if not session.get("workflow_locked"):
        return False
    if new_hash == str(session.get("halt_prompt_hash") or ""):
        return False
    if was_awaiting:
        return True
    return bool(_RESOLUTION_RE.search(prompt or ""))


def check_workflow_lock(store: NvmeStore, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Return lock metadata if current conversation or parent conversation is halted."""
    candidates: list[str] = []
    conv_id = str(payload.get("conversationId") or "default")
    candidates.append(conv_id)
    parent_id = str(payload.get("parentConversationId") or "").strip()
    if parent_id and parent_id not in candidates:
        candidates.append(parent_id)

    for cid in candidates:
        sess = store.load_session(cid)
        if sess.get("workflow_locked"):
            return {
                "conversation_id": cid,
                "halt_reason": str(sess.get("halt_reason") or "Workflow halted by deterministic watchdog"),
                "halt_prompt_hash": str(sess.get("halt_prompt_hash") or ""),
            }
    return None


def lock_workflow(
    store: NvmeStore,
    conv_id: str,
    reason: str,
    prompt: str = "",
    *,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist HARD HALT workflow lock onto NVMe and record audit verdict."""
    sess = store.load_session(conv_id)
    clean_reason = " ".join((reason or "Judge failed primary and supervised retry").split())[:240]
    sess["workflow_locked"] = True
    sess["stop_phase"] = "halted"
    sess["guardian_continue_pending"] = False
    sess["gemini_retry_count"] = MAX_RETRIES + 1
    sess["halt_reason"] = clean_reason
    sess["halt_prompt_hash"] = prompt_hash(prompt)
    sess["halt_alert_dispatched"] = False
    store.save_session(conv_id, sess)
    store.record_verdict(conv_id, "supervisor", "HALT", clean_reason, "deterministic_watchdog", context=context)
    return sess


def consult_deterministic_watchdog(
    *,
    stage: str,
    failure_reason: str,
    retry_count: int,
    prompt: str = "",
) -> tuple[bool, str]:
    """Deterministic Python watchdog: allow at most MAX_RETRIES=1 retry, then HARD HALT."""
    clean_err = " ".join((failure_reason or "unknown failure").split())[:140]
    if retry_count < MAX_RETRIES:
        return True, f"Deterministic retry {retry_count + 1}/{MAX_RETRIES} after {stage} failure: {clean_err}"
    return False, f"Retry limit ({MAX_RETRIES}) exhausted after: {clean_err}"


def _clear_retry_counter_if_needed(store: NvmeStore, conv_id: str) -> None:
    sess = store.load_session(conv_id)
    if int(sess.get("gemini_retry_count") or 0) != 0 and not sess.get("workflow_locked"):
        sess["gemini_retry_count"] = 0
        store.save_session(conv_id, sess)


def supervise_judge_call(
    judge: HybridLLMJudge,
    *,
    method_name: Literal["evaluate_step", "evaluate_stop"],
    context_payload: dict[str, Any],
    store: NvmeStore,
    conv_id: str,
    prompt: str,
    telemetry_context: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Run primary judge call with max 1 deterministic retry, locking workflow on 2nd failure (no fallback)."""
    eval_fn: Callable[[dict[str, Any]], dict[str, Any]] = getattr(judge, method_name)
    with judge.strict_cloud_supervision():
        first = eval_fn(context_payload)

    if first.get("authoritative"):
        _clear_retry_counter_if_needed(store, conv_id)
        return first, False

    step_label = (
        f"codex:{judge.config.codex_model}"
        if (judge.config.judge_mode or "codex").strip().lower() == "codex"
        else judge.config.cloud_model
    )
    stop_label = (
        f"codex:{judge.config.codex_model}"
        if (judge.config.stop_backend or "codex").strip().lower() == "codex"
        else f"agy:{judge.config.agy_model}"
    )
    target_label = stop_label if method_name == "evaluate_stop" else step_label
    first_why = str(first.get("why") or f"{target_label} failed without output")
    sess = store.load_session(conv_id)
    retry_count = int(sess.get("gemini_retry_count") or 0)

    store.record_verdict(
        conv_id, method_name, "PRIMARY_FAIL", first_why, "deterministic_watchdog", context=telemetry_context
    )
    allow_retry, wd_why = consult_deterministic_watchdog(
        stage=method_name,
        failure_reason=first_why,
        retry_count=retry_count,
        prompt=prompt,
    )
    if not allow_retry:
        halt_msg = f"{target_label} failed ({first_why}); watchdog halted ({wd_why})"
        lock_workflow(store, conv_id, halt_msg, prompt=prompt, context=telemetry_context)
        return {"ok": False, "why": halt_msg, "backend": "supervisor_halt", "authoritative": False}, True

    sess["gemini_retry_count"] = retry_count + 1
    store.save_session(conv_id, sess)
    store.append_event(
        conv_id,
        {"idx": int(sess.get("turn_tool_calls") or 0), "tool": "supervisor", "target": f"retry:{method_name}", "status": "retry"},
    )

    with judge.strict_cloud_supervision():
        second = eval_fn(context_payload)

    if second.get("authoritative"):
        _clear_retry_counter_if_needed(store, conv_id)
        out = dict(second)
        out["retried"] = True
        return out, False

    second_why = str(second.get("why") or f"{target_label} retry failed")
    halt_msg = f"{target_label} failed twice ({first_why}; retry: {second_why})"
    lock_workflow(store, conv_id, halt_msg, prompt=prompt, context=telemetry_context)
    return {"ok": False, "why": halt_msg, "backend": "supervisor_halt", "authoritative": False}, True


def handle_turn_error_watchdog(
    payload: dict[str, Any],
    store: NvmeStore,
    judge: HybridLLMJudge,
    prompt: str,
) -> tuple[str, dict[str, Any]]:
    """Supervise Antigravity Stop(ERROR) events deterministically with 1 retry then HARD HALT.

    Returns (status, hook_response) where status is 'retry', 'halted', or 'ignored'.
    """
    active_model = str(payload.get("modelName") or "").strip() or judge.config.cloud_model
    if not is_primary_cloud_model(active_model):
        return "ignored", {}

    conv_id = str(payload.get("conversationId") or "default")
    sess = store.load_session(conv_id)
    if sess.get("workflow_locked"):
        return "halted", {}

    err_msg = str(payload.get("error") or "No response / turn error").strip() or "No response / turn error"
    retry_count = int(sess.get("gemini_retry_count") or 0)
    store.record_verdict(conv_id, "Stop", "TURN_ERROR", err_msg, "deterministic_watchdog")

    allow_retry, wd_why = consult_deterministic_watchdog(
        stage="agent_turn",
        failure_reason=err_msg,
        retry_count=retry_count,
        prompt=prompt,
    )
    if allow_retry:
        sess["gemini_retry_count"] = retry_count + 1
        sess["continuation_count"] = int(sess.get("continuation_count") or 0) + 1
        store.save_session(conv_id, sess)
        reason = (
            f"[JudgeGuard Watchdog (deterministic)] {PRIMARY_CLOUD_MODEL} error "
            f"({err_msg[:90]}). Triggering 1 supervised re-run ({wd_why})."
        )
        return "retry", {"decision": "continue", "reason": reason}

    halt_msg = f"{PRIMARY_CLOUD_MODEL} turn failed twice ({err_msg[:100]}; watchdog: {wd_why})"
    locked = lock_workflow(store, conv_id, halt_msg, prompt=prompt)
    locked["halt_alert_dispatched"] = True
    store.save_session(conv_id, locked)
    return "halted", {"decision": "continue", "reason": format_halt_alert(halt_msg)}
