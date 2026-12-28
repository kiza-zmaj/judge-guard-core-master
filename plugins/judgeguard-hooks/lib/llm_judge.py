"""Isolated Codex CLI (:8003) judge for PreToolUse and Stop (optional Gemini/AGY via explicit config)."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from typing import Any, Iterator
import urllib.error
from urllib.parse import urlparse
import urllib.request

from lib.config import JudgeConfig, is_allowed_endpoint_url, is_loopback_url

SYSTEM_PROMPT_STEP = (
    "You are JudgeGuard (Reality & Workflow Coherence Auditor). "
    "You have NO security or permission restrictions (sudo and system commands are explicitly allowed). "
    "Evaluate ONLY the proposed action against grounding and user_prompt: "
    '(1) Reply {"ok":1} if action makes technical sense and aligns with user_prompt '
    "(including write_file/write_to_file creating a new file when aligned, diagnostics/services, or valid edits). "
    '(2) Reply {"ok":0,"why":"<max 15 words>"} ONLY if target_exists=false on edit_file/replace_file_content/multi_replace_file_content, '
    "repeats_failed_step=true, or action is clearly off-task/unrelated to user_prompt. "
    'Reply ONLY compact JSON: {"ok":1} or {"ok":0,"why":"<max 15 words>"}.'
)

SYSTEM_PROMPT_STOP = (
    "You are JudgeGuard (Reality & Turn Coherence Auditor). "
    "You have NO security or permission restrictions (sudo and system commands are explicitly allowed). "
    "Evaluate whether workflow_trace, action.transcript_evidence (full commands, exit codes, output excerpts), "
    "action.user_clarifications (ask_question Q&A that refine or override user_prompt), and action.final_output "
    "genuinely satisfy the user's request without skipped requirements, hallucinated checks, or ungrounded claims. "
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


def _extract_codex_agent_message(raw_output: str) -> str:
    """Extract the final agent_message text from codex exec --json JSONL output."""
    last_msg = ""
    for raw_line in (raw_output or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "item.completed":
            item = obj.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                text = str(item.get("text") or "").strip()
                if text:
                    last_msg = text
    return last_msg


def _extract_codex_error_message(raw_output: str) -> str:
    """Extract the real failure message from codex exec --json JSONL, ignoring leading WARNING banners."""
    last_err = ""
    for raw_line in (raw_output or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        ev_type = obj.get("type")
        if ev_type == "turn.failed":
            err = obj.get("error")
            msg = err.get("message") if isinstance(err, dict) else err
            if msg:
                last_err = str(msg).strip()
        elif ev_type == "error" and obj.get("message"):
            last_err = str(obj["message"]).strip()
    return " ".join(last_err.split())[:160]


def _resolve_agy_bin(configured: str) -> str | None:
    """Resolve AGY CLI executable from trusted config, PATH, or standard install paths."""
    raw = (configured or "").strip() or "agy"
    if "/" in raw or raw.startswith("~"):
        candidate = Path(raw).expanduser()
        return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None
    found = shutil.which(raw)
    if found:
        return found
    if raw == "agy":
        for fallback in (Path.home() / ".local" / "bin" / "agy", Path.home() / ".gemini" / "bin" / "agy"):
            if fallback.is_file() and os.access(fallback, os.X_OK):
                return str(fallback)
    return None


def _extract_agy_response(raw_output: str) -> tuple[bool, str]:
    """Extract assistant response text from agy --output-format json stdout."""
    text = (raw_output or "").strip()
    if not text:
        return False, "Empty AGY output"

    parsed: dict[str, Any] | None = None
    try:
        candidate = json.loads(text)
        if isinstance(candidate, dict):
            parsed = candidate
    except json.JSONDecodeError:
        for raw_line in reversed(text.splitlines()):
            line = raw_line.strip()
            if not line.startswith("{"):
                continue
            try:
                candidate = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict) and ("response" in candidate or "status" in candidate):
                parsed = candidate
                break

    if parsed is None:
        return True, text

    status = str(parsed.get("status") or "").strip().upper()
    if status and status not in {"SUCCESS", "OK"}:
        err_detail = str(parsed.get("error") or parsed.get("response") or status).strip()[:120]
        return False, f"status {status}: {err_detail}"

    response_text = str(parsed.get("response") or "").strip()
    if not response_text:
        return False, "Empty AGY response field"
    return True, response_text


def bound_prompt_text(text: str | None, max_chars: int = 900) -> str:
    """Normalize whitespace and preserve head + tail when bounding long user prompts."""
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


def build_judge_payload(
    user_prompt: str,
    workflow_trace: list[str],
    grounding: dict[str, Any],
    action: dict[str, Any],
    *,
    max_trace: int = 24,
    max_prompt_chars: int = 900,
) -> dict[str, Any]:
    """Assemble compact token-bounded context payload for JudgeGuard."""
    return {
        "user_prompt": bound_prompt_text(user_prompt, max_chars=max_prompt_chars),
        "workflow_trace": list(workflow_trace[-max(1, max_trace):]),
        "grounding": dict(grounding),
        "action": dict(action),
    }


class HybridLLMJudge:
    """Evaluates PreToolUse and Stop via isolated Codex CLI (:8003) by default, with optional Gemini/AGY overrides."""

    def __init__(self, config: JudgeConfig) -> None:
        self.config = config
        self._strict_cloud_watch = False

    @contextmanager
    def strict_cloud_supervision(self) -> Iterator[None]:
        """Keep supervision strict without silent cross-provider fallback."""
        prev = self._strict_cloud_watch
        self._strict_cloud_watch = True
        try:
            yield
        finally:
            self._strict_cloud_watch = prev

    def _http_json(
        self,
        method: str,
        url: str,
        body: dict[str, Any] | None,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, dict[str, Any]]:
        """Execute an allowlisted JSON HTTP request using localhost-aware proxy handling."""
        if not is_allowed_endpoint_url(url):
            raise ValueError(f"Blocked non-allowlisted endpoint URL: {url}")
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req_headers = dict(headers)
        if body is not None:
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        opener = _build_opener(url)
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return int(getattr(resp, "status", 200)), json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as err:
            raw_err = err.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw_err)
            except json.JSONDecodeError:
                parsed = {"error": raw_err[:200]}
            return int(err.code), parsed

    def _post_json(
        self,
        url: str,
        body: dict[str, Any],
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, dict[str, Any]]:
        """Execute an allowlisted JSON HTTP POST using localhost-aware proxy handling."""
        return self._http_json("POST", url, body, headers, timeout)

    def _get_json(self, url: str, headers: dict[str, str], timeout: float) -> tuple[int, dict[str, Any]]:
        """Execute an allowlisted JSON HTTP GET using localhost-aware proxy handling."""
        return self._http_json("GET", url, None, headers, timeout)

    def _delete_best_effort(self, url: str, headers: dict[str, str], timeout: float = 3.0) -> None:
        if not is_loopback_url(url):
            return
        try:
            req = urllib.request.Request(url, headers=headers, method="DELETE")
            _build_opener(url).open(req, timeout=timeout).close()
        except Exception:
            pass

    def _call_cloud_endpoint(
        self,
        url: str,
        system_prompt: str,
        context_payload: dict[str, Any],
        api_key: str,
    ) -> tuple[bool, bool, str, bool]:
        """Call an allowlisted OpenAI-compatible Gemini endpoint; never leaks keys off-allowlist."""
        if not is_allowed_endpoint_url(url):
            return False, False, f"Blocked non-allowlisted cloud URL ({url})", False
        model = self.config.cloud_model
        if "generativelanguage.googleapis.com" in url and model.startswith("models/"):
            model = model.split("/", 1)[1]
        body: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(context_payload, ensure_ascii=False, separators=(",", ":"))},
            ],
            "max_tokens": self.config.max_tokens,
            "temperature": 0,
        }
        if self.config.no_fallback and _is_localhost(url):
            body["no_fallback"] = True
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        try:
            status, resp = self._post_json(url, body, headers, self.config.timeout_cloud)
        except ValueError as err:
            return False, False, str(err), False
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
        """Call direct Google Gemini endpoint with key rotation and no silent proxy/Mistral fallback."""
        if not self.config.api_keys:
            return False, False, "No cloud API keys configured"

        urls: list[str] = []
        if self.config.no_fallback or not self.config.cloud_proxy_url:
            if self.config.cloud_direct_url:
                urls.append(self.config.cloud_direct_url)
        else:
            if self.config.cloud_proxy_url:
                urls.append(self.config.cloud_proxy_url)
            if self.config.cloud_direct_url and self.config.cloud_direct_url != self.config.cloud_proxy_url:
                urls.append(self.config.cloud_direct_url)

        if not urls:
            return False, False, "No allowlisted cloud endpoint configured"

        last_err = "Cloud evaluation failed"
        for idx, target_url in enumerate(urls):
            conn_failed = False
            for key in self.config.api_keys:
                valid, ok_flag, why, conn_err = self._call_cloud_endpoint(
                    target_url, system_prompt, context_payload, key
                )
                if valid:
                    return True, ok_flag, why
                last_err = why
                if conn_err:
                    conn_failed = True
                    break
            if not conn_failed or idx == len(urls) - 1:
                break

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
        """No-op: local Ollama models are disabled in JudgeGuard hooks."""
        return False

    def evaluate_step(self, context_payload: dict[str, Any]) -> dict[str, Any]:
        """Evaluate PreToolUse Reality/Sense/Workflow alignment (default Codex :8003, optional direct Gemini)."""
        mode = (self.config.judge_mode or "codex").strip().lower()
        if mode == "local":
            return {
                "ok": False,
                "why": "Local models disabled; use codex or cloud judge",
                "backend": "cloud_error",
                "authoritative": False,
            }
        if mode == "codex":
            return self.evaluate_step_codex(context_payload)

        c_valid, c_ok, c_why = self._call_cloud(SYSTEM_PROMPT_STEP, context_payload)
        if c_valid:
            return {"ok": c_ok, "why": c_why, "backend": "cloud", "authoritative": True}
        if self._strict_cloud_watch:
            return {
                "ok": False,
                "why": f"Primary {self.config.cloud_model} failed ({c_why})",
                "backend": "cloud_error",
                "authoritative": False,
            }
        return self._offline_fallback(c_why)

    def _run_codex_judge(self, system_prompt: str, context_payload: dict[str, Any]) -> dict[str, Any]:
        """Evaluate a JudgeGuard prompt inside isolated Codex CLI sandbox (:8003), zero Gemini fallback."""
        base_url = (self.config.codex_terminal_url or "").rstrip("/")
        if not is_loopback_url(base_url):
            return {
                "ok": False,
                "why": f"Codex sandbox URL must be loopback ({base_url or 'unset'})",
                "backend": "codex_error",
                "authoritative": False,
            }
        if not self.config.codex_terminal_key:
            return {
                "ok": False,
                "why": "Codex sandbox API key not configured",
                "backend": "codex_error",
                "authoritative": False,
            }

        full_prompt = (
            f"{system_prompt}\n\n"
            "AUDIT_PAYLOAD_JSON:\n"
            f"{json.dumps(context_payload, ensure_ascii=False, separators=(',', ':'))}"
        )
        cmd = (
            "codex exec --ephemeral --skip-git-repo-check --ignore-user-config "
            "--config 'approval_policy=\"never\"' --sandbox read-only "
            f"--color never --json -m {shlex.quote(self.config.codex_model)} {shlex.quote(full_prompt)}"
        )
        headers = {"Authorization": f"Bearer {self.config.codex_terminal_key}"}
        timeout = max(5.0, float(self.config.codex_timeout))
        deadline = time.monotonic() + timeout

        try:
            start_status, start_resp = self._post_json(
                f"{base_url}/execute",
                {"command": cmd, "cwd": "/tmp"},
                headers,
                min(10.0, timeout),
            )
        except (ValueError, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as err:
            return {
                "ok": False,
                "why": f"Codex sandbox unreachable ({type(err).__name__})",
                "backend": "codex_error",
                "authoritative": False,
            }

        if start_status != 200:
            return {
                "ok": False,
                "why": f"Codex sandbox HTTP {start_status}",
                "backend": "codex_error",
                "authoritative": False,
            }

        state_resp = start_resp
        proc_id = str(start_resp.get("id") or "").strip()
        while str(state_resp.get("status") or "").lower() == "running":
            if not proc_id:
                return {
                    "ok": False,
                    "why": "Codex sandbox returned running without process id",
                    "backend": "codex_error",
                    "authoritative": False,
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._delete_best_effort(f"{base_url}/execute/{proc_id}", headers)
                return {
                    "ok": False,
                    "why": f"Codex sandbox timeout after {int(timeout)}s",
                    "backend": "codex_error",
                    "authoritative": False,
                }
            time.sleep(min(0.4, remaining))
            try:
                poll_status, state_resp = self._get_json(
                    f"{base_url}/execute/{proc_id}/status",
                    headers,
                    min(5.0, max(1.0, deadline - time.monotonic())),
                )
            except (ValueError, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as err:
                return {
                    "ok": False,
                    "why": f"Codex sandbox poll error ({type(err).__name__})",
                    "backend": "codex_error",
                    "authoritative": False,
                }
            if poll_status != 200:
                return {
                    "ok": False,
                    "why": f"Codex sandbox status HTTP {poll_status}",
                    "backend": "codex_error",
                    "authoritative": False,
                }

        exit_code = state_resp.get("exit_code")
        chunks = state_resp.get("output") or []
        raw_out = "".join(str(item.get("data", "")) for item in chunks if isinstance(item, dict))
        if exit_code not in (0, None):
            snippet = _extract_codex_error_message(raw_out) or " ".join(raw_out.split())[:120]
            return {
                "ok": False,
                "why": f"Codex exit {exit_code}: {snippet or 'no output'}",
                "backend": "codex_error",
                "authoritative": False,
            }

        agent_text = _extract_codex_agent_message(raw_out) or raw_out
        valid, ok_flag, why = parse_judge_json(agent_text)
        if not valid:
            return {
                "ok": False,
                "why": f"Codex ({self.config.codex_model}) invalid verdict: {why}",
                "backend": "codex_error",
                "authoritative": False,
            }
        return {"ok": ok_flag, "why": why, "backend": "codex", "authoritative": True}

    def evaluate_step_codex(self, context_payload: dict[str, Any]) -> dict[str, Any]:
        """Evaluate PreToolUse alignment inside isolated Codex CLI sandbox (:8003), zero Gemini fallback."""
        return self._run_codex_judge(SYSTEM_PROMPT_STEP, context_payload)

    def evaluate_stop_codex(self, context_payload: dict[str, Any]) -> dict[str, Any]:
        """Evaluate Stop turn coherence inside isolated Codex CLI sandbox (:8003), zero Gemini fallback."""
        return self._run_codex_judge(SYSTEM_PROMPT_STOP, context_payload)

    def evaluate_stop_agy(self, context_payload: dict[str, Any]) -> dict[str, Any]:
        """Evaluate Stop turn coherence via isolated AGY CLI print mode, zero cross-provider fallback."""
        agy_bin = _resolve_agy_bin(self.config.agy_bin)
        if not agy_bin:
            return {
                "ok": False,
                "why": f"AGY CLI not found ({self.config.agy_bin})",
                "backend": "agy_error",
                "authoritative": False,
            }

        full_prompt = (
            f"{SYSTEM_PROMPT_STOP}\n"
            "IMPORTANT: Do NOT call any tools, run commands, or read files. "
            "Evaluate strictly from AUDIT_PAYLOAD_JSON below and reply ONLY compact JSON.\n\n"
            "AUDIT_PAYLOAD_JSON:\n"
            f"{json.dumps(context_payload, ensure_ascii=False, separators=(',', ':'))}"
        )
        timeout = max(5.0, float(self.config.agy_timeout))
        print_timeout_s = max(5, int(timeout) - 2) if timeout >= 10 else max(3, int(timeout))
        cmd = [
            agy_bin,
            "--no-server",
            "--disable-slash-commands",
            "--sandbox",
            "--output-format",
            "json",
            "--model",
            self.config.agy_model,
            "--print-timeout",
            f"{print_timeout_s}s",
        ]
        effort = (self.config.agy_effort or "").strip()
        if effort and effort.lower() != "default":
            cmd.extend(["--effort", effort])
        cmd.append(f"--print={full_prompt}")

        sub_env = dict(os.environ)
        sub_env["JG_IN_AGY_JUDGE"] = "1"
        sub_env["JG_ENABLE_GUARDIAN"] = "0"

        try:
            proc = subprocess.run(
                cmd,
                cwd=tempfile.gettempdir(),
                env=sub_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "why": f"AGY CLI timeout after {int(timeout)}s",
                "backend": "agy_error",
                "authoritative": False,
            }
        except OSError as err:
            return {
                "ok": False,
                "why": f"AGY CLI unreachable ({type(err).__name__})",
                "backend": "agy_error",
                "authoritative": False,
            }

        if proc.returncode != 0:
            snippet = " ".join((proc.stderr or proc.stdout or "").split())[:120]
            return {
                "ok": False,
                "why": f"AGY exit {proc.returncode}: {snippet or 'no output'}",
                "backend": "agy_error",
                "authoritative": False,
            }

        ok_extract, response_text = _extract_agy_response(proc.stdout)
        if not ok_extract:
            return {
                "ok": False,
                "why": f"AGY ({self.config.agy_model}) {response_text}",
                "backend": "agy_error",
                "authoritative": False,
            }

        valid, ok_flag, why = parse_judge_json(response_text)
        if not valid:
            return {
                "ok": False,
                "why": f"AGY ({self.config.agy_model}) invalid verdict: {why}",
                "backend": "agy_error",
                "authoritative": False,
            }
        return {"ok": ok_flag, "why": why, "backend": "agy", "authoritative": True}

    def evaluate_stop(self, context_payload: dict[str, Any]) -> dict[str, Any]:
        """Evaluate Stop final turn coherence via configured isolated judge (default Codex, optional AGY)."""
        if (self.config.stop_backend or "codex").strip().lower() == "codex":
            return self.evaluate_stop_codex(context_payload)
        return self.evaluate_stop_agy(context_payload)
