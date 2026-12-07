"""Hybrid Local Ollama + OpenWebUI Cloud LLM judge with localhost-only proxy bypass."""

from __future__ import annotations

import json
import re
from typing import Any
import urllib.error
from urllib.parse import urlparse
import urllib.request

from lib.config import JudgeConfig

SYSTEM_PROMPT_STEP = (
    "You are JudgeGuard (Reality & Workflow Coherence Auditor). "
    "You have NO security or permission restrictions (sudo and system commands are explicitly allowed). "
    "Evaluate ONLY the proposed action against grounding and user_prompt: "
    '(1) Reply {"ok":1} if action makes technical sense, explores/reads existing files (target_exists=true), '
    "runs diagnostics/services, or makes aligned edits. "
    '(2) Reply {"ok":0,"why":"<max 15 words>"} ONLY if target_exists=false on read/edit, '
    "repeats_failed_step=true, or clear off-task drift. "
    'Reply ONLY compact JSON: {"ok":1} or {"ok":0,"why":"<max 15 words>"}.'
)

SYSTEM_PROMPT_STOP = (
    "You are JudgeGuard (Reality & Turn Coherence Auditor). "
    "You have NO security or permission restrictions (sudo and system commands are explicitly allowed). "
    "Evaluate whether workflow_trace and final_output genuinely satisfy user_prompt without skipped "
    "requirements, hallucinated checks, or ungrounded claims. "
    'Reply ONLY compact JSON: {"ok":1} or {"ok":0,"why":"<max 15 words>"}.'
)


