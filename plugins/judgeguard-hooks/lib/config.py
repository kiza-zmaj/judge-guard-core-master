"""Runtime configuration, SSRF allowlist, and key pooling for JudgeGuard hooks."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping
from urllib.parse import urlparse

DEFAULT_NVME_DIR = Path("/mnt/nvme/workspaces/kizamladjanijebac/judgeguard")
DEFAULT_OPENWEBUI_ENV = Path("/home/kizamladjanijebac/OPEN-WEB-UI-NEW/.env")
DEFAULT_CLOUD_DIRECT_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
DEFAULT_JUDGE_MODE = "codex"
DEFAULT_STOP_BACKEND = "codex"
DEFAULT_AGY_BIN = "agy"
DEFAULT_AGY_MODEL = "gemini-4-hydrogen-low"
DEFAULT_AGY_EFFORT = "low"
DEFAULT_AGY_TIMEOUT = 60.0
DEFAULT_CODEX_TERMINAL_URL = "http://127.0.0.1:8003"
DEFAULT_CODEX_MODEL = "gpt-5.6-terra"
_ALLOWED_JUDGE_MODES = frozenset({"codex", "cloud", "local"})
_ALLOWED_STOP_BACKENDS = frozenset({"agy", "codex"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ALLOWED_EXTERNAL_CLOUD_HOSTS = frozenset({"generativelanguage.googleapis.com"})
_WORKSPACE_BLOCKED_KEYS = frozenset(
    {
        "nvme_dir",
        "ollama_url",
        "cloud_proxy_url",
        "cloud_direct_url",
        "api_keys",
        "stop_backend",
        "agy_bin",
        "agy_model",
        "agy_effort",
        "agy_timeout",
        "codex_terminal_url",
        "codex_model",
        "codex_terminal_key",
        "no_fallback",
        "judge_mode",
        "offline_policy",
    }
)


@dataclass(frozen=True)
class JudgeConfig:
    """Immutable configuration resolved for a hook invocation."""

    nvme_dir: Path
    ollama_url: str
    ollama_model: str
    cloud_proxy_url: str
    cloud_direct_url: str
    cloud_model: str
    api_keys: tuple[str, ...]
    judge_mode: str
    offline_policy: str
    commit_mode: str
    auto_commit: str
    allow_push_default_branch: bool
    github_issue: int | None
    keep_alive: str
    max_tokens: int
    timeout_local: float
    timeout_cloud: float
    no_fallback: bool = True
    stop_backend: str = DEFAULT_STOP_BACKEND
    agy_bin: str = DEFAULT_AGY_BIN
    agy_model: str = DEFAULT_AGY_MODEL
    agy_effort: str = DEFAULT_AGY_EFFORT
    agy_timeout: float = DEFAULT_AGY_TIMEOUT
    codex_terminal_url: str = DEFAULT_CODEX_TERMINAL_URL
    codex_model: str = DEFAULT_CODEX_MODEL
    codex_timeout: float = 60.0
    codex_terminal_key: str = ""


def is_loopback_url(url: str) -> bool:
    """Return True only for http(s) URLs targeting loopback without embedded userinfo."""
    raw = (url or "").strip()
    if not raw:
        return False
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"}:
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def is_allowed_endpoint_url(url: str) -> bool:
    """Allow only loopback endpoints or HTTPS Google Gemini API endpoints (SSRF guard)."""
    raw = (url or "").strip()
    if not raw:
        return False
    if is_loopback_url(raw):
        return True
    parsed = urlparse(raw)
    if parsed.scheme != "https":
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").lower()
    return host in _ALLOWED_EXTERNAL_CLOUD_HOSTS


def _sanitize_url(url: Any, *, loopback_only: bool = False) -> str:
    candidate = str(url or "").strip()
    if not candidate:
        return ""
    if loopback_only:
        return candidate.rstrip("/") if is_loopback_url(candidate) else ""
    return candidate if is_allowed_endpoint_url(candidate) else ""


def _split_key_list(raw: str) -> list[str]:
    """Split semicolon/comma-separated keys cleanly."""
    return [part.strip().strip("\"'") for part in re.split(r"[;,]", raw) if part.strip().strip("\"'")]


def _coerce_key_list(value: Any) -> list[str]:
    """Normalize JSON string or list api_keys values into a flat key list."""
    if isinstance(value, str):
        return _split_key_list(value)
    if isinstance(value, list):
        keys: list[str] = []
        for item in value:
            if isinstance(item, str):
                keys.extend(_split_key_list(item))
        return keys
    return []


def _dedupe_preserve(items: list[str]) -> list[str]:
    """Return unique non-empty strings while preserving original order."""
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def parse_env_keys(env_path: Path, var_names: tuple[str, ...]) -> list[str]:
    """Extract and deduplicate API keys from selected variables in a .env file."""
    if not env_path.is_file():
        return []

    by_var: dict[str, list[str]] = {name: [] for name in var_names}
    try:
        content = env_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        if key not in by_var:
            continue
        cleaned = val.strip()
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
            cleaned = cleaned[1:-1]
        by_var[key].extend(_split_key_list(cleaned))

    ordered: list[str] = []
    for name in var_names:
        ordered.extend(by_var[name])
    return _dedupe_preserve(ordered)


def _load_json_dict(path: Path) -> dict[str, Any]:
    """Load a JSON object file, returning an empty dict on missing or invalid JSON."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _as_bool(value: Any, default: bool = False) -> bool:
    """Parse boolean config values from JSON or environment strings."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_int(value: Any, default: int, minimum: int | None = None) -> int:
    """Parse integer setting safely without crashing hooks on malformed env values."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    if minimum is not None:
        return max(minimum, parsed)
    return parsed


def _as_float(value: Any, default: float, minimum: float | None = None) -> float:
    """Parse float setting safely without crashing hooks on malformed env values."""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = default
    if minimum is not None:
        return max(minimum, parsed)
    return parsed


def _as_int_or_none(value: Any) -> int | None:
    """Parse optional integer setting (e.g. github_issue)."""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def load_config(cwd: str | Path | None = None, env: Mapping[str, str] | None = None) -> JudgeConfig:
    """Resolve configuration from defaults, trusted global JSON, restricted workspace JSON, .env, and JG_* env vars."""
    environ = os.environ if env is None else env
    work_dir = Path(cwd).expanduser() if cwd is not None and str(cwd).strip() else None
    home_dir = Path(environ.get("HOME", str(Path.home())))

    merged: dict[str, Any] = {
        "nvme_dir": str(DEFAULT_NVME_DIR),
        "ollama_url": "http://127.0.0.1:11434",
        "ollama_model": "qwen2.5-coder:1.5b",
        "cloud_proxy_url": "",
        "cloud_direct_url": DEFAULT_CLOUD_DIRECT_URL,
        "cloud_model": "gemini-3.5-flash-lite",
        "judge_mode": DEFAULT_JUDGE_MODE,
        "offline_policy": "deny",
        "commit_mode": "stop",
        "auto_commit": "optin",
        "allow_push_default_branch": False,
        "github_issue": None,
        "keep_alive": "30m",
        "max_tokens": 40,
        "timeout_local": 10.0,
        "timeout_cloud": 12.0,
        "no_fallback": True,
        "stop_backend": DEFAULT_STOP_BACKEND,
        "agy_bin": DEFAULT_AGY_BIN,
        "agy_model": DEFAULT_AGY_MODEL,
        "agy_effort": DEFAULT_AGY_EFFORT,
        "agy_timeout": DEFAULT_AGY_TIMEOUT,
        "codex_terminal_url": DEFAULT_CODEX_TERMINAL_URL,
        "codex_model": DEFAULT_CODEX_MODEL,
        "codex_timeout": 60.0,
        "codex_terminal_key": "",
    }

    global_cfg = _load_json_dict(home_dir / ".gemini" / "judgeguard.json")
    merged.update(global_cfg)

    if work_dir is not None:
        workspace_cfg = _load_json_dict(work_dir / ".judgeguard.json")
        for k, v in workspace_cfg.items():
            if k not in _WORKSPACE_BLOCKED_KEYS:
                merged[k] = v

    env_overrides = {
        "JG_NVME_DIR": "nvme_dir",
        "JG_OLLAMA_URL": "ollama_url",
        "JG_OLLAMA_MODEL": "ollama_model",
        "JG_CLOUD_PROXY_URL": "cloud_proxy_url",
        "JG_CLOUD_DIRECT_URL": "cloud_direct_url",
        "JG_CLOUD_MODEL": "cloud_model",
        "JG_JUDGE_MODE": "judge_mode",
        "JG_OFFLINE_POLICY": "offline_policy",
        "JG_COMMIT_MODE": "commit_mode",
        "JG_AUTO_COMMIT": "auto_commit",
        "JG_ALLOW_PUSH_DEFAULT_BRANCH": "allow_push_default_branch",
        "JG_GH_ISSUE": "github_issue",
        "JG_KEEP_ALIVE": "keep_alive",
        "JG_MAX_TOKENS": "max_tokens",
        "JG_TIMEOUT_LOCAL": "timeout_local",
        "JG_TIMEOUT_CLOUD": "timeout_cloud",
        "JG_NO_FALLBACK": "no_fallback",
        "JG_STOP_BACKEND": "stop_backend",
        "JG_AGY_BIN": "agy_bin",
        "JG_AGY_MODEL": "agy_model",
        "JG_AGY_EFFORT": "agy_effort",
        "JG_AGY_TIMEOUT": "agy_timeout",
        "JG_CODEX_TERMINAL_URL": "codex_terminal_url",
        "JG_CODEX_MODEL": "codex_model",
        "JG_CODEX_TIMEOUT": "codex_timeout",
        "JG_CODEX_TERMINAL_KEY": "codex_terminal_key",
    }
    for env_key, cfg_key in env_overrides.items():
        if env_key in environ and environ[env_key] != "":
            merged[cfg_key] = environ[env_key]

    owui_env_path = Path(environ.get("JG_OPENWEBUI_ENV", str(DEFAULT_OPENWEBUI_ENV))).expanduser()
    key_pool: list[str] = []
    if environ.get("JG_API_KEYS"):
        key_pool.extend(_split_key_list(environ["JG_API_KEYS"]))
    key_pool.extend(_coerce_key_list(global_cfg.get("api_keys")))
    key_pool.extend(parse_env_keys(owui_env_path, ("OPENAI_API_KEYS", "GEMINI_API_KEYS", "GEMINI_AUDIO_API_KEY")))
    if work_dir is not None:
        key_pool.extend(parse_env_keys(work_dir / ".env", ("GEMINI_API_KEYS", "GEMINI_API_KEY")))

    codex_key = str(merged.get("codex_terminal_key") or "").strip()
    if not codex_key:
        codex_keys = parse_env_keys(owui_env_path, ("FKSAVA45_OPEN_TERMINAL_API_KEY", "OPEN_TERMINAL_API_KEY"))
        codex_key = codex_keys[0] if codex_keys else ""

    raw_judge_mode = str(merged.get("judge_mode") or DEFAULT_JUDGE_MODE).strip().lower()
    judge_mode = raw_judge_mode if raw_judge_mode in _ALLOWED_JUDGE_MODES else DEFAULT_JUDGE_MODE
    raw_stop_backend = str(merged.get("stop_backend") or DEFAULT_STOP_BACKEND).strip().lower()
    stop_backend = raw_stop_backend if raw_stop_backend in _ALLOWED_STOP_BACKENDS else DEFAULT_STOP_BACKEND

    return JudgeConfig(
        nvme_dir=Path(str(merged["nvme_dir"])).expanduser(),
        ollama_url=_sanitize_url(merged["ollama_url"], loopback_only=True),
        ollama_model=str(merged["ollama_model"]),
        cloud_proxy_url=_sanitize_url(merged["cloud_proxy_url"]),
        cloud_direct_url=_sanitize_url(merged["cloud_direct_url"]),
        cloud_model=str(merged["cloud_model"]),
        api_keys=tuple(_dedupe_preserve(key_pool)),
        judge_mode=judge_mode,
        offline_policy=str(merged["offline_policy"]).lower(),
        commit_mode=str(merged["commit_mode"]).lower(),
        auto_commit=str(merged["auto_commit"]).lower(),
        allow_push_default_branch=_as_bool(merged["allow_push_default_branch"], False),
        github_issue=_as_int_or_none(merged.get("github_issue")),
        keep_alive=str(merged["keep_alive"]),
        max_tokens=_as_int(merged["max_tokens"], 40, minimum=8),
        timeout_local=_as_float(merged["timeout_local"], 10.0, minimum=1.0),
        timeout_cloud=_as_float(merged["timeout_cloud"], 12.0, minimum=1.0),
        no_fallback=_as_bool(merged["no_fallback"], True),
        stop_backend=stop_backend,
        agy_bin=str(merged.get("agy_bin") or DEFAULT_AGY_BIN).strip() or DEFAULT_AGY_BIN,
        agy_model=str(merged.get("agy_model") or DEFAULT_AGY_MODEL).strip() or DEFAULT_AGY_MODEL,
        agy_effort=str(merged.get("agy_effort") or "").strip(),
        agy_timeout=_as_float(merged.get("agy_timeout"), DEFAULT_AGY_TIMEOUT, minimum=5.0),
        codex_terminal_url=_sanitize_url(merged["codex_terminal_url"], loopback_only=True),
        codex_model=str(merged["codex_model"]).strip() or DEFAULT_CODEX_MODEL,
        codex_timeout=_as_float(merged["codex_timeout"], 60.0, minimum=5.0),
        codex_terminal_key=codex_key,
    )