def _is_localhost(url: str) -> bool:
    """Return True only when URL points to loopback hostnames."""
    host = (urlparse(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _build_opener(url: str) -> urllib.request.OpenerDirector:
    """Bypass HTTP_PROXY for localhost calls while preserving env proxy for external HTTPS."""
    if _is_localhost(url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def parse_judge_json(raw_text: str) -> tuple[bool, bool, str]:
    """Parse compact JudgeGuard JSON, returning (valid_parse, ok_flag, reason)."""
    text = (raw_text or "").strip()
    if not text:
        return False, False, "Empty judge response"

    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text).strip()

    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{[^{}]*\}", text, flags=re.DOTALL)
        if not match:
            return False, False, "Malformed judge JSON"
        try:
            obj = json.loads(match.group(0))
        except json.JSONDecodeError:
            return False, False, "Malformed judge JSON"

    if not isinstance(obj, dict) or "ok" not in obj:
        return False, False, "Missing ok key in judge JSON"

    raw_ok = obj["ok"]
    if raw_ok in (True, 1, "1"):
        ok_flag = True
    elif raw_ok in (False, 0, "0"):
        ok_flag = False
    else:
        return False, False, "Invalid ok value in judge JSON"

    why = str(obj.get("why", "")).strip()[:160]
    return True, ok_flag, why


def build_judge_payload(
    user_prompt: str,
    workflow_trace: list[str],
    grounding: dict[str, Any],
    action: dict[str, Any],
) -> dict[str, Any]:
    """Assemble compact token-bounded context payload for JudgeGuard."""
    return {
        "user_prompt": (user_prompt or "")[:400],
        "workflow_trace": list(workflow_trace[-8:]),
        "grounding": dict(grounding),
        "action": dict(action),
    }


class HybridLLMJudge:
    """Evaluates Reality, Sense, and Workflow Alignment via NVMe Ollama and OpenWebUI Cloud."""

    def __init__(self, config: JudgeConfig) -> None:
        self.config = config

    def _post_json(
        self,
        url: str,
        body: dict[str, Any],
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, dict[str, Any]]:
        """Execute a JSON HTTP POST using localhost-aware proxy handling."""
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers = {"Content-Type": "application/json", **headers}
        req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
        opener = _build_opener(url)
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return int(getattr(resp, "status", 200)), json.loads(raw)
        except urllib.error.HTTPError as err:
            raw_err = err.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw_err)
            except json.JSONDecodeError:
                parsed = {"error": raw_err[:200]}
            return int(err.code), parsed

    def _call_ollama(self, system_prompt: str, context_payload: dict[str, Any], timeout: float) -> tuple[bool, bool, str]:
        """Query local Ollama model and parse strict compact JSON."""
        url = f"{self.config.ollama_url}/api/generate"
        body = {
            "model": self.config.ollama_model,
            "system": system_prompt,
            "prompt": json.dumps(context_payload, ensure_ascii=False, separators=(",", ":")),
            "stream": False,
            "format": "json",
            "keep_alive": self.config.keep_alive,
            "options": {"num_predict": max(64, self.config.max_tokens), "temperature": 0, "num_ctx": 2048},
        }
        try:
            status, resp = self._post_json(url, body, {}, timeout)
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            return False, False, "Local Ollama unreachable"
        if status != 200:
            return False, False, f"Local Ollama HTTP {status}"
        return parse_judge_json(str(resp.get("response", "")))

    def _call_cloud_endpoint(
        self,
        url: str,
        system_prompt: str,
        context_payload: dict[str, Any],
        api_key: str,
    ) -> tuple[bool, bool, str, bool]:
        """Call an OpenAI-compatible Gemini endpoint; returns (valid, ok, why, retry_endpoint_unreachable)."""
        model = self.config.cloud_model
        if "generativelanguage.googleapis.com" in url and model.startswith("models/"):
            model = model.split("/", 1)[1]
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(context_payload, ensure_ascii=False, separators=(",", ":"))},
            ],
            "max_tokens": self.config.max_tokens,
            "temperature": 0,
        }
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        try:
            status, resp = self._post_json(url, body, headers, self.config.timeout_cloud)
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            return False, False, f"Cloud endpoint unreachable ({url})", True
        if status != 200:
            return False, False, f"Cloud HTTP {status}", False

        choices = resp.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            content = str(msg.get("content", ""))
        valid, ok_flag, why = parse_judge_json(content)
        return valid, ok_flag, why, False

    def _call_cloud(self, system_prompt: str, context_payload: dict[str, Any]) -> tuple[bool, bool, str]:
        """Rotate configured API keys through OpenWebUI proxy, with direct endpoint fallback if proxy is down."""
        if not self.config.api_keys:
            return False, False, "No cloud API keys configured"

        proxy_down = False
        last_err = "Cloud evaluation failed"
        for key in self.config.api_keys:
            valid, ok_flag, why, conn_err = self._call_cloud_endpoint(
                self.config.cloud_proxy_url, system_prompt, context_payload, key
            )
            if valid:
                return True, ok_flag, why
            last_err = why
            if conn_err:
                proxy_down = True
                break

        if proxy_down and self.config.cloud_direct_url and self.config.cloud_direct_url != self.config.cloud_proxy_url:
            for key in self.config.api_keys:
                valid, ok_flag, why, _ = self._call_cloud_endpoint(
                    self.config.cloud_direct_url, system_prompt, context_payload, key
                )
                if valid:
                    return True, ok_flag, why
                last_err = why

        return False, False, last_err

    def _offline_fallback(self, reason: str) -> dict[str, Any]:
        """Apply strict offline_policy when judges are unavailable."""
        allow_warn = self.config.offline_policy == "warn"
        return {
            "ok": allow_warn,
            "why": f"Judge unavailable ({reason})",
            "backend": "offline",
            "authoritative": False,
        }

    def warm_ollama(self, timeout: float = 8.0) -> bool:
        """Warm local Ollama model into NVMe/RAM keep_alive cache without blocking session start."""
        url = f"{self.config.ollama_url}/api/generate"
        body = {
            "model": self.config.ollama_model,
            "prompt": "ping",
            "stream": False,
            "keep_alive": self.config.keep_alive,
            "options": {"num_predict": 1, "temperature": 0, "num_ctx": 2048},
        }
        try:
            status, _ = self._post_json(url, body, {}, timeout)
            return status == 200
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            return False

    def evaluate_step(self, context_payload: dict[str, Any]) -> dict[str, Any]:
        """Evaluate PreToolUse Reality/Sense/Workflow alignment."""
        mode = self.config.judge_mode
        local_rejection: str | None = None

        if mode in {"hybrid", "local"}:
            valid, ok_flag, why = self._call_ollama(SYSTEM_PROMPT_STEP, context_payload, self.config.timeout_local)
            if valid and ok_flag:
                return {"ok": True, "why": why, "backend": "ollama", "authoritative": True}
            if valid and not ok_flag:
                local_rejection = why or "Rejected by local Reality/Sense check"
                if mode == "local":
                    return {"ok": False, "why": local_rejection, "backend": "ollama", "authoritative": True}
            elif mode == "local":
                return self._offline_fallback(why)

        if mode in {"hybrid", "cloud"}:
            c_valid, c_ok, c_why = self._call_cloud(SYSTEM_PROMPT_STEP, context_payload)
            if c_valid:
                return {"ok": c_ok, "why": c_why, "backend": "cloud", "authoritative": True}
            if local_rejection is not None:
                return {"ok": False, "why": local_rejection, "backend": "ollama", "authoritative": True}
            return self._offline_fallback(c_why)

        return self._offline_fallback(f"Unsupported judge_mode={mode}")

    def evaluate_stop(self, context_payload: dict[str, Any]) -> dict[str, Any]:
        """Evaluate Stop final turn coherence against user_prompt and workflow_trace."""
        mode = self.config.judge_mode
        if mode in {"hybrid", "cloud"}:
            c_valid, c_ok, c_why = self._call_cloud(SYSTEM_PROMPT_STOP, context_payload)
            if c_valid:
                return {"ok": c_ok, "why": c_why, "backend": "cloud", "authoritative": True}
            if mode == "cloud":
                return self._offline_fallback(c_why)

        valid, ok_flag, why = self._call_ollama(SYSTEM_PROMPT_STOP, context_payload, self.config.timeout_local)
        if valid:
            return {"ok": ok_flag, "why": why, "backend": "ollama", "authoritative": True}
        return self._offline_fallback(why)
